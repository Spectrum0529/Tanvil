mod study;
pub use study::factor_batch;
use rayon::prelude::*;
use crate::{factor, MarketBuffer, Prepared, WideInt};
use crate::wide_int::Ratio::{self, Small, Wide};
use pyo3::{exceptions::PyValueError, prelude::*, types::{PyBytes, PyDict}};

fn product_parts(x: f64, y: f64) -> [f64; 2] {
    let p = x*y;
    [p, x.mul_add(y, -p)]
}

// Grouped sums keep the rounding residual of each addition (TwoSum).
// Cash and selection moments use a full expansion at rounding boundaries.
#[derive(Default, Clone, Copy)]
struct CompensatedSum { high: f64, low: f64 }

impl CompensatedSum {
    // Return the second addition's residual to callers requiring an exact sum.
    fn add(&mut self, value: f64) -> f64 {
        fn two_sum(total: &mut f64, x: f64) -> f64 {
            let old = *total;
            *total = old + x;
            let delta = *total - old;
            (old - (*total - delta)) + (x - delta)
        }
        two_sum(&mut self.low, two_sum(&mut self.high, value))
    }

    fn add_product(&mut self, x: f64, y: f64) {
        for p in product_parts(x, y) { self.add(p); }
    }

    fn add_weighted(&mut self, w: Self, x: f64) {
        self.add_product(w.high, x);
        self.add(w.low * x);
    }

    fn take(&mut self) -> f64 {
        let sum = std::mem::take(self);
        sum.high + sum.low
    }

    fn mean(self, n: usize) -> f64 {
        // Dividing an already rounded total can move even the mean of
        // identical observations by one bit. Correct the quotient once.
        let n = n as f64;
        let q = (self.high + self.low) / n;
        if self.low == 0. { return q; }
        q + ((-q).mul_add(n, self.high) + self.low) / n
    }
}

#[test]
fn opposite_benchmark_changes_keep_the_smaller_return() {
    let mut sum = CompensatedSum::default();
    let tiny = 2_f64.powi(-60);
    for change in [0.25, tiny, -0.25] { sum.add(change); }
    assert_eq!(sum.take(), tiny);
    assert_eq!(sum.take(), 0.);
}

// Two scalars usually hold the exact sum. Keep every smaller residual
// in an expansion and merge the leading terms before rounding once.
#[derive(Default)]
pub(crate) struct ExactSum {
    head: CompensatedSum,
    tail: Vec<f64>,
}

impl ExactSum {
    fn terms(&self) -> impl Iterator<Item=f64> + '_ {
        [self.head.high, self.head.low].into_iter().chain(self.tail.iter().copied()).filter(|&p| p != 0.)
    }

    pub(crate) fn add(&mut self, value: f64) {
        let error = self.head.add(value);
        if error != 0. { accumulate(&mut self.tail, error); }
    }

    pub(crate) fn value(&mut self) -> f64 {
        if self.tail.is_empty() { return self.head.high + self.head.low; }
        accumulate(&mut self.tail, self.head.low);
        accumulate(&mut self.tail, self.head.high);
        let result = rounded(&self.tail);
        // Leave the entire unrounded expansion available to a sliding sum.
        self.head.high = self.tail.pop().unwrap_or(0.);
        self.head.low = self.tail.pop().unwrap_or(0.);
        result
    }

    pub(crate) fn take(&mut self) -> f64 {
        let result = self.value();
        self.head = CompensatedSum::default();
        self.tail.clear();
        result
    }
}

#[test]
fn second_residual_decides_rounding_and_survives_cancellation() {
    let (half, tail) = (2_f64.powi(-53), 2_f64.powi(-108));
    let mut sum = ExactSum::default();
    for x in [1., half, tail] { sum.add(x); }
    assert_eq!(sum.take(), 1. + f64::EPSILON);
    for x in [1., half, -tail] { sum.add(x); }
    assert_eq!(sum.take(), 1.);
    for x in [1., half, tail, -1., -half] { sum.add(x); }
    assert_eq!(sum.take(), tail);
    assert_eq!(sum.take(), 0.);
}

