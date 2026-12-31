//! Bounded factor blocks. Correlations and control fits never inspect forward returns.
use super::{analyze, factor, finite, CompensatedSum, ExactSum, MarketBuffer, Prepared, Stability, Stats, Study, Summary};
use pyo3::{exceptions::PyValueError, prelude::*};
use rayon::prelude::*;
use std::{mem::size_of, sync::{Arc, OnceLock}};

type Panel = Arc<Vec<f64>>;
const MAX_CONTROLS: usize = 8;
type Pair = (Option<f64>, usize);
type Decay = (usize, Stats, Stats, Vec<Option<f64>>, Option<f64>, Option<f64>, Pair, Stability);
type Row = (Vec<Decay>, Vec<(Stats, Stats)>);

pub(super) fn correlation(x: &[f64], y: &[f64], ids: &[usize]) -> Option<f64> {
    let (_, a) = factor::centered(ids.iter().copied(), x);
    let (_, b) = factor::centered(ids.iter().copied(), y);
    let (mut xx, mut xy, mut yy) = (0., 0., 0.);
    for &j in ids {
        let (u, v) = (a(j), b(j));
        xx += u*u;
        xy += u*v;
        yy += v*v;
    }
    if xx == 0. || yy == 0. { return None; }
    super::coefficient(xy, xx.sqrt(), yy.sqrt(), ids.iter().map(|&j| (a(j), b(j))))
}

#[derive(Clone, Copy, PartialEq)]
enum Sample { Flat, Partial, Complete }

// For complete rows each partner uses the same centered column. Preserve
    // corr_above's subtraction order and leave extreme scales to its fallback.
#[derive(Default)]
struct Moments { mean: f64, norm: f64 }

impl Moments {
    fn new(x: &[f64]) -> Self {
        let mean = super::mean_offset(x);
        let xx = super::centered_values(x, mean).map(|d| d*d).sum::<f64>();
        Self { mean, norm: if xx.is_normal() { xx.sqrt() } else { 0. } }
    }
}

struct Candidate {
    values: Panel,
    samples: Vec<Sample>,
    moments: Vec<Moments>,
}

impl Candidate {
    // The matrix diagonal needs this scan anyway. A flat row can never give
    // a correlation, and two complete rows need no intersection buffer.
    fn new(m: &MarketBuffer, values: Panel, cache_rows: usize) -> Self {
        let samples: Vec<_> = values.chunks_exact(m.n).zip(m.in_universe.chunks_exact(m.n)).map(|(x, eligible)| {
            let (mut first, mut varies, mut full) = (f64::NAN, false, true);
            for (&v, &member) in x.iter().zip(eligible) {
                if member == 0 || !v.is_finite() { full = false; }
                else if first.is_nan() { first = v; }
                else { varies |= v != first; }
            }
            if !varies { Sample::Flat } else if full { Sample::Complete } else { Sample::Partial }
        }).collect();
        let prefix = &samples[..cache_rows];
        let moments = if prefix.contains(&Sample::Complete) {
            values.chunks_exact(m.n).zip(prefix).map(|(x, &sample)| {
                if sample == Sample::Complete { Moments::new(x) } else { Moments::default() }
            }).collect()
        } else { Vec::new() };
        Self { values, samples, moments }
    }

    fn day<'a>(&'a self, m: &'a MarketBuffer, d: usize) -> Day<'a> {
        let i = d * m.n;
        Day { scores: &self.values[i..i+m.n], mask: &m.in_universe[i..i+m.n],
              sample: self.samples[d], moments: self.moments.get(d).filter(|s| s.norm > 0.) }
    }
}

#[derive(Clone, Copy)]
struct Day<'a> { scores: &'a [f64], mask: &'a [u8], sample: Sample, moments: Option<&'a Moments> }

impl Day<'_> {
    fn includes(self, j: usize) -> bool { self.scores[j].is_finite() & (self.mask[j] != 0) }

    fn paired(self, other: Self, x: &mut [f64], y: &mut [f64]) -> Option<(f64, usize)> {
        if self.sample == Sample::Flat || other.sample == Sample::Flat { return None; }
        if let (Some(u), Some(v)) = (self.moments, other.moments) {
            let (a, b) = (self.scores, other.scores);
            let centered = super::centered_values(a, u.mean).zip(super::centered_values(b, v.mean));
            let xy = centered.clone().fold(0., |s, (x, y)| s + x*y);
            let r = super::coefficient(xy, u.norm, v.norm, centered)?;
            return super::refine_correlation(a, b, r).map(|v| (v, a.len()));
        }
        if self.sample == Sample::Complete && other.sample == Sample::Complete {
            return super::corr(self.scores, other.scores).map(|v| (v, self.scores.len()));
        }
        let mut n = 0;
        for j in 0..self.scores.len() {
            x[n] = self.scores[j];
            y[n] = other.scores[j];
            n += usize::from(self.includes(j) & other.includes(j));
        }
        super::corr(&x[..n], &y[..n]).map(|v| (v,n))
    }
}

