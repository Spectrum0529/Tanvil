use crate::{ledger::Targets, Config, EngineError, MarketBuffer};
use rayon::prelude::*;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::ops::Range;
use std::sync::{Arc, Mutex, OnceLock};

type Group = (Arc<[u16]>, usize);
pub type Groups = Mutex<HashMap<String, Group>>;

// Reset-specific classifications belong to the job, never the shared registry.
pub fn group(m: &MarketBuffer, chain: Option<&Arc<crate::options::Chain>>, groups: Option<&Groups>,
             name: &str, reset: usize) -> Result<Group, EngineError> {
    if let Some((chain,col)) = chain.filter(|_| reset>0).and_then(|c| c.derived(name)) {
        if reset>=m.t { return Err("invalid reset day".into()); }
        let mut labels = HashMap::new();
        let mut ids = Vec::with_capacity(m.t*m.n);
        for &v in chain.surface_column(m,reset,col).iter() {
            let key = if !v.is_finite() { f64::NAN.to_bits() } else if v==0. { 0 } else { v.to_bits() };
            let n = labels.len();
            ids.push(*labels.entry(key).or_insert(n as u16));
            if labels.len()>4096 || labels.len()*m.t>10_000_000 {
                return Err("attribution group budget exceeded".into());
            }
        }
        return Ok((ids.into(),labels.len()));
    }
    groups.and_then(|g| g.lock().unwrap().get(name).cloned()).ok_or_else(|| "unregistered group feature".into())
}
mod extended;
use extended::{ema, paired, neutralize};

type Key = [u8; 32];
type Series = Arc<Vec<f64>>;
pub type Features = Mutex<HashMap<String, Series>>;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Window { Momentum, Volatility, Mean, Lag, Delta, Min, Max, Sum, Zscore, Rank,
              Std, Var, Skew, Decay, ArgMin, ArgMax }

#[derive(Clone, Copy)]
enum UnaryOp { Neg, Abs, Log, Log1p, Sqrt, Exp, Sign }

impl UnaryOp {
    #[inline]
    fn apply(self, x: f64) -> f64 {
        match self {
            Self::Neg => -x,
            Self::Abs => x.abs(),
            Self::Sqrt => x.sqrt(),
            Self::Exp => x.exp(),
            Self::Log1p => x.ln_1p(),
            Self::Sign => if x == 0. { 0. } else { x.signum() },
            Self::Log => if x > 0. { x.ln() } else { f64::NAN },
        }
    }
}

#[derive(Clone, Copy)]
enum BinOp { Add, Sub, Mul, Div, Min, Max, Pow, SignedPower, Gt, Lt, Ge, Le, Eq, Ne, And, Or, Fill }

impl BinOp {
    #[inline]
    fn checked(self, x: f64, y: f64) -> f64 {
        if matches!(self, Self::Fill) { return self.apply(x, y); }
        let v = self.apply(x, y);
        if x.is_finite() && y.is_finite() && v.is_finite() { v } else { f64::NAN }
    }

    #[inline]
    fn apply(self, x: f64, y: f64) -> f64 {
        match self {
            Self::Add => x + y,
            Self::Sub => x - y,
            Self::Mul => x * y,
            Self::Div => x / y,
            Self::Min => x.min(y),
            Self::Max => x.max(y),
            Self::Pow => x.powf(y),
            Self::SignedPower => UnaryOp::Sign.apply(x) * x.abs().powf(y),
            Self::Gt => u8::from(x > y) as f64,
            Self::Lt => u8::from(x < y) as f64,
            Self::Ge => u8::from(x >= y) as f64,
            Self::Le => u8::from(x <= y) as f64,
            Self::Eq => u8::from(x == y) as f64,
            Self::Ne => u8::from(x != y) as f64,
            Self::And => u8::from(x != 0. && y != 0.) as f64,
            Self::Or => u8::from(x != 0. || y != 0.) as f64,
            Self::Fill => if x.is_finite() { x } else if y.is_finite() { y } else { f64::NAN },
        }
    }
}

#[derive(Clone, Copy)]
enum Ternary { Where, Clip }

enum Op {
    Constant(f64),
    Raw,
    Hfq,
    Volume,
    DollarVolume,
    Price(fn(&MarketBuffer) -> &[i64]),
    Feature(Series),
    Surface(Arc<crate::options::Chain>, usize),
    Window(Window, usize, usize),
    Ema { window: usize, child: usize, start: usize },
    Window2 { corr: bool, window: usize, x: usize, y: usize },
    Neutral(Arc<[u16]>, usize, usize),
    Select(Ternary, usize, usize, usize),
    Cross(String, usize),
    Regress(usize, usize),
    Unary(UnaryOp, usize),
    Binary(BinOp, usize, usize),
}

impl Op {
    fn inputs(&self) -> [Option<usize>; 3] {
        match *self {
            Self::Window(_, _, a) | Self::Unary(_, a) | Self::Cross(_, a) |
            Self::Neutral(_, _, a) | Self::Ema { child: a, .. } => [Some(a), None, None],
            Self::Binary(_, a, b) | Self::Regress(a, b) | Self::Window2 { x: a, y: b, .. } => [Some(a), Some(b), None],
            Self::Select(_, a, b, c) => [Some(a), Some(b), Some(c)],
            _ => [None; 3],
        }
    }
}

// Batch peers share through the bounded cache. Only repeated inputs
// within one expression need to stay live until its root is complete.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Sharing { Single, Batch, Local }

#[derive(Clone)]
pub struct Node {
    reset_day: usize,
    ops: Arc<[(Key, Op)]>,
    leading: Arc<[usize]>,
    root: usize,
    shared: Vec<Sharing>,
    batch: bool,
}

pub fn compile(code: &[(String, String)], m: &MarketBuffer, prefix: &str, reset_day: usize) -> Result<Node, EngineError> {
    compile_registered(code, m, prefix, reset_day, None, None, None)
}