fn accumulate(parts: &mut Vec<f64>, mut x: f64) {
    if x == 0. { return; }
    let mut kept = 0;
    for i in 0..parts.len() {
        let mut y = parts[i];
        if x.abs()<y.abs() { std::mem::swap(&mut x,&mut y); }
        let sum = x+y;
        let low = y-(sum-x);
        if low!=0. { parts[kept] = low; kept+=1; }
        x = sum;
    }
    parts.truncate(kept);
    if x!=0. { parts.push(x); }
}

fn rounded(parts: &[f64]) -> f64 {
    let mut total = 0.;
    for (i,&v) in parts.iter().enumerate().rev() {
        let sum = total+v;
        let low = v-(sum-total);
        total = sum;
        if low==0. { continue; }
        // At exactly half an ulp, the sign of the remaining expansion
        // decides which neighbour is closer. Avoid rounding the tail twice.
        if i>0 && low.is_sign_positive()==parts[i-1].is_sign_positive() {
            let step = 2.*low;
            if (total+step)-total==step { total+=step; }
        }
        break;
    }
    total
}

#[pyfunction(signature=(p, start, periods, group_ids, n_groups, weights=None, include_returns=true, include_cash=false))]
pub fn benchmark_inputs<'py>(
    py: Python<'py>, p: &Prepared, start: usize, periods: usize, group_ids: &[u8],
    n_groups: usize, weights: Option<&[u8]>, include_returns: bool, include_cash: bool,
) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    let m = &p.m;
    if start >= m.t || periods >= m.t - start || !(1..=4096).contains(&n_groups)
        || periods > 10_000_000 / n_groups {
        return Err(PyValueError::new_err("invalid benchmark dimensions"));
    }
    let row_bytes = 2 * m.n;
    let static_groups = group_ids.len() == row_bytes;
    if !static_groups && group_ids.len() != periods * row_bytes {
        return Err(PyValueError::new_err("invalid benchmark groups"));
    }
    if include_cash && weights.is_none() || weights.is_some_and(|w| w.len() != periods * m.n * 8) {
        return Err(PyValueError::new_err("invalid benchmark weight dimensions"));
    }
    let cells = periods * n_groups;
    let width = n_groups + usize::from(include_cash);
    let mut grouped = vec![0.; periods*width];
    let mut pnl = if include_returns { vec![0.; cells] } else { Vec::new() };
    // Static, fully eligible sessions share the same exact sector counts.
    let full_row = if static_groups && weights.is_none() {
        let mut row = vec![0.; n_groups];
        for b in group_ids.chunks_exact(2) {
            let g = u16::from_le_bytes([b[0], b[1]]) as usize;
            if g >= n_groups { return Err(PyValueError::new_err("invalid benchmark group id")); }
            row[g] += 1.;
        }
        for value in &mut row { *value /= m.n as f64; }
        Some(row)
    } else { None };
    let fill = |offset: usize, grouped: &mut [f64], pnl: &mut [f64]| -> Result<(), crate::EngineError> {
        let mut cash = ExactSum::default();
        let mut positions = vec![CompensatedSum::default(); if weights.is_some() { n_groups } else { 0 }];
        let mut changes = vec![CompensatedSum::default(); if include_returns { n_groups } else { 0 }];
        let mut eligible = Vec::new();
        for (local, row) in grouped.chunks_exact_mut(width).enumerate() {
            let day = offset + local;
            let first = (start + day) * m.n;
            let mut scale = 1.;
            let quiet = !m.action_days[start+day+1];
            if let Some(full) = full_row.as_ref().filter(|_| (first..first+m.n).all(|k| m.benchmark_member(k))) {
                row.copy_from_slice(full);
                if !include_returns { continue; }
                let w = 1. / m.n as f64;
                let mut add = |id: &[u8], r: f64| {
                    let g = u16::from_le_bytes([id[0], id[1]]) as usize;
                    changes[g].add(w * r);
                };
                let ids = group_ids.chunks_exact(2);
                if quiet {
                    let (old, new) = m.close_atoms[first..first+2*m.n].split_at(m.n);
                    for (id, (&a, &b)) in ids.zip(old.iter().zip(new)) {
                        add(id, crate::market::close_return(a, b));
                    }
                } else {
                    for (j, id) in ids.enumerate() { add(id, m.benchmark_return(first+j, quiet)); }
                }
            } else {
                eligible.clear();
                eligible.extend((0..m.n).filter(|&j| m.benchmark_member(first+j)));
                if eligible.is_empty() {
                    if include_cash { row[n_groups] = 1.; }
                    continue;
                }
                let equal_weight = 1. / eligible.len() as f64;
                let group_start = if static_groups { 0 } else { day * row_bytes };
                for &j in &eligible {
                    let k = group_start + 2*j;
                    let g = u16::from_le_bytes([group_ids[k], group_ids[k+1]]) as usize;
                    if g >= n_groups { return Err("invalid benchmark group id".into()); }
                    let w = if let Some(v) = weights {
                        let offset = 8 * (day * m.n + j);
                        let value = f64::from_le_bytes(v[offset..offset+8].try_into().unwrap());
                        if value==0. { continue; }
                        positions[g].add(value);
                        cash.add(-value);
                        value
                    } else {
                        row[g] += 1.;
                        equal_weight
                    };
                    if include_returns {
                        changes[g].add(w * m.benchmark_return(first+j,quiet));
                    }
                }
                if weights.is_some() {
                    cash.add(1.);
                    let balance = cash.take();
                    if include_cash { row[n_groups] = balance.max(0.); }
                    // The public input tolerance admits a small excess. Normalize
                    // only the eligible book, just as in the precise reconstruction.
                    scale = 1. - balance.min(0.);
                    for (value, parts) in row.iter_mut().zip(&mut positions) {
                        *value = parts.take() / scale;
                    }
                } else {
                    for value in row { *value /= eligible.len() as f64; }
                }
            }
            for (g, parts) in changes.iter_mut().enumerate() {
                pnl[local*n_groups+g] = parts.take() / scale;
            }
        }
        Ok(())
    };
    // Rows are independent but grouping within a row must retain symbol order
    // and its rounding residuals. Keep short windows and weights-only scans local.
    let rows = (16_384 / m.n).max(8);
    if include_returns && periods >= 2*rows && crate::thread_limit() > 1 {
        let pool = crate::pool(0)?;
        py.detach(|| pool.install(|| {
            grouped.par_chunks_mut(rows*width).zip(pnl.par_chunks_mut(rows*n_groups))
                .enumerate().try_for_each(|(i, (out, changes))| fill(i*rows, out, changes))
        }))?;
    } else {
        fill(0, &mut grouped, &mut pnl)?;
    }
    Ok((crate::bytes_f64(py, grouped.into_iter())?, crate::bytes_f64(py, pnl.into_iter())?))
}

