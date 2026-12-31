//! Build signed orders at the execution reference before allocating funds.
//! Only the loss of size to participation survives the current session.
use super::*;
use margin::{abs, signed};

/// An uncapped open is tradable on price alone. Capacity without an
/// auction feed uses only the last completed session, never today's bar.
#[derive(Clone, Default)]
pub enum Volume {
    #[default]
    Uncapped,
    Previous,
    Session,
    Window { sizes: Arc<[i64]>, at_open: bool },
}

#[derive(Clone, Default)]
pub struct Pricing {
    pub order_keys: Option<Arc<[AtomicU32]>>,
    pub spread: Option<Arc<[i32]>>,
    pub volume: Volume,
    pub impact_vol: Option<Arc<Vec<f64>>>,
    pub fallback_bps: Option<i64>,
}

// Orders for one extra session refer to the known close and volume. No market
// column is extended and no value after the as-of date is available.
impl MarketBuffer {
    #[inline]
    pub(super) fn order_cell(&self, k: usize) -> usize {
        if k >= self.volume.len() { k - self.n } else { k }
    }
}

impl Pricing {
    #[inline]
    pub(super) fn exec_volume(&self, m: &MarketBuffer, k: usize) -> i64 {
        match &self.volume {
            Volume::Window { sizes, at_open } => {
                let i = m.order_cell(k);
                let size = sizes[if sizes.len()==m.n { i%m.n } else { i }];
                if size < 0 && !at_open { m.volume[i] } else { size }
            }
            Volume::Session => m.volume[m.order_cell(k)],
            Volume::Previous | Volume::Uncapped => m.volume[k-m.n],
        }
    }

    #[inline]
    pub(super) fn slip_half_bps(&self, m: &MarketBuffer, c: &Config, k: usize) -> i64 {
        if let Some(s) = &self.spread {
            let x = s[if s.len() == m.n { k % m.n } else { k - m.n }];
            if x >= 0 { return i64::from(x) * c.spread_scale; }
        }
        c.slippage_bps * 2
    }

    #[inline]
    pub(super) fn sigma_ppm(&self, m: &MarketBuffer, k: usize) -> Option<i64> {
        let sigma = self.impact_vol.as_ref()?[k - m.n];
        Some(if sigma.is_finite() && sigma > 0.0 {
            (sigma.min(100.0) * 1_000_000.0).round() as i64
        } else {
            self.fallback_bps.unwrap_or(200) * 100
        })
    }
}

impl Config {
    #[inline]
    pub(super) fn reference(&self, m: &MarketBuffer, k: usize) -> i64 {
        if k >= m.volume.len() { return m.close_atoms[k-m.n]; }
        match self.execution_price {
            ExecutionPrice::Open => m.open_atoms[k],
            ExecutionPrice::Close => m.close_atoms[k],
            ExecutionPrice::Vwap => m.vwap_atoms[k],
        }
    }
}

#[inline]
pub(super) fn bounded<M: MoneyOps>(price: M, limit: &Option<M>, sell: bool) -> M {
    match limit {
        Some(bound) if sell && &price < bound || !sell && &price > bound => bound.clone(),
        _ => price,
    }
}

pub(super) struct Request<M> {
    pub j: usize,
    pub delta: M,
    pub reference: M,
    pub base: M,
    pub limit: Option<M>,
    ttl: u8,
}

#[derive(Default)]
pub(super) struct Flow<M> {
    pub ready: Vec<Request<M>>,
    pub delist: Delistings,
    pub pricing: Pricing,
    pub(super) missing_volume: bool,
    // No heap allocation before the first carry. Every blocked order ages
    // on the same trading calendar, irrespective of its stock's quote.
    pending: BTreeMap<usize, (M, u8)>,
}

impl<M: MoneyOps> Flow<M> {
    pub fn queued(&self) -> bool { !self.pending.is_empty() }

    pub fn clear(&mut self) {
        self.ready.clear();
        self.pending.clear();
    }

