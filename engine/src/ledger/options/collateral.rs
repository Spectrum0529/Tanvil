//! Listed US options, strategy-based requirements under FINRA 4210(f)(2).
use super::*;

#[derive(Default)]
pub(super) struct Security {
    pub(super) cash: Money,
    covered: Money,
    pub(super) called: Money,
    pub(super) shares: BTreeMap<usize, Money>,
    pub(super) uncovered: i64,
}

// The initial-margin saving reduces funding needs, never the liability
// charged to NAV or the equity used by the single-name weight limit.
#[derive(Clone,Copy,Default)]
pub(super) struct Reserve {
    pub(super) due: Money,
    pub(super) full: Money,
}

impl Reserve {
    pub(super) fn replace(self, old: Self, new: Self) -> Result<Self> {
        Ok(Self { due:add(&self.due,&(new.due-old.due))?, full:add(&self.full,&(new.full-old.full))? })
    }
}

impl Security {
    pub(super) fn initial(&self, c: &Config) -> Result<Reserve> {
        let full = self.charge(c.initial_margin_bps.is_some())?;
        let saving = mul(&self.called,&Money::from(c.initial_margin_bps.unwrap_or(0)))?/BASIS;
        Ok(Reserve { due:full-saving,full })
    }

    // Stock collateral remains encumbered by its short option. Never add its
    // liability back to margin equity, even before the day's first option quote.
    pub(super) fn charge(&self, margin: bool) -> Result<Money> {
        if margin { add(&self.cash,&self.covered) } else { Ok(self.cash) }
    }
}

// Sweep piecewise affine P&L on an integer grid, including both sides of
// exercise jumps. FINRA uses continuous intrinsic, sizing uses the OCC cutoff.
#[derive(Default)]
pub(super) struct Payoff {
    value: Money,
    slope: Money,
    jumps: BTreeMap<Money,(Money,Money)>,
}

impl Payoff {
    pub(super) fn leg(&mut self, c: &Contract, v: Terms, qty: Money, exercise: bool) -> Result<()> {
        let strike = -v.delivery(0);
        let (step,min) = if exercise { (v.shares as Money,v.exercise_threshold(c.cash_settled)) } else { (1,1) };
        let slope = step*qty;
        let edge = if c.put {
            if strike<min { return Ok(()); }
            accumulate(&mut self.value,mul(&strike,&qty)?)?;
            accumulate(&mut self.slope,-slope)?;
            (strike-min)/step+1
        } else if strike<=-min {
            // Cash alone triggers this call even at spot zero.
            accumulate(&mut self.value,mul(&-strike,&qty)?)?;
            return accumulate(&mut self.slope,slope);
        } else { (strike+min+step-1)/step };
        let (change,jump) = self.jumps.entry(edge).or_default();
        accumulate(change,slope)?;
        accumulate(jump,mul(&(edge*step-strike),&qty)?)
    }

    pub(super) fn loss(mut self, trace: &mut impl FnMut(i64)) -> Result<Option<Money>> {
        let (mut prior,mut worst) = (0,self.value);
        for (k,(change,jump)) in self.jumps {
            accumulate(&mut self.value,mul(&self.slope,&(k-prior))?)?;
            worst = lesser(worst,sub(&self.value,&self.slope)?,trace);
            accumulate(&mut self.value,jump)?;
            worst = lesser(worst,self.value,trace);
            accumulate(&mut self.slope,change)?;
            prior = k;
        }
        Ok((self.slope>=0).then_some(sub(&0,&lesser(worst,0,trace))?))
    }
}

// (E) listed option value, OTM deduction, percentage floor and short put cap.
// A specified house haircut is an additional minimum, never a substitute.
fn single(c: &Contract, v: Terms, spot: i64, premium: Money, house: i64) -> Money {
    let stock = spot as Money*v.shares as Money;
    let strike = (-v.delivery(0)).max(0);
    let otm = if c.put { stock-strike } else { strike-stock };
    let ceil = |x: Money,bps: i64| (x*bps as Money+BASIS-1)/BASIS;
    let base = ceil(stock,if c.broad_index { 1500 } else { 2000 })-otm.max(0);
    let floor = ceil(if c.put { strike } else { stock },1000);
    let total = premium+base.max(floor).max(ceil(stock.max(strike),house));
    if c.put { total.min(strike) } else { total }
}

#[derive(Default)]
struct Bucket {
    payoff: Payoff,
    cap: Money,
    naked: [Vec<(i64,Money,Money)>;2],
}