fn finite(x: f64) -> Option<f64> {
    x.is_finite().then_some(x)
}

// For nearly parallel vectors the dot product and product of norms can
// round to the same value. Measure the distance between unit directions
// instead. Recenter the difference to remove drift from long mean sums.
fn coefficient(xy: f64, nx: f64, ny: f64,
               centered: impl ExactSizeIterator<Item=(f64,f64)>) -> Option<f64> {
    let r = finite(xy / (nx * ny))?;
    let n = centered.len() as f64;
    if 1. - r.abs() > 8. * f64::EPSILON * n { return Some(r); }
    let (mut sum, mut squares) = (0., 0.);
    let sign = r.signum();
    for (x, y) in centered {
        let d = x / nx - sign * (y / ny);
        sum += d;
        squares += d*d;
    }
    Some(sign * (1. - 0.5 * (squares - sum*sum/n).max(0.)))
}

pub(crate) fn corr(x: &[f64], y: &[f64]) -> Option<f64> {
    corr_above(x, y, 0.)
}

// At near-zero correlation, translating by an arbitrary first security can
// erase small terms. Scale each axis by a power of two and translate only
// when subtraction is exact throughout the range (Sterbenz's lemma).
fn weak_correlation(x: &[f64], y: &[f64]) -> f64 {
    fn scaled(v: &[f64]) -> impl Iterator<Item=f64> + Clone + '_ {
        let (lo, hi) = v.iter().fold((v[0], v[0]), |(a,b), &x| (a.min(x), b.max(x)));
        let base = if lo >= hi/2. || hi <= lo/2. { lo } else { 0. };
        let scale = factor::magnitude(lo.abs().max(hi.abs()));
        v.iter().map(move |&x| (x - base) / scale)
    }
    let n = x.len() as f64;
    let (mut sx, mut sy, mut xy) = (ExactSum::default(), ExactSum::default(), ExactSum::default());
    let pairs = scaled(x).zip(scaled(y));
    for (a, b) in pairs.clone() {
        sx.add(a);
        sy.add(b);
        for p in product_parts(a, b) { xy.add(p); }
    }
    // Each cancellation matters here: even a tiny spurious covariance can
    // dominate the ICIR when several days should have exactly zero IC.
    let mut cov = ExactSum::default();
    let mut product = |a, b| { for p in product_parts(a, b) { cov.add(p); } };
    for p in xy.terms() { product(n, p); }
    for a in sx.terms() {
        for b in sy.terms() { product(-a, b); }
    }
    let (mx, my) = (sx.value()/n, sy.value()/n);
    let (mut xx, mut yy) = (0., 0.);
    for (a, b) in pairs {
        xx += (a-mx)*(a-mx);
        yy += (b-my)*(b-my);
    }
    cov.take() / (n * xx.sqrt() * yy.sqrt())
}

