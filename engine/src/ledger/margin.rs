//! Margin-only decisions. Settlement, actions, fills and close still belong
//! to the same ledger as cash accounts. All quantities here are magnitudes
//! except for inventory, desired positions and the final signed fill.
use super::*;

// A full binary search tree over 32,768 candidate steps fits even without
// pruning. Larger normal books prune whole ranges. Bound work when rounding
// leaves an almost flat relief curve, independently of the share count.
pub(super) const MAX_FORCE_SEARCH_NODES: usize = 65_536;

pub(super) fn abs<M: MoneyOps>(a: &M) -> Result<M> {
    a.checked_abs().ok_or_else(|| overflow("absolute value"))
}

pub(super) fn maintenance<M: MoneyOps>(c: &Config, gross: &M, invested: &M) -> Result<M> {
    let long = div(&add(gross, invested)?, &M::from(2))?;
    let short = sub(gross, &long)?;
    add(&mul(&long, &M::from(c.long_maintenance_margin_bps.unwrap().into()))?,
        &mul(&short, &M::from(c.short_maintenance_margin_bps.unwrap().into()))?)
}

pub(super) fn signed<M: MoneyOps>(a: M, negative: bool) -> Result<M> {
    if negative { a.checked_neg().ok_or_else(|| overflow("negate")) } else { Ok(a) }
}

#[derive(Default)]
pub(super) struct Funding<M> {
    pub(super) deposit: M,
    pub(super) debit: M,
    pub(super) rebate: M,
    pub(super) loan: M,
    pub(super) net: M,
}

pub(super) fn accrue<M: MoneyOps, S: LedgerSink<M>>(c: &Config, cash: &M, unsettled: &M,
    shares: &[M], marks: &[M], held: &[usize], elapsed: Money, sink: &mut S,
    rates: Option<&[i32]>) -> Result<Funding<M>>
{
    if rates.is_none() && c.cash_rate_bps | c.margin_rate_bps | c.short_rebate_bps | c.borrow_rate_bps == 0 {
        return Ok(Funding::default());
    }
    let interest = |amount: &M, rate: i64| {
        if rate == 0 { return Ok(M::default()); }
        rounded(&mul(amount, &M::from(Money::from(rate) * elapsed))?, &M::from(365 * BASIS), Rounding::HalfEven)
    };
    let mut short = M::default();
    let mut f = Funding::default();
    for &j in held {
        if !shares[j].is_negative() { continue; }
        let value = mul(&abs(&shares[j])?, &marks[j])?;
        short = add(&short, &value)?;
        let rate = rates.map(|a| a[j] as i64).filter(|&x| x >= 0).unwrap_or(c.borrow_rate_bps);
        if rate > 0 {
            let charge = interest(&value, rate)?;
            f.loan = add(&f.loan, &charge)?;
            if S::ENABLED { sink.borrow(j, &charge); }
        }
    }
    let free = sub(&add(cash, unsettled)?, &short)?;
    if free.is_negative() {
        f.debit = interest(&abs(&free)?, c.margin_rate_bps)?;
    } else {
        f.deposit = interest(&free, c.cash_rate_bps)?;
    }
    f.rebate = interest(&short, c.short_rebate_bps)?;
    f.net = sub(&add(&f.deposit, &f.rebate)?, &f.debit)?;
    Ok(f)
}

#[derive(Default)]
pub(super) struct Picks {
    units: Vec<Money>,
    long: Vec<usize>,
    short: Vec<usize>,
    sides: Vec<i8>,
    water: Waterfill,
}

impl Picks {
    fn select<M: MoneyOps>(&mut self, s: &TargetSegment<'_>, rank: &[usize], shares: &[M]) {
        let n = rank.len();
        let (mut l, mut r) = match s.rows {
            Targets::Equal { .. } => (n, 0), // already truncated on the signal day
            _ => (super::seats(n, s.top_k, s.top_pct), super::seats(n, s.bottom_k, s.bottom_pct)),
        };
        let (long_width, short_width) = (l, r);
        if l > n - r {
            // Shrink the larger side to fit, or shrink *both* at a tie.
            if l.min(r) > n / 2 { l = n / 2; r = n / 2; }
            else if l > r { l = n - r; } else { r = n - l; }
        }
        self.long.clear();
        self.short.clear();
        self.sides.resize(shares.len(), 0);
        self.sides.fill(0);
        let front = s.buffer_k.unwrap_or(long_width).max(l).min(n - r);
        let back = l.max(n.saturating_sub(s.short_buffer_k.unwrap_or(short_width).max(r)));
        self.long.extend(rank[..front].iter().copied().filter(|&j| shares[j] > M::default()).take(l));
        self.short.extend(rank[back..].iter().rev().copied().filter(|&j| shares[j].is_negative()).take(r));
        for &j in self.long.iter().chain(&self.short) { self.sides[j] = 1; }
        let free = rank.iter().copied().filter(|&j| self.sides[j]==0);
        self.long.extend(free.clone().take(l - self.long.len()));
        self.short.extend(free.rev().take(r - self.short.len()));
        // Reuse the buffer mask for eligible directions after constraints, before share rounding.
        if s.ranked_overlay() { self.sides.fill(0); }
    }

