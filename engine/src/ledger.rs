mod margin;
pub(crate) mod options;
#[cfg(test)]
mod option_tests;
mod execution;
mod delist;
use delist::Delistings;
mod portfolio;
pub use portfolio::Portfolio;
pub use execution::{Pricing, Volume};
use execution::{bounded, Flow};
use crate::config::{ExecutionPrice, Weighting, seats};

use crate::{factor::salt, money_ops::MoneyOps, Config, EngineError, MarketBuffer};
use std::sync::atomic::{AtomicU32, Ordering};
use std::{cmp::max, collections::BTreeMap, iter::Enumerate, ops::Range, slice::Iter, sync::Arc};

pub(crate) type Money = i128;
pub(crate) type Result<T> = std::result::Result<T, EngineError>;
pub(crate) const BASIS: Money = 10_000;
const WEIGHT: Money = 1_000_000_000_000;
const IMPACT_SCALE: Money = 1_000_000;
const IMPACT_SCALE_SQ: Money = IMPACT_SCALE * IMPACT_SCALE;

impl Config {
    pub fn validate(&self) -> Result<()> {
        let c = self;
        if c.rebalance_every == 0 { return Err("invalid rebalance_every".into()); }
        if c.buffer_k == Some(0) { return Err("invalid buffer_k".into()); }
        if !(0..=50_000).contains(&c.cash_rate_bps) { return Err("invalid cash_rate_bps".into()); }
        if c.initial_cash_atoms < 0 || c.min_commission_atoms < 0
            || c.commission_per_share_atoms < 0 || c.min_price_atoms < 0 || c.min_dollar_volume_usd < 0
            || c.dividend_delay_days < 0 || !(0..10_000).contains(&c.slippage_bps)
            || [c.both_side_fee_bps, c.sell_tax_bps, c.dividend_tax_bps].iter().any(|x| !(0..=10_000).contains(x))
            || c.buy_lot_size <= 0 || c.price_limit_bps.is_some_and(|x| !(1..=10_000).contains(&x))
        {
            return Err("invalid market configuration".into());
        }
        if c.limit_offset_bps.is_some_and(|v| !(-5000..=5000).contains(&v) ||
                c.execution_price != ExecutionPrice::Open || c.carry_unfilled_days != 0) {
            return Err("limit_offset_bps requires open pricing, no carry, and -5000..5000".into());
        }
        if c.carry_unfilled_days > 20 || c.carry_unfilled_days > 0 && c.max_participation_bps.is_none() {
            return Err("carry_unfilled_days requires participation and 0..20".into());
        }
        c.validate_margin()
    }

    #[inline]
    pub fn eligible(&self, m: &MarketBuffer, cell: usize) -> bool {
        (self.min_price_atoms == 0 || m.close_atoms[cell] >= self.min_price_atoms)
            && (self.min_dollar_volume_usd == 0
                || (m.close_atoms[cell] as Money) * (m.volume[cell] as Money)
                    >= (self.min_dollar_volume_usd as Money) * BASIS)
    }

    fn sell_qty<M: MoneyOps>(&self, qty: M, owned: &M) -> Result<M> {
        if self.odd_lot_exit_only && &qty != owned {
            whole_lots(&qty, &M::from(self.buy_lot_size.into()))
        } else {
            Ok(qty)
        }
    }

    fn at_limit<M: MoneyOps>(&self, opening: &M, reference: &M, sell: bool) -> Result<bool> {
        let Some(limit) = self.price_limit_bps else { return Ok(false); };
        if reference.is_zero() { return Ok(false); }
        let limit = M::from(limit.into());
        let basis = M::from(BASIS);
        let movement = if sell { sub(reference, opening)? } else { sub(opening, reference)? };
        // Split-adjusted references may exceed i64. Divide before multiplying.
        let (whole, remainder) = div_rem(reference, &basis)?;
        let threshold = add(&mul(&whole, &limit)?,
            &rounded(&mul(&remainder, &limit)?, &basis, Rounding::Ceiling)?)?;
        Ok(movement >= threshold)
    }
}

/// A paper projection only retains requests from the virtual session.
#[derive(Clone)]
pub(crate) struct Plan<M> {
    pub status: &'static str,
    pub equity: M,
    pub cash: M,
    pub unquoted: Vec<usize>,
    pub requests: Vec<(usize, M, M, Option<M>, i64)>,
}

impl<M: MoneyOps> Plan<M> {
    fn capture(&mut self, flow: &mut Flow<M>, m: &MarketBuffer, day: usize, shares: &[M], force: bool, replay: bool) {
        self.status = if force { "margin_call" } else if replay { "carry" } else { "rebalance" };
        flow.ready.retain(|q| {
            let volume = flow.pricing.exec_volume(m, day*m.n+q.j);
            flow.missing_volume |= volume < 0;
            self.requests.push((q.j, shares[q.j].clone(), q.delta.clone(), q.limit.clone(), volume.max(0)));
            volume > 0 || matches!(flow.pricing.volume, Volume::Uncapped)
        });
    }
}

#[inline]
fn execution_salt(m: &MarketBuffer, c: &Config, day: usize, j: usize) -> blake3::Hash {
    if day == m.t { crate::factor::salt_key(c.paper_date.unwrap(), &m.symbols[j]) }
    else { salt(m, day, j) }
}

#[derive(Clone)]
pub(crate) struct Outcome<M = Money> {
    pub plan: Option<Box<Plan<M>>>,
    pub options: Option<Box<options::Journal>>,
    pub nav: Vec<M>,
    pub cash: Vec<M>,
    pub cash_interest: M,
    pub daily_cash_interest: Vec<M>,
    pub margin_interest: M,
    pub short_rebate: M,
    pub borrow_fee: M,
    pub daily_margin_interest: Vec<M>,
    pub daily_short_rebate: Vec<M>,
    pub daily_borrow_fee: Vec<M>,
    pub n_margin_calls: usize,
    pub writeoff: M,
    pub avg_gross_exposure: f64,
    pub avg_net_exposure: f64,
    pub receivable: Vec<M>,
    pub unsettled: Vec<M>,
    pub trades: Vec<(usize, usize, M, M, M)>,
    pub fees: M,
    pub traded: M,
    pub first_trade_day: Option<usize>,
    pub n_signal_days: usize,
    pub estimated_volume: bool,
    pub missing_volume: bool,
    pub n_delistings: usize,
    pub delist_cash_atoms: M,
    pub bankruptcy_day: Option<usize>,
}

#[inline]
fn overflow(context: &'static str) -> EngineError {
    EngineError::WideOverflow { day: 0, context }
}

#[inline]
pub(crate) fn add<M: MoneyOps>(a: &M, b: &M) -> Result<M> {
    a.checked_add(b).ok_or_else(|| overflow("add"))
}

#[inline]
pub(crate) fn sub<M: MoneyOps>(a: &M, b: &M) -> Result<M> {
    a.checked_sub(b).ok_or_else(|| overflow("sub"))
}

#[inline]
pub(crate) fn mul<M: MoneyOps>(a: &M, b: &M) -> Result<M> {
    a.checked_mul(b).ok_or_else(|| overflow("mul"))
}

#[inline]
fn div<M: MoneyOps>(a: &M, b: &M) -> Result<M> {
    a.checked_div(b).ok_or_else(|| overflow("div"))
}

#[inline]
fn div_rem<M: MoneyOps>(a: &M, b: &M) -> Result<(M, M)> {
    a.checked_div_rem(b).ok_or_else(|| overflow("div"))
}

#[inline]
fn whole_lots<M: MoneyOps>(qty: &M, lot: &M) -> Result<M> {
    mul(&div(qty, lot)?, lot)
}

pub(crate) enum Rounding { HalfEven, HalfUp, Ceiling }

fn rounded<M: MoneyOps>(a: &M, b: &M, mode: Rounding) -> Result<M> {
    debug_assert!(!a.is_negative() && b > &M::default());
    let (whole, rem) = div_rem(a, b)?;
    if rem.is_zero() { return Ok(whole); }
    let up = match mode {
        Rounding::HalfEven => {
            let complement = sub(b, &rem)?;
            rem > complement || (rem == complement && whole.is_odd())
        }
        Rounding::HalfUp => rem >= sub(b, &rem)?,
        Rounding::Ceiling => true,
    };
    if up { add(&whole, &M::from(1)) } else { Ok(whole) }
}

fn portion<M: MoneyOps>(a: &M, b: &M, mode: Rounding) -> Result<M> {
    rounded(&mul(a, b)?, &M::from(BASIS), mode)
}

#[derive(Clone, Copy, Default)]
pub(crate) struct Action<M = Money> {
    pub pre: M,
    pub was_short: bool,
    pub post_split: M,
    pub cash_in_lieu: M,
    pub div_tax: M,
    pub net_div: M,
}

#[derive(Clone, Copy, Default)]
pub(crate) struct Fill<M = Money> {
    pub qty: M,
    pub px: M,
    pub commission: M,
    pub sell_tax: M,
    pub slippage: M,
}