impl Bucket {
    fn reserve(self, margin: bool, trace: &mut impl FnMut(i64)) -> Result<Money> {
        let loss = self.payoff.loss(trace)?.ok_or("unbounded spread")?;
        let mut cash = if margin { lesser(loss,self.cap,trace) } else { loss };
        let [mut calls,mut puts] = self.naked;
        // (G) Use the greater requirement, plus the opposite premium.
        while let (Some(a),Some(b)) = (calls.last_mut(),puts.last_mut()) {
            let n = lesser(a.0,b.0,trace);
            let paired = if a.1>=b.1 { a.1+b.2 } else { b.1+a.2 };
            accumulate(&mut cash,n as Money*paired)?;
            a.0 -= n;
            b.0 -= n;
            if a.0==0 { calls.pop(); }
            if b.0==0 { puts.pop(); }
        }
        for (n,cost,_) in calls.into_iter().chain(puts) { accumulate(&mut cash,n as Money*cost)?; }
        Ok(cash)
    }
}

// Trace the active pieces only when resizing a ticket. Between equal traces
// every allocation, payoff and funding shortfall is affine in buyback size.
// Ties matter because they exhaust both legs. Normal reserves pass a no-op.
fn lesser<T: Ord>(a: T, b: T, trace: &mut impl FnMut(i64)) -> T {
    trace(a.cmp(&b) as i64);
    a.min(b)
}

pub(super) fn minimize<K: Ord,T>(limit: i64, step: i64, mut check: impl FnMut(i64,&mut Vec<i64>)->Result<(K,T)>) -> Result<T> {
    let mut best = None;
    let mut remaining = margin::MAX_FORCE_SEARCH_NODES;
    let mut probe = |n| -> Result<_> {
        if remaining==0 { return Err(EngineError::Runtime("option funding search limit exceeded".into())); }
        remaining -= 1;
        let mut path = Vec::new();
        let (key,value) = check(n,&mut path)?;
        if best.as_ref().is_none_or(|(prior,_)| key<*prior) { best = Some((key,value)); }
        Ok((n,path))
    };
    // The lexicographic minimum on one affine interval is at an endpoint.
    // Split only across changes of protection, active loss or solvency.
    let mut ranges = Vec::new();
    for first in 0..step.min(limit+1) {
        let last = first+(limit-first)/step*step;
        let start = probe(first)?;
        if last>first { ranges.push((start,probe(last)?)); }
        while let Some((left,right)) = ranges.pop() {
            if left.0+step>=right.0 || left.1==right.1 { continue; }
            let mid = probe(left.0+(right.0-left.0)/step/2*step)?;
            ranges.push((mid.clone(),right));
            ranges.push((left,mid));
        }
    }
    Ok(best.unwrap().1)
}