    fn fixed<M: MoneyOps>(&mut self, m: &MarketBuffer, c: &Config, day: usize,
        s: &TargetSegment<'_>, equity: &M, shares: &[M], desired: &mut [M], nav: &[M],
        policy: &Portfolio, delist: &Delistings) -> Result<bool>
    {
        let row = day - 1 - s.range.start;
        let offset = day*m.n;
        let cap = Money::from(c.max_weight_bps)*(WEIGHT/BASIS);
        let units = |w: f64| ((w.abs() * WEIGHT as f64).round() as Money).min(cap);
        self.units.resize(m.n, 0);
        self.units.fill(0);
        let signal = match &s.rows {
            Targets::Dense(weights) => {
                for (j,&w) in weights[row*m.n..(row+1)*m.n].iter().enumerate() {
                    let valid = if c.initial_margin_bps.is_some() { (-10.0..=10.0).contains(&w) }
                                else { (0.0..=1.0).contains(&w) };
                    if !w.is_finite() || !valid { return Err("invalid target weight".into()); }
                    self.units[j] = if w < 0. { -units(w) } else { units(w) };
                }
                true
            }
            Targets::Equal { offsets, ids } | Targets::Ranked { offsets, ids } => {
                self.select(s, &ids[offsets[row]..offsets[row+1]], shares);
                for (leg, bps, sign) in [(&self.long, s.long_weight_bps, 1), (&self.short, s.short_weight_bps, -1)] {
                    if leg.is_empty() { continue; }
                    if let Some(weights) = s.weights(&mut self.water, m, c, day, leg, sign < 0) {
                        for (&j, &w) in leg.iter().zip(weights) { self.units[j] = sign*units(w); }
                    } else {
                        let equal = (Money::from(bps)*(WEIGHT/BASIS)/leg.len() as Money).min(cap);
                        for &j in leg { self.units[j] = sign*equal; }
                    }
                }
                !self.long.is_empty() || !self.short.is_empty()
            }
        };
        policy.constrain(&mut self.units, nav, day, cap);
        desired.fill(M::default());
        let divisor = M::from(WEIGHT);
        for (j, &w) in self.units.iter().enumerate() {
            if w == 0 { continue; }
            let k = offset+j;
            let px = c.reference(m, k);
            if delist.blocked(j) || px == 0 || m.in_universe[m.order_cell(k)] == 0 || !c.eligible(m,k-m.n) { continue; }
            if s.ranked_overlay() { self.sides[j] = w.signum() as i8; }
            let budget = div(&mul(equity,&M::from(w.abs()))?, &divisor)?;
            desired[j] = signed(div(&budget, &M::from(px.into()))?, w < 0)?;
        }
        Ok(signal)
    }