pub fn compile_registered(code: &[(String, String)], m: &MarketBuffer, prefix: &str, reset_day: usize,
                          groups: Option<&Groups>, features: Option<&Features>,
                          chain: Option<&Arc<crate::options::Chain>>) -> Result<Node, EngineError> {
    if reset_day >= m.t { return Err("invalid reset day".into()); }
    if code.len() > 256 { return Err("factor program exceeds 256 nodes".into()); }
    let mut stack: Vec<usize> = Vec::new();
    let mut ops = Vec::<(Key, Op)>::new();
    let mut uses = Vec::new();
    let mut leading = Vec::<usize>::new();
    // History is independent of missing-value substitution. It sets the reset
    // boundary of a stateful parent even if the child has no missing prefix.
    let mut history = Vec::<usize>::new();
    let mut memo = HashMap::new();
    for (op, value) in code {
        let mut operand = || stack.pop().ok_or("missing operand");
        let node = match op.as_str() {
            "constant" => {
                let x: f64 = value.parse().map_err(|_| "invalid constant")?;
                if !x.is_finite() { return Err("constant must be finite".into()); }
                Op::Constant(x)
            }
            "open" => Op::Price(|m| &m.open_atoms),
            "high" => Op::Price(|m| &m.high_atoms),
            "low" => Op::Price(|m| &m.low_atoms),
            "dollar_volume" => Op::DollarVolume,
            "close" => Op::Raw,
            "hfq" => Op::Hfq,
            "volume" => Op::Volume,
            "feature" => {
                match chain.filter(|_| reset_day>0).and_then(|c| c.derived(value)) {
                    Some((chain,col)) => Op::Surface(chain,col),
                    None => Op::Feature(m.features.get(value).cloned()
                        .or_else(|| features.and_then(|f| f.lock().unwrap().get(value).cloned()))
                        .ok_or_else(|| format!("unknown operator or feature: {op} {value}"))?),
                }
            }
            "momentum" | "volatility" | "sma" | "lag" | "delta" | "ts_min" | "ts_max" | "ts_sum" | "ts_zscore" | "ts_rank" |
            "ts_std" | "ts_var" | "ts_skew" | "ts_decay_linear" | "ts_argmin" | "ts_argmax" => {
                let w = value.parse::<usize>().map_err(|_| "invalid window")?;
                if !(1..=100_000).contains(&w) { return Err("invalid window".into()); }
                let kind = match op.as_str() {
                    "momentum" => Window::Momentum,
                    "volatility" => Window::Volatility,
                    "sma" => Window::Mean,
                    "lag" => Window::Lag,
                    "delta" => Window::Delta,
                    "ts_min" => Window::Min,
                    "ts_max" => Window::Max,
                    "ts_zscore" => Window::Zscore,
                    "ts_rank" => Window::Rank,
                    "ts_std" => Window::Std,
                    "ts_var" => Window::Var,
                    "ts_skew" => Window::Skew,
                    "ts_decay_linear" => Window::Decay,
                    "ts_argmin" => Window::ArgMin,
                    "ts_argmax" => Window::ArgMax,
                    _ => Window::Sum,
                };
                Op::Window(kind, w, operand()?)
            }
            "ema" | "ts_corr" | "ts_cov" => {
                let w = value.parse::<usize>().map_err(|_| "invalid window")?;
                if !(1..=100_000).contains(&w) { return Err("invalid window".into()); }
                if op == "ema" {
                    let child = operand()?;
                    let start = if reset_day == 0 { 0 } else { reset_day.saturating_add(history[child]) };
                    Op::Ema { window: w, child, start }
                } else {
                    if w < 2 { return Err("invalid pair window".into()); }
                    let y = operand()?;
                    Op::Window2 { corr: op == "ts_corr", window: w, x: operand()?, y }
                }
            }
            "cs_neutralize" => {
                let (ids, count) = group(m,chain,groups,value,reset_day)?;
                Op::Neutral(ids, count, operand()?)
            }
            "where" | "clip" => {
                let c = operand()?;
                let b = operand()?;
                Op::Select(if op == "where" { Ternary::Where } else { Ternary::Clip }, operand()?, b, c)
            }
            "neg" => Op::Unary(UnaryOp::Neg, operand()?),
            "abs" => Op::Unary(UnaryOp::Abs, operand()?),
            "log" => Op::Unary(UnaryOp::Log, operand()?),
            "sqrt" => Op::Unary(UnaryOp::Sqrt, operand()?),
            "exp" => Op::Unary(UnaryOp::Exp, operand()?),
            "log1p" => Op::Unary(UnaryOp::Log1p, operand()?),
            "sign" => Op::Unary(UnaryOp::Sign, operand()?),
            "cs_regress" => {
                let x = operand()?;
                Op::Regress(operand()?, x)
            }
            "cs_rank" | "cs_zscore" | "cs_demean" => Op::Cross(op.clone(), operand()?),
            "+" | "-" | "*" | "/" | ">" | "<" | ">=" | "<=" | "==" | "!=" | "&" | "|" | "fillna" |
            "min" | "max" | "pow" | "signed_power" => {
                let b = operand()?;
                let a = operand()?;
                Op::Binary(match op.as_str() {
                    "+" => BinOp::Add, "-" => BinOp::Sub,
                    "*" => BinOp::Mul, "/" => BinOp::Div,
                    "min" => BinOp::Min, "max" => BinOp::Max,
                    "pow" => BinOp::Pow, "signed_power" => BinOp::SignedPower,
                    ">" => BinOp::Gt, "<" => BinOp::Lt,
                    ">=" => BinOp::Ge, "<=" => BinOp::Le,
                    "!=" => BinOp::Ne, "&" => BinOp::And, "|" => BinOp::Or,
                    "fillna" => BinOp::Fill, _ => BinOp::Eq,
                }, a, b)
            }
            _ => return Err(format!("unknown operator or feature: {op} {value}").into()),
        };
        let mut children = node.inputs();
        if let [Some(a), Some(b), None] = children {
            if matches!(op.as_str(), "+" | "*" | "==" | "!=" | "&" | "|" | "min" | "max" | "ts_cov" | "ts_corr") && ops[a].0 > ops[b].0 { children.swap(0, 1); }
        }
        let mut hash = blake3::Hasher::new();
        hash.update(prefix.as_bytes());
        if matches!(node, Op::Hfq) || reset_day>0 && matches!(node, Op::Surface(..) | Op::Neutral(..) | Op::Window(..) | Op::Window2 {..}) {
            hash.update(&reset_day.to_le_bytes());
        }
        if let Op::Ema { start, .. } = node {
            hash.update(&reset_day.to_le_bytes());
            hash.update(&start.to_le_bytes());
        }
        hash.update(op.as_bytes());
        hash.update(&[0]);
        hash.update(value.as_bytes());
        hash.update(&[0]);
        for child in children.into_iter().flatten() {
            let (key, _) = &ops[child];
            hash.update(key);
        }
        let key = *hash.finalize().as_bytes();
        stack.push(*memo.entry(key).or_insert_with(|| {
            let idx = ops.len();
            // This is a lower bound on the first finite row, independent of
            // listing gaps. Right-side training need not scan its NaN prefix.
            let first = match node {
                Op::Hfq => reset_day,
                Op::Cross(_, a) | Op::Unary(_, a) | Op::Neutral(_, _, a) => leading[a],
                Op::Binary(BinOp::Fill, a, b) => leading[a].min(leading[b]),
                Op::Binary(_, a, b) | Op::Regress(a, b) => leading[a].max(leading[b]),
                Op::Select(Ternary::Where, a, b, c) => leading[a].max(leading[b].min(leading[c])),
                Op::Select(Ternary::Clip, a, b, c) => leading[a].max(leading[b]).max(leading[c]),
                Op::Ema { window, child, start } => m.t.min(start.max(leading[child]).saturating_add(window-1)),
                Op::Window2 { window, x, y, .. } => m.t.min(leading[x].max(leading[y]).saturating_add(window-1)),
                Op::Window(kind, w, a) => m.t.min(leading[a].saturating_add(window_history(kind, w))),
                _ => 0,
            };
            let extra = match node {
                Op::Window(kind, w, _) => window_history(kind, w),
                Op::Ema { window, .. } | Op::Window2 { window, .. } => window-1,
                _ => 0,
            };
            let prior = children.iter().flatten().map(|&i| history[i]).max().unwrap_or(0);
            history.push(prior.saturating_add(extra));
            ops.push((key, node));
            leading.push(first.max(reset_day));
            uses.push(0);
            for child in children.into_iter().flatten() { uses[child] += 1; }
            idx
        }));
    }
    if stack.len() != 1 { return Err("invalid expression".into()); }
    let shared = uses.into_iter().map(|n| if n > 1 { Sharing::Local } else { Sharing::Single }).collect();
    Ok(Node { reset_day, ops: ops.into(), leading: leading.into(), root: stack[0], shared, batch: false })
}

fn window_history(kind: Window, w: usize) -> usize {
    w - 1 + usize::from(matches!(kind, Window::Momentum | Window::Lag | Window::Delta | Window::Volatility))
}

#[derive(Clone, Copy, Default)]
struct Moments { mean: f64, m2: f64 }

impl Moments {
    #[inline]
    fn merge(self, rhs: Self, n: f64, fraction: f64, shift: f64) -> Self {
        let delta = shift + (rhs.mean - self.mean);
        Self { mean: self.mean + delta * fraction,
               m2: self.m2 + rhs.m2 + delta * delta * n * fraction }
    }
}

// Update a sparse sequence of full windows. Disjoint queries start
// afresh. For overlapping queries visit only arrivals and departures.
#[derive(Default)]
struct Sliding<T> { next: usize, state: T }

impl<T: Default> Sliding<T> {
    fn advance(&mut self, src: &[f64], i: usize, step: usize, w: usize,
               mut replace: impl FnMut(&mut T, f64, f64)) -> f64 {
        let start = i - (w-1)*step;
        let overlap = self.next > start && self.next <= i && (i-self.next)%step == 0;
        if !overlap {
            self.state = T::default();
            self.next = start;
        }
        let previous = if overlap { src[self.next-step] } else { 0. };
        for j in (self.next..=i).step_by(step) {
            let old = if overlap { src[j-w*step] } else { 0. };
            if old != src[j] { replace(&mut self.state, old, src[j]); }
        }
        self.next = i+step;
        previous
    }
}

// Maintain w*x - sum only where subtracting a rounded mean could lose
// the sign. A sample requiring extra headroom stays in the window for w steps.
#[derive(Default)]
struct WindowCenter {
    down: f64,
    residual: Sliding<crate::analysis::ExactSum>,
    tiny: Sliding<crate::wide_int::BinaryMoments>,
}

impl WindowCenter {
    #[inline(never)]
    fn score(&mut self, src: &[f64], i: usize, step: usize, w: usize, scale: f64, sd: f64) -> f64 {
        let n = w as f64;
        // Leave room for opposite extremes even when w=100000.
        const HEADROOM: f64 = (1 << 20) as f64;
        let down = if scale > f64::MAX / HEADROOM { 1. / HEADROOM } else { 1. };
        if down != self.down {
            self.residual.next = 0;
            self.down = down;
        }
        let previous = self.residual.advance(src, i, step, w, |sum, old, new| {
            sum.add(old*down);
            sum.add(-new*down);
        });
        let sum = &mut self.residual.state;
        // Splitting the low 17 bits makes each product by n <= 100000 exact.
        if previous != src[i] {
            for value in [-previous, src[i]] {
                let x = value * down;
                let hi = f64::from_bits(x.to_bits() & !0x1ffff);
                sum.add(hi*n);
                sum.add((x-hi)*n);
            }
        }
        let num = sum.value();
        if num == 0. && down == 1. { return 0.; }
        let unit = scale * down;
        let denominator = unit * (sd * n);
        let z = if denominator.is_normal() { num / denominator } else { num / unit / (sd * n) };
        if z.abs() >= 1.5*f64::MIN_POSITIVE { return z; }
        // A rounded standard deviation can cross a subnormal midpoint
        // (including the first one, which changes an x > 0 decision).
        self.tiny.advance(src, i, step, w, crate::wide_int::BinaryMoments::replace);
        self.tiny.state.tiny_score(src[i], w)
    }
}