fn cross(m: &MarketBuffer, a: &Candidate, b: &Candidate) -> Pair {
    if Arc::ptr_eq(&a.values, &b.values) {
        let n = a.samples.iter().filter(|&&s| s != Sample::Flat).count();
        return ((n > 0).then_some(1.), n);
    }
    let (mut x, mut y) = (vec![0.; m.n], vec![0.; m.n]);
    let mut raw = super::Mean::default();
    for d in 0..m.t {
        if let Some((r,_)) = a.day(m,d).paired(b.day(m,d), &mut x, &mut y) { raw.push(r); }
    }
    (raw.get(), raw.n)
}

#[derive(Clone, Default)]
pub(super) struct Ranks { order: Vec<usize>, values: Vec<f64> }
pub(super) type Labels = OnceLock<Ranks>;

impl Ranks {
    pub(super) fn new(values: &[f64]) -> Self {
        let mut row = Self::default();
        row.signal(values);
        row
    }

    pub(super) fn copy_order(&self, order: &mut Vec<usize>) -> &[f64] {
        order.clone_from(&self.order);
        &self.values
    }

    // Both passes share a 4 MiB rank cache per worker (or one row), excluding scratch.
    fn capacity(m: &MarketBuffer) -> usize {
        let bytes = size_of::<Ranks>() + m.n * (size_of::<usize>() + size_of::<f64>());
        ((4 << 20) / bytes).max(1)
    }

    fn reserve(&mut self, n: usize) {
        self.order.clear();
        self.order.reserve_exact(n);
        self.values.reserve_exact(n.saturating_sub(self.values.len()));
        self.values.resize(n, 0.);
    }

    pub(super) fn signal(&mut self, scores: &[f64]) -> &[f64] {
        if self.order.is_empty() {
            self.reserve(scores.len());
            self.order.extend(0..scores.len());
            factor::midranks(scores, &mut self.order, &mut self.values, 1.);
        }
        &self.values
    }

    // Persistence uses exact ties, independent of the IC rank tolerance.
    fn prepare(&mut self, day: Day<'_>, same_day: bool) {
        // Compact IC indices coincide with the persistence symbol indices
        // only when the signal used the whole market row.
        if same_day && self.order.len() == day.scores.len() {
            factor::sorted_midranks(day.scores, &self.order, &mut self.values, 1., |x,y| x == y);
            return;
        }
        self.reserve(day.scores.len());
        self.order.extend((0..day.scores.len()).filter(|&j| day.includes(j)));
        factor::midranks_by(day.scores, &mut self.order, &mut self.values, 1., |x,y| x == y);
    }

    fn common<'a>(&'a self, day: Day<'_>, other: Day<'_>, n: usize, scratch: &'a mut Self) -> &'a Self {
        if n == self.order.len() { return self; }
        scratch.order.clear();
        scratch.order.extend(self.order.iter().copied().filter(|&j| other.includes(j)));
        // Filtering preserves order but changes the midranks of survivors.
        factor::sorted_midranks(day.scores, &scratch.order, &mut scratch.values, 1., |x,y| x == y);
        scratch
    }
}

fn persistence(m: &MarketBuffer, x: &Candidate, lags: &[usize], mut recent: Vec<Ranks>) -> Vec<(Stats, Stats)> {
    let mut pairs: Vec<_> = lags.iter().map(|_| (Summary::default(), Summary::default())).collect();
    if let Some(max) = lags.iter().copied().filter(|&lag| lag < m.t).max() {
        // The cached prefix becomes a ring. After wraparound recompute
        // current order and use scratch for dates older than the ring.
        let prefix = recent.len();
        // A growing Vec would reserve at least four headers, even for one wide row.
        if prefix == 0 { recent = vec![Ranks::default(); (max + 1).min(Ranks::capacity(m))]; }
        let slots = recent.len();
        let first = *lags.iter().min().unwrap();
        let mut older = Ranks::default();
        let mut a = Ranks { order: Vec::new(), values: vec![0.; m.n] };
        let mut b = a.clone();
        for d in 0..m.t {
            if d < first && (first >= slots || d >= m.t-first) { continue; }
            let now = x.day(m,d);
            if now.sample == Sample::Flat { continue; }
            recent[d % slots].prepare(now, d < prefix);
            for (&lag, (raw, rank)) in lags.iter().zip(&mut pairs) {
                if d < lag { continue; }
                let then = x.day(m,d-lag);
                let Some((r,n)) = now.paired(then, &mut a.values, &mut b.values) else { continue };
                raw.push(r);
                let prior = if lag < slots { &recent[(d-lag) % slots] } else {
                    older.prepare(then, false);
                    &older
                };
                let left = recent[d % slots].common(now,then,n,&mut a);
                let right = prior.common(then,now,n,&mut b);
                if let Some(v) = correlation(&left.values, &right.values, &right.order) { rank.push(v); }
            }
        }
    }
    pairs.into_iter().map(|(x,y)| (x.stats(),y.stats())).collect()
}

