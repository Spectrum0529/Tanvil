//! Fixed-point portfolio construction on the signal-day universe.
use super::*;
use execution::Request;

type Groups = (Arc<[u16]>, usize);

#[derive(Default)]
pub struct Portfolio {
    groups: Option<Groups>,
    gross_cap: Option<Money>,
    net_cap: Option<Money>,
    risk: Option<(usize, i64, i64)>,
}

impl Portfolio {
    pub(crate) fn new(cfg: &Config, groups: Option<Groups>) -> Option<Self> {
        if cfg.target_vol_bps.is_none() && groups.is_none() { return None; }
        let units = |bps: i64| Money::from(bps) * (WEIGHT / BASIS);
        Some(Self {
            groups,
            gross_cap: cfg.max_group_weight_bps.map(units),
            net_cap: cfg.max_group_net_weight_bps.map(units),
            risk: cfg.target_vol_bps.map(|target| (cfg.target_vol_window.unwrap(), target,
                                                    cfg.target_vol_max_scale_bps.unwrap())),
        })
    }

    fn scale<M: MoneyOps>(&self, nav: &[M]) -> Money {
        let Some((w, target, ceiling)) = self.risk else { return WEIGHT; };
        if nav.len() <= w { return WEIGHT; }
        let mut returns: Vec<_> = nav[nav.len()-w-1..].windows(2)
            .map(|pair| pair[1].return_since(&pair[0])).collect();
        let largest = returns.iter().map(|r| r.abs()).fold(0., f64::max);
        let divisor = if largest > 1e100 || (largest > 0. && largest < 1e-100) { largest } else { 1. };
        for r in &mut returns { *r /= divisor; }
        let base = returns[0];
        let mean = returns.iter().map(|r| r-base).sum::<f64>() / w as f64;
        let variance = returns.iter().map(|r| ((r-base)-mean).powi(2)).sum::<f64>() / w as f64;
        let sd = variance.sqrt();
        if sd <= 0. { return WEIGHT; }
        let ann = sd * divisor * 252_f64.sqrt() * BASIS as f64;
        if !ann.is_finite() { return 0; }
        let scale = (target as f64 / ann).clamp(0., ceiling as f64 / BASIS as f64);
        (scale * WEIGHT as f64).round() as Money
    }

    pub(super) fn constrain<M: MoneyOps>(&self, weights: &mut [Money], nav: &[M], day: usize, cap: Money) {
        let scale = self.scale(nav);
        if scale != WEIGHT {
            for w in weights.iter_mut() {
                *w = w.signum() * (w.abs() * scale / WEIGHT).min(cap);
            }
        }
        let Some((codes, count)) = &self.groups else { return; };
        let first = if codes.len() == weights.len() { 0 } else { (day-1)*weights.len() };
        let ids = &codes[first..first+weights.len()];
        // Weights <= 10^13 units. Even the maximum panel fits in i128.
        let mut totals = vec![[0_i128; 2]; *count];
        for net in [false, true] {
            let Some(bound) = (if net { self.net_cap } else { self.gross_cap }) else { continue; };
            totals.fill([0,0]);
            for (&w, &g) in weights.iter().zip(ids) {
                totals[g as usize][usize::from(w<0)] += w.abs();
            }
            for (w, &g) in weights.iter_mut().zip(ids) {
                if *w == 0 { continue; }
                let group = totals[g as usize];
                let side = usize::from(*w<0);
                let allowed = if net { group[1-side] + bound } else { bound };
                if group[side] > allowed {
                    *w = w.signum() * (w.abs() * allowed / group[side]);
                }
            }
        }
    }
}

impl<M: MoneyOps> Flow<M> {
    // Passive crossings spend only the budget left at the open.
    pub(super) fn windows(&mut self, bps: Option<i64>, equity: &M,
        out: &mut Outcome<M>) -> Result<Option<Vec<Request<M>>>> {
        out.estimated_volume |= matches!(self.pricing.volume, Volume::Previous);
        out.missing_volume |= std::mem::take(&mut self.missing_volume);
        let mut later = None;
        if self.ready.first().is_some_and(|q| q.limit.is_some()) {
            self.ready.sort_by_key(|q| q.base!=q.reference);
            let split = self.ready.partition_point(|q| q.base==q.reference);
            if split>0 && split<self.ready.len() { later = Some(self.ready.split_off(split)); }
        }
        if let Some(bps) = bps {
            let mut budget = div(&mul(equity, &M::from(bps.into()))?, &M::from(BASIS))?;
            for orders in std::iter::once(&mut self.ready).chain(later.iter_mut()) {
                let mut gross = M::default();
                for q in orders.iter() {
                    gross = add(&gross, &mul(&margin::abs(&q.delta)?, &q.reference)?)?;
                }
                if gross > budget {
                    for q in orders {
                        let scaled = div(&mul(&margin::abs(&q.delta)?, &budget)?, &gross)?;
                        q.delta = margin::signed(scaled, q.delta.is_negative())?;
                    }
                }
                budget = sub(&budget,&gross)?.max(M::default());
            }
        }
        Ok(later)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wide_int::WideInt;

    #[test]
    fn infinite_annual_volatility_means_zero_not_one() {
        let p = Portfolio { risk: Some((5,1000,10000)), ..Portfolio::default() };
        let a = WideInt::from(1);
        let mut huge = a.clone();
        for _ in 0..1030 { huge = huge.checked_mul(&WideInt::from(2)).unwrap(); }
        let history = [a.clone(),a.clone(),a.clone(),a.clone(),a,huge];
        assert_eq!(p.scale(&history),0);
        assert_eq!(p.scale(&history[..5]),WEIGHT);
        println!("nonfinite annual volatility scaled to zero: 1");
    }
}