// A non-finite sample invalidates the whole window. Keep the same merge
// order as aggregate, including the partial first block after a reset.
// Z-score means are relative to the first sample in each span. The input
// already stores these origins, so both kernels need only two moments.
fn rolling_moments<const COLUMN_MAJOR: bool, const RETURNS: bool>(src: &[f64], out: &mut [f64],
        layout: Layout, w: usize, first: usize) {
    let begin = usize::from(RETURNS);
    let start = first / w * w + begin;
    let first = first + begin;
    if first + w > layout.days { return; }
    // Reserve room for the squared span of opposite values and for the
    // variance of one half-epsilon step in w observations.
    let guard = (8. * w as f64).sqrt();
    let min = f64::MIN_POSITIVE.sqrt() * guard / f64::EPSILON;
    let max = f64::MAX.sqrt() / guard;
    // Keep a short strip of names in cache and the scratch bounded for long windows.
    let width = if COLUMN_MAJOR { 1 } else { (2048 / w).clamp(1, 64).min(layout.stocks) };
    let mut block = vec![Moments::default(); width * w];
    let mut prefix = vec![Moments::default(); width];
    let mut skip = vec![0; width];
    let step = layout.day_stride::<COLUMN_MAJOR>();
    let stride = begin * step;
    let mut centers = Vec::new();
    if !RETURNS { centers.resize_with(width, WindowCenter::default); }
    let bound = ((w-1) as f64).sqrt();
    // The span is at most sqrt(2*w) standard deviations. Recheck when
    // cancellation can cost half the mantissa, without rounding to zero.
    let check = 8. * (f64::EPSILON * w as f64).sqrt();
    let score = |slot: &mut WindowCenter, i: usize, delta: f64, sd: f64, scale: f64| {
        if sd == 0. { return 0.; }
        let z = delta / sd;
        if z.abs() <= check { return slot.score(src, i, step, w, scale, sd); }
        if z.abs() >= bound-check && w > 1 && src[i] != src[i-step] {
            // Equality in the population bound requires identical preceding
            // samples. Each constant run is scanned only at its first change.
            if (2..w).all(|k| src[i-k*step] == src[i-step]) {
                return bound.copysign(src[i] - src[i-step]);
            }
        }
        z
    };
    let mut rescale = false;
    for j in (0..layout.stocks).step_by(width) {
        let n = width.min(layout.stocks - j);
        let prefix = &mut prefix[..n];
        let skip = &mut skip[..n];
        let origin = |day| {
            let i = layout.index::<COLUMN_MAJOR>(day, j);
            &src[i..i+n]
        };
        skip.fill(0);
        for base in (start..layout.days).step_by(w) {
            if base != start {
                for k in (first.saturating_sub(base-w).max(1)..w-1).rev() {
                    let ratio = (w-k-1) as f64 / (w-k) as f64;
                    let (left, right) = block.split_at_mut((k+1)*n);
                    let (old, next) = (origin(base-w+k), origin(base-w+k+1));
                    for (t, (a, &b)) in left[k*n..].iter_mut().zip(right.iter()).enumerate() {
                        let shift = if RETURNS { 0. } else { next[t] - old[t] };
                        *a = a.merge(b, 1., ratio, shift);
                    }
                }
            }
            let head = origin(base.max(first));
            for k in first.saturating_sub(base)..w.min(layout.days-base) {
                let i = layout.index::<COLUMN_MAJOR>(base+k, j);
                let row = &src[i..i+n];
                let prev = &src[i-stride..i-stride+n];
                let (left, suffix) = block.split_at_mut((k+1)*n);
                let ratio = 1. / (k+1) as f64;
                let slots = &mut left[k*n..];
                for t in 0..n {
                    let x = if RETURNS { row[t] / prev[t] - 1. } else { row[t] };
                    skip[t] = if x.is_finite() { skip[t] } else { base+k+w };
                    let m2 = if RETURNS || x == 0. || (min..=max).contains(&x.abs()) { 0. } else { f64::NAN };
                    let v = Moments { mean: if RETURNS { x } else { 0. }, m2 };
                    slots[t] = v;
                    let shift = if RETURNS { 0. } else { x - head[t] };
                    prefix[t] = if k == 0 { v } else { prefix[t].merge(v, k as f64, ratio, shift) };
                }
                if base+k+1 < first+w { continue; }
                let ratio = (k+1) as f64 / w as f64;
                let dest = &mut out[i..i+n];
                let tail = origin(base+k+1-w);
                for t in 0..n {
                    let p = prefix[t];
                    let shift = if RETURNS { 0. } else { head[t] - tail[t] };
                    let acc = if k+1 == w { p } else { suffix[t].merge(p, (w-k-1) as f64, ratio, shift) };
                    let sd = (acc.m2 / w as f64).sqrt();
                    let value = if RETURNS { sd } else {
                        score(&mut centers[t], i+t, row[t] - tail[t] - acc.mean, sd, 1.)
                    };
                    let valid = base+k >= skip[t];
                    rescale |= valid & !value.is_finite();
                    dest[t] = if valid { value } else { f64::NAN };
                }
            }
        }
    }
    if rescale {
        // No earlier result or neighbouring stock may change merely because
        // this panel contains an extreme.
        let mut slot = WindowCenter::default();
        aggregate::<COLUMN_MAJOR, _>(layout, w, first-begin, begin,
            |i| Distribution::sample(if RETURNS { src[i] / src[i-stride] - 1. } else { src[i] }), Distribution::merge,
            |v, i| if !out[i].is_finite() && v.n == w {
                let sd = (v.m2 / w as f64).sqrt();
                let value = if RETURNS { sd*v.scale } else {
                    score(&mut slot, i, src[i]/v.scale - v.base/v.scale - v.mean, sd, v.scale)
                };
                if value.is_finite() { out[i] = value; }
            });
    }
}

// Shift by the block's first value, then keep centered moments in power-of-two
// units. Both a large common offset and extreme magnitudes occur in features.
#[derive(Clone, Copy, Default)]
struct Distribution {
    n: usize, base: f64, scale: f64, mean: f64, m2: f64, m3: f64,
}

impl Distribution {
    fn sample(x: f64) -> Self {
        if x.is_finite() { Self { n: 1, base: x, scale: magnitude(x), ..Self::default() } }
        else { Self::default() }
    }

    fn merge(self, rhs: Self) -> Self {
        if self.n == 0 { return rhs; }
        if rhs.n == 0 { return self; }
        let n = self.n + rhs.n;
        let scale = self.scale.max(rhs.scale);
        let (a, b) = (self.scale / scale, rhs.scale / scale);
        let (p, q) = (self.n as f64 / n as f64, rhs.n as f64 / n as f64);
        let d = (rhs.base / scale - self.base / scale) + (rhs.mean*b - self.mean*a);
        let (l, r) = (self.m2*a*a, rhs.m2*b*b);
        let between = d*d*self.n as f64*q;
        Self {
            n, scale, base: self.base, mean: self.mean*a + d*q, m2: l + r + between,
            m3: self.m3*a*a*a + rhs.m3*b*b*b + d*(between*(p-q) + 3.*(p*r-q*l)),
        }
    }

    fn finish(self, w: usize, kind: Window) -> f64 {
        if self.n != w { return f64::NAN; }
        let var = self.m2 / w as f64;
        let value = match kind {
            Window::Std => var.sqrt()*self.scale,
            Window::Var => var*self.scale*self.scale,
            _ => self.m3 / (self.m2*var.sqrt()),
        };
        if value.is_finite() { value } else { f64::NAN }
    }
}

#[derive(Clone, Copy)]
struct Layout {
    days: usize,
    stocks: usize,
}

impl Layout {
    #[inline]
    fn index<const COLUMN_MAJOR: bool>(self, day: usize, stock: usize) -> usize {
        if COLUMN_MAJOR { stock * self.days + day } else { day * self.stocks + stock }
    }

    fn day_stride<const COLUMN_MAJOR: bool>(self) -> usize {
        if COLUMN_MAJOR { 1 } else { self.stocks }
    }
}

// At each block boundary convert the previous samples to right-associated
// suffixes in place. The new left-associated prefix consumes one suffix per
// step, so expired slots can hold fresh samples without changing merge order.
fn aggregate<const COLUMN_MAJOR: bool, T: Copy + Default>(layout: Layout, w: usize, first: usize, begin: usize,
                      sample: impl Fn(usize) -> T, merge: impl Fn(T, T) -> T,
                      mut emit: impl FnMut(T, usize)) {
    // Keep the floating point merge order, but never sample before the reset.
    let start = first / w * w + begin;
    let first = first + begin;
    if first+w>layout.days { return; }
    let mut block = vec![T::default(); w];
    for j in 0..layout.stocks {
        for base in (start..layout.days).step_by(w) {
            if base != start {
                for k in (1..w - 1).rev() { block[k] = merge(block[k], block[k + 1]); }
            }
            let mut prefix = T::default();
            for k in first.saturating_sub(base)..w.min(layout.days - base) {
                let i = layout.index::<COLUMN_MAJOR>(base + k, j);
                let v = sample(i);
                prefix = if k == 0 { v } else { merge(prefix, v) };
                block[k] = v;
                if base+k+1 < first+w { continue; }
                if k + 1 == w {
                    emit(prefix, i);
                } else if base != start {
                    emit(merge(block[k + 1], prefix), i);
                }
            }
        }
    }
}

fn tiled(m: &MarketBuffer) -> bool {
    m.n >= 1024 && m.t * m.n >= 500_000
}