fn dot(x: &[f64], y: &[f64]) -> f64 {
    x.iter().zip(y).map(|(a,b)| a*b).sum()
}

pub(super) struct Residuals {
    pub(super) values: Vec<f64>,
    pub(super) tolerance: Vec<f64>,
}

type Coefficients = [CompensatedSum; MAX_CONTROLS+1];
type Scaled<'a> = (&'a [f64], f64);
type SharedFit<'a> = OnceLock<ControlFit<'a>>;

struct Direction {
    values: Vec<f64>,
    weights: Coefficients,
}

struct Projection {
    scale: f64,
    norm: f64,
    remaining: f64,
    weights: Coefficients,
}

// A fit contains only signal-day controls. The score may affect the sample,
// never the pivot order, scales or directions of a fit on that sample.
struct ControlFit<'a> {
    columns: [Scaled<'a>; MAX_CONTROLS],
    basis: Vec<Direction>,
    rank: usize,
}

impl<'a> ControlFit<'a> {
    fn new(count: usize) -> Self {
        let basis = (0..count).map(|_| Direction {
            values: Vec::new(), weights: Coefficients::default(),
        }).collect();
        Self { columns: [(&[], 0.); MAX_CONTROLS], basis, rank: 0 }
    }

    fn project(&self, v: &mut [f64], weights: &mut [CompensatedSum]) {
        for q in &self.basis[..self.rank] {
            let coef = dot(v, &q.values);
            for (y, b) in v.iter_mut().zip(&q.values) { *y -= coef*b; }
            for (w, b) in weights.iter_mut().zip(&q.weights) { w.add_weighted(*b, -coef); }
        }
    }

    fn prepare(&self, x: &[f64], ids: &[usize], k: usize, v: &mut Vec<f64>) -> Projection {
        let (scale, centered) = factor::centered(ids.iter().copied(), x);
        v.clear();
        v.reserve_exact(ids.len());
        v.extend(ids.iter().map(|&j| centered(j)));
        let norm = dot(v, v).sqrt();
        let mut weights = Coefficients::default();
        weights[k].high = 1.;
        self.project(v, &mut weights[..k]);
        let remaining = if self.rank == 0 { 0. } else { dot(v, v) };
        Projection { scale, norm, remaining, weights }
    }

    // Reorthogonalize. Rebuild a thin direction from the original columns
    // first, so that unit-vector rounding cannot dominate a small residual.
    fn refine(&self, x: &[f64], ids: &[usize], k: usize, v: &mut [f64], p: &mut Projection) -> f64 {
        if self.rank == 0 { return p.norm; }
        let relative = if k < self.basis.len() { 0.25 } else { f64::EPSILON.sqrt() };
        if p.remaining < relative * p.norm * p.norm {
            rebuild(v, ids, &self.columns[..k], (x, p.scale), &p.weights);
        }
        self.project(v, &mut p.weights[..k]);
        dot(v, v).sqrt()
    }

    fn fit(&mut self, controls: &'a [Panel], day: std::ops::Range<usize>, ids: &[usize], col: &mut Vec<f64>, trial: &mut Vec<f64>) {
        self.rank = 0;
        for (slot, x) in self.columns.iter_mut().zip(controls) { slot.0 = &x[day.clone()]; }
        for k in 0..controls.len() {
            let mut p = self.prepare(self.columns[k].0, ids, k, col);
            // Delay a nearly dependent control before its inverse scale
            // can amplify roundoff through a chain of later columns.
            if self.rank > 0 && p.remaining < f64::EPSILON.sqrt()*p.norm*p.norm {
                for j in k+1..controls.len() {
                    let next = self.prepare(self.columns[j].0, ids, k, trial);
                    if next.remaining * p.norm * p.norm > p.remaining * next.norm * next.norm {
                        p = next;
                        std::mem::swap(col, trial);
                        self.columns.swap(k, j);
                    }
                }
            }
            self.columns[k].1 = p.scale;
            let size = self.refine(self.columns[k].0, ids, k, col, &mut p);
            if size <= p.norm * f64::EPSILON * ids.len() as f64 { continue; }
            for v in col.iter_mut() { *v /= size; }
            let q = &mut self.basis[self.rank];
            std::mem::swap(&mut q.values, col);
            q.weights = Coefficients::default();
            for (w, &input) in q.weights.iter_mut().zip(&p.weights[..=k]) {
                w.add_weighted(input, 1. / size);
            }
            self.rank += 1;
        }
    }
}