pub(crate) trait LedgerSink<M: MoneyOps = Money> {
    const ENABLED: bool;
    fn history(&mut self) -> Option<&mut Option<History<M>>> { None }
    fn action(&mut self, _j: usize, _event: Action<M>) {}
    fn option(&mut self, _j: usize, _amounts: options::OptionAmounts) {}
    fn short_position(&mut self) {}
    fn borrow(&mut self, _j: usize, _amount: &M) {}
    fn fill(&mut self, _j: usize, _event: Fill<M>) {}
    fn close(&mut self, _day: usize, _prev: &M, _nav: &M, _writeoff: &M,
             _shares: &[M], _marks: &[M], _interest: &M) -> Result<()> { Ok(()) }
}

pub(crate) struct NoopSink;
impl<M: MoneyOps> LedgerSink<M> for NoopSink { const ENABLED: bool = false; }

pub(crate) type History<M> = (Box<Outcome<M>>, crate::summary::Statistics);
pub(crate) struct Paper<'a, M>(pub Option<&'a mut Option<History<M>>>);

impl<M: MoneyOps> LedgerSink<M> for Paper<'_, M> {
    const ENABLED: bool = false;
    fn history(&mut self) -> Option<&mut Option<History<M>>> { self.0.take() }
}

fn fee<M: MoneyOps>(notional: &M, qty: &M, sell: bool, r: &Config) -> Result<(M, M)> {
    let minimum = M::from(r.min_commission_atoms.into());
    if r.both_side_fee_bps == 0 && r.commission_per_share_atoms == 0 && (!sell || r.sell_tax_bps == 0) {
        return Ok((minimum, M::default()));
    }
    let commission = add(&portion(notional, &M::from(r.both_side_fee_bps.into()), Rounding::HalfUp)?,
        &mul(qty, &M::from(r.commission_per_share_atoms.into()))?)?.max(minimum);
    let tax = if sell { portion(notional, &M::from(r.sell_tax_bps.into()), Rounding::Ceiling)? }
        else { M::default() };
    Ok((commission, tax))
}

impl<M: MoneyOps> Outcome<M> {
    fn post_fill<S: LedgerSink<M>>(&mut self, c: &Config, sink: &mut S, day: usize, j: usize,
        qty: &M, px: &M, opening: &M, detail: bool) -> Result<(M, M)>
    {
        let absolute_qty = qty.checked_abs().ok_or_else(|| overflow("quantity"))?;
        let value = mul(&absolute_qty, px)?;
        let (commission, sell_tax) = fee(&value, &absolute_qty, qty.is_negative(), c)?;
        let cost = add(&commission, &sell_tax)?;
        if S::ENABLED {
            let difference = sub(px, opening)?.checked_abs().ok_or_else(|| overflow("slippage"))?;
            sink.fill(j, Fill { qty: qty.clone(), px: px.clone(), commission, sell_tax,
                slippage: mul(&absolute_qty, &difference)? });
        }
        self.fees = add(&self.fees, &cost)?;
        self.traded = add(&self.traded, &value)?;
        self.first_trade_day.get_or_insert(day);
        if detail { self.trades.push((day, j, qty.clone(), px.clone(), cost.clone())); }
        Ok((value, cost))
    }
}

fn enqueue<M: MoneyOps>(map: &mut BTreeMap<i128, M>, day: i128, amount: &M) -> Result<()> {
    let current = map.entry(day).or_default();
    *current = add(current, amount)?;
    Ok(())
}

struct Buy<M> {
    symbol: usize,
    // The reference for timing and slippage must survive rationing.
    base_px: M,
    limit: Option<M>,
    price: M,
    requested: M,
    qty: M,
}

#[cfg(test)]
fn impact_price<M: MoneyOps>(opening: &M, qty: &M, volume: i64, slip: i64, impact: i64, sell: bool) -> Result<M> {
    execution_price(opening, qty, volume, slip * 2, impact, None, sell)
}

// Spread and impact share a denominator so odd quoted spreads never
// introduce an intermediate tick. Only quantity varies during allocation.
fn execution_price<M: MoneyOps>(base: &M, qty: &M, volume: i64, slip_half_bps: i64,
                                impact: i64, sigma_ppm: Option<i64>, sell: bool) -> Result<M> {
    let (total, denom) = if impact == 0 {
        if slip_half_bps == 0 { return Ok(base.clone()); }
        (M::from(slip_half_bps.into()), M::from(20_000))
    } else {
        let scaled = div(&mul(qty, &M::from(IMPACT_SCALE_SQ))?, &M::from(volume.into()))?;
        let root = scaled.checked_isqrt().ok_or_else(|| overflow("isqrt"))?;
        let (denom, coefficient) = match sigma_ppm {
            None => (BASIS * IMPACT_SCALE, M::from(impact.into())),
            Some(ppm) => (BASIS * IMPACT_SCALE_SQ, mul(&M::from(impact.into()), &M::from(ppm.into()))?),
        };
        let spread = mul(&M::from(slip_half_bps.into()), &M::from(denom / 20_000))?;
        (add(&spread, &mul(&coefficient, &root)?)?, M::from(denom))
    };
    if sell && total >= denom { return Ok(M::from(1)); }
    let factor = if sell { sub(&denom, &total)? } else { add(&denom, &total)? };
    Ok(rounded(&mul(base, &factor)?, &denom, Rounding::HalfEven)?.max(M::from(1)))
}

fn delivery_cash<M: MoneyOps>(c: &Config, qty: &M, px: &M, sell: bool) -> Result<M> {
    let value = mul(qty,px)?;
    let (commission,tax) = fee(&value,qty,sell,c)?;
    sub(&margin::signed(value,!sell)?,&add(&commission,&tax)?)
}

// Maximize proceeds when the gap cannot be filled or a full exit costs cash.
// The initial candidate includes an odd full exit when one is available.
#[cold]
fn best_delivery_sale<M: MoneyOps>(c: &Config, day: usize, step: &M, limit: &M, mut best: (M,M),
    price: impl Fn(&M) -> Result<M>) -> Result<(M,M)> {
    let lots = div(limit,step)?;
    let rate = 10000-c.both_side_fee_bps-c.sell_tax_bps;
    if lots.is_zero() || rate <= 0 { return Ok(best); }
    let one = M::from(1);
    let mut ranges = vec![(one.clone(),lots)];
    let mut remaining = margin::MAX_FORCE_SEARCH_NODES;
    while let Some((lo,hi)) = ranges.pop() {
        if remaining == 0 {
            return Err(EngineError::Runtime(format!("delivery funding search exceeded budget on day {day}")));
        }
        remaining -= 1;
        let first = mul(&lo,step)?;
        let px = price(&first)?;
        // The first lot has the best price on the interval. Bound net proceeds
        // at the last quantity under both the variable and minimum commissions.
        // HalfUp can save at most 4999/10000 atom. Ceiling tax cannot save any.
        let unit = sub(&mul(&px,&M::from(rate.into()))?,&M::from(c.commission_per_share_atoms as Money*BASIS))?;
        if unit <= M::default() { continue; }
        let last = mul(&hi,step)?;
        let variable = div(&add(&mul(&unit,&last)?,&M::from(BASIS/2-1))?,&M::from(BASIS))?;
        let gross = mul(&last,&px)?;
        let after_tax = div(&mul(&gross,&M::from((10000-c.sell_tax_bps).into()))?,&M::from(BASIS))?;
        let upper = variable.min(sub(&after_tax,&M::from(c.min_commission_atoms.into()))?);
        if upper < best.1 || upper == best.1 && first >= best.0 { continue; }
        let mid = add(&lo,&div(&sub(&hi,&lo)?,&M::from(2))?)?;
        let qty = mul(&mid,step)?;
        let px = if mid==lo { px } else { price(&qty)? };
        let net = delivery_cash(c,&qty,&px,true)?;
        if net > best.1 || net == best.1 && qty < best.0 { best = (qty,net); }
        if lo < mid { ranges.push((lo,sub(&mid,&one)?)); }
        if mid < hi { ranges.push((add(&mid,&one)?,hi)); }
    }
    Ok(best)
}