// A singleton rank only depends on the current cell, including warmup NaNs.
fn rank_one(x: f64) -> f64 {
    if x.is_finite() { 0. } else { f64::NAN }
}

fn rolling(src: &[f64], m: &MarketBuffer, kind: Window, w: usize, first: usize, parallel: bool) -> Vec<f64> {
    let mut out = vec![f64::NAN; src.len()];
    if w > m.t || first >= m.t { return out; }
    if !tiled(m) {
        rolling_tile::<false>(src, &mut out, Layout { days: m.t, stocks: m.n }, kind, w, first);
    } else {
        rolling_batches(src, m, kind, w, first, parallel, &mut out, |row, j, x| row[j] = x);
    }
    out
}

// Write uncached root windows straight to the immutable Python result. The
// tiles then die before the caller sees the bytes, with no second full panel.
pub fn rolling_export<'a>(m: &'a MarketBuffer, node: &'a Node, cache: &'a Mutex<Cache>, limit: usize)
    -> Option<impl FnOnce(&mut [u8]) + Send + 'a>
{
    let Op::Window(kind, w, child) = node.ops[node.root].1 else { return None };
    if !tiled(m) || m.n * m.t <= limit / 8 || matches!(kind, Window::Momentum | Window::Lag | Window::Delta) {
        return None;
    }
    Some(move |out: &mut [u8]| {
        let first = node.leading[child];
        if w > m.t || first >= m.t {
            for cell in out.chunks_exact_mut(8) { cell.copy_from_slice(&f64::NAN.to_le_bytes()); }
            return;
        }
        let src = scores_at(m, node, child, cache, limit, true, None);
        if kind == Window::Rank && w == 1 {
            // PyBytes::new_with guarantees zero-filled bytes. Finite cells
            // already contain +0.0, so only invalid observations need stores.
            for (cell, &x) in out.chunks_exact_mut(8).zip(src.iter()) {
                if !x.is_finite() { cell.copy_from_slice(&f64::NAN.to_le_bytes()); }
            }
            return;
        }
        rolling_batches(&src, m, kind, w, first, true, out, |row, j, x| {
            row[8*j..8*j+8].copy_from_slice(&x.to_le_bytes());
        });
    })
}

fn rolling_batches<T: Send>(src: &[f64], m: &MarketBuffer, kind: Window, w: usize, first: usize,
                            parallel: bool, out: &mut [T], store: impl Fn(&mut [T], usize, f64) + Sync) {
    tile_batches([src], m, parallel, out, store, |[x], y, layout| {
        rolling_tile::<true>(x, y, layout, kind, w, first)
    });
}

fn tile_batches<T: Send, const N: usize>(src: [&[f64]; N], m: &MarketBuffer, parallel: bool,
        out: &mut [T], store: impl Fn(&mut [T], usize, f64) + Sync,
        kernel: impl Fn(&[Vec<f64>; N], &mut [f64], Layout) + Sync) {
    const TILE: usize = 64;
    let row_len = out.len() / m.t;
    // Reuse at most one input/output pair per worker, including the serial
    // path used by outer-parallel batches. Each stock keeps its full history.
    let workers = if parallel { rayon::current_num_threads() } else { 1 };
    // Even on a narrow panel, scratch must fit in the space of one panel.
    let batch = workers.min(m.n / ((N+1) * TILE));
    let mut buffers = vec![(std::array::from_fn(|_| Vec::new()), Vec::new()); batch];
    for base in (0..m.n).step_by(batch * TILE) {
        let count = batch.min((m.n - base).div_ceil(TILE));
        let tiles = &mut buffers[..count];
        let compute = |(i, (inputs, outputs)): (usize, &mut ([Vec<f64>; N], Vec<f64>))| {
            let begin = base + i * TILE;
            let stocks = TILE.min(m.n - begin);
            let layout = Layout { days: m.t, stocks };
            outputs.clear();
            outputs.resize(stocks * m.t, f64::NAN);
            for (input, source) in inputs.iter_mut().zip(src) {
                input.resize(stocks * m.t, 0.);
                for (day, row) in source.chunks_exact(m.n).enumerate() {
                    for (stock, &x) in row[begin..begin + stocks].iter().enumerate() {
                        input[layout.index::<true>(day, stock)] = x;
                    }
                }
            }
            kernel(inputs, outputs, layout);
        };
        if count > 1 {
            tiles.par_iter_mut().enumerate().for_each(compute);
        } else {
            compute((0, &mut tiles[0]));
        }

        // Split ownership by day for the transpose back to row-major order.
        // Visit a short block of days per tile to keep its columns hot.
        const DAYS: usize = 32;
        let write = |(block, rows): (usize, &mut [T])| {
            for (i, (_, values)) in tiles.iter().enumerate() {
                let begin = base + i * TILE;
                let stocks = TILE.min(m.n - begin);
                for (d, row) in rows.chunks_exact_mut(row_len).enumerate() {
                    let day = block * DAYS + d;
                    for stock in 0..stocks {
                        store(row, begin + stock, values[stock * m.t + day]);
                    }
                }
            }
        };
        if count > 1 {
            out.par_chunks_mut(DAYS * row_len).enumerate().for_each(write);
        } else {
            out.chunks_mut(DAYS * row_len).enumerate().for_each(write);
        }
    }
}

fn rolling_tile<const COLUMN_MAJOR: bool>(src: &[f64], out: &mut [f64], layout: Layout, kind: Window, w: usize, first: usize) {
    if kind == Window::Rank {
        rolling_rank::<COLUMN_MAJOR>(src, out, layout, w, first);
    } else if kind == Window::Volatility {
        rolling_moments::<COLUMN_MAJOR, true>(src, out, layout, w, first);
    } else if kind == Window::Zscore {
        rolling_moments::<COLUMN_MAJOR, false>(src, out, layout, w, first);
    } else if matches!(kind, Window::Std | Window::Var | Window::Skew) {
        aggregate::<COLUMN_MAJOR, _>(layout, w, first, 0, |i| Distribution::sample(src[i]),
            Distribution::merge, |v, i| out[i] = v.finish(w, kind));
    } else if kind == Window::Decay {
        // Shift to the first value in each block. Constant series stay exact,
        // even at the ends of the floating-point range.
        let weights = |n: usize| n as f64 * (n+1) as f64 * 0.5;
        let total = weights(w);
        aggregate::<COLUMN_MAJOR, _>(layout, w, first, 0,
            |i| {
                let x = src[i];
                let scale = if x.abs() > f64::MAX / (4.*total) { magnitude(x) } else { 1. };
                (1usize, x, scale, 0., 0.)
            },
            |(n, x, a, s, u), (k, y, b, t, v)| {
                let scale = a.max(b);
                let (l, r, delta) = if scale == 1. { (1., 1., y-x) }
                                    else { (a/scale, b/scale, y/scale - x/scale) };
                let right = t*r + k as f64*delta;
                (n+k, x, scale, s*l + right, u*l + v*r + weights(k)*delta + n as f64*right)
            },
            |(_, x, scale, _, v), i| out[i] = ((x/scale + v/total)*scale).clamp(f64::MIN, f64::MAX));
    } else if matches!(kind, Window::Mean | Window::Sum) {
        let divisor = if kind == Window::Mean { w as f64 } else { 1. };
        rolling_total::<COLUMN_MAJOR>(src, out, layout, w, first, divisor);
    } else {
        let max = matches!(kind, Window::Max | Window::ArgMax);
        let age = matches!(kind, Window::ArgMin | Window::ArgMax);
        let mut queue = VecDeque::new();
        for j in 0..layout.stocks {
            queue.clear();
            let mut valid = 0;
            for day in first..layout.days {
                let i = layout.index::<COLUMN_MAJOR>(day, j);
                let x = src[i];
                if queue.front().is_some_and(|&(d, _)| d + w == day) { queue.pop_front(); }
                if x.is_finite() {
                    while queue.back().is_some_and(|&(_, y)| if max { y <= x } else { y >= x }) {
                        queue.pop_back();
                    }
                    queue.push_back((day, x));
                    valid += 1;
                }
                if day - first >= w {
                    let old = src[i - w * layout.day_stride::<COLUMN_MAJOR>()];
                    if old.is_finite() { valid -= 1; }
                }
                if valid == w { out[i] = if age { (day - queue[0].0) as f64 } else { queue[0].1 }; }
            }
        }
    }
}