impl Book<'_> {
    // Within each residue class, stock cover varies by whole deliverables.
    // Trace any remaining staircases exactly if the common period is large.
    pub(super) fn cover_step<M: MoneyOps>(&self, date: i64, shares: &M, ids: &[usize], fills: &[FillLeg]) -> (i64,i64) {
        if shares.is_zero() { return (1,1); }
        let size = |id: usize| self.chain.contracts[id].terms(date).unwrap().shares;
        let lot = fills.iter().map(|f| size(f.id)).fold(0,gcd);
        let mut unit = lot;
        for id in ids.iter().copied().filter(|id| self.held[id].qty<0).chain(fills.iter().filter(|f| f.ratio<0).map(|f| f.id)) {
            let n = size(id);
            let lcm = unit/gcd(unit,n)*n;
            if lcm/lot<=margin::MAX_FORCE_SEARCH_NODES.isqrt() as i64 { unit = lcm; }
        }
        (unit,unit/lot)
    }

    // At each executable tick use the same published marks as an ordinary order.
    // Stock unlocked by a buyback can reduce the next auction's deficit, never
    // the cash spent today. Keep the opening call and its relief in atom-bps.
    pub(super) fn liquidate<M: MoneyOps>(&mut self, ex: &mut Execution<M>, cl: &mut Clearing,
        gap: M, unlock: bool) -> Result<bool> {
        let margin = ex.c.initial_margin_bps.is_some();
        let track = margin && ex.day<ex.m.t;
        let date = ex.m.days[ex.day.min(ex.m.t-1)];
        let (mut groups,mut updates) = self.groups(ex,track);
        let mut orders = Vec::new();
        for &id in groups.values().flat_map(|g| &g.ids) {
            let qty = -self.held[&id].qty;
            if qty>0 {
                if let Some(o) = self.ticket(ex,&[(id,1)],qty,"margin_call",34201,ex.date*DAY+34200) {
                    orders.push(o);
                }
            }
        }
        orders.sort_unstable_by_key(|o| (o.at,o.fills[0].id));
        let Some(last) = orders.last().map(|o| o.at) else { return Ok(true); };
        if track { self.track_shares(ex,&mut groups,&mut updates,0); }
        let mut at = 0;
        let opening = std::mem::take(&mut self.locks);
        let mut failed = opening.uncovered>0 || gap>M::default();
        let bps = M::from(BASIS);
        for mut o in orders {
            if !failed { break; }
            if track && o.at!=at {
                at = o.at;
                if at==self.chain.closes[ex.day] { self.track_shares(ex,&mut groups,&mut updates,at); }
                self.refresh_margin(ex,&mut groups,cl,&mut updates,at,at<last)?;
            }
            let f = &o.fills[0];
            let j = self.chain.contracts[f.id].underlying;
            let debit = f.price as Money*f.multiplier + self.rule.fee_atoms as Money*ex.c.spread_scale as Money;
            let price = |k:usize| groups.get(&k).filter(|g| g.spot>0).map(|g| g.spot);
            let rate = |j:usize| M::from(if ex.shares[j].is_negative() { ex.c.short_maintenance_margin_bps }
                                        else { ex.c.long_maintenance_margin_bps }.unwrap_or(0).into());
            let load = |s: &Security| -> Result<M> {
                let mut cost = mul(&M::from(s.charge(margin)?),&bps)?;
                if margin {
                    cost = sub(&cost,&mul(&M::from(s.called),&M::from(ex.c.long_maintenance_margin_bps.unwrap().into()))?)?;
                }
                if unlock {
                    for (&k,n) in &s.shares {
                        let mark = price(k).map_or_else(|| ex.marks[k].clone(),|p| M::from(p.into()));
                        cost = add(&cost,&mul(&mul(&M::from(n.abs()),&mark)?,&rate(k))?)?;
                    }
                }
                Ok(cost)
            };
            let mut base = add(&sub(&gap,&load(&opening)?)?,&mul(&M::from(cl.debits),&bps)?)?;
            if margin {
                for (&k,g) in &groups {
                    let q = &ex.shares[k];
                    if g.spot>0 && !q.is_zero() {
                        let delta = sub(&M::from(g.spot.into()),&ex.marks[k])?;
                        let change = sub(&mul(&margin::abs(q)?,&rate(k))?,&mul(q,&bps)?)?;
                        base = add(&base,&mul(&delta,&change)?)?;
                    }
                }
            }
            let mut p = self.held[&f.id].clone();
            p.premium = f.mid as Money*f.multiplier;
            let (unit,step) = self.cover_step(date,&ex.shares[j],&groups[&j].ids,&o.fills);
            let (n,locks,next) = minimize(o.size.min(o.requested),step,|n,path| {
                p.qty = n-o.requested;
                let trial = self.held.iter().filter(|(id,_)| **id!=f.id).chain(std::iter::once((&f.id,&p)));
                let locks = self.project(trial,ex.shares,|k| self.order_spot(ex,k,price(k).unwrap_or(0)),
                    date,margin,(unit,|branch| path.push(branch)))?;
                let cost = mul(&M::from(n as Money*debit),&bps)?;
                let residual = add(&base,&add(&cost,&load(&locks)?)?)?;
                let short = residual>M::default();
                path.push(i64::from(short));
                let key = (locks.uncovered,residual.max(M::default()),n);
                Ok((key,(n,locks,short)))
            })?;
            if n>0 {
                o.requested = n;
                self.execute(ex,&o,&mut Group::default(),cl,0)?;
            }
            failed = locks.uncovered>0 || next;
            self.locks = locks;
        }
        Ok(failed)
    }

    pub(super) fn security<'b,M: MoneyOps>(&self, positions: impl Iterator<Item=(&'b usize,&'b Position)> + Clone, shares: &[M],
        price: impl Fn(usize)->Result<i64>, date: i64, margin: bool) -> Result<Security> {
        self.project(positions,shares,price,date,margin,(0,|_| {}))
    }

    pub(super) fn project<'b,M: MoneyOps>(&self, positions: impl Iterator<Item=(&'b usize,&'b Position)> + Clone, shares: &[M],
        price: impl Fn(usize)->Result<i64>, date: i64, margin: bool, (unit,mut trace): (i64,impl FnMut(i64))) -> Result<Security> {
        let mut required = Security::default();
        let mut sold = positions.clone().filter(|(_,p)| p.qty<0);
        let Some(mut first) = sold.next() else { trace(0); return Ok(required); };
        // A single short needs neither an allocation nor a sort.
        let mut rest: Vec<_> = sold.collect();
        let shorts = if rest.is_empty() { std::slice::from_mut(&mut first) } else {
            rest.push(first);
            &mut rest[..]
        };
        trace(shorts.len() as i64);
        let cs = &self.chain.contracts;
        let mut longs: Vec<_> = positions.filter(|(_,p)| p.qty>0).map(|(&i,p)| (i,p.qty)).collect();
        let order = |i: usize| {
            let c = &cs[i];
            let k = c.terms(date).unwrap().strike;
            ((c.expiry,c.expiry_at),if c.put { -k } else { k },&c.id)
        };
        shorts.sort_unstable_by_key(|&(&i,_)| { let (t,k,id) = order(i); (std::cmp::Reverse(t),k,id) });
        longs.sort_unstable_by_key(|&(i,_)| (cs[i].underlying,order(i)));
        let mut buckets = BTreeMap::new();
        for &(&id,p) in shorts.iter() {
            let c = &cs[id];
            let j = c.underlying;
            let v = c.terms(date).unwrap();
            let key = |c: &Contract,v: Terms| (c.cash_settled,c.european,c.broad_index,c.lag,v.shares,v.multiplier,v.cash);
            let bucket = (j,c.expiry,c.expiry_at,key(c,v));
            let spot = match p.expiry_spot { Some(p) => p, None => price(j)? };
            // A carried mark may predate a gap. Floor each short once, before pairing.
            let side = if c.put { -1 } else { 1 };
            let intrinsic = (side*v.delivery(spot)).max(0);
            let premium = p.premium.max(intrinsic);
            let naked = if margin { single(c,v,spot,premium,self.rule.naked_margin_bps) } else { 0 };
            let mut left = -p.qty;
            // Match scarce later protection once. Calendar legs cannot net
            // losses from a different expiry against a same-day wing.
            let start = longs.partition_point(|&(i,_)| cs[i].underlying<j);
            for (i,available) in &mut longs[start..] {
                if left==0 || cs[*i].underlying!=j { break; }
                let h = &cs[*i];
                let u = h.terms(date).unwrap();
                if *available==0 || h.put!=c.put || key(h,u)!=key(c,v) || h.expiry<c.expiry
                    || h.expiry==c.expiry && h.expiry_at!=c.expiry_at
                    || h.expiry>c.expiry && (!margin || h.european && !h.cash_settled) { continue; }
                let n = lesser(left,*available,&mut trace);
                let width = if c.put { v.strike-u.strike } else { u.strike-v.strike };
                if h.expiry>c.expiry {
                    let risk = width.max(0) as Money*v.multiplier as Money;
                    accumulate(&mut required.cash,n as Money*if margin && spot>0 { risk.min(naked) } else { risk })?;
                } else if margin || width>0 {
                    // Cash requires paid-for debit spreads. Never borrow
                    // against their upside to secure an independent sale.
                    let b = buckets.entry(bucket).or_insert_with(Bucket::default);
                    b.payoff.leg(c,v,-(n as Money),false)?;
                    b.payoff.leg(h,u,n as Money,false)?;
                    let limit = if spot>0 { naked } else { width.max(0) as Money*v.multiplier as Money };
                    accumulate(&mut b.cap,n as Money*limit)?;
                }
                *available -= n;
                left -= n;
            }
            // (I) Delivery must close a real stock position in the right direction.
            if left>0 && !c.cash_settled && v.delivery(0)<=0 && shares[j].is_negative()==c.put && !shares[j].is_zero() {
                let used = required.shares.entry(j).or_default();
                let lot = v.shares as Money;
                let demand = add(&used.abs(),&(left as Money*lot))?;
                let held = margin::abs(&shares[j])?.min(M::from(demand));
                let n = (held.as_i128().ok_or_else(|| overflow("cover"))?-used.abs()).max(0)/lot;
                // A partial share cover is a staircase when deliverable sizes differ.
                trace(if n==left as Money { -1 } else if unit%v.shares==0 { -2 } else { n as i64 });
                *used += side*n*lot;
                if margin {
                    let liability = (premium-p.opening_credit).max(0);
                    accumulate(&mut required.covered,n*liability)?;
                    // An unsettled credit already offsetting liability cannot fund another opening.
                    if !c.put { accumulate(&mut required.called,n*intrinsic.min(liability))?; }
                }
                left -= n as i64;
            }
            if left==0 { continue; }
            if self.rule.allow_naked && spot>0 {
                let b = buckets.entry(bucket).or_insert_with(Bucket::default);
                b.naked[c.put as usize].push((left,naked,premium));
            } else if c.put && !self.rule.allow_naked {
                accumulate(&mut required.cash,left as Money*(-v.delivery(0)).max(0))?;
            } else {
                required.uncovered += left;
                accumulate(&mut required.covered,left as Money*premium)?;
            }
        }
        for b in buckets.into_values() { accumulate(&mut required.cash,b.reserve(margin,&mut trace)?)?; }
        Ok(required)
    }
}