// Cover involuntary shorts first, then raise just the residual amount. For a
// sale, each iteration raises a lower bound on the required lots using its
// executable price, commissions and tax. Never spend a pending credit here.
fn fund_delivery<M: MoneyOps>(m: &MarketBuffer, c: &Config, day: usize, segment: &TargetSegment<'_>,
    flow: &mut Flow<M>, shares: &[M], mut gap: M, flatten: bool, plan: Option<&mut Plan<M>>) -> Result<()> {
    let mut plan = plan.map(|p| { p.status = "margin_call"; (p,gap.clone()) });
    let mut uncut = None;
    flow.ready.sort_by_key(|q| q.delta.is_negative());
    let step = M::from(if c.odd_lot_exit_only { c.buy_lot_size.into() } else { 1 });
    let p = &flow.pricing;
    for q in &mut flow.ready {
        let k = day*m.n+q.j;
        let sell = q.delta.is_negative();
        let funding = sell && !flatten;
        if q.delta.is_zero() || funding && gap <= M::default() && plan.as_ref().is_none_or(|(_,t)| *t <= M::default()) {
            q.delta = M::default();
            continue;
        }
        let owned = margin::abs(&shares[q.j])?;
        let requested = margin::abs(&q.delta)?;
        let volume = p.exec_volume(m,k);
        flow.missing_volume |= volume < 0;
        let allowed = if volume<=0 && !matches!(p.volume,Volume::Uncapped) { M::default() }
            else if let Some(bps) = segment.max_participation_bps {
                requested.clone().min(M::from(Money::from(volume)*Money::from(bps)/BASIS))
            } else { requested.clone() };
        let cap = c.sell_qty(allowed,&owned)?;
        let impact = if volume>0 { segment.impact_bps } else { 0 };
        let slip = p.slip_half_bps(m,c,k);
        let sigma = p.sigma_ppm(m,k);
        let price = |n: &M| execution_price(&q.base,n,volume,slip,impact,sigma,sell);
        let size = |limit: &M, needed: &M| -> Result<(M,M)> {
            if limit.is_zero() || funding && needed <= &M::default() { return Ok((M::default(),M::default())); }
            let mut qty = if funding { M::default() } else { limit.clone() };
            let mut net;
            let mut search = impact > 0;
            let mut remaining = margin::MAX_FORCE_SEARCH_NODES;
            loop {
                if remaining==0 { return Err(EngineError::Runtime(format!("cash force search exceeded budget on day {day}"))); }
                remaining -= 1;
                let px = price(&qty)?;
                net = delivery_cash(c,&qty,&px,sell)?;
                if !sell || &qty==limit || &net>=needed { break; }
                // Price cannot rise with quantity. HalfUp commission can save
                // less than half an atom and Ceiling tax can never save any.
                let rate = 10000-c.both_side_fee_bps-c.sell_tax_bps;
                let unit = sub(&mul(&px,&M::from(rate.into()))?,&M::from(c.commission_per_share_atoms as Money*BASIS))?;
                if unit<=M::default() { break; }
                // At a fixed price, rounding commission and tax can erase
                // strictly less than two atoms of incremental proceeds.
                search |= (c.both_side_fee_bps>0 || c.sell_tax_bps>0) && unit < M::from(2*BASIS);
                let target = sub(&mul(needed,&M::from(BASIS))?,&M::from(BASIS/2-1))?;
                let lots = rounded(&target,&mul(&unit,&step)?,Rounding::Ceiling)?;
                let more = rounded(&sub(needed,&net)?,&mul(&px,&step)?,Rounding::Ceiling)?;
                qty = mul(&lots,&step)?.max(add(&qty,&mul(&more,&step)?)?).min(limit.clone());
            }
            let order = if sell && net<=M::default() { (M::default(),M::default()) } else { (qty,net) };
            // A pure option strategy still requests a full exit. If that
            // would raise no cash, try smaller legal lots before giving up.
            let retry = if flatten { order.0.is_zero() } else { search && &order.1 < needed };
            if sell && retry {
                best_delivery_sale(c,day,&step,limit,order,price)
            } else { Ok(order) }
        };
        let (qty,net) = size(&cap,&gap)?;
        if let Some((plan,target_gap)) = &mut plan {
            // Reducing every unlocked share still leaves a partial position
            // when collateral remains. Only a true exit may include an odd tail.
            let requested = c.sell_qty(requested,&owned)?;
            // Only projected fills move gap. Credit each planned sale once, even
            // when capacity forces the estimate to sell a different holding.
            let request = |target: M| -> Result<_> {
                Ok((q.j,shares[q.j].clone(),margin::signed(target,sell)?,q.limit.clone(),volume.max(0)))
            };
            let desired = if funding {
                let target = |limit: &M, need: &M| {
                    if limit==&cap && need==&gap { Ok((qty.clone(),net.clone())) } else { size(limit,need) }
                };
                let order = target(&requested,target_gap)?;
                let mut preferred = None;
                if !cap.is_zero() && cap < order.0 && order.0 < requested && order.1 < *target_gap {
                    let limited = target(&cap,target_gap)?;
                    if !limited.0.is_zero() && limited.1 >= delivery_cash(c,&requested,&price(&requested)?,true)? {
                        // Prefer a smaller executable improvement if it still
                        // lets the remaining holdings cover the obligation.
                        uncut.get_or_insert_with(|| (target_gap.clone(),plan.requests.clone()));
                        preferred = Some(limited);
                    }
                }
                if let Some((need,requests)) = &mut uncut {
                    let full = if need==target_gap { order.clone() } else { target(&requested,need)? };
                    *need = sub(need,&full.1)?;
                    if !full.0.is_zero() || !qty.is_zero() { requests.push(request(full.0)?); }
                }
                let (target,proceeds) = preferred.unwrap_or(order);
                *target_gap = sub(target_gap,&proceeds)?;
                target
            } else {
                // Known volume bounds the cover. Missing volume leaves its
                // price and fees as an obligation without an estimated fill.
                if !sell {
                    *target_gap = if volume<0 { sub(target_gap,&size(&requested,target_gap)?.1)? }
                        else { sub(target_gap,&net)? };
                }
                requested
            };
            if !desired.is_zero() || !qty.is_zero() {
                plan.requests.push(request(desired)?);
            }
        }
        q.delta = margin::signed(qty,sell)?;
        gap = sub(&gap,&net)?;
    }
    if let (Some((plan,remaining)),Some((need,requests))) = (plan,uncut) {
        if remaining > M::default() && need < remaining { plan.requests = requests; }
    }
    flow.ready.retain(|q| !q.delta.is_zero());
    Ok(())
}

#[inline]
fn cash_order<M: MoneyOps, S: LedgerSink<M>, const CAPACITY: bool>(
    m: &MarketBuffer, c: &Config, day: usize, j: usize, delta: M, base_px: M, limit: Option<M>,
    impact: i64, pricing: &Pricing, lot: &M, one: &M, shares: &mut [M], cash: &mut M, unsettled: &mut M,
    settlement: &mut BTreeMap<i128, M>, buys: &mut Vec<Buy<M>>, out: &mut Outcome<M>, sink: &mut S, detail: bool,
) -> Result<()> {
    if delta.is_zero() { return Ok(()); }
    let sell = delta.is_negative();
    let k = day*m.n+j;
    let mut px = if CAPACITY {
        // Defer impact until both lot rounding and size rationing are known.
        if impact != 0 { base_px.clone() }
        else { execution_price(&base_px, &delta, 0, pricing.slip_half_bps(m, c, k), 0, None, sell)? }
    } else if c.slippage_bps == 0 { base_px.clone() } else {
        let slip = Money::from(c.slippage_bps);
        portion(&base_px, &M::from(BASIS + if sell { -slip } else { slip }), Rounding::HalfEven)?.max(one.clone())
    };
    if sell {
        let qty = c.sell_qty(delta.checked_neg().ok_or_else(|| overflow("quantity"))?, &shares[j])?;
        if qty.is_zero() { return Ok(()); }
        if CAPACITY {
            if impact != 0 {
                px = execution_price(&base_px, &qty, pricing.exec_volume(m, k),
                    pricing.slip_half_bps(m, c, k), impact, pricing.sigma_ppm(m, k), true)?;
            }
            px = bounded(px, &limit, true);
        }
        let signed_qty = qty.checked_neg().ok_or_else(|| overflow("quantity"))?;
        let (value, cost) = out.post_fill(c, sink, day, j, &signed_qty, &px, &base_px, detail)?;
        shares[j] = sub(&shares[j], &qty)?;
        let proceeds = sub(&value, &cost)?;
        if c.settlement_days == 0 || proceeds.is_negative() { *cash = add(cash, &proceeds)?; }
        else {
            enqueue(settlement, day as i128 + c.settlement_days as i128, &proceeds)?;
            *unsettled = add(unsettled, &proceeds)?;
        }
    } else {
        let qty = if lot == one { delta } else { whole_lots(&delta, lot)? };
        if !qty.is_zero() {
            if CAPACITY { px = bounded(px, &limit, false); }
            buys.push(Buy { symbol: j, base_px, limit, price: px, requested: qty.clone(), qty });
        }
    }
    Ok(())
}

fn buy_cost<M: MoneyOps>(qty: &M, price: &M, r: &Config) -> Result<M> {
    if qty.is_zero() { return Ok(M::default()); }
    let notional = mul(qty, price)?;
    add(&notional, &fee(&notional, qty, false, r)?.0)
}

fn affordable<M: MoneyOps>(mut high: M, budget: &M, mut cost: impl FnMut(&M) -> Result<M>) -> Result<M> {
    let mut low = M::default();
    let one = M::from(1);
    let two = M::from(2);
    while low < high {
        let width = sub(&high, &low)?;
        let (half, remainder) = div_rem(&width, &two)?;
        let mid = add(&add(&low, &half)?, &remainder)?;
        if &cost(&mid)? <= budget { low = mid; } else { high = sub(&mid, &one)?; }
    }
    Ok(low)
}