#[test]
fn correlations_across_the_entire_exponent_range() {
    let m = f64::MAX;
    let x = [m, -m, m/2., 0.];
    for sign in [1., -1.] {
        let mut y = [sign*(m/2.), -sign*(m/2.), sign*(m/4.), 0.];
        assert_eq!(corr(&x, &y), Some(sign));
        y[3] = m * 2_f64.powi(-25);
        assert!(corr(&x, &y).unwrap().abs() < 1.);
    }
}

fn mean_offset(v: &[f64]) -> f64 {
    v.iter().map(|a| a - v[0]).sum::<f64>() / v.len() as f64
}

fn centered_values(v: &[f64], mean: f64) -> impl ExactSizeIterator<Item=f64> + Clone + '_ {
    v.iter().map(move |&a| (a - v[0]) - mean)
}

fn refine_correlation(x: &[f64], y: &[f64], r: f64) -> Option<f64> {
    if r.abs() <= 8. * f64::EPSILON * x.len() as f64 { finite(weak_correlation(x, y)) } else { Some(r) }
}

fn corr_above(x: &[f64], y: &[f64], min_norm: f64) -> Option<f64> {
    if x.len() < 2 { return None; }
    if x.len() == 2 {
        if (x[0] - x[1]).abs() <= min_norm * std::f64::consts::SQRT_2 || y[0] == y[1] {
            return None;
        }
        return Some(if (x[0]<x[1]) == (y[0]<y[1]) { 1. } else { -1. });
    }
    let (mx, my) = (mean_offset(x), mean_offset(y));
    let centered = centered_values(x, mx).zip(centered_values(y, my));
    let (mut xx, mut xy, mut yy) = (0., 0., 0.);
    for (dx, dy) in centered.clone() {
        xx += dx * dx;
        xy += dx * dy;
        yy += dy * dy;
    }
    if min_norm > 0. && xx <= min_norm * min_norm { return None; }
    let r = if xx.is_normal() && yy.is_normal() {
        coefficient(xy, xx.sqrt(), yy.sqrt(), centered)?
    } else {
        // Squared differences can overflow or underflow even for varying inputs.
        if x.iter().all(|v| *v == x[0]) || y.iter().all(|v| *v == y[0]) { return None; }
        study::correlation(x, y, &(0..x.len()).collect::<Vec<_>>())?
    };
    refine_correlation(x, y, r)
}

pub(crate) fn ranks(values: &[f64], ids: &mut Vec<usize>, out: &mut Vec<f64>) {
    ids.clear();
    ids.extend(0..values.len());
    out.resize(values.len(), 0.);
    factor::midranks(values, ids, out, 1.);
}

#[derive(Default)]
struct Daily {
    signal_days: Vec<usize>,
    ic: Vec<Option<f64>>,
    rank_ic: Vec<Option<f64>>,
}

enum Study<'a> {
    Daily(&'a mut Daily),
    Batch(&'a mut [study::Ranks], &'a [study::Labels]),
}

struct Analysis {
    sessions: usize,
    ic: Summary,
    rank_ic: Summary,
    groups: Vec<Option<f64>>,
    monotonicity: Option<f64>,
    residual: Mean,
    stability: Stability,
}