    pub(super) fn targets<M: MoneyOps>(&mut self, m: &MarketBuffer, c: &Config, day: usize,
        s: &TargetSegment<'_>, equity: &M, shares: &[M], desired: &mut [M], nav: &[M], delist: &Delistings) -> Result<bool>
    {
        if let Some(policy) = &s.portfolio {
            return self.fixed(m, c, day, s, equity, shares, desired, nav, policy, delist);
        }
        let row = day - 1 - s.range.start;
        let offset = day * m.n;
        let cap = Money::from(c.max_weight_bps) * (WEIGHT / BASIS);
        desired.fill(M::default());
        if let Targets::Equal { offsets, ids } | Targets::Ranked { offsets, ids } = &s.rows {
            self.select(s, &ids[offsets[row]..offsets[row+1]], shares);
        }
        let overlay = s.ranked_overlay();
        let mut set = |j: usize, short, budget: Option<&M>, w: f64| -> Result<()> {
            let k = offset + j;
            let reference = c.reference(m, k);
            if delist.blocked(j) || reference == 0 || m.in_universe[m.order_cell(k)] == 0 || !c.eligible(m, k - m.n) { return Ok(()); }
            if overlay && (budget.is_some() || w>0.) { self.sides[j] = if short { -1 } else { 1 }; }
            let open = M::from(reference.into());
            let qty = if let Some(b) = budget { div(b, &open)? } else {
                let units = (w * WEIGHT as f64).round() as Money;
                let value = div(&mul(equity, &M::from(units.min(cap)))?, &M::from(WEIGHT))?;
                div(&value, &open)?
            };
            desired[j] = signed(qty, short)?;
            Ok(())
        };
        if let Targets::Dense(weights) = &s.rows {
            for (j, &w) in weights[row*m.n..(row+1)*m.n].iter().enumerate() {
                if !w.is_finite() || !(-10.0..=10.0).contains(&w) { return Err("invalid margin weight".into()); }
                if w != 0. { set(j, w < 0., None, w.abs())?; }
            }
            return Ok(true);
        }
        for (leg, bps, short) in [(&self.long, s.long_weight_bps, false), (&self.short, s.short_weight_bps, true)] {
            if leg.is_empty() { continue; }
            if let Some(weights) = s.weights(&mut self.water, m, c, day, leg, short) {
                for (&j, &w) in leg.iter().zip(weights) { set(j, short, None, w)?; }
            } else {
                let budget = div(&mul(equity, &M::from(bps.into()))?, &M::from(BASIS * leg.len() as Money))?;
                let limit = div(&mul(equity, &M::from(c.max_weight_bps.into()))?, &M::from(BASIS))?;
                let per_name = budget.min(limit);
                for &j in leg { set(j, short, Some(&per_name), 0.)?; }
            }
        }
        Ok(!self.long.is_empty() || !self.short.is_empty())
    }
}

#[derive(Default)]
struct Order<M> {
    sell: bool,
    opening: M,
    reference: M,
    limit: Option<M>,
    volume: i64,
    impact: i64,
    slip_half_bps: i64,
    sigma_ppm: Option<i64>,
    trim: M,
    drag: M,
    steps: M,
    qty: M,
}

impl<M: MoneyOps> Order<M> {
    fn price(&self, q: &M) -> Result<M> {
        let price = execution_price(&self.opening, q, self.volume, self.slip_half_bps,
                                    self.impact, self.sigma_ppm, self.sell)?;
        Ok(bounded(price, &self.limit, self.sell))
    }

    fn friction(&self, c: &Config, q: &M) -> Result<M> {
        if q.is_zero() { return Ok(M::default()); }
        let px = self.price(q)?;
        let (commission, tax) = fee(&mul(&px, q)?, q, self.sell, c)?;
        let slippage = mul(q, &abs(&sub(&px, &self.opening)?)?)?;
        add(&slippage, &add(&commission, &tax)?)
    }

    fn margin_cost(&self, c: &Config, initial: &M, q: &M) -> Result<M> {
        if q.is_zero() { return Ok(M::default()); }
        let extra = sub(&self.friction(c, &add(&self.trim, q)?)?, &self.drag)?;
        add(&mul(&mul(&self.opening, q)?, initial)?, &mul(&extra, &M::from(BASIS))?)
    }

    fn base(&self, step: &M, num: &M, den: &M) -> Result<M> {
        if num == den { return Ok(self.trim.clone()); }
        let units = if &self.steps == den { num.clone() } else { div(&mul(&self.steps, num)?, den)? };
        mul(&units, step)
    }

    fn released(&self, c: &Config, q: &M) -> Result<M> {
        let mm = if self.sell { c.long_maintenance_margin_bps } else { c.short_maintenance_margin_bps };
        mul(&mul(q, &self.opening)?, &M::from(mm.unwrap().into()))
    }

    fn relief(&self, c: &Config, q: &M) -> Result<M> {
        sub(&self.released(c, q)?, &mul(&self.friction(c, q)?, &M::from(BASIS))?)
    }

    // An upper bound for every quantity in [a,b], even if commission
    // rounding or an impact tick temporarily makes relief decrease.
    fn upper_relief(&self, c: &Config, a: &M, b: &M) -> Result<M> {
        if a == b { return self.relief(c, a); }
        let px = self.price(a)?;
        let slip = abs(&sub(&px, &self.opening)?)?;
        let tax = if self.sell { c.sell_tax_bps } else { 0 };
        // Using the best price over the interval is optimistic even for
        // a sale: the two ad valorem rates together cannot exceed 100%.
        let rate = M::from((tax + c.both_side_fee_bps).into());
        let fixed = add(&slip, &M::from(c.commission_per_share_atoms.into()))?;
        let slope = sub(&self.released(c, &M::from(1))?,
            &add(&mul(&px, &rate)?, &mul(&fixed, &M::from(BASIS))?)?)?;
        let best = mul(&slope, if slope.is_negative() { a } else { b })?;
        let bound = if c.both_side_fee_bps == 0 { best } else { add(&best, &M::from(BASIS/2))? };
        // A commission minimum is particularly relevant for small exits.
        let direct = sub(&self.released(c, b)?, &mul(&self.friction(c, a)?, &M::from(BASIS))?)?;
        Ok(bound.min(direct))
    }
}

pub(super) struct Book<M> {
    pub(super) flow: Flow<M>,
    desired: Vec<M>,
    picks: Picks,
    orders: Vec<Order<M>>,
    pending: Vec<usize>,
    openings: Vec<Buy<M>>,
    participation: Option<i64>,
    impact: i64,
}

impl<M: MoneyOps> Book<M> {
    pub(super) fn new(n: usize, c: &Config) -> Self {
        Self {
            flow: Flow::default(),
            desired: vec![M::default(); n],
            picks: Picks { sides: vec![0; n], ..Picks::default() },
            orders: (0..n).map(|_| Order::default()).collect(),
            pending: vec![], openings: vec![],
            participation: c.max_participation_bps, impact: c.impact_bps,
        }
    }