// Incoming samples and outgoing negations update the same exact sum.
// A full window spans at most 2098 + 17 bits in units of the smallest
// subnormal. Only windows at risk of binary64 overflow need wide division.
fn rolling_total<const COLUMN_MAJOR: bool>(src: &[f64], out: &mut [f64], layout: Layout,
        w: usize, first: usize, divisor: f64) {
    use crate::{analysis::ExactSum, wide_int::WideInt};
    if first + w > layout.days { return; }
    let limit = f64::MAX / (2. * w as f64);
    for j in 0..layout.stocks {
        let mut total = ExactSum::default();
        let mut wide = Sliding::<WideInt>::default();
        let mut wide_end = 0;
        let mut start = first;
        let at = |d| src[layout.index::<COLUMN_MAJOR>(d, j)];
        for day in first..layout.days {
            let x = at(day);
            if !x.is_finite() {
                start = day+1;
                total = ExactSum::default();
                wide.next = 0;
                continue;
            }
            if day >= start+w {
                let old = at(day-w);
                if old.abs() <= limit { total.add(-old); }
            }
            if x.abs() <= limit { total.add(x); } else { wide_end = day+w; }
            if day+1 < start+w { continue; }
            let value = if day < wide_end {
                wide.advance(src, layout.index::<COLUMN_MAJOR>(day, j), layout.day_stride::<COLUMN_MAJOR>(), w,
                    |sum, old, new| *sum = sum.bounded_sub(&WideInt::binary_units(old)).unwrap()
                        .bounded_add(&WideInt::binary_units(new)).unwrap());
                wide.state.ratio(&WideInt::binary_units(divisor))
            } else {
                total.value()/divisor
            };
            out[layout.index::<COLUMN_MAJOR>(day, j)] = if value.is_finite() { value } else { f64::NAN };
        }
    }
}

// Coordinate compression in overlapping blocks bounds scratch to O(w).
// The Fenwick tree counts only the active window. Pairwise ULP ties are
// not transitive, so find both boundaries for each current observation.
fn rolling_rank<const COLUMN_MAJOR: bool>(src: &[f64], out: &mut [f64], layout: Layout, w: usize, first: usize) {
    debug_assert!(w > 1);
    fn prefix(tree: &[i32], mut end: usize) -> i32 {
        let mut count = 0;
        while end > 0 {
            count += tree[end];
            end &= end - 1;
        }
        count
    }
    let mut sorted = Vec::with_capacity(2 * w);
    let mut tree = vec![0; 2 * w + 1];
    for j in 0..layout.stocks {
        let get = |d: usize| src[layout.index::<COLUMN_MAJOR>(d, j)];
        for start in (first..=layout.days - w).step_by(w) {
            let end = (start + 2 * w - 1).min(layout.days);
            sorted.clear();
            sorted.extend((start..end).map(get).filter(|x| x.is_finite()));
            sorted.sort_unstable_by(f64::total_cmp);
            sorted.dedup();
            tree.fill(0);
            let mut valid = 0;
            for d in start..end {
                let x = get(d);
                let old = if d - start >= w { get(d - w) } else { f64::NAN };
                let mut pos = 0;
                for (v, delta) in [(old, -1), (x, 1)] {
                    if !v.is_finite() { continue; }
                    valid += delta;
                    pos = sorted.partition_point(|&y| y < v);
                    let mut i = pos + 1;
                    while i <= sorted.len() {
                        tree[i] += delta;
                        i += i & i.wrapping_neg();
                    }
                }
                if valid == w as i32 {
                    // A full window ends with a finite x, the last insertion.
                    // Expand around its known index, comparing each neighbor to x.
                    let (mut lo, mut hi) = (pos, pos + 1);
                    while lo > 0 && near(sorted[lo - 1], x) { lo -= 1; }
                    while hi < sorted.len() && near(sorted[hi], x) { hi += 1; }
                    let rank2 = prefix(&tree, lo) + prefix(&tree, hi) - 1;
                    out[layout.index::<COLUMN_MAJOR>(d, j)] = rank2 as f64 * 0.5 / (w - 1) as f64;
                }
            }
        }
    }
}

// Ranking filters non-finite values. Both signs of zero are in the same tie group.
#[inline]
pub(crate) fn score_cmp(a: f64, b: f64) -> std::cmp::Ordering {
    a.partial_cmp(&b).unwrap_or_else(|| a.total_cmp(&b))
}

pub(crate) fn near(a: f64, b: f64) -> bool {
    let lower = a.min(b).abs();
    let next = lower.to_bits() + 1;
    let spacing = if lower == f64::MAX {
        lower - f64::from_bits(lower.to_bits() - 1)
    } else {
        f64::from_bits(next) - lower
    };
    (a - b).abs() <= spacing
}

pub fn midranks(values: &[f64], ids: &mut [usize], output: &mut [f64], scale: f64) {
    midranks_by(values, ids, output, scale, near);
}

pub(crate) fn midranks_by(values: &[f64], ids: &mut [usize], output: &mut [f64], scale: f64,
                           tied: impl Fn(f64, f64) -> bool) {
    ids.sort_unstable_by(|&a, &b| score_cmp(values[a], values[b]));
    sorted_midranks(values, ids, output, scale, tied);
}

pub(crate) fn sorted_midranks(values: &[f64], ids: &[usize], output: &mut [f64], scale: f64,
                              tied: impl Fn(f64, f64) -> bool) {
    let mut begin = 0;
    while begin < ids.len() {
        let mut end = begin + 1;
        while end < ids.len() && tied(values[ids[end - 1]], values[ids[end]]) { end += 1; }
        let mid = (begin + end - 1) as f64 / 2. / scale;
        for &j in &ids[begin..end] { output[j] = mid; }
        begin = end;
    }
}

pub(crate) fn magnitude(x: f64) -> f64 {
    f64::from_bits(x.to_bits() & 0x7ff0_0000_0000_0000).max(f64::MIN_POSITIVE)
}

pub(crate) fn centered(ids: impl ExactSizeIterator<Item=usize> + Clone,
    values: &[f64]) -> (f64, impl Fn(usize) -> f64 + '_) {
    let n = ids.len() as f64;
    let largest = ids.clone().map(|j| values[j].abs()).fold(0_f64, f64::max);
    // Power-of-two rescaling is exact and keeps opposite-sign extremes and squares finite.
    let scale = magnitude(largest);
    let base = values[ids.clone().next().unwrap()] / scale;
    let delta = move |j: usize| values[j] / scale - base;
    let mean_delta = ids.map(delta).sum::<f64>() / n;
    (scale, move |j| delta(j) - mean_delta)
}

fn center(ids: &[usize], values: &[f64], output: &mut [f64], demean: bool) {
    let n = ids.len() as f64;
    let (scale, centered) = centered(ids.iter().copied(), values);
    if demean {
        for &j in ids.iter() { output[j] = centered(j) * scale; }
    } else {
        let sd = (ids.iter().map(|&j| centered(j).powi(2)).sum::<f64>() / n).sqrt();
        for &j in ids.iter() { output[j] = if sd > 0. { centered(j) / sd } else { 0. }; }
    }
}

fn cross(src: &[f64], m: &MarketBuffer, op: &str, control: Option<&[f64]>, parallel: bool) -> Vec<f64> {
    let mut out = vec![f64::NAN; src.len()];
    let row = |ids: &mut Vec<usize>, (d, (values, output)): (_, (&[f64], &mut [f64]))| {
        ids.clear();
        let x = control.map(|src| &src[d*m.n..(d+1)*m.n]);
        ids.extend((0..m.n).filter(|&j| values[j].is_finite() && m.in_universe[d * m.n + j] != 0
            && x.is_none_or(|v| v[j].is_finite())));
        if ids.is_empty() { return; }
        if let Some(x) = x {
            let (_, dx) = centered(ids.iter().copied(), x);
            let (scale, dy) = centered(ids.iter().copied(), values);
            let (mut xx, mut xy, mut yy) = (0., 0., 0.);
            for &j in ids.iter() {
                let (a, b) = (dx(j), dy(j));
                xx += a*a;
                xy += a*b;
                yy += b*b;
            }
            let slope = if xx > 0. { xy / xx } else { 0. };
            let mut rr = 0.;
            for &j in ids.iter() {
                let r = dy(j) - slope * dx(j);
                rr += r*r;
                let value = r * scale;
                if value.is_finite() { output[j] = value; }
            }
            // Use the same numerical rank threshold as residual IC. Otherwise
            // tiny roundoff in an exactly explained signal acquires a ranking.
            if rr.sqrt() <= yy.sqrt() * f64::EPSILON * ids.len() as f64 {
                for &j in ids.iter() { output[j] = 0.; }
            }
        } else if op == "cs_rank" {
            let scale = (ids.len() - 1).max(1) as f64;
            midranks(values, ids, output, scale);
        } else {
            center(ids, values, output, op == "cs_demean");
        }
    };
    if parallel && src.len() >= 500_000 {
        src.par_chunks_exact(m.n).zip(out.par_chunks_exact_mut(m.n)).enumerate()
            .for_each_init(|| Vec::with_capacity(m.n), row);
    } else {
        let mut ids = Vec::with_capacity(m.n);
        for entry in src.chunks_exact(m.n).zip(out.chunks_exact_mut(m.n)).enumerate() {
            row(&mut ids, entry);
        }
    }
    out
}

fn cells(size: usize, parallel: bool, f: impl Fn(usize) -> f64 + Sync + Send) -> Series {
    Arc::new(if parallel && size >= 500_000 {
        (0..size).into_par_iter().map(f).collect()
    } else {
        (0..size).map(f).collect()
    })
}

type Flight = OnceLock<Series>;
#[derive(Default)]
pub struct Cache {
    bytes: usize,
    hits: u64,
    sequence: u64,
    map: HashMap<Key, (Series, u64)>,
    order: BTreeMap<u64, Key>,
    in_flight: HashMap<Key, Arc<Flight>>,
}

impl Cache {
    pub fn info(&self) -> (usize, u64) { (self.map.len(), self.hits) }