#[derive(IntoPyObject)]
pub(crate) struct Stability {
    horizon: usize,
    possible_sessions: usize,
    ic_sessions: usize,
    rank_ic_sessions: usize,
    disjoint_rank_ic_sessions: usize,
    mean_names: Option<f64>,
    paired_spread_sessions: usize,
    paired_spread: Option<f64>,
    rank_ic_positive_rate: Option<f64>,
    block_sessions: Vec<usize>,
    block_rank_ic: Vec<Option<f64>>,
    leave_one_out_min: Option<f64>,
    leave_one_out_max: Option<f64>,
}

// Keep the two common partial sums inline. If adding a finite observation
// would overflow, or its second rounding residual is nonzero, store just
// that term in units of 2^-1074. The next observation still uses TwoSum.
// Even usize::MAX finite inputs need fewer than 2200 bits in these units.
#[derive(Default)]
struct Mean {
    n: usize,
    sum: CompensatedSum,
    extra: Option<WideInt>,
}

impl Mean {
    fn carry(&mut self, value: &WideInt) {
        let extra = self.extra.get_or_insert_with(WideInt::default);
        *extra = extra.bounded_add(value).unwrap();
    }

    fn add_term(&mut self, x: f64) {
        let mut next = self.sum;
        let tail = next.add(x);
        if (next.high + next.low).is_finite() {
            self.sum = next;
            if tail != 0. { self.carry(&WideInt::binary_units(tail)); }
        } else {
            self.carry(&WideInt::binary_units(x));
        }
    }

    fn push(&mut self, x: f64) {
        self.n += 1;
        self.add_term(x);
    }

    fn merge(&mut self, other: &Self) {
        self.n += other.n;
        self.add_term(other.sum.high);
        self.add_term(other.sum.low);
        if let Some(extra) = &other.extra { self.carry(extra); }
    }

    fn get(&self) -> Option<f64> {
        (self.n > 0).then(|| match &self.extra {
            None => self.sum.mean(self.n),
            Some(extra) => extra.bounded_add(&WideInt::binary_units(self.sum.high)).unwrap()
                .bounded_add(&WideInt::binary_units(self.sum.low)).unwrap()
                .ratio(&WideInt::binary_units(self.n as f64)),
        })
    }
}

#[test]
fn signed_means_merge_overflow_and_nested_cancellation() {
    let mut a = Mean::default();
    let mut b = Mean::default();
    for x in [f64::MAX, f64::MAX, 1., 2_f64.powi(-60), 2_f64.powi(-600)] { a.push(x); }
    for x in [-f64::MAX, -f64::MAX, -1., -2_f64.powi(-60)] { b.push(x); }
    a.merge(&b);
    assert_eq!(a.get(), Some(2_f64.powi(-600) / 9.));
}

fn leave_one_out(blocks: &[Mean], total: usize) -> (Option<f64>, Option<f64>) {
    let (mut lo, mut hi) = (f64::INFINITY, f64::NEG_INFINITY);
    for (i, omitted) in blocks.iter().enumerate() {
        if omitted.n == 0 || omitted.n == total { continue; }
        // Sum the retained observations, not the block means. Preserve tiny
        // effects even if the omitted block held almost all of the signal.
        let mut sum = Mean::default();
        for (j, block) in blocks.iter().enumerate() {
            if j != i { sum.merge(block); }
        }
        let mean = sum.get().unwrap();
        lo = lo.min(mean);
        hi = hi.max(mean);
    }
    (finite(lo), finite(hi))
}

fn action(m: &MarketBuffer, mut k: usize, prices: &[i64], open: bool) -> Option<Ratio> {
    let p = prices[k] as u128;
    if p == 0 { return None; }
    if !open && prices[k-m.n] == 0 {
        // A halted share reinvests cash only at the next close. Work back to
        // the last quote so each dividend uses the shares then outstanding.
        let mut value = Small(p, 1);
        loop {
            if m.dividend_atoms[k] != 0 { value = value.add_cash(m.dividend_atoms[k] as u128); }
            value = value.times(&Ratio::reduced(m.split_num[k] as u128, m.split_den[k] as u128));
            if k < m.n || prices[k-m.n] != 0 { break; }
            k -= m.n;
        }
        return Some(value.times(&Small(1, p)));
    }
    if m.split_num[k] == m.split_den[k] && m.dividend_atoms[k] == 0 { return None; }
    let a = (p + m.dividend_atoms[k] as u128) * m.split_num[k] as u128;
    let b = p * m.split_den[k] as u128;
    Some(Ratio::reduced(a, b))
}