    // Stage 7a uses reduction-only prices. Stage 7b charges just the
    // difference for the larger single fill, including impact on the exit.
    fn allocate_openings(&mut self, c: &Config, m: &MarketBuffer, day: usize,
        equity: &M, gross: &M) -> Result<()>
    {
        if self.openings.is_empty() { return Ok(()); }
        let initial = M::from(c.initial_margin_bps.unwrap().into());
        let mut equity = equity.clone();
        let mut gross = gross.clone();
        for &j in &self.pending {
            let o = &mut self.orders[j];
            if !o.trim.is_zero() {
                o.drag = o.friction(c, &o.trim)?;
                equity = sub(&equity, &o.drag)?;
                // The old inventory was marked at the reference. A limit
                // crossing can realize a gain as well as a loss versus it.
                if o.opening != o.reference {
                    let delta = if o.sell { sub(&o.opening, &o.reference)? } else { sub(&o.reference, &o.opening)? };
                    equity = add(&equity, &mul(&o.trim, &delta)?)?;
                }
                gross = sub(&gross, &mul(&o.reference, &o.trim)?)?;
            }
        }
        let budget = sub(&mul(&equity, &M::from(BASIS))?, &mul(&gross, &initial)?)?;
        if budget <= M::default() { return Ok(()); }
        allocate(&mut self.openings, &budget, c, m, day, &[],
            |buy, q| self.orders[buy.symbol].margin_cost(c, &initial, q))?;
        for buy in &self.openings {
            let o = &mut self.orders[buy.symbol];
            o.qty = add(&o.trim, &buy.qty)?;
        }
        Ok(())
    }

    fn force(&mut self, c: &Config, m: &MarketBuffer, day: usize, deficit: &M, step: &M) -> Result<()> {
        let den = self.pending.iter().map(|&j| &self.orders[j].steps).max().unwrap().clone();
        let relief = |num: &M| self.pending.iter().try_fold(M::default(), |total, &j| {
            let o = &self.orders[j];
            add(&total, &o.relief(c, &o.base(step, num, &den)?)?)
        });
        // A large sale can lose more to impact than it releases. If the
        // endpoint fails, search every smaller step unless relief is monotone.
        let friction = self.impact != 0 || c.slippage_bps != 0 || c.both_side_fee_bps != 0
            || self.pending.iter().any(|&j| self.orders[j].slip_half_bps != 0)
            || c.sell_tax_bps != 0 || c.min_commission_atoms != 0 || c.commission_per_share_atoms != 0;
        let full_recovers = &relief(&den)? >= deficit;
        if !full_recovers && !friction { return Ok(()); }
        let one = M::from(1);
        let mut lo = if full_recovers { M::default() } else { den.clone() };
        let mut hi = den.clone();
        while sub(&hi, &lo)? > one {
            let mid = add(&lo, &div(&sub(&hi, &lo)?, &M::from(2))?)?;
            if &relief(&mid)? >= deficit { hi = mid; } else { lo = mid; }
        }
        // With rounded friction a failed midpoint alone cannot rule out
        // its left half. Bisect those intervals left-first, pruning only
        // when even the best attainable relief is insufficient. Frictionless
        // calls are monotone and need only the ordinary bisection above.
        if lo > one && friction {
            let mut ranges = vec![(one.clone(), sub(&lo, &one)?)];
            let mut remaining = MAX_FORCE_SEARCH_NODES;
            while !ranges.is_empty() {
                if remaining == 0 {
                    // A wider integer cannot resolve an unproved minimum.
                    return Err(EngineError::Runtime(format!(
                        "force search exceeded {MAX_FORCE_SEARCH_NODES} nodes on day {day}")));
                }
                remaining -= 1;
                let (left, right) = ranges.pop().unwrap();
                let mut bound = M::default();
                for &j in &self.pending {
                    let o = &self.orders[j];
                    let a = o.base(step, &left, &den)?;
                    let b = o.base(step, &right, &den)?;
                    bound = add(&bound, &o.upper_relief(c, &a, &b)?)?;
                }
                if &bound < deficit { continue; }
                if left == right {
                    hi = left;
                    lo = sub(&hi, &one)?;
                    break;
                }
                let mid = add(&left, &div(&sub(&right, &left)?, &M::from(2))?)?;
                ranges.push((add(&mid, &one)?, right));
                ranges.push((left, mid));
            }
        }
        // No feasible step. Leave the original maximum permitted trims intact.
        if lo == hi { return Ok(()); }
        let mut total = M::default();
        let mut next = Vec::new();
        for &j in &self.pending {
            let o = &mut self.orders[j];
            o.qty = o.base(step, &lo, &den)?;
            let old = o.relief(c, &o.qty)?;
            total = add(&total, &old)?;
            let q = o.base(step, &hi, &den)?;
            if q > o.qty { next.push((*execution_salt(m, c, day, j).as_bytes(), j, q, old)); }
        }
        next.sort_unstable_by_key(|x| (x.0, x.1));
        for (_, j, q, old) in next {
            if &total >= deficit { break; }
            let o = &mut self.orders[j];
            total = add(&sub(&total, &old)?, &o.relief(c, &q)?)?;
            o.qty = q;
        }
        Ok(())
    }