    fn get(&mut self, key: Key) -> Option<Series> {
        let (value, stamp) = self.map.get_mut(&key)?;
        self.hits += 1;
        self.order.remove(stamp);
        self.sequence += 1;
        *stamp = self.sequence;
        self.order.insert(*stamp, key);
        Some(value.clone())
    }

    fn insert(&mut self, key: Key, value: Series, limit: usize) {
        let bytes = value.len() * std::mem::size_of::<f64>();
        if let Some((old, stamp)) = self.map.remove(&key) {
            self.order.remove(&stamp);
            self.bytes -= old.len() * std::mem::size_of::<f64>();
        }
        while self.bytes > limit - bytes {
            let (_, oldest) = self.order.pop_first().unwrap();
            self.bytes -= self.map.remove(&oldest).unwrap().0.len() * std::mem::size_of::<f64>();
        }
        self.sequence += 1;
        self.order.insert(self.sequence, key);
        self.bytes += bytes;
        self.map.insert(key, (value, self.sequence));
    }
}

// A node with distinct consumers across the batch is a useful cache boundary.
// Count edges once per parent key so its internal scalar chain can still fuse.
pub fn share_batch<'a>(nodes: impl Iterator<Item = &'a mut Node>) {
    let nodes: Vec<_> = nodes.collect();
    let mut seen = std::collections::HashSet::new();
    let mut uses = HashMap::<Key, usize>::new();
    for node in &nodes {
        *uses.entry(node.ops[node.root].0).or_default() += 1;
        for (key, op) in node.ops.iter() {
            if !seen.insert(*key) { continue; }
            for j in op.inputs().into_iter().flatten() { *uses.entry(node.ops[j].0).or_default() += 1; }
        }
    }
    for node in nodes {
        node.batch = true;
        for (i, (key, op)) in node.ops.iter().enumerate() {
            if node.shared[i] == Sharing::Single && uses[key] > 1
                && matches!(op, Op::Unary(..) | Op::Binary(..) | Op::Select(..) | Op::Window(..)) {
                node.shared[i] = Sharing::Batch;
            }
        }
    }
}

enum Scalar<'a> {
    Values(Series),
    Constant(f64),
    Price(&'a [i64]),
    Volume(&'a [i64]),
    DollarVolume(&'a MarketBuffer),
    Unary(UnaryOp, Box<Self>),
    Binary(BinOp, Box<Self>, Box<Self>),
    Select(Ternary, Box<Self>, Box<Self>, Box<Self>),
}

impl Scalar<'_> {
    fn at(&self, k: usize) -> f64 {
        let x = match self {
            Self::Values(v) => v[k],
            Self::Constant(x) => *x,
            Self::Price(v) => if v[k] == 0 { f64::NAN } else { v[k] as f64 / 10_000. },
            Self::Volume(v) => v[k] as f64,
            Self::DollarVolume(m) => m.raw_f64[k] * m.volume[k] as f64,
            Self::Unary(f, a) => f.apply(a.at(k)),
            Self::Binary(f, a, b) => {
                let (x, y) = (a.at(k), b.at(k));
                if !matches!(f, BinOp::Fill) && (!x.is_finite() || !y.is_finite()) { return f64::NAN; }
                f.apply(x, y)
            }
            Self::Select(Ternary::Where, cond, yes, no) => {
                let test = cond.at(k);
                if !test.is_finite() { f64::NAN } else if test != 0. { yes.at(k) } else { no.at(k) }
            }
            Self::Select(Ternary::Clip, value, low, high) => {
                let (x, lo, hi) = (value.at(k), low.at(k), high.at(k));
                if x.is_finite() && lo.is_finite() && hi.is_finite() && lo <= hi { x.clamp(lo, hi) } else { f64::NAN }
            }
        };
        if x.is_finite() { x } else { f64::NAN }
    }
}

fn fuse<'a>(m: &'a MarketBuffer, node: &Node, i: usize, root: usize, cache: &Mutex<Cache>,
            child: &mut impl FnMut(usize) -> Series) -> Scalar<'a> {
    let (key, op) = &node.ops[i];
    if i != root && matches!(op, Op::Unary(..) | Op::Binary(..) | Op::Select(..)) {
        if node.shared[i] != Sharing::Single { return Scalar::Values(child(i)); }
        if let Some(v) = cache.lock().unwrap().get(*key) { return Scalar::Values(v); }
    }
    let mut subtree = |j| Box::new(fuse(m, node, j, root, cache, child));
    match op {
        Op::Constant(x) => Scalar::Constant(*x),
        Op::Price(field) => Scalar::Price(field(m)),
        Op::Volume => Scalar::Volume(&m.volume),
        Op::DollarVolume => Scalar::DollarVolume(m),
        Op::Unary(f, a) => Scalar::Unary(*f, subtree(*a)),
        Op::Binary(f, a, b) => Scalar::Binary(*f, subtree(*a), subtree(*b)),
        Op::Select(f, a, b, c) => Scalar::Select(*f, subtree(*a), subtree(*b), subtree(*c)),
        _ => Scalar::Values(child(i)),
    }
}

fn shifted(kind: Window, now: f64, old: f64) -> f64 {
    match kind {
        Window::Lag => old,
        Window::Delta => BinOp::Sub.checked(now, old),
        _ => BinOp::Div.checked(now, old) - 1.,
    }
}

// Consume an unshared shift and rolling window in place. The result remains
// a normal memoized node; preserve any pinned, shared or cached inputs.
fn window_pair(m: &MarketBuffer, node: &Node, cache: &Mutex<Cache>, parallel: bool,
               op: &Op, child: &mut impl FnMut(usize) -> Series) -> Option<Series> {
    let Op::Binary(f, a, b) = *op else { return None; };
    if node.shared[a] != Sharing::Single || node.shared[b] != Sharing::Single || matches!(f, BinOp::Fill) { return None; }
    let shift = |i: usize| matches!(node.ops[i].1, Op::Window(Window::Momentum | Window::Lag | Window::Delta, ..));
    let swap = shift(b);
    let (x, y) = if swap { (b, a) } else { (a, b) };
    if !shift(x) || shift(y) { return None; }
    let Op::Window(shift_kind, lag, input) = node.ops[x].1 else { return None; };
    let Op::Window(kind, w, other) = node.ops[y].1 else { return None; };
    if kind == Window::Rank { return None; }
    {
        let c = cache.lock().unwrap();
        let reusable = |key| c.map.contains_key(key) || c.in_flight.contains_key(key);
        if reusable(&node.ops[a].0) || reusable(&node.ops[b].0) { return None; }
    }
    let src = child(input);
    let values = if input == other { src.clone() } else { child(other) };
    let mut dst = rolling(&values, m, kind, w, node.leading[other], parallel);
    let offset = lag.saturating_mul(m.n);
    let start = offset.saturating_add(node.reset_day*m.n).min(dst.len());
    if start > node.leading[y]*m.n { dst[..start].fill(f64::NAN); }
    for (k, value) in dst.iter_mut().enumerate().skip(start) {
        let u = shifted(shift_kind, src[k], src[k-offset]);
        *value = if swap { f.checked(*value, u) } else { f.checked(u, *value) };
    }
    Some(Arc::new(dst))
}

pub fn scores(m: &MarketBuffer, node: &Node, cache: &Mutex<Cache>, limit: usize, parallel: bool) -> Series {
    scores_at(m, node, node.root, cache, limit, parallel, None)
}

// Pin one ordinary DSL panel while this batch still has consumers, even if
// the LRU is disabled or other strategy roots displace it between jobs.
pub struct Volatility {
    node: Node,
    panel: Flight,
}

impl Volatility {
    pub fn new(m: &MarketBuffer, prefix: &str, reset: usize, window: usize) -> Result<Self, EngineError> {
        let code = [("hfq".into(), String::new()), ("volatility".into(), window.to_string())];
        Ok(Self { node: compile(&code, m, prefix, reset)?, panel: Flight::new() })
    }

    pub fn values(&self, m: &MarketBuffer, cache: &Mutex<Cache>, limit: usize, parallel: bool) -> Series {
        let mut first = false;
        let values = self.panel.get_or_init(|| {
            first = true;
            scores(m, &self.node, cache, limit, parallel)
        });
        if !first && values.len() <= limit / std::mem::size_of::<f64>() {
            let key = self.node.ops[self.node.root].0;
            let mut cache = cache.lock().unwrap();
            if cache.get(key).is_none() { cache.insert(key, values.clone(), limit); }
        }
        values.clone()
    }

    // When no panel fits the LRU, seed the local expression cache directly.
    // This also covers a nested use, e.g. -volatility(20).
    pub fn uncached_scores(&self, m: &MarketBuffer, node: &Node, cache: &Mutex<Cache>, parallel: bool) -> Series {
        let key = self.node.ops[self.node.root].0;
        scores_at(m, node, node.root, cache, 0, parallel, self.panel.get().map(|v| (key, v)))
    }
}