// The window straddles two horizon-sized blocks. Build the left product
// backwards once per block. When its wide prefix expires, resume from
// the last small suffix. Rebuilding also discards expired inverse factors.
#[derive(Clone)]
struct ReturnWindow {
    left: Ratio,
    right: Ratio,
    recovery: Option<(usize, u128, u128)>,
    missing: usize,
}

impl ReturnWindow {
    fn advance(&mut self, m: &MarketBuffer, entry: usize, exit: usize, rebuild: bool, open: bool) -> Ratio {
        let prices = if open { &m.open_atoms } else { &m.close_atoms };
        if rebuild {
            self.left = Small(1, 1);
            self.right = Small(1, 1);
            self.recovery = None;
            self.missing = 0;
            for k in (entry/m.n+1..=exit/m.n).rev().map(|d| d*m.n + entry%m.n) {
                self.missing += usize::from(open && prices[k] == 0);
                if let Some(f) = action(m, k, prices, open) {
                    let next = f.times(&self.left);
                    if let (Wide(_), &Small(a,b)) = (&next, &self.left) {
                        self.recovery = Some((k, a, b));
                    }
                    self.left = next;
                }
            }
        } else {
            self.missing -= usize::from(open && prices[entry] == 0);
            self.missing += usize::from(open && prices[exit] == 0);
            if let Some((_, a, b)) = self.recovery.filter(|(k, ..)| *k == entry) {
                self.left = Small(a, b);
                self.recovery = None;
            } else if let Some(f) = action(m, entry, prices, open) { self.left = self.left.times(&f.inverse()); }
            if let Some(f) = action(m, exit, prices, open) { self.right = self.right.times(&f); }
        }
        self.left.times(&self.right)
    }
}