    pub(super) fn sides(&self) -> &[i8] { &self.picks.sides }

    pub(super) fn execute<S: LedgerSink<M>>(&mut self, m: &MarketBuffer, c: &Config, day: usize,
        mut options: Option<&mut options::Book<'_>>, current: Option<&TargetSegment<'_>>, equity: &M, gross: &M, invested: &M,
        shares: &mut [M], marks: &mut [M], last_close: &[M], held: &mut Vec<usize>, flags: &mut [bool],
        cash: &mut M, unsettled: &mut M, settlement: &mut BTreeMap<i128, M>,
        out: &mut Outcome<M>, sink: &mut S, detail: bool) -> Result<Option<M>>
    {
        // No current fold means no rebalance, but the last active execution
        // limits remain in force for maintenance checks throughout the gap.
        if let Some(s) = current {
            self.participation = s.max_participation_bps;
            self.impact = s.impact_bps;
        }
        let zero = M::default();
        let (adjusted, base);
        let (equity,gross,invested) = if let Some(book) = &options {
            adjusted = sub(&sub(equity,&M::from(book.net))?,&M::from(book.reserved))?;
            base = book.margin_base(gross,invested)?;
            (&adjusted,&base.0,&base.1)
        } else { (equity,gross,invested) };
        let requirement = maintenance(c,gross,invested)?;
        let mut deficit = sub(&requirement, &mul(equity, &M::from(BASIS))?)?;
        let force = deficit > zero && (requirement > zero || options.as_ref().is_some_and(|b| b.reserved>0));
        let mut replay = false;
        let mut offset = None;
        let mut ttl = 0;
        if force || equity <= &zero {
            self.flow.clear();
            // A call replaces trading, not the signed selection for a later roll.
            if let Some(s) = current.filter(|s| s.ranked_overlay()
                && (day-1-s.range.start)%s.rebalance_every==0) {
                self.picks.targets(m,c,day,s,&zero,shares,&mut self.desired,&out.nav,&self.flow.delist)?;
            }
        }
        if force {
            out.n_margin_calls += 1;
        } else {
            let Some(s) = current else { return Ok(None); };
            if equity <= &zero || s.options.is_some_and(|x| !x.rule.stock) { return Ok(None); }
            if (day - 1 - s.range.start) % s.rebalance_every != 0 {
                if !self.flow.queued() { return Ok(None); }
                self.flow.resume(m, c, day, last_close, shares)?;
                replay = true;
            } else {
                self.flow.clear();
                offset = s.limit_offset_bps;
                ttl = s.carry_unfilled_days;
                if self.picks.targets(m, c, day, s, equity, shares, &mut self.desired, &out.nav, &self.flow.delist)? {
                    out.n_signal_days += 1;
                }
            }
        }
        let lot = M::from(c.buy_lot_size.into());
        let step = if c.odd_lot_exit_only { &lot } else { &M::from(1) };
        if !replay {
            for (j, holding) in shares.iter().enumerate() {
                let target = if force { &zero } else { &self.desired[j] };
                if target != holding {
                    self.flow.stage(m, c, day*m.n+j, last_close, sub(target, holding)?, offset, ttl)?;
                }
            }
        }
        if let Some(book) = &options { book.protect(&mut self.flow, shares)?; }
        if let Some(plan) = &mut out.plan {
            plan.capture(&mut self.flow, m, day, shares, force, replay);
        }
        let turnover = current.and_then(|s| s.max_turnover_bps).filter(|_| !force);
        let mut later = self.flow.windows(turnover,equity,out)?;
        let previous_count = held.len();
        let mut updated = None;
        loop {
            self.pending.clear();
            self.openings.clear();
            self.flow.participate(m, day, self.participation)?;
            for q in self.flow.ready.drain(..) {
                let j = q.j;
                let holding = &shares[j];
                let k = day*m.n+j;
                let volume = self.flow.pricing.exec_volume(m, k);
                let opening = q.base;
                let sell = q.delta.is_negative();
                let limit = abs(&q.delta)?;
                let mut trim = M::default();
                let mut available = limit;
                if !holding.is_zero() && sell != holding.is_negative() {
                    let held_qty = abs(holding)?;
                    trim = c.sell_qty(available.clone().min(held_qty.clone()), &held_qty)?;
                    available = if trim == held_qty { sub(&available, &trim)? } else { M::default() };
                }
                let request = whole_lots(&available, &lot)?;
                if trim.is_zero() && request.is_zero() { continue; }
                let steps = if force { rounded(&trim, step, Rounding::Ceiling)? } else { M::default() };
                if !request.is_zero() {
                    self.openings.push(Buy { symbol: j, price: opening.clone(), base_px: opening.clone(),
                        limit: q.limit.clone(), qty: request.clone(), requested: request });
                }
                self.orders[j] = Order { sell, opening, reference: q.reference, limit: q.limit, volume, impact: self.impact,
                    slip_half_bps: self.flow.pricing.slip_half_bps(m, c, k),
                    sigma_ppm: self.flow.pricing.sigma_ppm(m, k),
                    steps, qty: trim.clone(), trim, drag: M::default() };
                self.pending.push(j);
            }
            if !self.pending.is_empty() {
                if force {
                    if equity > &zero { self.force(c, m, day, &deficit, step)?; }
                } else {
                    let (e,g) = updated.as_ref().map_or((equity,gross),|(e,g)| (e,g));
                    self.allocate_openings(c,m,day,e,g)?;
                }
            }
            for &j in &self.pending {
                let o = &mut self.orders[j];
                if o.qty.is_zero() { continue; }
                if !force && o.qty>o.trim && current.is_some_and(|s| s.options.is_some()) {
                    if let Some(book) = options.as_deref_mut() {
                        if !book.stock_allowed(m,day,shares,&signed(o.qty.clone(),o.sell)?)? {
                            o.qty = o.trim.clone();
                            if o.qty.is_zero() { continue; }
                        }
                    }
                }
                let px = o.price(&o.qty)?;
                let qty = signed(o.qty.clone(), o.sell)?;
                let (value, cost) = out.post_fill(c, sink, day, j, &qty, &px, &o.opening, detail)?;
                if force && options.is_some() {
                    deficit = sub(&deficit,&o.relief(c,&o.qty)?)?;
                } else if later.is_some() {
                    let (e,g) = updated.get_or_insert_with(|| (equity.clone(),gross.clone()));
                    *e = sub(e,&add(&cost,&abs(&sub(&value,&mul(&o.qty,&o.reference)?)?)?)?)?;
                    let change = sub(&sub(&o.qty,&o.trim)?,&o.trim)?;
                    *g = add(g,&mul(&change,&o.reference)?)?;
                }
                if o.sell {
                    let proceeds = sub(&value, &cost)?;
                    if c.settlement_days != 0 && proceeds > zero {
                        enqueue(settlement, day as Money + c.settlement_days as Money, &proceeds)?;
                        *unsettled = add(unsettled, &proceeds)?;
                    } else { *cash = add(cash, &proceeds)?; }
                } else { *cash = sub(cash, &add(&value, &cost)?)?; }
                let was_short = shares[j].is_negative();
                shares[j] = add(&shares[j], &qty)?;
                if S::ENABLED && shares[j].is_negative() { sink.short_position(); }
                if !flags[j] || (!shares[j].is_zero() && was_short != shares[j].is_negative()) {
                    marks[j] = o.opening.clone();
                }
                if !flags[j] {
                    held.push(j);
                    flags[j] = true;
                }
            }
            let Some(next) = later.take() else { break; };
            self.flow.ready = next;
        }
        if self.flow.queued() { self.flow.finish(c, shares); }
        if held.len() > previous_count { held.sort_unstable(); }
        Ok(force.then_some(deficit))
    }
}

#[cfg(test)]
mod cost_tests;

#[cfg(test)]
mod tests {
    use super::*;