pub(crate) fn memo(cache: &Mutex<Cache>, key: Key, limit: usize, size: usize, compute: impl FnOnce() -> Series) -> Series {
    if size == 0 || size > limit / std::mem::size_of::<f64>() { return compute(); }
    let flight = {
        let mut c = cache.lock().unwrap();
        if let Some(v) = c.get(key) { return v; }
        c.in_flight.entry(key).or_default().clone()
    };
    let value = flight.get_or_init(compute).clone();
    let mut c = cache.lock().unwrap();
    if c.in_flight.get(&key).is_some_and(|current| Arc::ptr_eq(current,&flight)) {
        c.in_flight.remove(&key);
        c.insert(key,value.clone(),limit);
    } else {
        c.get(key);
    }
    value
}

fn scores_at(m: &MarketBuffer, node: &Node, root: usize, cache: &Mutex<Cache>, limit: usize, parallel: bool,
             seed: Option<(Key, &Series)>) -> Series {
    fn eval(m: &MarketBuffer, node: &Node, i: usize, cache: &Mutex<Cache>, limit: usize, parallel: bool, local: &mut [Option<Series>]) -> Series {
        if let Some(value) = &local[i] { return value.clone(); }
        let (key, op) = &node.ops[i];
        // Market views already share storage and require no cache budget.
        if matches!(op, Op::Raw) { return m.raw_f64.clone(); }
        if node.reset_day == 0 && matches!(op, Op::Hfq) { return m.hfq_f64.clone(); }
        if let Op::Feature(data) = op { return data.clone(); }
        let size = m.n * m.t;
        let value = memo(cache,*key,limit,size,|| {
            let pinned = matches!(op, Op::Binary(_, a, b) if local[*a].is_some() || local[*b].is_some());
            let mut child = |j| eval(m, node, j, cache, limit, parallel, local);
            match op {
                Op::Raw | Op::Feature(_) => unreachable!("resolved market view"),
                Op::Hfq => m.hfq_from(node.reset_day),
                Op::Surface(chain,col) => chain.surface_column(m,node.reset_day,*col),
                Op::Cross(kind, a) => Arc::new(cross(&child(*a), m, kind, None, parallel)),
                Op::Regress(y, x) => Arc::new(cross(&child(*y), m, "cs_regress", Some(&child(*x)), parallel)),
                Op::Neutral(ids, count, a) => Arc::new(neutralize(&child(*a), m, ids, *count, parallel)),
                Op::Ema { window, child: a, start } => Arc::new(ema(&child(*a), m, *window, *start, parallel)),
                Op::Window2 { corr, window, x, y } => Arc::new(paired(&child(*x), &child(*y), m, *window,
                    node.leading[*x].max(node.leading[*y]), *corr, parallel)),
                Op::Window(Window::Rank, 1, a) => {
                    let src = child(*a);
                    cells(size, parallel, |k| rank_one(src[k]))
                }
                Op::Window(kind, w, a) => {
                    let first = node.leading[*a];
                    let a = child(*a);
                    if matches!(kind, Window::Momentum | Window::Lag | Window::Delta) {
                        let shift = w.saturating_mul(m.n);
                        let start = shift.saturating_add(node.reset_day*m.n);
                        cells(size, parallel, |k| {
                            if k < start { return f64::NAN; }
                            shifted(*kind, a[k], a[k - shift])
                        })
                    } else { Arc::new(rolling(&a, m, *kind, *w, first, parallel)) }
                }
                _ => {
                    // Standalone programs keep their window cache for subsequent calls.
                    if !pinned && (node.batch || size > limit / 8) {
                        if let Some(pair) = window_pair(m, node, cache, parallel, op, &mut child) { return pair; }
                    }
                    let scalar = fuse(m, node, i, i, cache, &mut child);
                    if let Scalar::Binary(f, a, b) = &scalar {
                        if let (Scalar::Values(x), Scalar::Values(y)) = (a.as_ref(), b.as_ref()) {
                            return cells(size, parallel, |k| f.checked(x[k], y[k]));
                        }
                    }
                    cells(size, parallel, |k| scalar.at(k))
                }
            }
        });
        if node.shared[i] == Sharing::Local { local[i] = Some(value.clone()); }
        value
    }
    let mut local = vec![None; node.ops.len()];
    if let Some((key, values)) = seed {
        if let Some(i) = node.ops.iter().position(|(k, _)| *k == key) { local[i] = Some(values.clone()); }
    }
    eval(m, node, root, cache, limit, parallel, &mut local)
}

pub fn salt(m: &MarketBuffer, d: usize, s: usize) -> blake3::Hash {
    salt_key(m.days[d], &m.symbols[s])
}

pub fn salt_key(date: i64, symbol: &str) -> blake3::Hash {
    let day = date.to_le_bytes();
    // One-shot hashing avoids a streaming hasher for single-block keys.
    if symbol.len() <= blake3::BLOCK_LEN - day.len() {
        let mut input = [0; blake3::BLOCK_LEN];
        let end = day.len() + symbol.len();
        input[..day.len()].copy_from_slice(&day);
        input[day.len()..end].copy_from_slice(symbol.as_bytes());
        return blake3::hash(&input[..end]);
    }
    let mut h = blake3::Hasher::new();
    h.update(&day);
    h.update(symbol.as_bytes());
    h.finalize()
}

enum RankRows<'a> {
    Full(&'a [f64]),
    Shift { data: &'a [f64], kind: Window, width: usize, first: usize },
}

impl RankRows<'_> {
    fn row<'a>(&'a self, local: usize, day: usize, n: usize, scratch: &'a mut [f64]) -> Option<&'a [f64]> {
        match *self {
            Self::Full(data) => Some(&data[local*n..(local+1)*n]),
            Self::Shift { data, kind, width, first } => {
                if day < first { return None; }
                let current = &data[day*n..(day+1)*n];
                let prev = (day-width)*n;
                for ((out, &now), &before) in scratch.iter_mut().zip(current).zip(&data[prev..prev+n]) {
                    *out = shifted(kind, now, before);
                }
                Some(scratch)
            }
        }
    }
}

pub(crate) fn window_targets(m: &MarketBuffer, node: &Node, k: usize, range: &Range<usize>,
                             cfg: &Config, vol: Option<&[f64]>, parallel: bool) -> Option<Targets<'static>> {
    let Op::Window(kind @ (Window::Momentum | Window::Lag | Window::Delta), width, input) = node.ops[node.root].1
        else { return None; };
    let data = match &node.ops[input].1 {
        Op::Raw => &m.raw_f64,
        Op::Hfq if node.reset_day == 0 => &m.hfq_f64,
        Op::Feature(series) => series,
        _ => return None,
    };
    Some(rank_rows(m, RankRows::Shift { data, kind, width, first: node.reset_day+width }, k, range, cfg, vol, parallel))
}

pub(crate) fn select_targets(m: &MarketBuffer, scores: &[f64], k: usize, range: &Range<usize>,
                             cfg: &Config, vol: Option<&[f64]>, parallel: bool) -> Targets<'static> {
    rank_rows(m, RankRows::Full(scores), k, range, cfg, vol, parallel)
}

fn rank_rows(m: &MarketBuffer, source: RankRows<'_>, k: usize, range: &Range<usize>,
             cfg: &Config, vol: Option<&[f64]>, parallel: bool) -> Targets<'static> {
    // Opposite buffers can overlap. Rank the complete eligible row once,
    // including salt ordering of both cutoffs, for cached and shifted scores.
    let rank_all = cfg.bottom_k != 0 || cfg.bottom_pct != 0 || cfg.top_pct != 0 && cfg.buffer_k.is_some();
    let buffer = if rank_all { Some(m.n) } else { cfg.buffer_k.filter(|&width| width > k) };
    if let Some(width) = buffer {
        let (offsets, ids) = rank_csr::<true>(m, source, width.min(m.n), range, cfg, vol, parallel);
        Targets::Ranked { offsets, ids }
    } else {
        let width = crate::config::seats(m.n, k, cfg.top_pct);
        let (offsets, ids) = rank_csr::<false>(m, source, width, range, cfg, vol, parallel);
        Targets::Equal { offsets, ids }
    }
}

fn rank_csr<const RANKED: bool>(m: &MarketBuffer, source: RankRows<'_>, width: usize, segment: &Range<usize>,
                                cfg: &Config, vol: Option<&[f64]>, parallel: bool) -> (Vec<usize>, Vec<usize>) {
    // Choose the candidate predicate once per chunk. Equal weighting keeps
    // its original scan without a weighting branch or extra pass over IDs.
    let days = segment.len();
    let rank = |range| match vol {
        Some(v) => rank_chunk::<RANKED>(m, &source, range, width, segment.start, cfg, |k| v[k].is_finite() && v[k] > 0.),
        None => rank_chunk::<RANKED>(m, &source, range, width, segment.start, cfg, |_| true),
    };
    // Bound the transient CSR used to merge parallel chunks. Wide selections
    // can run directly without holding a second copy of their symbol IDs.
    let capacity = days.div_ceil(cfg.rebalance_every) * width;
    if !parallel || days * m.n < 500_000 || capacity > 1_000_000 {
        return rank(0..days);
    }
    let chunk = days.div_ceil(rayon::current_num_threads() * 2).max(8);
    let pieces: Vec<_> = (0..days.div_ceil(chunk)).into_par_iter().map(|i| {
        let first = i * chunk;
        rank(first..(first + chunk).min(days))
    }).collect();
    let mut offsets = Vec::with_capacity(days + 1);
    let mut ids = Vec::with_capacity(capacity);
    offsets.push(0);
    for (local, mut choices) in pieces {
        offsets.extend(local.into_iter().skip(1).map(|offset| ids.len() + offset));
        ids.append(&mut choices);
    }
    (offsets, ids)
}