fn analyze(m: &MarketBuffer, scores: &[f64], groups: usize, horizon: usize, open: bool,
           residuals: Option<&study::Residuals>, study: Study<'_>) -> Analysis {
    let mut residual = Mean::default();
    let (mut u, mut v) = (Vec::new(), Vec::new());
    let possible = m.t.saturating_sub(horizon).saturating_sub(usize::from(open));
    let (mut path, cache, labels) = match study {
        Study::Daily(p) => {
            p.signal_days.reserve(possible);
            p.ic.reserve(possible);
            p.rank_ic.reserve(possible);
            (Some(p), &mut [][..], &[][..])
        }
        Study::Batch(cache, labels) => (None, cache, labels),
    };
    let (mut sessions, mut names, mut positive) = (0, 0usize, 0usize);
    let (mut disjoint, mut next) = (0, 0);
    let (mut ic, mut rank_ic) = (Summary::default(), Summary::default());
    let mut blocks: [Mean; 4] = Default::default();
    let blocks = &mut blocks[..possible.min(4)];
    let mut paired = Mean::default();
    let mut means: [Mean; 10] = Default::default();
    let (mut x, mut y) = (Vec::new(), Vec::new());
    let (mut ids, mut rx, mut ry) = (Vec::new(), Vec::new(), Vec::new());
    let rolling = possible > 0 && horizon > 1 && (open || m.action_days.contains(&true));
    let mut windows = if rolling {
        vec![ReturnWindow { left: Small(1,1), right: Small(1,1), recovery: None, missing: 0 }; m.n]
    } else { vec![] };
    let prices = if open { &m.open_atoms } else { &m.close_atoms };
    for d in 0..possible {
        let mut eligible = 0;
        let mut complete = true;
        x.clear();
        y.clear();
        u.clear();
        v.clear();
        for j in 0..m.n {
            let k = d * m.n + j;
            let entry = k + usize::from(open) * m.n;
            let exit = entry + horizon * m.n;
            // This cohort does not depend on the requested holding period.
            let available = m.tradable(k) && m.in_universe[entry] != 0 && prices[entry] != 0;
            let include = available && scores[k].is_finite();
            complete &= !available || include;
            eligible += usize::from(include);
            // Roll even on an ineligible signal so the following windows stay aligned.
            let actions = if let Some(window) = windows.get_mut(j) {
                let product = window.advance(m, entry, exit, d % horizon == 0, open);
                if window.missing != 0 { continue; }
                product
            } else if horizon == 1 && m.action_days[exit/m.n] {
                action(m, exit, prices, open).unwrap_or(Small(1,1))
            } else { Small(1,1) };
            let (p,q) = (prices[exit], prices[entry]);
            if !include || p == 0 { continue; }
            let change = if matches!(actions, Small(1,1)) {
                crate::market::close_return(q,p)
            } else {
                actions.times(&Ratio::reduced(p as u128,q as u128)).net()
            };
            if change.is_finite() {
                x.push(scores[k]);
                y.push(change);
                if let Some(r) = residuals {
                    if r.values[k].is_finite() {
                        u.push(r.values[k]);
                        v.push(change);
                    }
                }
            }
        }
        if x.len() < 2 { continue; }
        // A halt can leave just the constant part of a genuine residual.
        // Keep the original signal-day fit and its numerical rank threshold.
        if let Some(ic) = residuals.and_then(|r| corr_above(&u, &v, r.tolerance[d])) {
            residual.push(ic);
        }
        // Reuse only if every eligible signal survived label filtering. Two
        // incomplete cohorts of equal size may contain different securities.
        let score_ranks = if let Some(row) = cache.get_mut(d).filter(|_| x.len() == eligible) {
            row.signal(&x)
        } else {
            ranks(&x, &mut ids, &mut rx);
            &rx
        };
        // Share return order only when the signal dropped no tradable
        // observations. Each candidate breaks exact ties on its own copy.
        let label_ranks = if let Some(slot) = labels.get(d).filter(|_| complete) {
            slot.get_or_init(|| study::Ranks::new(&y)).copy_order(&mut ids)
        } else {
            ranks(&y, &mut ids, &mut ry);
            &ry
        };
        // Identical pairs must reach Pearson in the same order. Even a
        // one-bit difference can create an enormous spurious ICIR.
        for tie in ids.chunk_by_mut(|&a, &b| y[a] == y[b]) {
            if tie.len() > 1 { tie.sort_unstable_by(|&a, &b| factor::score_cmp(x[a], x[b])); }
        }
        u.clear();
        v.clear();
        for &j in &ids { u.push(x[j]); v.push(y[j]); }
        sessions += 1;
        names += x.len();
        let (raw, rank) = (corr(&u, &v), corr(score_ranks, label_ranks));
        if let Some(r) = raw { ic.push(r); }
        if let Some(r) = rank {
            rank_ic.push(r);
            positive += usize::from(r > 0.);
            // Earliest finish maximizes disjoint holding intervals. Adjacent
            // intervals can share an endpoint, including on the opening clock.
            if d >= next {
                disjoint += 1;
                next = d + horizon;
            }
            // Fixed signal-day boundaries floor(i * possible / block_count).
            // Warm-up, suspensions and undefined IC cannot move the boundaries.
            let block = ((d + 1) * blocks.len() - 1) / possible;
            blocks[block].push(r);
        }
        if let Some(p) = &mut path {
            p.signal_days.push(d);
            p.ic.push(raw);
            p.rank_ic.push(rank);
        }
        let mut daily: [Mean; 10] = Default::default();
        for (&rank, &r) in score_ranks.iter().zip(&y) {
            let g = (groups as f64 * (rank + 0.5) / x.len() as f64) as usize;
            daily[g].push(r);
        }
        for g in 0..groups {
            if let Some(r) = daily[g].get() { means[g].push(r); }
        }
        if let (Some(hi), Some(lo)) = (daily[groups-1].get(), daily[0].get()) {
            paired.push(hi - lo);
        }
    }
    x.clear();
    y.clear();
    let grouped = (0..groups).map(|g| {
        let r = means[g].get()?;
        x.push(g as f64);
        y.push(r);
        Some(r)
    }).collect();
    ranks(&y, &mut ids, &mut ry);
    let (leave_one_out_min, leave_one_out_max) = leave_one_out(blocks, rank_ic.values.n);
    let stability = Stability {
        horizon, possible_sessions: possible, ic_sessions: ic.values.n, rank_ic_sessions: rank_ic.values.n,
        disjoint_rank_ic_sessions: disjoint,
        mean_names: (sessions > 0).then(|| names as f64 / sessions as f64),
        paired_spread_sessions: paired.n, paired_spread: paired.get(),
        rank_ic_positive_rate: (rank_ic.values.n > 0).then(|| positive as f64 / rank_ic.values.n as f64),
        block_sessions: blocks.iter().map(|b| b.n).collect(),
        block_rank_ic: blocks.iter().map(|b| b.get()).collect(),
        leave_one_out_min, leave_one_out_max,
    };
    Analysis { sessions, ic, rank_ic, groups: grouped, monotonicity: corr(&x, &ry), residual, stability }
}