fn rebuild(col: &mut [f64], ids: &[usize], columns: &[Scaled<'_>], last: Scaled<'_>, weights: &Coefficients) {
    let add = |sum: &mut ExactSum, j: usize, sign: f64| {
        for ((x, scale), weight) in columns.iter().copied().chain([last]).zip(weights) {
            for w in [weight.high, weight.low] {
                if w == 0. { continue; }
                for p in super::product_parts(w, sign*x[j] / scale) { sum.add(p); }
            }
        }
    };
    // The common origin is an expansion, never a rounded dot product.
    let mut origin = ExactSum::default();
    add(&mut origin, ids[0], -1.);
    let mut mean = CompensatedSum::default();
    let mut sum = ExactSum::default();
    for (v, &j) in col.iter_mut().zip(ids) {
        for p in origin.terms() { sum.add(p); }
        add(&mut sum, j, 1.);
        *v = sum.take();
        mean.add(*v);
    }
    let shift = mean.mean(col.len());
    for v in col { *v -= shift; }
}

fn residuals<'a>(m: &MarketBuffer, scores: &[f64], controls: &'a [Panel], shared: &[SharedFit<'a>],
                 offset: usize) -> Residuals {
    let mut out = Residuals { values: vec![f64::NAN; scores.len()], tolerance: vec![0.; m.t] };
    let mut local = ControlFit::new(controls.len());
    let (mut ids, mut col, mut trial) = (Vec::with_capacity(m.n), Vec::new(), Vec::new());
    // Start independent workers on different days to avoid queuing on a fit.
    for day in (offset..m.t).chain(0..offset) {
        let i = day*m.n;
        ids.clear();
        let eligible = |j: usize| m.in_universe[i+j] != 0 && controls.iter().all(|c| c[i+j].is_finite());
        ids.extend((0..m.n).filter(|&j| scores[i+j].is_finite() && eligible(j)));
        if ids.len() < 2 { continue; }
        // Only reuse a fit if no eligible control observation was dropped.
        let complete = || ids.len() == m.n || (0..m.n).all(|j| scores[i+j].is_finite() || !eligible(j));
        let fit = if let Some(slot) = shared.get(day).filter(|_| complete()) {
            slot.get_or_init(|| {
                let mut fit = ControlFit::new(controls.len());
                fit.fit(controls, i..i+m.n, &ids, &mut col, &mut trial);
                fit
            })
        } else {
            local.fit(controls, i..i+m.n, &ids, &mut col, &mut trial);
            &local
        };
        if fit.rank == 0 {
            // Subtracting only a common mean can erase variation after an outlier halts.
            for &j in &ids { out.values[i+j] = scores[i+j]; }
        } else if fit.rank + 1 < ids.len() {
            let x = &scores[i..i+m.n];
            let mut p = fit.prepare(x, &ids, controls.len(), &mut col);
            let size = fit.refine(x, &ids, controls.len(), &mut col, &mut p);
            let tolerance = p.norm * f64::EPSILON * ids.len() as f64;
            if size <= tolerance { continue; }
            out.tolerance[day] = tolerance;
            for (&j, &v) in ids.iter().zip(&col) { out.values[i+j] = v; }
        }
    }
    out
}

#[pyfunction]
pub fn factor_batch(
    py: Python<'_>, p: &Prepared, codes: Vec<Vec<(String, String)>>, n: usize, groups: usize,
    horizons: Vec<usize>, lags: Vec<usize>, return_mode: &str,
) -> PyResult<(Vec<Row>, Vec<Vec<Pair>>)> {
    if !(1..=32).contains(&n) || !(n..=n+MAX_CONTROLS).contains(&codes.len()) || !matches!(groups, 5 | 10)
        || !(1..=16).contains(&horizons.len()) || lags.len() > 16 || horizons.contains(&0)
        || lags.contains(&0) || !matches!(return_mode, "open_to_open" | "close_to_close") {
        return Err(PyValueError::new_err("invalid factor batch"));
    }
    let pool = crate::pool(0)?;
    let mut nodes = codes.iter().map(|c| p.compile(c, 0)).collect::<Result<Vec<_>,_>>()?;
    factor::share_batch(nodes.iter_mut());
    let m = &p.m;
    let open = return_mode == "open_to_open";
    let score = |nodes: &[factor::Node]| -> Vec<Panel> {
        nodes.par_iter().map(|node| factor::scores(m, node, &p.cache, p.limit, nodes.len()==1)).collect()
    };
    // Limit the optional moments, including Vec headers, to 4 MiB across
    // both disjoint column blocks. Small batches don't amortize the extra pass.
    let cache_rows = if n >= 8 && m.n > 2 {
        m.t.min(((4 << 20) / n - size_of::<Vec<Moments>>()) / size_of::<Moments>())
    } else { 0 };
    let candidates = |nodes: &[factor::Node]| -> Vec<Candidate> {
        score(nodes).into_par_iter().map(|values| Candidate::new(m, values, cache_rows)).collect()
    };
    Ok(py.detach(|| pool.install(|| {
        let controls = score(&nodes[n..]);
        // At most 4 MiB of complete control fits, including empty slots,
        // coefficient arrays, and vector headers. Partial samples fit locally.
        let bytes = size_of::<SharedFit>() + controls.len() * (size_of::<Direction>() + m.n * size_of::<f64>());
        let limit = ((4 << 20) - size_of::<Vec<SharedFit>>()) / bytes;
        let slots = if n > 1 && controls.len() > 1 { m.t.min(limit) } else { 0 };
        let shared: Vec<SharedFit> = (0..slots).map(|_| OnceLock::new()).collect();
        // A candidate-independent return sort can be shared across the
        // batch. Split 4 MiB evenly among the requested holding periods.
        let bytes = size_of::<Labels>() + m.n * (size_of::<usize>() + size_of::<f64>());
        let days = if n > 1 {
            m.t.min(((4 << 20) - size_of::<Vec<Labels>>()) / bytes / horizons.len())
        } else { 0 };
        let labels: Vec<Labels> = (0..days*horizons.len()).map(|_| OnceLock::new()).collect();
        let mut rows = Vec::with_capacity(n);
        let mut matrix = vec![vec![(None, 0); n]; n];
        // Keep one block if it fits. Larger studies need room for two at a time.
        let panels = (512usize << 20) / (m.n * m.t * 8);
        let available = panels.saturating_sub(controls.len());
        let width = if n <= available { n } else { (available / 2).max(1) };
        for first in (0..n).step_by(width) {
            let block = candidates(&nodes[first..n.min(first+width)]);
            let summaries = block.par_iter().enumerate().map(|(j, candidate)| {
                let values = &candidate.values;
                let r = (!controls.is_empty()).then(|| residuals(m, values, &controls, &shared, j*slots/block.len()));
                let prefix = if horizons.len() > 1 { m.t.min(Ranks::capacity(m)) } else { 0 };
                let mut recent = vec![Ranks::default(); prefix];
                let decay = horizons.iter().enumerate().map(|(i, &h)| {
                    let window = &labels[i*days..(i+1)*days];
                    let a = analyze(m, values, groups, h, open, r.as_ref(), Study::Batch(&mut recent, window));
                    let spread = a.groups[groups-1].zip(a.groups[0]).and_then(|(hi,lo)| finite(hi-lo));
                    (a.sessions, a.ic.stats(), a.rank_ic.stats(), a.groups, spread,
                     a.monotonicity, (a.residual.get(), a.residual.n), a.stability)
                }).collect();
                (decay, persistence(m, candidate, &lags, recent))
            }).collect::<Vec<_>>();
            rows.extend(summaries);
            for left in (0..=first).step_by(width) {
                let previous;
                let other = if left == first { &block } else {
                    previous = candidates(&nodes[left..left+width]);
                    &previous
                };
                let pairs: Vec<_> = (0..block.len()).flat_map(|i| (0..other.len())
                    .filter(move |&j| left+j <= first+i).map(move |j| (i,j))).collect();
                let cells: Vec<_> = pairs.par_iter().map(|&(i,j)| cross(m, &block[i], &other[j])).collect();
                for ((i,j), cell) in pairs.into_iter().zip(cells) {
                    matrix[first+i][left+j] = cell;
                    matrix[left+j][first+i] = cell;
                }
            }
        }
        (rows, matrix)
    })))
}
