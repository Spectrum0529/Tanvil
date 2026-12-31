//! Stateful, paired and grouped operators share the ordinary factor layout.
use super::{aggregate, center, tile_batches, tiled, Layout, MarketBuffer};
use rayon::prelude::*;

fn smooth<const COL: bool>(x: &[f64], y: &mut [f64], layout: Layout, w: usize, start: usize) {
    let alpha = 2. / (w as f64 + 1.);
    for j in 0..layout.stocks {
        let (mut state, mut seen) = (0., 0);
        for day in start..layout.days {
            let i = layout.index::<COL>(day, j);
            if !x[i].is_finite() { continue; }
            state = if seen == 0 { x[i] } else { alpha*x[i] + (1.-alpha)*state };
            seen += 1;
            if seen >= w && state.is_finite() { y[i] = state; }
        }
    }
}

pub(super) fn ema(src: &[f64], m: &MarketBuffer, w: usize, start: usize, parallel: bool) -> Vec<f64> {
    let mut out = vec![f64::NAN; src.len()];
    if start.saturating_add(w) > m.t { return out; }
    if tiled(m) {
        tile_batches([src], m, parallel, &mut out, |row,j,x| row[j] = x,
                     |[x], y, layout| smooth::<true>(x, y, layout, w, start));
    } else {
        smooth::<false>(src, &mut out, Layout { days: m.t, stocks: m.n }, w, start);
    }
    out
}

#[derive(Clone, Copy, Default)]
struct Pair {
    n: usize,
    x: f64,
    y: f64,
    xx: f64,
    yy: f64,
    xy: f64,
}

impl Pair {
    fn merge(self, rhs: Self) -> Self {
        if self.n == 0 { return rhs; }
        if rhs.n == 0 { return self; }
        let n = self.n + rhs.n;
        let fraction = rhs.n as f64 / n as f64;
        let (dx, dy) = (rhs.x - self.x, rhs.y - self.y);
        Self {
            n, x: self.x + dx*fraction, y: self.y + dy*fraction,
            xx: self.xx + rhs.xx + dx*dx*self.n as f64*fraction,
            yy: self.yy + rhs.yy + dy*dy*self.n as f64*fraction,
            xy: self.xy + rhs.xy + dx*dy*self.n as f64*fraction,
        }
    }

    fn finish(self, w: usize, corr: bool) -> f64 {
        if self.n != w || !self.xx.is_finite() || !self.yy.is_finite() || !self.xy.is_finite() {
            return f64::NAN;
        }
        if !corr { return self.xy / w as f64; }
        if self.xx <= 0. || self.yy <= 0. { return f64::NAN; }
        let r = self.xy / (self.xx.sqrt() * self.yy.sqrt());
        if r.is_finite() { r.clamp(-1., 1.) } else { f64::NAN }
    }
}

fn pairs<const COL: bool>(a: &[f64], b: &[f64], out: &mut [f64], layout: Layout,
                           w: usize, first: usize, corr: bool) {
    // Keep the stack transfers aligned with those of a literal NaN prefix.
    aggregate::<COL, _>(layout, w, first, 0, |i| {
        let (x,y) = (a[i],b[i]);
        if x.is_finite() && y.is_finite() { Pair { n: 1, x, y, ..Pair::default() } }
        else { Pair::default() }
    }, Pair::merge, |pair,i| out[i] = pair.finish(w, corr));
}

pub(super) fn paired(x: &[f64], y: &[f64], m: &MarketBuffer, w: usize, first: usize,
                     corr: bool, parallel: bool) -> Vec<f64> {
    let mut out = vec![f64::NAN; x.len()];
    if first.saturating_add(w) > m.t { return out; }
    if tiled(m) {
        tile_batches([x,y], m, parallel, &mut out, |row,j,v| row[j] = v,
                     |[a,b], dst, layout| pairs::<true>(a, b, dst, layout, w, first, corr));
    } else {
        pairs::<false>(x, y, &mut out, Layout { days: m.t, stocks: m.n }, w, first, corr);
    }
    out
}

pub(super) fn neutralize(x: &[f64], m: &MarketBuffer, codes: &[u16], count: usize,
                          parallel: bool) -> Vec<f64> {
    let mut out = vec![f64::NAN; x.len()];
    let init = || vec![Vec::<usize>::new(); count];
    let row = |groups: &mut Vec<Vec<usize>>, (d, dst): (usize, &mut [f64])| {
        let offset = d * m.n;
        let base = if codes.len() == m.n { 0 } else { offset };
        let values = &x[offset..offset+m.n];
        for (j, v) in values.iter().enumerate() {
            if v.is_finite() && m.in_universe[offset+j] != 0 {
                groups[codes[base+j] as usize].push(j);
            }
        }
        for ids in groups {
            if !ids.is_empty() {
                center(ids, values, dst, true);
                ids.clear();
            }
        }
    };
    if parallel && x.len() >= 500_000 {
        out.par_chunks_exact_mut(m.n).enumerate().for_each_init(init, row);
    } else {
        let mut groups = init();
        for entry in out.chunks_exact_mut(m.n).enumerate() { row(&mut groups, entry); }
    }
    out
}