fn allocate<M: MoneyOps>(orders: &mut [Buy<M>], cash: &M, r: &Config, m: &MarketBuffer, day: usize,
    keys: &[AtomicU32], cost: impl Fn(&Buy<M>, &M) -> Result<M>) -> Result<()> {
    if orders.is_empty() { return Ok(()); }
    let total = orders.iter().try_fold(M::default(), |sum, o| add(&sum, &cost(o, &o.requested)?))?;
    if &total <= cash { return Ok(()); }
    let lot = M::from(r.buy_lot_size.into());
    let zero = M::default();
    let cash = max(cash, &zero);
    let mut scaled = |numerator: &M| {
        orders.iter_mut().try_fold(M::default(), |sum, o| {
            let lots = mul(&div(&o.requested, &lot)?, numerator)?;
            o.qty = mul(&div(&lots, &total)?, &lot)?;
            add(&sum, &cost(o, &o.qty)?)
        })
    };
    let mut spent = scaled(cash)?;
    if &spent > cash {
        // A commission floor can make scaled orders cost more than the proportional budget.
        let limit = affordable(cash.clone(), cash, &mut scaled)?;
        spent = scaled(&limit)?;
    }
    let mut left = sub(cash, &spent)?;
    if left.is_zero() { return Ok(()); }
    // All workers compute the same key for a given session and symbol. A zero
    // prefix is a harmless miss. Prefix ties always compare the full digest.
    let keys = keys.get(day*m.n..).unwrap_or_default();
    let full = |i: usize| (*execution_salt(m, r, day, orders[i].symbol).as_bytes(), i);
    let mut order: Vec<_> = orders.iter().enumerate().map(|(i, o)| {
        let slot = keys.get(o.symbol);
        let mut key = slot.map_or(0, |s| s.load(Ordering::Relaxed));
        if key == 0 {
            key = u32::from_be_bytes(full(i).0[..4].try_into().unwrap());
            if let Some(s) = slot { s.store(key, Ordering::Relaxed); }
        }
        (key, i)
    }).collect();
    order.sort_unstable_by(|&(a,i), &(b,j)| a.cmp(&b).then_with(|| full(i).cmp(&full(j))));
    let one = M::from(1);
    while !order.is_empty() && !left.is_zero() {
        // Spend one lot at a time before pricing any bulk rounds. A rejected lot
        // can never become affordable as the remaining cash only decreases.
        let mut cap = M::default();
        let mut keep = 0;
        for slot in 0..order.len() {
            let (_, i) = order[slot];
            let o = &mut orders[i];
            if o.qty == o.requested { continue; }
            let next = add(&o.qty, &lot)?;
            let cost = sub(&cost(o, &next)?, &cost(o, &o.qty)?)?;
            if cost <= left {
                left = sub(&left, &cost)?;
                o.qty = next;
                if o.qty < o.requested {
                    cap = cap.max(sub(&o.requested, &o.qty)?);
                    order[keep] = order[slot];
                    keep += 1;
                }
            }
        }
        order.truncate(keep);
        if cap <= lot || left.is_zero() { continue; }
        // Requested and filled quantities are whole lots. Bound the next
        // step in shares before adding it, including for wide order sizes.
        let next_qty = |o: &Buy<M>, step: &M| add(&o.qty, &sub(&o.requested, &o.qty)?.min(step.clone()));
        let round_cost = |rounds: &M| {
            let step = mul(rounds, &lot)?;
            order.iter().try_fold(M::default(), |sum, &(_, i)| {
                let o = &orders[i];
                let next = next_qty(o, &step)?;
                add(&sum, &sub(&cost(o, &next)?, &cost(o, &o.qty)?)?)
            })
        };
        if round_cost(&one)? <= left {
            let rounds = affordable(div(&cap, &lot)?, &left, &round_cost)?;
            left = sub(&left, &round_cost(&rounds)?)?;
            let step = mul(&rounds, &lot)?;
            for &(_, i) in &order {
                let o = &mut orders[i];
                o.qty = next_qty(o, &step)?;
            }
        }
    }
    Ok(())
}

fn ex_price<M: MoneyOps>(m: &MarketBuffer, k: usize, price: &M) -> Result<M> {
    let split = if m.split_num[k] == m.split_den[k] { price.clone() } else {
        rounded(&mul(price, &M::from(m.split_den[k].into()))?, &M::from(m.split_num[k].into()), Rounding::HalfEven)?
    };
    Ok(sub(&split, &M::from(m.dividend_atoms[k].into()))?.max(M::default()))
}

fn last_price<M: MoneyOps>(m: &MarketBuffer, j: usize, start: usize, end: usize) -> Result<M> {
    let Some(prev) = (start..end).rev().find(|&d| m.close_atoms[d*m.n+j]>0) else { return Ok(M::default()); };
    let mut price = M::from(m.close_atoms[prev*m.n+j].into());
    for d in prev+1..end {
        price = ex_price(m,d*m.n+j,&price).map_err(|e| e.on_day(d))?;
    }
    Ok(price)
}

pub enum Targets<'a> {
    Equal { offsets: Vec<usize>, ids: Vec<usize> },
    Ranked { offsets: Vec<usize>, ids: Vec<usize> },
    Dense(&'a [f64]),
}

pub struct TargetSegment<'a> {
    pub options: Option<&'a options::Strategy>,
    pub range: Range<usize>,
    pub rows: Targets<'a>,
    pub top_k: usize,
    pub top_pct: usize,
    pub bottom_pct: usize,
    pub bottom_k: usize,
    pub short_buffer_k: Option<usize>,
    pub long_weight_bps: i64,
    pub short_weight_bps: i64,
    pub buffer_k: Option<usize>,
    pub rebalance_every: usize,
    // Inverse volatility or unmodified factor scores and their first absolute day.
    pub sizing: Option<(Weighting, Arc<Vec<f64>>, usize)>,
    pub max_participation_bps: Option<i64>,
    pub impact_bps: i64,
    pub pricing: Pricing,
    pub limit_offset_bps: Option<i64>,
    pub carry_unfilled_days: u8,
    pub portfolio: Option<Portfolio>,
    pub max_turnover_bps: Option<i64>,
    pub borrow: Option<Arc<[i32]>>,
}

enum Orders<'a> {
    Equal { selected: &'a [usize], held: &'a [usize] },
    Dense(Enumerate<Iter<'a, f64>>),
}

impl Iterator for Orders<'_> {
    type Item = (usize, f64);

    fn next(&mut self) -> Option<Self::Item> {
        match self {
            Self::Dense(row) => row.next().map(|(j, &w)| (j, w)),
            Self::Equal { selected, held } => match (selected.first(), held.first()) {
                (Some(&s), old) if old.is_none_or(|&h| s <= h) => {
                    *selected = &selected[1..];
                    if old == Some(&s) { *held = &held[1..]; }
                    Some((s, 1.))
                }
                (_, Some(&h)) => {
                    *held = &held[1..];
                    Some((h, 0.))
                }
                _ => None,
            },
        }
    }
}

impl TargetSegment<'_> {
    fn ranked_overlay(&self) -> bool { self.options.is_some() && (self.bottom_k!=0 || self.bottom_pct!=0) }

    fn weights<'a>(&self, water: &'a mut Waterfill, m: &MarketBuffer, c: &Config,
                   day: usize, ids: &[usize], short: bool) -> Option<&'a [f64]> {
        let (mode, panel, start) = self.sizing.as_ref()?;
        let k = (day - 1 - start) * m.n;
        let bps = if short { self.short_weight_bps } else { self.long_weight_bps };
        Some(water.calculate(ids, &m.symbols, &panel[k..k+m.n], c.max_weight_bps as f64 / BASIS as f64,
                             bps as f64 / BASIS as f64, *mode, short))
    }

    fn orders<'a>(&'a self, d: usize, held: &'a [usize], n: usize, owns: impl Fn(usize) -> bool,
                  picked: &'a mut Vec<usize>) -> (Option<usize>, Orders<'a>) {
        let row = d - self.range.start;
        match &self.rows {
            Targets::Dense(weights) => (None, Orders::Dense(weights[row*n..(row+1)*n].iter().enumerate())),
            Targets::Equal { offsets, ids } => {
                let selected = &ids[offsets[row]..offsets[row + 1]];
                (Some(selected.len()), Orders::Equal { selected, held })
            }
            Targets::Ranked { offsets, ids } => {
                let candidates = &ids[offsets[row]..offsets[row + 1]];
                let k = seats(candidates.len(), self.top_k, self.top_pct);
                let limit = self.buffer_k.unwrap_or(k).max(k).min(candidates.len());
                let candidates = &candidates[..limit];
                // Splits can remove the last share before today's orders. The
                // previous close's held list still includes these names.
                picked.clear();
                picked.extend(candidates.iter().copied().filter(|&j| owns(j)).take(k));
                let free = k - picked.len();
                picked.extend(candidates.iter().copied().filter(|&j| !owns(j)).take(free));
                picked.sort_unstable();
                (Some(picked.len()), Orders::Equal { selected: picked, held })
            }
        }
    }
}