    fn account() -> Config {
        Config { initial_margin_bps: Some(5000), long_maintenance_margin_bps: Some(2500),
            short_maintenance_margin_bps: Some(3000), ..Config::default() }
    }

    fn market() -> MarketBuffer {
        let prices = vec![8, 11, 8, 11, 4, 11];
        MarketBuffer {
            days: vec![0, 1, 2], symbols: vec!["S0".into(), "S1".into()], t: 3, n: 2, action_days: vec![false; 3],
            vwap_atoms: vec![], delist_price_atoms: vec![], delist_events: vec![],
            open_atoms: prices.clone(), close_atoms: prices.clone(), high_atoms: prices.clone(),
            low_atoms: prices, volume: vec![100_000_000; 6], split_num: vec![1; 6],
            split_den: vec![1; 6], dividend_atoms: vec![0; 6], pay_days: vec![-1; 6],
            in_universe: vec![1; 6], raw_f64: Arc::default(), hfq_f64: Arc::default(),
            features: Default::default(),
        }
    }

    fn segment(weights: &[f64]) -> TargetSegment<'_> {
        TargetSegment { options: None, range: 0..2, rows: Targets::Dense(weights), top_k: 1, bottom_k: 0,
            short_buffer_k: None, long_weight_bps: 10000, short_weight_bps: 0,
            buffer_k: None, rebalance_every: 1, sizing: None, top_pct: 0, bottom_pct: 0, max_participation_bps: None,
            portfolio: None, max_turnover_bps: None, borrow: None,
            pricing: Pricing::default(), impact_bps: 0, limit_offset_bps: None, carry_unfilled_days: 0 }
    }