type Stats = (usize, Option<f64>, Option<f64>, Option<f64>);

#[derive(Default)]
struct Summary {
    values: Mean,
    origin: f64,
    offset: f64,
    m2: f64,
    scale: f64,
}

impl Summary {
    fn push(&mut self, v: f64) {
        self.values.push(v);
        if self.values.n == 1 {
            self.origin = v;
            return;
        }
        // A rounded mean can equal either of two adjacent observations.
        // Center on the first value and use the *previous* mean throughout
        // the variance update. Keep the unshifted sum for cancellation.
        let delta = (v - self.origin) - self.offset;
        if delta == 0. { return; }
        let n = self.values.n as f64;
        self.offset += delta / n;
        // The standard deviation can be representable even when its square is not.
        let scale = factor::magnitude(delta);
        if scale > self.scale {
            let ratio = self.scale / scale;
            self.m2 *= ratio * ratio;
            self.scale = scale;
        }
        let z = delta / self.scale;
        self.m2 += z * z * ((n - 1.) / n);
    }

    fn stats(&self) -> Stats {
        let n = self.values.n;
        let mean = self.values.get();
        let sd = (n >= 2).then(|| self.scale * (self.m2 / (n - 1) as f64).sqrt());
        (n, mean, sd, mean.zip(sd).and_then(|(m,s)| finite(m / s)))
    }
}

fn write_ic(out: &Bound<'_, PyDict>, name: &str, summary: Summary, daily: Vec<Option<f64>>) -> PyResult<()> {
    let (_, mean, sd, ir) = summary.stats();
    out.set_item(name, mean)?;
    out.set_item(format!("{name}_std"), sd)?;
    out.set_item(format!("{name}ir"), ir)?;
    out.set_item(format!("daily_{name}"), daily)
}

#[pyfunction]
pub fn factor_analysis<'py>(
    py: Python<'py>, p: &Prepared, code: Vec<(String, String)>, groups: usize,
    horizon: usize, return_mode: &str,
) -> PyResult<Bound<'py, PyDict>> {
    if !matches!(groups, 5 | 10) || horizon == 0 {
        return Err(PyValueError::new_err("groups must be 5 or 10 and horizon must be positive"));
    }
    let open = match return_mode {
        "close_to_close" => false,
        "open_to_open" => true,
        _ => return Err(PyValueError::new_err("unknown return_mode")),
    };
    let mut path = Daily::default();
    let a = py.detach(|| p.scores(&code, 0)
        .map(|scores| analyze(&p.m, &scores, groups, horizon, open, None, Study::Daily(&mut path))))?;
    let out = PyDict::new(py);
    out.set_item("sessions", a.sessions)?;
    out.set_item("return_mode", return_mode)?;
    out.set_item("horizon", horizon)?;
    out.set_item("signal_days", path.signal_days)?;
    write_ic(&out, "ic", a.ic, path.ic)?;
    write_ic(&out, "rank_ic", a.rank_ic, path.rank_ic)?;
    let spread = a.groups[groups - 1].zip(a.groups[0]).and_then(|(hi, lo)| finite(hi - lo));
    out.set_item("long_short_spread", spread)?;
    out.set_item("group_returns", a.groups)?;
    out.set_item("monotonicity", a.monotonicity)?;
    out.set_item("stability", vec![a.stability])?;
    Ok(out)
}