#[derive(Default)]
struct Waterfill {
    free: Vec<(usize, f64)>,
    weights: Vec<f64>,
}

impl Waterfill {
    fn calculate(&mut self, selected: &[usize], symbols: &[String], values: &[f64],
                 cap: f64, budget: f64, mode: Weighting, short: bool) -> &[f64] {
        let cap = cap.min(budget);
        self.weights.clear();
        self.weights.resize(selected.len(), cap);
        if selected.len() as f64 * cap <= budget { return &self.weights; }

        self.free.clear();
        self.free.extend((0..selected.len()).map(|i| (i, 0.)));
        if mode == Weighting::Rank {
            // Average ranks of ties, from one (weakest) through N (strongest).
            let score = |i: usize| if short { -values[selected[i]] } else { values[selected[i]] };
            self.free.sort_unstable_by(|a,b| crate::factor::score_cmp(score(a.0), score(b.0)));
            let mut start = 0;
            for group in self.free.chunk_by_mut(|a,b| crate::factor::near(values[selected[a.0]], values[selected[b.0]])) {
                let mid = start as f64 + (group.len()+1) as f64 / 2.;
                for (_, u) in group.iter_mut() { *u = mid; }
                start += group.len();
            }
        }
        // A user-supplied symbol axis need not be lexical. Sum in name order
        // while keeping the result aligned with the sparse inventory merge.
        self.free.sort_unstable_by(|&(a, _), &(b, _)| symbols[selected[a]].cmp(&symbols[selected[b]]));
        if mode == Weighting::Zscore {
            // Shift the weakest signed z-score to 1; every selected name remains eligible.
            let (_, centered) = crate::factor::centered((0..self.free.len()).map(|i| selected[self.free[i].0]), values);
            let signed = |i: usize| if short { -centered(selected[i]) } else { centered(selected[i]) };
            let min = self.free.iter().map(|&(i,_)| signed(i)).fold(f64::INFINITY, f64::min);
            let sd = (self.free.iter().map(|&(i,_)| signed(i).powi(2)).sum::<f64>() / selected.len() as f64).sqrt();
            for (i,u) in &mut self.free { *u = if sd > 0. { 1. + (signed(*i)-min)/sd } else { 1. }; }
        }
        let mut rem = budget;
        while !self.free.is_empty() {
            let count = self.free.len();
            if mode == Weighting::InvVol {
                // Preserve normal reciprocal rounding. Below this bound even the
                // sum of finite reciprocals can overflow. Recompute the scale
                // after each cap so previously negligible names regain precision.
                let min = self.free.iter().map(|&(i, _)| values[selected[i]]).fold(f64::INFINITY, f64::min);
                let scale = if min <= f64::MIN_POSITIVE * count as f64 * budget.max(1.) { min } else { 1. };
                for (i, u) in &mut self.free { *u = scale / values[selected[*i]]; }
            }
            let sum: f64 = self.free.iter().map(|&(_, u)| u).sum();
            self.free.retain(|&(_, u)| rem * u < cap * sum);
            let locked = count - self.free.len();
            if locked == 0 {
                for &(i, u) in &self.free { self.weights[i] = rem * u / sum; }
                break;
            }
            rem = (rem - locked as f64 * cap).max(0.);
        }
        &self.weights
    }
}