    #[test]
    fn one_remaining_share_respects_full_key_even_when_prefixes_match() {
        let m = market();
        let c = Config::default();
        let keys = [const { AtomicU32::new(0) }; 6];
        let tied = [const { AtomicU32::new(1) }; 6];
        for day in 0..m.t {
            let first = (0..m.n).min_by_key(|&j| *salt(&m, day, j).as_bytes()).unwrap();
            for cache in [&keys, &tied] {
                for ids in [[0,1], [1,0]] {
                    let mut buys = ids.map(|symbol| Buy::<Money> { symbol, base_px: 1, price: 1, limit: None, requested: 1, qty: 1 });
                    allocate(&mut buys, &1, &c, &m, day, cache, |_, q| Ok(*q)).unwrap();
                    assert_eq!(buys.iter().find(|o| o.qty == 1).unwrap().symbol, first);
                    assert_eq!(buys[0].qty + buys[1].qty, 1);
                }
            }
        }
    }

    #[test]
    fn upper_relief_bounds_every_integer_quantity() {
        // Include a zero slope (exact 25% commission), negative slopes,
        // the combined 100% sell boundary and an active minimum charge.
        for (sell, price, impact, fee, tax, floor, per_share) in [
            (true, 4, 0, 2500, 0, 0, 0),
            (true, 37, 1900, 401, 234, 95, 1),
            (true, 53, 6000, 4531, 5469, 103, 0),
            (false, 101, 3500, 308, 79, 63, 2),
            (false, 5, 0, 4000, 0, 1, 1),
        ] {
            let cfg = Config { both_side_fee_bps: fee, sell_tax_bps: tax, min_commission_atoms: floor,
                commission_per_share_atoms: per_share, impact_bps: impact, ..account() };
            cfg.validate().unwrap();
            let order = Order::<Money> { sell, opening: price, volume: 40, impact, ..Order::default() };
            let actual: Vec<_> = (0..=40).map(|q| order.relief(&cfg, &q).unwrap()).collect();
            for a in 0..=40 {
                for b in a..=40 {
                    let bound = order.upper_relief(&cfg, &a, &b).unwrap();
                    let peak = *actual[a as usize..=b as usize].iter().max().unwrap();
                    assert!(peak <= bound, "{sell} {price} [{a}, {b}]: {peak} > {bound}");
                    if a == b { assert_eq!(peak, bound); }
                }
            }
        }
    }

    #[test]
    fn forced_steps_only_take_odd_tails_at_the_endpoint() {
        let m = market();
        let c = Config { odd_lot_exit_only: true, buy_lot_size: 10, ..account() };
        let mut out = run_range(&m, &[], &c, true, 0..1, 0, &mut NoopSink).unwrap();
        let mut book = Book::<Money>::new(2, &c);
        // With zero equity execute prepares the actual maximum trim and step counts.
        book.execute(&m, &c, 1, None, None, &0, &205, &-125, &mut [5, -15], &mut [8, 11],
            &[], &mut vec![0, 1], &mut [true; 2], &mut 125, &mut 0, &mut BTreeMap::new(),
            &mut out, &mut NoopSink, true).unwrap();
        for (o, trim, steps) in [(&book.orders[0], 5, 1), (&book.orders[1], 15, 2)] {
            assert_eq!((o.trim, o.steps), (trim, steps));
            for den in [steps, 2, 7] {
                assert!(den >= 1);
                for num in 0..den {
                    let q = o.base(&10, &num, &den).unwrap();
                    assert_eq!(q, (steps * num / den) * 10);
                    assert!(q < trim);
                }
                assert_eq!(o.base(&10, &den, &den).unwrap(), trim);
            }
        }
    }