fn rank_chunk<const RANKED: bool>(m: &MarketBuffer, source: &RankRows<'_>, days: Range<usize>,
                                  width: usize, start: usize, cfg: &Config,
                                  valid: impl Fn(usize) -> bool) -> (Vec<usize>, Vec<usize>) {
    let mut scratch = if matches!(source, RankRows::Shift { .. }) { vec![0.; m.n] } else { Vec::new() };
    let mut offsets = Vec::with_capacity(days.len() + 1);
    let mut selected = Vec::with_capacity(days.len().div_ceil(cfg.rebalance_every) * width);
    let mut candidates = vec![0; m.n];
    let filtered = cfg.min_price_atoms > 0 || cfg.min_dollar_volume_usd > 0;
    let mut ties = Vec::new();
    offsets.push(0);
    for d in days {
        // The signal index is relative to the segment, never to the parallel chunk.
        if cfg.rebalance_every > 1 && d % cfg.rebalance_every != 0 {
            offsets.push(selected.len());
            continue;
        }
        let Some(row) = source.row(d, start + d, m.n, &mut scratch) else {
            offsets.push(selected.len());
            continue;
        };
        let market_offset = (start + d) * m.n;
        let mut len = 0;
        let volume = &m.volume[market_offset..market_offset + m.n];
        let universe = &m.in_universe[market_offset..market_offset + m.n];
        let mut cells = row.iter().zip(volume).zip(universe).enumerate();
        let valid_cell = |(j, ((&score, &qty), &member))| {
            f64::is_finite(score) & (qty > 0) & (member != 0) & valid(market_offset + j)
        };
        // On a fully eligible row the 16 maxima belong to different names.
        // Even the first excluded score is at least their minimum for K < 16.
        const LANES: usize = 16;
        let prefix = if width < LANES && m.n >= 4 * LANES && !filtered {
            cells.by_ref().take_while(|&cell| valid_cell(cell)).count()
        } else { 0 };
        let dense = prefix == m.n;
        if dense {
            let mut upper = [f64::NEG_INFINITY; LANES];
            for block in row.chunks_exact(LANES) {
                for (peak, &v) in upper.iter_mut().zip(block) {
                    if v > *peak { *peak = v; }
                }
            }
            let floor = upper.into_iter().fold(f64::INFINITY, f64::min);
            for (j, &score) in row.iter().enumerate() {
                candidates[len] = j;
                len += usize::from(score >= floor);
            }
        } else {
            // take_while consumed the first rejected cell. Keep the eligible
            // prefix and resume with the remaining cells without rescanning.
            len = prefix;
            for (j, slot) in candidates[..len].iter_mut().enumerate() { *slot = j; }
            for cell in cells {
                candidates[len] = cell.0;
                len += usize::from(valid_cell(cell) & (!filtered || cfg.eligible(m, market_offset + cell.0)));
            }
        }

        // Dense percentages already used all m.n eligible names in rank_rows.
        let count = if RANKED || dense { width.min(len) } else { crate::config::seats(len, width, cfg.top_pct) };
        let mut end = count;
        ties.clear();
        if count != 0 && count < len {
            // Partition only the finite candidates. Ties are resolved below.
            let (top, next, _) = candidates[..len].select_nth_unstable_by(count, |&a, &b|
                row[b].partial_cmp(&row[a]).unwrap_or(std::cmp::Ordering::Equal));
            let cut = top.iter().map(|&j| row[j]).fold(f64::INFINITY, f64::min);
            let runner_up = row[*next];
            if near(runner_up, cut) {
                // A chain of adjacent ULPs may continue below the bound.
                if dense {
                    for (j, slot) in candidates.iter_mut().enumerate() { *slot = j; }
                    len = m.n;
                }
                let ids = &mut candidates[..len];
                ids.sort_unstable_by(|&a, &b| score_cmp(row[b], row[a]));
                while end < ids.len() && near(row[ids[end - 1]], row[ids[end]]) { end += 1; }
            }
        }
        let ids = &mut candidates[..len];
        if RANKED {
            // The last group may straddle the cutoff. Salt the entire chain
            // of adjacent ULPs before truncating it, just like internal ties.
            if end == count { ids[..count].sort_unstable_by(|&a, &b| score_cmp(row[b], row[a])); }
            for group in ids[..end].chunk_by_mut(|&a, &b| near(row[a], row[b])) {
                if group.len() < 2 { continue; }
                ties.clear();
                ties.extend(group.iter().map(|&j| (*salt(m, start + d, j).as_bytes(), j)));
                ties.sort_unstable();
                for (slot, &(_, j)) in group.iter_mut().zip(&ties) { *slot = j; }
            }
            selected.extend_from_slice(&ids[..count]);
            offsets.push(selected.len());
            continue;
        }
        let mut first = count;
        if end > count {
            first = count - 1;
            while first > 0 && near(row[ids[first - 1]], row[ids[first]]) { first -= 1; }
            ties.extend(ids[first..end].iter().map(|&j| (*salt(m, start + d, j).as_bytes(), j)));
            ties.select_nth_unstable(count - first - 1);
        }
        let choices = ids[..first].iter().copied().chain(ties[..count-first].iter().map(|&(_, j)| j));
        // Emit symbol order directly for small panels; larger panels sort just the chosen names.
        if m.n <= 256 && count < ids.len() {
            let mut names = [0_u64; 4];
            for j in choices { names[j/64] |= 1 << (j%64); }
            for (word, mut mask) in names.into_iter().enumerate() {
                while mask != 0 {
                    selected.push(word*64 + mask.trailing_zeros() as usize);
                    mask &= mask-1;
                }
            }
        } else {
            let begin = selected.len();
            selected.extend(choices);
            if count < ids.len() { selected[begin..].sort_unstable(); }
        }
        offsets.push(selected.len());
    }
    (offsets, selected)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn salt_matches_streaming_across_block_boundary() {
        for day in [i64::MIN, -1, 0, i64::MAX] {
            for len in [0, 1, 55, 56, 57, 1024] {
                let symbol = "x".repeat(len);
                let mut h = blake3::Hasher::new();
                h.update(&day.to_le_bytes()).update(symbol.as_bytes());
                assert_eq!(salt_key(day, &symbol), h.finalize());
            }
        }
    }

    #[test]
    fn reset_too_late_for_a_window_never_merges_stale_columns() {
        let layout = Layout { days: 41, stocks: 128 };
        let src = vec![1.;layout.days*layout.stocks];
        let mut out = vec![f64::NAN;src.len()];
        rolling_tile::<false>(&src,&mut out,layout,Window::Mean,40,39);
        assert!(out.iter().all(|x| x.is_nan()));
    }

    #[test]
    fn hit_refreshes_lru_order() {
        let mut cache = Cache::default();
        for key in [1, 2] { cache.insert([key; 32], Arc::new(vec![0.]), 16); }
        assert!(cache.get([1; 32]).is_some());
        cache.insert([3; 32], Arc::new(vec![0.]), 16);
        assert!(cache.get([1; 32]).is_some());
        assert!(cache.get([2; 32]).is_none());
        cache.insert([1; 32], Arc::new(vec![7.]), 16);
        assert_eq!(cache.bytes, 16);
        assert_eq!(cache.order.len(), 2);
        assert_eq!(cache.get([1; 32]).unwrap()[0], 7.);
    }

    #[test]
    fn distinct_strategy_roots_reuse_the_same_cached_node() {
        let m = MarketBuffer {
            days: vec![1, 2, 3], symbols: vec!["A".into()], t: 3, n: 1, action_days: vec![false; 3],
            vwap_atoms: vec![], delist_price_atoms: vec![], delist_events: vec![],
            open_atoms: vec![], high_atoms: vec![], low_atoms: vec![], close_atoms: vec![], volume: vec![], split_num: vec![],
            split_den: vec![], dividend_atoms: vec![], pay_days: vec![], in_universe: vec![],
            raw_f64: Arc::new(vec![1., 2., 4.]), hfq_f64: Arc::new(vec![1., 2., 4.]),
            features: HashMap::new(),
        };
        let build = |window: &str| {
            let code = [("hfq", ""), ("momentum", "1"), ("hfq", ""), ("volatility", window), ("+", "")];
            compile(&code.map(|(op, value)| (op.into(), value.into())), &m, "market", 0).unwrap()
        };
        let (a, b) = (build("1"), build("2"));
        let key = a.ops[1].0;
        assert_eq!(key, b.ops[1].0);
        assert_ne!(a.ops[a.root].0, b.ops[b.root].0);
        let cache = Mutex::new(Cache::default());
        scores(&m, &a, &cache, 1024, false);
        let (first, stamp) = cache.lock().unwrap().map[&key].clone();
        assert_eq!(scores(&m, &b, &cache, 1024, false)[2], 1.);
        let (second, later) = cache.lock().unwrap().map[&key].clone();
        assert!(Arc::ptr_eq(&first, &second) && later > stamp);
    }
}