    pub fn stage(&mut self, m: &MarketBuffer, c: &Config, k: usize, last_close: &[M],
                 delta: M, offset: Option<i64>, ttl: u8) -> Result<()> {
        let j = k % m.n;
        if self.delist.blocked(j) { return Ok(()); }
        let raw = c.reference(m, k);
        if raw==0 || delta.is_zero() { return Ok(()); }
        if k<m.volume.len() && !matches!(self.pricing.volume, Volume::Uncapped) {
            let volume = self.pricing.exec_volume(m,k);
            self.missing_volume |= volume<0;
            if volume<=0 { return Ok(()); }
        }
        let reference = M::from(raw.into());
        let mut base = reference.clone();
        let mut limit = None;
        let sell = delta.is_negative();
        if let Some(previous) = last_close.get(j) {
            let paper = k >= m.volume.len();
            let prev = if paper { previous.clone() } else { ex_price(m, k, previous)? };
            if let Some(bps) = offset {
                if prev.is_zero() { return Ok(()); }
                let shift = if sell { bps } else { -bps };
                let l = portion(&prev, &M::from(BASIS + Money::from(shift)), Rounding::HalfEven)?.max(M::from(1));
                if (sell && reference < l) || (!sell && reference > l) {
                    // Size a passive limit conditional on a fill, without inventing a high or low.
                    if !paper && ((sell && M::from(m.high_atoms[k].into()) <= l) ||
                       (!sell && M::from(m.low_atoms[k].into()) >= l)) { return Ok(()); }
                    base = l.clone();
                }
                limit = Some(l);
            }
            if c.at_limit(&base, &prev, sell)? { return Ok(()); }
        }
        self.ready.push(Request { j, delta, reference, base, limit, ttl });
        Ok(())
    }

    pub fn resume(&mut self, m: &MarketBuffer, c: &Config, day: usize, last_close: &[M], shares: &[M]) -> Result<()> {
        self.ready.clear();
        for (j, (old, ttl)) in std::mem::take(&mut self.pending) {
            if self.delist.blocked(j) { continue; }
            let k = day*m.n+j;
            let sell = old.is_negative();
            let mut amount = abs(&old)?;
            if day < m.t && m.split_num[k] != m.split_den[k] {
                amount = div(&mul(&amount, &M::from(m.split_num[k].into()))?, &M::from(m.split_den[k].into()))?;
            }
            if m.in_universe[m.order_cell(k)] == 0 || !c.eligible(m, k-m.n) {
                if shares[j].is_zero() || sell == shares[j].is_negative() { continue; }
                amount = amount.min(abs(&shares[j])?);
            }
            if amount.is_zero() { continue; }
            let qty = signed(amount, sell)?;
            let before = self.ready.len();
            self.stage(m, c, k, last_close, qty.clone(), None, ttl-1)?;
            if ttl > 1 && self.ready.len() == before {
                self.pending.insert(j, (qty, ttl-1));
            }
        }
        Ok(())
    }

    pub fn participate(&mut self, m: &MarketBuffer, day: usize, participation: Option<i64>) -> Result<()> {
        let Some(bps) = participation else { return Ok(()); };
        for order in &mut self.ready {
            let cap = Money::from(self.pricing.exec_volume(m, day*m.n+order.j)) * Money::from(bps) / BASIS;
            let sell = order.delta.is_negative();
            let allowed = if sell { order.delta.clone().max(M::from(-cap)) } else { order.delta.clone().min(M::from(cap)) };
            if order.ttl > 0 && allowed != order.delta {
                self.pending.insert(order.j, (sub(&order.delta, &allowed)?, order.ttl));
            }
            order.delta = allowed;
        }
        Ok(())
    }

    pub fn finish(&mut self, c: &Config, shares: &[M]) {
        let lot = M::from(c.buy_lot_size.into());
        self.pending.retain(|&j, (rem, _)| {
            if rem.is_zero() { return false; }
            let hold = &shares[j];
            let reducing = !hold.is_zero() && rem.is_negative() != hold.is_negative();
            // Compare magnitudes without negating the minimum signed integer.
            let enough = |x: &M| if rem.is_negative() { rem.checked_abs().is_none_or(|a| &a >= x) }
                else { &*rem >= x };
            enough(&lot) || reducing && (!c.odd_lot_exit_only || hold.checked_abs().is_some_and(|q| enough(&q)))
        });
        self.ready.clear();
    }
}