    #[test]
    fn new_holding_before_an_incumbent_keeps_inventory_sorted() {
        let m = market();
        let c = account();
        let mut out = run_range(&m, &[], &c, true, 0..1, 0, &mut NoopSink).unwrap();
        let mut held = vec![1];
        Book::<Money>::new(2, &c).execute(&m, &c, 1, None, Some(&segment(&[0.3, 0.22])), &100, &22, &22,
            &mut [0, 2], &mut [0, 11], &[], &mut held, &mut [false, true], &mut 78, &mut 0,
            &mut BTreeMap::new(), &mut out, &mut NoopSink, true).unwrap();
        assert_eq!(held, [0, 1]);
    }

    fn exit(sell: bool, price: Money) -> Order<Money> {
        Order { sell, opening: price, trim: 6, qty: 6, steps: 6, ..Order::default() }
    }

    #[test]
    fn force_finds_the_first_feasible_sale_across_tax_rounding() {
        let cfg = Config { sell_tax_bps: 1250, ..account() };
        let mut book = Book::new(2, &cfg);
        book.pending.push(0);
        book.orders[0] = exit(true, 3);
        // Equity 4 on a position worth 18: deficit 0.5 atom.
        assert_eq!([2, 3, 4].map(|q| book.orders[0].relief(&cfg, &q).unwrap()),
            [5000, 2500, 10000]);
        book.force(&cfg, &market(), 2, &5000, &1).unwrap();
        assert_eq!(book.orders[0].qty, 2);
    }

    #[test]
    fn force_continues_after_negative_incremental_relief() {
        let m = market();
        let cfg = Config { sell_tax_bps: 1250, ..account() };
        let mut book = Book::new(2, &cfg);
        book.pending = vec![0, 1];
        book.orders = vec![exit(false, 5), exit(true, 3)];
        assert!(salt(&m, 2, 1).as_bytes() < salt(&m, 2, 0).as_bytes());
        // At step 2 total relief is 35000. First sell S1 (−2500), then
        // cover S0 (+15000) to restore the required 45000.
        book.force(&cfg, &m, 2, &45000, &1).unwrap();
        let [buy, sell] = [&book.orders[0], &book.orders[1]];
        assert_eq!((buy.qty, sell.qty), (3, 3));
        assert_eq!(buy.relief(&cfg, &buy.qty).unwrap() + sell.relief(&cfg, &sell.qty).unwrap(), 47500);
    }

    #[test]
    fn flat_relief_search_exhaustion_never_replays_wide() {
        let n = 1_000_000;
        let cash = 7*n + 6;
        let cfg = Config { initial_cash_atoms: cash, max_weight_bps: 20000,
            both_side_fee_bps: 2500, ..account() };
        let prep = crate::Prepared { options: None, m: Arc::new(market()), borrow: Default::default(),
            spreads: Default::default(), volumes: Default::default(), groups: Default::default(), cache: Default::default(),
            features: Default::default(), limit: 0, prefix: String::new() };
        // The long's relief is zero for every quantity, but the rounding
        // bound admits 5000. Only the last step can cover the short (+3000).
        let weights = [(8*n + 4) as f64 / cash as f64, -16. / cash as f64, 0., 0.];
        let result = crate::run_plan(&prep, &[segment(&weights)], &cfg, true, 0..3, 0, false,
            || Ok(NoopSink), || -> Result<NoopSink> { panic!("unexpected WideInt retry") });
        let Err(EngineError::Runtime(message)) = result else { panic!("expected force limit") };
        assert!(message.contains("force") && message.contains("65536") && message.contains("day 2"));
    }

    #[test]
    fn oracle_blake3_vectors_match_the_rust_hash_and_trade_salt() {
        assert_eq!(blake3::hash(b"").to_hex().as_str(),
            "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262");
        assert_eq!(blake3::hash(&(0..64).collect::<Vec<u8>>()).to_hex().as_str(),
            "4eed7141ea4a5cd4b788606bd23f46e212af9cacebacdc7d1f4c6dc7f2511b98");
        for (day, symbol, expected) in [
            (2_i64, "S0", "d5b2d17c365767a0003a4a2b7eca2f1ec00f40c2d53fe4954a957e60d109fa8b"),
            (2_i64, "S1", "68350fd25f7da6934c4f7f664c1f6762213b35a705a031b544193f761954efe3"),
            (20004_i64, "S2", "0d50b39dab256612d6314b15ed5d337b01d80ec65e2abf2d728adf35de7662da"),
            (-1_i64, "BRK.B", "9a0a5cdecfa66bc785cf67408bf8b220bee9d77e3d4e00d33d2faa85dcf2cd18"),
        ] {
            let msg = [day.to_le_bytes().as_slice(), symbol.as_bytes()].concat();
            let digest = blake3::hash(&msg);
            assert_eq!(digest.to_hex().as_str(), expected);
            assert_eq!(crate::factor::salt_key(day, symbol), digest);
        }
    }
}