pub(crate) fn run_range<M: MoneyOps, S: LedgerSink<M>>(m: &MarketBuffer, segments: &[TargetSegment<'_>],
    c: &Config, detail: bool, range: Range<usize>, reset_day: usize, sink: &mut S) -> Result<Outcome<M>>
{
    // Paper orders need one close snapshot, never a separate ledger kernel.
    if S::ENABLED {
        execute(m, segments, c, detail, range, reset_day, sink)
    } else {
        execute(m, segments, c, detail, range, reset_day, &mut Paper(sink.history()))
    }
}

fn execute<M: MoneyOps, S: LedgerSink<M>>(m: &MarketBuffer, segments: &[TargetSegment<'_>],
    c: &Config, detail: bool, range: Range<usize>, reset_day: usize, sink: &mut S) -> Result<Outcome<M>>
{
    // Dispatch once per plan. The default ledger has no capacity branches
    // inside its day, order or allocation loops.
    if c.initial_margin_bps.is_some() {
        run_ledger::<M, S, true, true>(m, segments, c, detail, range, reset_day, sink)
    } else if c.paper_date.is_some() || Delistings::enabled(m, c) || c.spread_feature.is_some()
        || segments.iter().any(|s| !matches!(s.pricing.volume, Volume::Uncapped) ||
            s.options.is_some() || s.sizing.is_some() || s.pricing.impact_vol.is_some() ||
            s.limit_offset_bps.is_some() || s.carry_unfilled_days > 0 || s.portfolio.is_some() || s.max_turnover_bps.is_some()) {
        run_ledger::<M, S, true, false>(m, segments, c, detail, range, reset_day, sink)
    } else {
        run_ledger::<M, S, false, false>(m, segments, c, detail, range, reset_day, sink)
    }
}

// Wide ratios may exceed f64 even with a positive integer NAV. Keep the
// original sum for bit-identical finite books and a bounded fallback per leg.
#[derive(Default)]
struct Exposure {
    sum: f64,
    avg: f64,
    overflowed: bool,
}

impl Exposure {
    #[inline]
    fn push<M: MoneyOps>(&mut self, value: &M, nav: &M, days: usize) {
        if !M::IS_WIDE {
            self.sum += value.to_f64() / nav.to_f64();
            return;
        }
        let r = value.ratio(nav);
        self.sum += r;
        self.overflowed |= !r.is_finite() || !self.sum.is_finite();
        let bounded = if r.is_infinite() { r.signum() * f64::MAX } else { r.clamp(-f64::MAX, f64::MAX) };
        let d = days as f64;
        // Clamp again in case both summands round upwards at MAX.
        self.avg = (self.avg * ((days - 1) as f64 / d) + bounded / d).clamp(-f64::MAX, f64::MAX);
    }

    fn mean(&self, periods: f64) -> f64 {
        if self.overflowed { self.avg } else { self.sum / periods }
    }
}

fn run_ledger<M: MoneyOps, S: LedgerSink<M>, const CAPACITY: bool, const MARGIN: bool>(m: &MarketBuffer, segments: &[TargetSegment<'_>],
    c: &Config, detail: bool, range: Range<usize>, reset_day: usize, sink: &mut S) -> Result<Outcome<M>>
{
    if reset_day > range.start || range.start >= range.end || range.end > m.t {
        return Err("invalid market configuration or backtest range".into());
    }
    if let Some(date) = c.paper_date {
        if range.end != m.t || date <= m.days[m.t-1] || !CAPACITY {
            return Err("paper orders require a later session and a market ending at the signal close".into());
        }
    }
    let track_previous = c.price_limit_bps.is_some()
        || CAPACITY && segments.iter().any(|s| s.limit_offset_bps.is_some());
    let borrow = segments.first().and_then(|s| s.borrow.as_deref());
    let mut fixed_cash = margin::Picks::default();
    let mut desired = Vec::new();
    let mut options = if CAPACITY {
        segments.iter().find_map(|s| s.options).map(|s| options::Book::new(s, detail, m.days[reset_day]))
    } else { None };
    let mut controls = None;
    let mut segments = segments.iter().peekable();
    let mut cash_flow = Flow::default();
    let mut out = Outcome {
        plan: None, options: None,
        nav: Vec::with_capacity(range.len()), cash: vec![], receivable: vec![], unsettled: vec![],
        cash_interest: M::default(), daily_cash_interest: if detail { Vec::with_capacity(range.len()) } else { vec![] },
        margin_interest: M::default(), short_rebate: M::default(), borrow_fee: M::default(),
        daily_margin_interest: vec![], daily_short_rebate: vec![], daily_borrow_fee: vec![],
        n_margin_calls: 0, writeoff: M::default(), avg_gross_exposure: 0., avg_net_exposure: 0.,
        trades: vec![], fees: M::default(), traded: M::default(),
        first_trade_day: None, n_signal_days: 0, estimated_volume: false, missing_volume: false, bankruptcy_day: None,
        n_delistings: 0, delist_cash_atoms: M::default(),
    };
    let (mut cash, mut receivable, mut unsettled) = (M::from(c.initial_cash_atoms), M::default(), M::default());
    let zero = M::default();
    let one = M::from(1);
    let weight_scale = M::from(WEIGHT);
    let weight_cap = Money::from(c.max_weight_bps) * (WEIGHT / BASIS);
    let mut picked = Vec::new();
    let mut waterfill = Waterfill::default();
    let mut shares = vec![zero.clone(); m.n];
    let mut marks = vec![zero.clone(); m.n];
    let mut last_close = if track_previous { vec![zero.clone(); m.n] } else { vec![] };
    for (j, reference) in last_close.iter_mut().enumerate() {
        *reference = last_price(m,j,reset_day,range.start)?;
    }
    let mut held_indices: Vec<usize> = Vec::new();
    let mut held_flag = vec![false; m.n];
    let lot = M::from(c.buy_lot_size.into());
    let mut buys = Vec::new();
    let mut exposure_days = 0_usize;
    let mut net_exposure = Exposure::default();
    let mut gross_exposure = Exposure::default();
    let mut margin_book = margin::Book::new(if MARGIN { m.n } else { 0 }, c);
    let track_delist = CAPACITY && Delistings::enabled(m, c);
    if track_delist {
        let flow = if MARGIN { &mut margin_book.flow } else { &mut cash_flow };
        flow.delist = Delistings::start(m, c, reset_day..range.start);
    }
    let mut payouts: BTreeMap<i128, M> = BTreeMap::new();
    let mut settlement: BTreeMap<i128, M> = BTreeMap::new();
    for (local, day) in (range.start..range.end + usize::from(c.paper_date.is_some())).enumerate() {
        (|| -> Result<()> {
            let paper = CAPACITY && day == m.t;
            if paper {
                if let Some(slot) = sink.history() {
                    // Snapshot before next-session accrual, requests or fills.
                    // Sizing still needs the observed NAV. Don't duplicate it.
                    let stats = crate::summary::statistics(&out, c, range.start)?;
                    let nav = std::mem::take(&mut out.nav);
                    let mut closed = Box::new(out.clone());
                    out.nav = nav;
                    closed.options = options.as_ref().map(|b| b.at_close());
                    let periods = exposure_days.max(1) as f64;
                    closed.avg_net_exposure = net_exposure.mean(periods);
                    closed.avg_gross_exposure = if MARGIN || options.is_some() { gross_exposure.mean(periods) } else { closed.avg_net_exposure };
                    *slot = Some((closed, stats));
                }
            }
            let detail = detail || paper;
            let date = i128::from(if paper { c.paper_date.unwrap() } else { m.days[day] });
            let offset = day * m.n;
            // Financing uses the previous close. A cash account earns only
            // on settled cash, a margin account nets unsettled sale proceeds.
            let mut funding = margin::Funding::default();
            let interest = if MARGIN {
                if local > 0 && out.bankruptcy_day.is_none() {
                    funding = margin::accrue(c, &cash, &unsettled, &shares, &marks, &held_indices,
                                             date - i128::from(m.days[day - 1]), sink,
                                             borrow.map(|a| if a.len() == m.n { a } else { &a[offset-m.n..offset] }))?;
                    cash = add(&cash, &sub(&funding.net, &funding.loan)?)?;
                    out.cash_interest = add(&out.cash_interest, &funding.deposit)?;
                    out.margin_interest = add(&out.margin_interest, &funding.debit)?;
                    out.short_rebate = add(&out.short_rebate, &funding.rebate)?;
                    out.borrow_fee = add(&out.borrow_fee, &funding.loan)?;
                }
                funding.net.clone()
            } else if c.cash_rate_bps > 0 && local > 0 && cash > zero && out.bankruptcy_day.is_none() {
                let elapsed = date - i128::from(m.days[day - 1]);
                let annual = mul(&cash, &M::from(c.cash_rate_bps.into()))?;
                let earned = rounded(&mul(&annual, &M::from(elapsed))?, &M::from(BASIS * 365), Rounding::HalfEven)?;
                cash = add(&cash, &earned)?;
                out.cash_interest = add(&out.cash_interest, &earned)?;
                earned
            } else { M::default() };
            if let Some(x) = settlement.remove(&(day as i128)) {
                unsettled = sub(&unsettled, &x)?;
                cash = add(&cash, &x)?;
            }
            let flow = if MARGIN { &mut margin_book.flow } else { &mut cash_flow };
            if track_delist && !paper { flow.delist.advance(m, c, day); }
            let mut invested = M::default();
            let mut gross = M::default();
            for &j in &held_indices {
                let holding = &mut shares[j];
                if !paper {
                    let k = offset + j;
                    let mut event = Action::default();
                    if S::ENABLED {
                        event.was_short = (MARGIN || CAPACITY && options.is_some()) && holding.is_negative();
                        event.pre = mul(holding, &marks[j])?;
                    }
                    marks[j] = if m.open_atoms[k] > 0 { M::from(m.open_atoms[k].into()) }
                        else { ex_price(m, k, &marks[j])? };
                    if m.split_num[k] != m.split_den[k] {
                        let short = (MARGIN || CAPACITY && options.is_some()) && holding.is_negative();
                        let qty = mul(&margin::abs(holding)?, &M::from(m.split_num[k].into()))?;
                        let den = M::from(m.split_den[k].into());
                        let (whole, remainder) = div_rem(&qty, &den)?;
                        let fraction = rounded(&mul(&remainder, &marks[j])?, &den, Rounding::HalfEven)?;
                        event.cash_in_lieu = margin::signed(fraction, short)?;
                        cash = add(&cash, &event.cash_in_lieu)?;
                        *holding = margin::signed(whole, short)?;
                    }
                    if m.dividend_atoms[k] > 0 && !holding.is_zero() {
                        let gross_div = mul(holding, &M::from(m.dividend_atoms[k].into()))?;
                        if !gross_div.is_negative() {
                            event.div_tax = portion(&gross_div, &M::from(c.dividend_tax_bps.into()), Rounding::Ceiling)?;
                        }
                        event.net_div = sub(&gross_div, &event.div_tax)?;
                        // A valid delay may extend beyond the last representable market date.
                        let due = if m.pay_days[k] == -1 { date + i128::from(c.dividend_delay_days) }
                            else { i128::from(m.pay_days[k]) };
                        enqueue(&mut payouts, due, &event.net_div)?;
                        receivable = add(&receivable, &event.net_div)?;
                    }
                    // A blocked security cannot reopen. A nonzero holding here is
                    // therefore its first redemption, including on a quoted last day.
                    if track_delist && flow.delist.blocked(j) && !holding.is_zero() {
                        let proceeds = Delistings::settle(m, c, k, holding, &marks[j])?;
                        cash = add(&cash, &proceeds)?;
                        event.cash_in_lieu = add(&event.cash_in_lieu, &proceeds)?;
                        *holding = M::default();
                        out.n_delistings += 1;
                        out.delist_cash_atoms = add(&out.delist_cash_atoms, &proceeds)?;
                    }
                    if S::ENABLED {
                        event.post_split = holding.clone();
                        sink.action(j, event);
                    }
                    if CAPACITY && c.execution_price != ExecutionPrice::Open {
                        let px = c.reference(m, k);
                        if px > 0 { marks[j] = M::from(px.into()); }
                    }
                }
                let market_value = mul(holding, &marks[j])?;
                invested = add(&invested, &market_value)?;
                if MARGIN { gross = add(&gross, &margin::abs(&market_value)?)?; }
            }
            while payouts.first_key_value().is_some_and(|(&d, _)| d <= date) {
                let (_, x) = payouts.pop_first().unwrap();
                receivable = sub(&receivable, &x)?;
                cash = add(&cash, &x)?;
            }
            // A gap carries inventory; an explicit empty Equal row may liquidate it.
            while segments.peek().is_some_and(|s| s.range.end < day) {
                segments.next();
                if MARGIN { margin_book.flow.clear(); }
                else if CAPACITY { cash_flow.clear(); }
            }
            let current = segments.peek().copied().filter(|s| s.range.start < day);
            if CAPACITY {
                if let Some(book) = &mut options { book.select_rule(current); }
            }
            let mut equity = add(&add(&cash, &receivable)?, &add(&unsettled, &invested)?)?;
            if CAPACITY && out.bankruptcy_day.is_none() {
                if let Some(book) = &mut options {
                    let px = if paper { &m.close_atoms[offset-m.n..] } else { &m.open_atoms[offset..] };
                    book.reserve(m, day, &shares, &marks, px, MARGIN)?;
                    equity = add(&equity, &M::from(book.net))?;
                    if !MARGIN { cash = sub(&cash, &M::from(book.reserved))?; }
                }
            }
            let stock_budget;
            let available_equity = if let Some(b) = options.as_ref().filter(|b| !MARGIN && b.locked_cash()>0) {
                stock_budget = sub(&equity,&M::from(b.locked_cash()))?;
                max(&stock_budget,&zero)
            } else { max(&equity,&zero) };
            if paper {
                let status = if out.bankruptcy_day.is_some() || equity<=zero { "bankrupt" } else { "off_cycle" };
                let unquoted = held_indices.iter().copied().filter(|j| m.close_atoms[offset-m.n+j] == 0).collect();
                out.plan = Some(Box::new(Plan { status, equity: equity.clone(), cash: cash.clone(), unquoted, requests: vec![] }));
            }
            let gap = if CAPACITY && !MARGIN && !held_indices.is_empty() {
                options.as_ref().map(|b| b.cash_gap(&cash,&unsettled)).transpose()?
            } else { None };
            let gap = gap.filter(|x| x>&zero || held_indices.iter().any(|&j| shares[j].is_negative()));
            let delivery = gap.is_some();
            if CAPACITY {
                if let Some(s) = current {
                    let pricing = if MARGIN { &mut margin_book.flow.pricing } else { &mut cash_flow.pricing };
                    if day == s.range.start+1 { *pricing = s.pricing.clone(); }
                    if let Some(book) = &options {
                        controls = current;
                        // Only the active segment and actual carried exposure set today's clock.
                        if s.options.is_none() && (delivery || book.active()) {
                            c.check_option_open(s.limit_offset_bps,s.max_participation_bps,s.impact_bps)?;
                        }
                    }
                }
            }
            let stocks = if delivery { controls } else { current.filter(|s| !CAPACITY || s.options.is_none_or(|p| p.rule.stock)) };
            let mut stock_call = delivery.then(M::default);
            if MARGIN {
                if out.bankruptcy_day.is_none() {
                    stock_call = margin_book.execute(m, c, day, options.as_mut(), current, &equity, &gross, &invested, &mut shares,
                        &mut marks, &last_close, &mut held_indices, &mut held_flag, &mut cash, &mut unsettled,
                        &mut settlement, &mut out, sink, detail)?;
                }
            } else if let Some(segment) = stocks.filter(|s| out.bankruptcy_day.is_none()
                && (delivery || s.rebalance_every == 1 || (day - s.range.start - 1) % s.rebalance_every == 0
                    || CAPACITY && cash_flow.queued())) {
                let replay = CAPACITY && !delivery && segment.rebalance_every > 1
                    && (day - segment.range.start - 1) % segment.rebalance_every != 0;
                let (divisor, orders) = if delivery {
                    // Physical delivery can create a compulsory short or debit even in a cash account.
                    cash_flow.clear();
                    out.n_margin_calls += 1;
                    for &j in &held_indices {
                        cash_flow.stage(m,c,offset+j,&last_close,sub(&zero,&shares[j])?,None,0)?;
                    }
                    (Some(0), Orders::Equal { selected: &[], held: &[] })
                } else if replay {
                    cash_flow.resume(m, c, day, &last_close, &shares)?;
                    (Some(0), Orders::Equal { selected: &[], held: &[] })
                } else if CAPACITY && segment.portfolio.is_some() {
                    cash_flow.clear();
                    desired.resize(m.n, M::default());
                    if fixed_cash.targets(m, c, day, segment, available_equity, &shares, &mut desired, &out.nav, &cash_flow.delist)? {
                        out.n_signal_days += 1;
                    }
                    for (j, (want, held)) in desired.iter().zip(&shares).enumerate() {
                        if want != held {
                            cash_flow.stage(m, c, offset+j, &last_close, sub(want, held)?,
                                segment.limit_offset_bps, segment.carry_unfilled_days)?;
                        }
                    }
                    (Some(0), Orders::Equal { selected: &[], held: &[] })
                } else {
                    if CAPACITY { cash_flow.clear(); }
                    segment.orders(day - 1, &held_indices, m.n, |j| !shares[j].is_zero(), &mut picked)
                };
                let mut weights = if CAPACITY && divisor != Some(0) {
                    match &orders {
                        Orders::Equal { selected, .. } =>
                            segment.weights(&mut waterfill, m, c, day, selected, false).map(|w| w.iter()),
                        _ => None,
                    }
                } else { None };
                let mut equal_budget = divisor.filter(|&n| n > 0 && weights.is_none())
                    .map(|n| div(available_equity, &M::from(n as Money))).transpose()?;
                if c.max_weight_bps < 10_000 && equal_budget.is_some() {
                    let cap = div(&mul(available_equity, &M::from(c.max_weight_bps.into()))?, &M::from(BASIS))?;
                    equal_budget = equal_budget.map(|budget| budget.min(cap));
                }
                if divisor != Some(0) { out.n_signal_days += 1; }
                buys.clear();
                for (j, mut w) in orders {
                    // Only selected names consume a sparse weight. Held-only
                    // exits have w == 0, and skipped fills still consume one.
                    if CAPACITY && w != 0. {
                        if let Some(weights) = &mut weights { w = *weights.next().unwrap(); }
                    }
                    if w == 0. && shares[j].is_zero() { continue; }
                    if !w.is_finite() || !(0.0..=1.0).contains(&w) { return Err("invalid long-only weight".into()); }
                    let k = offset + j;
                    let reference = if CAPACITY { c.reference(m,k) } else { m.open_atoms[k] };
                    if reference == 0 || track_delist && cash_flow.delist.blocked(j) { continue; }
                    let opening = M::from(reference.into());
                    let desired = if w == 0. || m.in_universe[m.order_cell(k)] == 0 || !c.eligible(m, k - m.n) { M::default() }
                    else if let Some(budget) = &equal_budget {
                        div(budget, &opening)?
                    } else {
                        // WEIGHT is divisible by BASIS, so capping before
                        // multiplication gives the same floor in atoms.
                        let weight = (w * WEIGHT as f64).round() as Money;
                        let scaled = mul(available_equity, &M::from(weight.min(weight_cap)))?;
                        div(&div(&scaled, &weight_scale)?, &opening)?
                    };
                    let delta = sub(&desired, &shares[j])?;
                    if delta.is_zero() { continue; }
                    if CAPACITY {
                        cash_flow.stage(m, c, k, &last_close, delta, segment.limit_offset_bps, segment.carry_unfilled_days)?;
                    } else {
                        if let Some(previous) = last_close.get(j) {
                            if c.at_limit(&opening, &ex_price(m, k, previous)?, delta.is_negative())? { continue; }
                        }
                        cash_order::<M, S, false>(m, c, day, j, delta, opening, None, 0, &segment.pricing, &lot, &one, &mut shares,
                            &mut cash, &mut unsettled, &mut settlement, &mut buys, &mut out, sink, detail)?;
                    }
                }
                let mut later = if CAPACITY {
                    if let Some(book) = &options { book.protect(&mut cash_flow, &shares)?; }
                    if let Some(gap) = gap {
                        let flatten = segment.options.is_some_and(|s| !s.rule.stock && !s.rule.wheel)
                            && options.as_ref().is_some_and(|b| b.unfunded_delivery(&cash));
                        fund_delivery(m,c,day,segment,&mut cash_flow,&shares,gap,flatten,out.plan.as_deref_mut())?;
                    } else if let Some(plan) = &mut out.plan {
                        plan.capture(&mut cash_flow, m, day, &shares, false, replay);
                    }
                    cash_flow.windows(segment.max_turnover_bps.filter(|_| !delivery),available_equity,&mut out)?
                } else { None };
                let previous_count = held_indices.len();
                loop {
                    if CAPACITY {
                        if !delivery { cash_flow.participate(m, day, segment.max_participation_bps)?; }
                        for q in cash_flow.ready.drain(..) {
                            if delivery && q.delta > zero {
                                let k = offset+q.j;
                                let p = &cash_flow.pricing;
                                let qty = c.sell_qty(q.delta, &margin::abs(&shares[q.j])?)?;
                                if qty.is_zero() { continue; }
                                let px = execution_price(&q.base,&qty,p.exec_volume(m,k),p.slip_half_bps(m,c,k),
                                    segment.impact_bps,p.sigma_ppm(m,k),false)?;
                                let (value,cost) = out.post_fill(c,sink,day,q.j,&qty,&px,&q.base,detail)?;
                                cash = sub(&cash,&add(&value,&cost)?)?;
                                shares[q.j] = add(&shares[q.j],&qty)?;
                                continue;
                            }
                            cash_order::<M, S, true>(m, c, day, q.j, q.delta, q.base, q.limit, segment.impact_bps,
                                &cash_flow.pricing, &lot, &one,
                                &mut shares, &mut cash, &mut unsettled, &mut settlement, &mut buys, &mut out, sink, detail)?;
                        }
                    }
                    if CAPACITY && segment.impact_bps != 0 {
                        let inputs = &cash_flow.pricing;
                        let price = |o: &Buy<M>, qty: &M| {
                            let k = offset + o.symbol;
                            execution_price(&o.base_px, qty, inputs.exec_volume(m, k), inputs.slip_half_bps(m, c, k),
                                segment.impact_bps, inputs.sigma_ppm(m, k), false).map(|px| bounded(px, &o.limit, false))
                        };
                        allocate(&mut buys, &cash, c, m, day, &[], |o, qty| {
                            if qty.is_zero() { return Ok(M::default()); }
                            buy_cost(qty, &price(o, qty)?, c)
                        })?;
                        for o in &mut buys {
                            if !o.qty.is_zero() { o.price = price(o, &o.qty)?; }
                        }
                    } else {
                        let keys = segment.pricing.order_keys.as_deref().unwrap_or_default();
                        allocate(&mut buys, &cash, c, m, day, keys, |o, qty| buy_cost(qty, &o.price, c))?;
                    }
                    for o in &buys {
                        if o.qty.is_zero() { continue; }
                        if CAPACITY && segment.options.is_some() {
                            if let Some(book) = &mut options {
                                if !book.stock_allowed(m,day,&shares,&o.qty)? { continue; }
                            }
                        }
                        let (value, cost) = out.post_fill(c, sink, day, o.symbol, &o.qty, &o.price, &o.base_px, detail)?;
                        shares[o.symbol] = add(&shares[o.symbol], &o.qty)?;
                        if !held_flag[o.symbol] {
                            held_flag[o.symbol] = true;
                            held_indices.push(o.symbol);
                        }
                        marks[o.symbol] = o.base_px.clone();
                        cash = sub(&cash, &add(&value, &cost)?)?;
                    }
                    let Some(next) = later.take() else { break; };
                    cash_flow.ready = next;
                    buys.clear();
                }
                if CAPACITY && cash_flow.queued() { cash_flow.finish(c, &shares); }
                if held_indices.len() > previous_count { held_indices.sort_unstable(); }
            }
            if CAPACITY && out.bankruptcy_day.is_none() {
                if let Some(book) = &mut options {
                    if !MARGIN { cash = add(&cash, &M::from(book.reserved))?; }
                    let delist = if MARGIN { &margin_book.flow.delist } else { &cash_flow.delist };
                    let stock = options::Stock { delist, receivable:&receivable, sides:margin_book.sides(), shares:&mut shares,
                        held:&mut held_indices,flags:&mut held_flag,marks:&mut marks };
                    let daily = book.day(m,c,day,current,stock,stock_call,day+1==range.end,
                        &mut cash,&mut unsettled,&mut settlement,&mut out,sink)?;
                    if S::ENABLED {
                        for (j, row) in daily { sink.option(j, row); }
                    }
                }
            }
            // The extra open never becomes an observed close or a historical NAV.
            if paper { return Ok(()); }
            for (j, reference) in last_close.iter_mut().enumerate() {
                let p = m.close_atoms[offset + j];
                *reference = if p > 0 { M::from(p.into()) } else { ex_price(m, offset + j, reference)? };
            }
            let liquid = add(&add(&cash, &receivable)?, &unsettled)?;
            let mut nav = liquid.clone();
            let mut close_gross = M::default();
            for &j in &held_indices {
                let p = m.close_atoms[offset + j];
                if p > 0 { marks[j] = M::from(p.into()); }
                let value = mul(&shares[j], &marks[j])?;
                nav = add(&nav, &value)?;
                if MARGIN || CAPACITY && options.is_some() { close_gross = add(&close_gross, &margin::abs(&value)?)?; }
            }
            if CAPACITY && out.bankruptcy_day.is_none() {
                if let Some(book) = &mut options {
                    if MARGIN && day+1==range.end {
                        book.close_margin(c,&nav,&liquid,&close_gross)?;
                    }
                    nav = add(&nav, &M::from(book.net))?;
                    close_gross = add(&close_gross, &M::from(book.gross))?;
                }
            }
            if local > 0 && nav > zero {
                let net = sub(&nav, &liquid)?;
                exposure_days += 1;
                net_exposure.push(&net, &nav, exposure_days);
                if MARGIN || CAPACITY && options.is_some() { gross_exposure.push(&close_gross, &nav, exposure_days); }
            }
            // Keep today's exits marked through the close for passive and timing attribution.
            held_indices.retain(|&j| {
                held_flag[j] = !shares[j].is_zero();
                held_flag[j]
            });
            if nav.is_negative() {
                out.writeoff = margin::abs(&nav)?;
            }
            if S::ENABLED && local > 0 {
                let loss = if nav.is_negative() { &out.writeoff } else { &zero };
                sink.close(day, &out.nav[local - 1], max(&nav, &zero), loss, &shares, &marks, &interest)?;
            }
            if nav <= zero {
                if MARGIN { margin_book.flow.clear(); }
                else if CAPACITY { cash_flow.clear(); }
                if out.bankruptcy_day.is_none() {
                    out.bankruptcy_day = Some(day);
                    if let Some(book) = &mut options { book.bankrupt(day); }
                }
                for j in held_indices.drain(..) {
                    shares[j] = M::default();
                    held_flag[j] = false;
                }
                cash = M::default();
                receivable = M::default();
                unsettled = M::default();
                payouts.clear();
                settlement.clear();
            }
            out.nav.push(nav.max(M::default()));
            if detail {
                out.cash.push(cash.clone());
                if MARGIN {
                    out.daily_cash_interest.push(funding.deposit);
                    out.daily_margin_interest.push(funding.debit);
                    out.daily_short_rebate.push(funding.rebate);
                    out.daily_borrow_fee.push(funding.loan);
                } else { out.daily_cash_interest.push(interest); }
                out.receivable.push(receivable.clone());
                out.unsettled.push(unsettled.clone());
            }
            Ok(())
        })().map_err(|e| e.on_day(day))?;
    }
    let periods = exposure_days.max(1) as f64;
    out.avg_net_exposure = net_exposure.mean(periods);
    out.avg_gross_exposure = if MARGIN || CAPACITY && options.is_some() { gross_exposure.mean(periods) } else { out.avg_net_exposure };
    if CAPACITY { out.options = options.map(|b| b.finish(out.nav.len())); }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tiny_volatilities_preserve_budget_through_successive_caps() {
        let mut fill = Waterfill::default();
        let selected = [0, 1, 2, 3];
        let names = ["D", "B", "A", "C"].map(String::from);
        let tiny = f64::from_bits(1);
        for (sigma, cap, expected) in [
            // All reciprocals are finite, but their sum exceeds f64::MAX.
            ([1e-308; 4], 1., [0.25; 4]),
            ([tiny, 2. * tiny, 4. * tiny, 4. * tiny], 1., [0.5, 0.25, 0.125, 0.125]),
            // Once the two smallest sigmas are capped, the other names must
            // be rescaled even if they initially underflowed relative to tiny.
            ([tiny, 1e-307, 1e100, 2e100], 0.35, [0.35, 0.35, 0.2, 0.1]),
        ] {
            let weights = fill.calculate(&selected, &names, &sigma, cap, 1., super::Weighting::InvVol, false);
            assert!((weights.iter().sum::<f64>() - 1.).abs() < 1e-14, "{weights:?}");
            for (&w, target) in weights.iter().zip(expected) {
                assert!(w > 0. && w <= cap && (w - target).abs() < 1e-14, "{weights:?}");
            }
        }
    }

    #[test]
    fn rounding_modes_and_overflow() {
        assert_eq!(rounded(&5, &2, Rounding::HalfEven).unwrap(), 2_i128);
        assert_eq!(rounded(&7, &2, Rounding::HalfEven).unwrap(), 4_i128);
        assert_eq!(rounded(&5, &2, Rounding::HalfUp).unwrap(), 3_i128);
        assert_eq!(rounded(&6, &5, Rounding::Ceiling).unwrap(), 2_i128);
        assert_eq!(portion(&i128::MAX, &2, Rounding::HalfEven).unwrap_err().on_day(5),
            EngineError::WideOverflow { day: 5, context: "mul" });
        assert_eq!(rounded(&i128::MAX, &1, Rounding::HalfEven).unwrap(), i128::MAX);
    }

    #[test]
    fn impact_rounds_once_and_reports_integer_overflow() {
        // The fixed and volume components combine to exactly half the opening.
        for (opening, buy, sell) in [(5_i128, 8, 2), (7, 10, 4)] {
            assert_eq!(impact_price(&opening, &1, 4, 1000, 8000, false).unwrap(), buy);
            assert_eq!(impact_price(&opening, &1, 4, 1000, 8000, true).unwrap(), sell);
        }
        assert_eq!(impact_price(&2_i128, &1, 1, 0, 9999, true).unwrap(), 1);
        assert_eq!(impact_price(&100_i128, &4, 1, 0, 5000, true).unwrap(), 1);
        assert_eq!(impact_price(&1_i128, &(1 << 90), 1, 0, 1, false).unwrap_err(),
            EngineError::WideOverflow { day: 0, context: "mul" });
    }

    #[test]
    fn market_rule_hooks() {
        let r = Config { buy_lot_size: 2, odd_lot_exit_only: true,
            price_limit_bps: Some(1000), min_commission_atoms: 10000,
            commission_per_share_atoms: 10, sell_tax_bps: 100, both_side_fee_bps: 5, ..Config::default() };
        assert_eq!(r.sell_qty(5_i128, &5).unwrap(), 5);
        assert_eq!(r.sell_qty(3_i128, &5).unwrap(), 2);
        assert_eq!(r.sell_qty(1_i128, &5).unwrap(), 0);
        assert!(r.at_limit(&110_i128, &100, false).unwrap());
        assert!(r.at_limit(&90_i128, &100, true).unwrap());
        assert!(!r.at_limit(&110_i128, &100, true).unwrap());
        assert_eq!(fee(&891001_i128, &3, true, &r).unwrap(), (10000, 8911));
    }
}
