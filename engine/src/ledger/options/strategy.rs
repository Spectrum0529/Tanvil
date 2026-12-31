//! Slots have independent exit clocks. Funding and collateral are shared across all slots.
use super::*;
use screen::{Candidate, Filter};

use std::borrow::Cow;

pub(super) type Queue = BTreeMap<(i64,bool,usize,usize,usize),Ticket>;
pub(super) type Updates = std::collections::BTreeSet<(i64,usize)>;

pub(super) struct Execution<'a,M> {
    pub m: &'a MarketBuffer,
    pub day: usize,
    pub delist: &'a Delistings,
    pub date: i64,
    pub c: &'a Config,
    pub marks: &'a mut [M],
    pub shares: &'a mut [M],
    pub sides: &'a [i8],
    pub prices: &'a [i64],
    pub balance: M,
}

impl Group {
    // Frozen claims remain in ids for every collateral projection.
    pub(super) fn trading(&self) -> &[usize] { &self.ids[self.claims..] }

    // Reprice stock credit without overwriting stock-ledger marks or accepting a late, older observation.
    pub(super) fn reprice<M: MoneyOps>(&mut self, ex: &mut Execution<M>, j: usize, at: i64, spot: i64) -> Result<()> {
        if spot<=0 || at<self.spot_at { return Ok(()); }
        if let Some(initial) = ex.c.initial_margin_bps {
            let value = |px: i64| credit(&ex.shares[j],&M::from(px.into()),initial);
            if !ex.shares[j].is_zero() && self.spot!=spot {
                let prior = if self.spot>0 { value(self.spot)? } else { credit(&ex.shares[j],&ex.marks[j],initial)? };
                ex.balance = add(&ex.balance,&sub(&value(spot)?,&prior)?)?;
            }
        }
        self.spot = spot;
        self.spot_at = at;
        Ok(())
    }
}

impl Rule {
    fn stops(&self) -> bool { self.stop_loss_bps.is_some() || self.take_profit_bps.is_some() }
    fn intraday_stops(&self) -> bool { self.entry_at.is_some() && self.stops() }

    fn eligible(&self, c: &Contract, q: Quote, obs: Observed, at: i64) -> bool {
        if !q.live() || self.entry_at.is_some() && (q.spot<=0 || q.at<34200) || self.max_age.is_some_and(|age| at-q.at>age)
            || self.max_spread_bps.is_some_and(|max| (q.ask-q.bid) as Money*20000 > (q.ask+q.bid) as Money*max as Money) {
            return false;
        }
        let observed = |field: usize| obs[field-5].and_then(|i| c.observations[i].3[field]).unwrap_or(-1.);
        self.min_volume.is_none_or(|n| observed(6)>=n as f64)
            && self.min_open_interest.is_none_or(|n| observed(7)>=n as f64)
    }
}

impl Book<'_> {
    fn choose<'a,M: MoneyOps>(&self, ex: &Execution<M>, (j,slot): (usize,usize), (day,at): (usize,i64),
        rows: &[&Candidate], taken: &BTreeMap<(usize,i64),usize>, orders: &'a mut [(usize,i64);MAX_LEGS]) -> Option<&'a [(usize,i64)]> {
        let date = ex.m.days[day];
        let spot = if day==ex.day { 0 } else { ex.m.close_atoms[day*ex.m.n+j] };
        let earliest = if day==ex.day { at+1 } else { 34200 };
        let r = self.rule;
        let reserved = |c: &Contract| taken.get(&(j,c.expiry)).is_some_and(|&owner| owner!=slot);
        let mut count = 0;
        let mut snapshot = None;
        // Assignment of an adjusted put can leave less than one deliverable.
        // Missing call quotes must not turn a covered position into another put sale.
        let wheel_put = r.wheel && (ex.shares[j].is_zero() || rows.iter().filter_map(|item| {
            let c = &self.chain.contracts[item.q.id];
            if c.put || c.cash_settled || c.last_trade<ex.date*DAY+earliest { return None; }
            Some(c.terms(date)?.shares)
        }).min().is_some_and(|n| ex.shares[j]<M::from(n.into())));
        for leg in &r.legs {
            if r.wheel && leg.put!=Some(wheel_put) { continue; }
            let q = if let Some(id) = leg.id {
                let c = &self.chain.contracts[id];
                let (_,q) = self.chain.visible(self.chain.range(day,id),at)?;
                let obs = c.observation(self.since,date*DAY+at);
                if reserved(c) || !r.eligible(c,q,obs,at) || c.last_trade<ex.date*DAY+earliest { return None; }
                q
            } else {
                let mut best = None;
                let mut chosen = None;
                for item in rows {
                    let q = item.q;
                    let c = &self.chain.contracts[q.id];
                    let dte = c.expiry-date;
                    let distance = (dte-leg.dte?).abs();
                    if Some(c.put)!=leg.put || c.last_trade<ex.date*DAY+earliest || !r.eligible(c,q,item.obs,at)
                        || reserved(c)
                        || r.roll_dte.or(r.exit_dte).is_some_and(|cut| dte<=cut)
                        || r.dte_tolerance.is_some_and(|t| distance>t) || r.wheel && c.cash_settled { continue; }
                    let v = c.terms(date)?;
                    if r.wheel && !c.put && ex.shares[j]<M::from(v.shares.into()) { continue; }
                    let error = if let Some(target) = leg.delta {
                        let Some(d) = item.risk[1] else { continue };
                        (d-target).abs()
                    } else if let Some(k) = leg.strike_atoms {
                        (v.strike-k).abs() as f64
                    } else {
                        let price = if q.spot>0 { q.spot } else { spot };
                        if price<=0 { continue; }
                        let delivered = price as f64*v.shares as f64;
                        (-(v.delivery(0) as f64)/delivered-1.-leg.moneyness_bps? as f64/10000.).abs()
                    };
                    let key = (distance,c.expiry,error,v.strike,&c.id,q.id);
                    if best.is_none_or(|old| key<old) && !self.held.contains_key(&q.id) {
                        best = Some(key);
                        chosen = Some(q);
                    }
                }
                chosen?
            };
            if r.entry_at.is_some() && *snapshot.get_or_insert((q.at,q.spot)) != (q.at,q.spot) {
                return None;
            }
            let id = q.id;
            if orders[..count].iter().any(|&(other,_)| other==id) || self.held.contains_key(&id) { return None; }
            orders[count] = (id,leg.quantity);
            count += 1;
        }
        (count!=0).then_some(&orders[..count])
    }

    // An intraday cash expiry leaves a claim in the same slot until settlement.
    fn live_leg(&self, id: usize, slot: usize, date: i64, at: i64) -> bool {
        self.held[&id].slot==slot && !self.chain.contracts[id].pending(date,at)
    }

    fn batch<'a>(&self, ids: &'a [usize], slot: usize, date: i64, at: i64) -> Cow<'a,[usize]> {
        // Borrow a contiguous tranche. Contract IDs of different slots may interleave.
        let same = |&id: &usize| self.live_leg(id,slot,date,at);
        let mut runs = ids.split(|id| !same(id)).filter(|s| !s.is_empty());
        let first = runs.next().unwrap_or_default();
        if runs.next().is_none() { Cow::Borrowed(first) } else { Cow::Owned(ids.iter().copied().filter(same).collect()) }
    }

    fn timed_exit(&self, ids: &[usize], date: i64, day: usize) -> Option<&'static str> {
        let r = self.rule;
        // Apply precedence to the whole tranche. A later expiry listed
        // first cannot turn another leg's roll into a holding-period exit.
        if r.exit_dte.or(r.roll_dte).is_some_and(|n| ids.iter().any(|&id| self.chain.contracts[id].expiry-date<=n)) {
            return Some(if r.roll_dte.is_some() { "roll" } else { "exit_dte" });
        }
        if r.hold_days.is_some_and(|n| ids.iter().any(|id| day-self.held[id].opened>=n)) { return Some("holding_period"); }
        None
    }

    fn exit_reason(&self, m: &MarketBuffer, date: i64, day: usize, j: usize, unselected: bool, ids: &[usize]) -> Option<&'static str> {
        let r = self.rule;
        if !self.repair.is_empty() && self.repair.contains(&(j,self.held[&ids[0]].slot)) { return Some("repair"); }
        if unselected { return Some("unselected"); }
        if let Some(reason) = self.timed_exit(ids,date,day) { return Some(reason); }
        if r.intraday_stops() {
            // An opening retry needs a common final quote after the last fill.
            // Notices and stale marks belong to NAV, not to the intraday path.
            return self.chain.snapshots::<_,true>(day-1,ids.iter().copied(),self.first_stop(day-1,ids),true,true,
                |quotes| self.quote_stop(m,day-1,quotes,true));
        }
        // A split can round the per-contract reserve up. The prior close's signed total is exact.
        self.threshold(self.positions(ids).map(|(_,p)| (p.entry,p.value)))
    }

    fn first_stop(&self, day: usize, ids: &[usize]) -> i64 {
        ids.iter().map(|id| self.held[id].filled_at).filter(|&(d,_)| d==day)
            .map(|(_,at)| at+1).max().unwrap_or(34200)
    }

    fn quote_stop(&self, m: &MarketBuffer, day: usize, quotes: &[Quote], previous: bool) -> Option<&'static str> {
        self.threshold(quotes.iter().map(|q| {
            let c = &self.chain.contracts[q.id];
            let p = &self.held[&q.id];
            // reserve() already checked and applied the overnight ratio.
            let qty = if previous { p.qty/c.ratio(m,day+1).unwrap() } else { p.qty };
            let terms = c.terms(m.days[day]).unwrap();
            (p.entry,qty as Money*q.mid() as Money*terms.multiplier as Money)
        }))
    }

    fn threshold(&self, marks: impl Iterator<Item=(Money,Money)>) -> Option<&'static str> {
        let r = self.rule;
        if !r.stops() { return None; }
        let (mut basis,mut gain) = (0,0);
        for (entry,value) in marks {
            basis += entry;
            gain += value-entry;
        }
        // A zero-cost package has no return on premium. Compare whole and
        // fractional parts separately, so a large threshold cannot overflow.
        if basis == 0 { return None; }
        let basis = basis.abs();
        let reached = |n: i64, value: Money| value >= 0 &&
            (value / basis, value % basis * BASIS) >= (n as Money / BASIS, n as Money % BASIS * basis);
        if r.take_profit_bps.is_some_and(|n| reached(n,gain)) { return Some("take_profit"); }
        if r.stop_loss_bps.is_some_and(|n| reached(n,-gain)) { return Some("stop_loss"); }
        None
    }

    fn cash_deadline(&self, id: usize, date: i64) -> i64 {
        let c = &self.chain.contracts[id];
        if c.cash_settled && c.expiry==date { c.expiry_at } else { DAY }
    }

    fn after_claims<M: MoneyOps>(&self, ex: &Execution<M>, ids: impl Iterator<Item=usize>) -> Option<i64> {
        let end = ids.map(|id| self.cash_deadline(id,ex.date)).max()?;
        (ex.day!=ex.m.t && end<self.chain.closes[ex.day]).then_some(end+1)
    }

    // A cash claim stays on the ledger after expiry but no longer trades.
    fn remaining<M: MoneyOps>(&self, ex: &Execution<M>, ids: &[usize]) -> Option<(i64,Vec<usize>)> {
        if ex.day==ex.m.t || ids.len()<2 { return None; }
        let end = ids.iter().map(|&id| self.cash_deadline(id,ex.date)).min()?;
        if end>=self.chain.closes[ex.day] { return None; }
        let live = ids.iter().copied().filter(|&id| self.cash_deadline(id,ex.date)>end).collect();
        Some((end,live))
    }

    fn intraday_exit<M: MoneyOps>(&mut self, ex: &Execution<M>, ids: &[usize]) -> Option<(&'static str,i64,i64)> {
        let r = self.rule;
        if ids.is_empty() || ex.day==ex.m.t || !r.intraday_stops() {
            return None;
        }
        let earliest = self.first_stop(ex.day,ids);
        let mut observed = false;
        let hit = self.monitor(ex,ids,earliest,&mut observed);
        if !observed { self.journal.gaps += 1; }
        hit
    }

    fn monitor<M: MoneyOps>(&self, ex: &Execution<M>, ids: &[usize], earliest: i64, observed: &mut bool)
        -> Option<(&'static str,i64,i64)> {
        let remaining = self.remaining(ex,ids);
        let mut later = None;
        let hit = self.chain.snapshots::<_,true>(ex.day,ids.iter().copied(),earliest,false,true,|quotes| {
            let t = quotes.iter().map(|q| q.known).max()?;
            if remaining.as_ref().is_some_and(|(end,_)| t>=*end) { return None; }
            if t>quotes[0].at {
                // A later observation may already have superseded a delayed quote.
                // Scan each stream once, allocating only for delayed feeds.
                let streams = later.get_or_insert_with(|| ids.iter().map(|&id| self.chain.publications(ex.day,id)).collect::<Vec<_>>());
                for stream in streams {
                    while stream.last().is_some_and(|&i| self.chain.row(i).at<=quotes[0].at) { stream.pop(); }
                    if stream.last().is_some_and(|&i| self.chain.row(i).known<=t) { return None; }
                }
            }
            *observed = true;
            self.quote_stop(ex.m,ex.day,quotes,false).map(|reason| (reason,t+1,ex.date*DAY+t))
        });
        hit.or_else(|| {
            let (end,live) = remaining?;
            if live.is_empty() { return None; }
            self.monitor(ex,&live,earliest.max(end+1),observed)
        })
    }

    // A replacement must wait for every exit or intraday cash expiry.
    fn close_group<M: MoneyOps>(&mut self, ex: &Execution<M>, j: usize, ids: &[usize],
        (reason,earliest,decision): (&'static str,i64,i64), queue: &mut Queue) -> Result<Option<i64>> {
        let mut buffer = [(0,0);MAX_LEGS];
        let legs = buffer.get_mut(..ids.len()).ok_or("too many live option legs in slot")?;
        let slot = self.held[ids.first().ok_or("empty option exit")?].slot;
        if self.rule.execution=="legged" && ids.len()>1 {
            let mut tickets = Vec::with_capacity(ids.len());
            let mut ready = Some(earliest);
            for &id in ids {
                let qty = self.held[&id].qty;
                let ticket = self.ticket(ex,&[(id,-qty.signum())],qty.abs(),reason,earliest,decision);
                if ticket.as_ref().is_none_or(|o| o.size<o.requested) {
                    let wait = self.after_claims(ex,std::iter::once(id));
                    if ticket.is_none() && wait.is_none() { self.journal.rejected += 1; }
                    ready = ready.zip(wait).map(|(a,b)| a.max(b));
                }
                if let Some(o) = ticket {
                    ready = ready.map(|t| t.max(o.at));
                    tickets.push(o);
                }
            }
            if tickets.is_empty() { return Ok(None); }
            // Ties cover shorts before releasing protection. Each pays separately.
            tickets.sort_unstable_by_key(|o| (o.at,o.fills[0].ratio<0,&self.chain.contracts[o.fills[0].id].id));
            for (n,o) in tickets.into_iter().enumerate() { queue.insert((o.at,false,j,slot,n),o); }
            return Ok(ready);
        }
        let units = ids.iter().map(|id| self.held[id].qty.abs()).fold(0,gcd);
        for (leg,&id) in legs.iter_mut().zip(ids) { *leg = (id,-self.held[&id].qty/units); }
        let Some(o) = self.ticket(ex,legs,units,reason,earliest,decision) else {
            if let Some((end,live)) = self.remaining(ex,ids) {
                if live.is_empty() { return Ok(None); }
                let time = (reason,earliest.max(end+1),decision.max(ex.date*DAY+end));
                return self.close_group(ex,j,&live,time,queue);
            }
            self.journal.rejected += 1;
            return Ok(None);
        };
        let ready = if o.size>=o.requested { Some(o.at) } else { self.after_claims(ex,ids.iter().copied()) };
        queue.insert((o.at,false,j,slot,0),o);
        Ok(ready)
    }

    // An unfunded close can leave more than the quoted depth implied.
    // Keep the signal's contracts, but rematch after the last claim freezes.
    fn delay_roll<M: MoneyOps>(&mut self, ex: &Execution<M>, queue: &mut Queue, j: usize, slot: usize, active: bool) {
        let Some(&key) = queue.keys().find(|&&(_,open,k,s,_)| open && (k,s)==(j,slot)) else { return };
        let wait = self.after_claims(ex,self.fills.iter().map(|f| f.id));
        let Some(at) = wait.filter(|_| active || queue.keys().any(|&(_,open,k,s,_)| !open && (k,s)==(j,slot))) else {
            queue.remove(&key);
            return;
        };
        if key.0<at {
            let old = queue.remove(&key).unwrap();
            let legs: Vec<_> = old.fills.iter().map(|f| (f.id,f.ratio)).chain(old.rest).collect();
            if let Some(next) = self.ticket(ex,&legs,old.requested,"entry",at,old.decision) {
                queue.insert((next.at,true,j,slot,0),next);
            } else { self.journal.rejected += 1; }
        }
    }

    fn group_cash<M: MoneyOps>(&self, ex: &Execution<M>, group: &Group) -> Result<Reserve> {
        self.security(self.positions(&group.ids),ex.shares,
            |j| self.order_spot(ex,j,group.spot),
            ex.m.days[ex.day.min(ex.m.t-1)],ex.c.initial_margin_bps.is_some())?.initial(ex.c)
    }

    pub(super) fn update_reserve<M: MoneyOps>(&self, ex: &Execution<M>, group: &mut Group, cl: &mut Clearing) -> Result<()> {
        let cash = self.group_cash(ex,group)?;
        cl.reserved = cl.reserved.replace(group.reserved,cash)?;
        group.reserved = cash;
        Ok(())
    }

    // Advance each relevant underlying once in publication order. Option premiums
    // are contract-specific and a late observation cannot undo a newer mark.
    pub(super) fn refresh_margin<M: MoneyOps>(&mut self, ex: &mut Execution<M>, groups: &mut BTreeMap<usize,Group>,
        cl: &mut Clearing, updates: &mut Updates, at: i64, more: bool) -> Result<()> {
        while updates.first().is_some_and(|&(t,_)| t<=at) {
            let (_,j) = updates.pop_first().unwrap();
            let Some(group) = groups.get_mut(&j) else { continue };
            let chain = self.chain;
            let price = |i| chain.row(i);
            // Drain from the back in publication order. The newest observation
            // wins a tie, before a superseded premium can affect a withdrawal.
            let order = |&i: &usize| { let q = price(i); (std::cmp::Reverse(q.known),q.at) };
            let mut update = |q: &Quote, buffer: Option<(usize,&mut Vec<usize>)>| {
                let c = &chain.contracts[q.id];
                if let Some(p) = self.held.get_mut(&q.id) {
                    if p.qty<0 && q.at>p.premium_at && (ex.date,q.known)<=(c.expiry,c.expiry_at) {
                        if let Some((i,rows)) = buffer {
                            if q.known!=q.at || !rows.is_empty() { rows.push(i); return; }
                        }
                        // A withdrawal retires older updates without releasing collateral.
                        if q.live() { p.premium = q.mid() as Money*c.terms(ex.date).unwrap().multiplier as Money; }
                        p.premium_at = q.at;
                    }
                }
            };
            let prior = (group.spot_at,group.spot);
            let (t,spot) = if let Some(path) = &mut group.pending {
                let start = path.partition_point(|&i| price(i).known>at);
                Chain::stock_spot(prior,path.drain(start..).rev().map(price).inspect(|q| update(q,None)))?
            } else {
                let mut path = Vec::new();
                let mut delayed = Vec::new();
                let runs = chain.by_stock.get(&j).map_or(&[][..],Vec::as_slice);
                let visible = chain.stock_ranges(ex.day,runs).flatten().filter_map(|i| {
                    let q = price(i);
                    if q.known<=at { update(&q,Some((i,&mut delayed))); Some(q) }
                    else { if more { path.push(i); } None }
                });
                let spot = Chain::stock_spot(prior,visible)?;
                delayed.sort_unstable_by_key(order);
                for i in delayed.into_iter().rev() { update(&price(i),None); }
                path.sort_unstable_by_key(order);
                group.pending = Some(path);
                spot
            };
            let price_at_close = at==chain.closes[ex.day] && t<at;
            let close = if price_at_close { ex.m.close_atoms[ex.day*ex.m.n+j] } else { 0 };
            let (t,spot) = if close>0 { (at,close) } else { (t,spot) };
            group.reprice(ex,j,t,spot)?;
            if let Some(&i) = group.pending.as_ref().and_then(|p| p.last()) { updates.insert((price(i).known,j)); }
            if !group.ids.is_empty() {
                for &id in &group.ids {
                    let p = self.held.get_mut(&id).unwrap();
                    if p.qty<0 && p.expiry_spot.is_none() {
                        p.expiry_spot = chain.fixing(ex.m,ex.day,at,id,self.since)?;
                    }
                }
                self.update_reserve(ex,group,cl)?;
            }
        }
        Ok(())
    }

    pub(super) fn groups<M: MoneyOps>(&mut self, ex: &Execution<M>, track: bool) -> (BTreeMap<usize,Group>,Updates) {
        let mut groups = std::mem::take(&mut self.group_buf);
        let mut updates = Updates::new();
        // Pending cash claims retain their reserve and value, but cannot join a new exit ticket.
        for (&id,p) in &self.held {
            let c = &self.chain.contracts[id];
            let group = groups.entry(c.underlying).or_default();
            if c.pending(ex.date,34200) {
                group.ids.insert(group.claims,id);
                group.claims += 1;
                continue;
            }
            group.ids.push(id);
            group.slots |= 1<<p.slot;
            if track && c.cash_settled && c.expiry==ex.date { updates.insert((c.expiry_at,c.underlying)); }
        }
        // A fixed cash strategy can reuse its empty ID buffer between round trips.
        // Both margin and hedge clocks use group membership as a subscription.
        let reusable = self.rule.underlying.filter(|_| !track && self.rule.hedge_band.is_none());
        groups.retain(|&j,g| !g.ids.is_empty() || reusable==Some(j));
        (groups,updates)
    }

    pub(super) fn track_shares<M: MoneyOps>(&self, ex: &Execution<M>, groups: &mut BTreeMap<usize,Group>,
        updates: &mut Updates, at: i64) {
        if at==0 {
            for &j in self.chain.by_stock.keys() {
                if !ex.shares[j].is_zero() || groups.contains_key(&j) {
                    groups.entry(j).or_default();
                    updates.insert((0,j));
                }
            }
        } else {
            for (k,qty) in ex.shares.iter().enumerate() {
                if !qty.is_zero() { groups.entry(k).or_default(); }
            }
            updates.extend(groups.keys().map(|&k| (at,k)));
        }
    }

    pub(super) fn manage<M: MoneyOps,S: LedgerSink<M>>(&mut self, ex: &mut Execution<M>, segment: &TargetSegment, cl: &mut Clearing,
        out: &mut Outcome<M>, mut hedge: Option<hedge::Hedge<M,S>>) -> Result<()> {
        let r = self.rule;
        let day = ex.day-1;
        let at = self.chain.closes[day];
        let date = ex.m.days[day];
        let offset = (day-segment.range.start)%segment.rebalance_every;
        let rebalance = offset==0;
        let track = ex.c.initial_margin_bps.is_some() && ex.day<ex.m.t;
        let (mut groups,mut updates) = self.groups(ex,track);
        let total = self.locks.initial(ex.c)?;
        let mut picked = Vec::new();
        let owns = |j: usize| if r.stock { !ex.shares[j].is_zero() } else { groups.get(&j).is_some_and(|g| g.slots!=0) };
        let names: &[usize] = if r.hedge_underlying.is_some() {
            if ex.shares.iter().any(|n| !n.is_zero()) { r.hedge_underlying.as_slice() } else { &[] }
        } else if segment.ranked_overlay() || matches!(segment.rows,Targets::Dense(_)) {
            // A covered short can prevent a stock exit. Do not mistake locked
            // inventory for a selection, or roll the lock after a sign change.
            let selected = |j: usize,n: &M| {
                if let Targets::Dense(w) = &segment.rows {
                    let target = w[(day-offset-segment.range.start)*ex.m.n+j];
                    target!=0. && (target<0.)==n.is_negative()
                } else {
                    let target = ex.sides[j];
                    target!=0 && (target<0)==n.is_negative()
                }
            };
            picked.extend(ex.shares.iter().enumerate().filter_map(|(j,n)| (!n.is_zero() && selected(j,n)).then_some(j)));
            &picked
        } else {
            let (_,Orders::Equal { selected,.. }) = segment.orders(day-offset,&[],ex.m.n,owns,&mut picked) else { unreachable!() };
            selected
        };
        let name_count = names.len();
        if ex.day==ex.m.t && r.entry_at.is_some() {
            for &j in names { self.journal.blocked.push((j,None,0,"intraday_path_required")); }
            return Ok(());
        }
        // Close before opening at equal timestamps, then use name and slot order.
        let mut queue = std::mem::take(&mut self.queue);
        self.signals.clear();
        let monitor = r.exit_dte.is_some() || r.roll_dte.is_some() || r.hold_days.is_some()
            || r.stops() || !self.repair.is_empty() || rebalance && r.exit_unselected;
        let tenor_date = if r.entry_at.is_some() { ex.date } else { date };
        for (&j,group) in &mut groups {
            if total.full!=0 {
                group.reserved = if group.ids.len()==self.held.len() { total } else { self.group_cash(ex,group)? };
                cl.reserved = cl.reserved.replace(Reserve::default(),group.reserved)?;
            }
            if !monitor { continue; }
            let selected = names.binary_search(&j).is_ok();
            let unselected = rebalance && r.exit_unselected && !selected;
            let mut slots = group.slots;
            // A date trigger on any leg closes its whole tranche. Inspect
            // the clocks once before collecting potentially interleaved legs.
            if slots.count_ones()>1 && !unselected && !r.stops() && self.repair.is_empty() {
                slots = group.trading().iter().filter(|&&id| self.timed_exit(&[id],tenor_date,ex.day).is_some())
                    .fold(0,|mask,id| mask | 1<<self.held[id].slot);
            }
            while slots!=0 {
                let slot = slots.trailing_zeros() as usize;
                slots &= slots-1;
                let ids = if group.slots.is_power_of_two() { Cow::Borrowed(group.trading()) } else { self.batch(group.trading(),slot,ex.date,34200) };
                let trigger = self.exit_reason(ex.m,tenor_date,ex.day,j,unselected,&ids)
                    .map(|reason| if r.entry_at.is_some() && matches!(reason,"roll"|"exit_dte") {
                        (reason,34201,ex.date*DAY+34200)
                    } else { (reason,34200,date*DAY+at) }).or_else(|| self.intraday_exit(ex,&ids));
                if let Some(t) = trigger {
                    let time = self.close_group(ex,j,&ids,t,&mut queue)?;
                    if selected && slot<r.tranches && t.0=="roll" && (time.is_some() || r.tranches>1) {
                        self.signals.push((j,slot,time,false));
                    }
                }
            }
        }
        if rebalance {
            for &j in names {
                if r.tranche_days.is_some_and(|gap| self.launched.get(&j).is_some_and(|last| ex.date-last<gap)) { continue; }
                let slots = groups.get(&j).map_or(0,|g| g.slots);
                if slots.count_ones() as usize>=r.tranches { continue; }
                let slot = slots.trailing_ones() as usize;
                self.signals.push((j,slot,Some(34200),r.tranches>1));
            }
        }
        if !self.signals.is_empty() {
            let signal = if r.entry_at.is_some() { ex.day } else { day };
            let cutoff = r.entry_at.unwrap_or(at);
            if r.entry_at.is_some() && cutoff>=self.chain.closes[signal] {
                self.journal.gaps += self.signals.len();
            } else {
                self.entries(ex,signal,cutoff,&mut queue,out);
            }
        }
        if let Some(h) = &mut hedge {
            for &j in h.held.iter() {
                if !ex.shares[j].is_zero() { groups.entry(j).or_default(); }
            }
            for (&j,g) in &groups {
                if !ex.delist.blocked(j) && (g.slots!=0 || !ex.shares[j].is_zero()) { h.watch(self.chain,ex.day,ex.date,j,34200); }
            }
        }
        if track && (!queue.is_empty() || hedge.is_some()) {
            self.track_shares(ex,&mut groups,&mut updates,0);
        }
        let mut allocated = sizing::Allocated::default();
        let mut partial = BTreeMap::new();
        let mut mark_close = track;
        loop {
            let option_at = queue.first_key_value().map_or(DAY,|(k,_)| k.0);
            let tick = hedge.as_ref().and_then(|h| h.ticks.first_key_value().map(|(k,_)| k.0));
            let at = option_at.min(tick.unwrap_or(DAY));
            if at==DAY { break; }
            // Index hedges can rely on credit from shares with no option chain.
            if mark_close && at==self.chain.closes[ex.day] {
                mark_close = false;
                self.track_shares(ex,&mut groups,&mut updates,at);
            }
            if at<option_at {
                self.refresh_margin(ex,&mut groups,cl,&mut updates,at,true)?;
                self.hedge_tick(ex,hedge.as_mut().unwrap(),cl,out,&mut groups)?;
                continue;
            }
            let ((_,opening,j,slot,_),mut order) = queue.pop_first().unwrap();
            // Do not let a later ticket subscribe an unowned name early.
            let fresh = track && !groups.contains_key(&j);
            if fresh {
                groups.insert(j,Group::default());
                if order.spot==0 { updates.insert((at,j)); }
                else { self.chain.quoted_spot(ex.day,j,at,0)?; }
            }
            let more = track && (hedge.is_some() || !queue.is_empty() || !order.rest.is_empty()
                || opening && r.intraday_stops());
            if track { self.refresh_margin(ex,&mut groups,cl,&mut updates,at,more)?; }
            let group = groups.entry(j).or_default();
            group.reprice(ex,j,at,order.spot)?;
            if opening && r.size_by!="fixed" {
                order.requested = self.size(ex,&order,j,name_count,out.nav.last().ok_or("missing sizing NAV")?,&mut allocated)?;
                if order.requested==0 || r.all_or_none && order.requested>order.size {
                    self.journal.rejected += 1;
                    self.journal.sizing_rejections += 1;
                    if ex.day==ex.m.t { self.journal.blocked.push((j,None,0,"sizing_unavailable")); }
                    continue;
                }
            }
            let occupied = |book: &Self, g: &Group| g.trading().iter().any(|&id| book.live_leg(id,slot,ex.date,at));
            let continuing = opening && occupied(self,group);
            if opening && !continuing {
                partial.remove(&(j,slot));
                // Freeze the previous generation's cash claims before reusing
                // its slot. They still collateralize, but cannot join a new exit.
                for i in group.claims..group.ids.len() {
                    if self.held[&group.ids[i]].slot==slot {
                        group.ids[group.claims..=i].rotate_right(1);
                        group.claims += 1;
                    }
                }
            }
            let units = self.execute(ex,&order,group,cl,slot)?;
            if opening && units!=0 {
                if order.launch { self.launched.insert(j,ex.date); }
                if r.size_by!="fixed" && queue.first_key_value().is_some_and(|(k,_)| k.0==at) {
                    self.charge_slot(ex,&mut allocated,j,order.fills.iter().map(|f| f.id))?;
                }
            }
            // A cash claim can change collateral at expiry even if the feed has ended.
            if more && opening && units!=0 {
                if fresh && order.spot>0 { updates.insert((at+1,j)); }
                for fill in &order.fills {
                    let end = self.cash_deadline(fill.id,ex.date);
                    if end<DAY { updates.insert((end,j)); }
                }
            }
            self.fills = order.fills; // Reuse the consumed ticket for the next match.
            if let Some(h) = hedge.as_mut().filter(|_| units!=0) {
                h.orders.remove(&j);
                if h.missing.remove(&j) && !opening { self.journal.gaps += 1; }
                if !group.trading().is_empty() || !ex.shares[j].is_zero() {
                    h.watch(self.chain,ex.day,ex.date,j,at);
                }
            }
            if !opening {
                if !group.trading().iter().any(|id| self.held[id].slot==slot) {
                    self.repair.remove(&(j,slot));
                    partial.remove(&(j,slot));
                } else if units!=0 && r.execution=="legged" {
                    // Equal reductions across every live leg preserve a complete
                    // smaller position, even with unequal contract ratios.
                    let d = gcd(units,order.requested);
                    let fraction = (units<order.requested).then_some((units/d,order.requested/d));
                    let (common,count) = partial.entry((j,slot)).or_insert((fraction,0));
                    if *common!=fraction { *common = None; }
                    *count += 1;
                }
                if group.ids.is_empty() && ex.shares[j].is_zero() && (!queue.is_empty() || hedge.is_some()) { groups.remove(&j); }
                if units!=order.requested {
                    if order.reason=="roll" {
                        self.delay_roll(ex,&mut queue,j,slot,units!=0 || partial.contains_key(&(j,slot)));
                    }
                    self.journal.rejected += 1;
                }
                continue;
            }
            if units!=0 && (!continuing || units==order.requested) {
                if order.rest.is_empty() {
                    if !r.intraday_stops() { continue; }
                    let ids = self.batch(group.trading(),slot,ex.date,at);
                    if let Some(t) = self.intraday_exit(ex,&ids) {
                        self.close_group(ex,j,&ids,t,&mut queue)?;
                    }
                    continue;
                }
                if let Some(next) = self.ticket(ex,&order.rest,units,"entry",at+1,order.decision) {
                    queue.insert((next.at,true,j,slot,0),next);
                    continue;
                }
            }
            self.journal.rejected += 1;
            if occupied(self,group) {
                self.journal.broken += 1;
                self.repair.insert((j,slot));
            } else if group.ids.is_empty() && ex.shares[j].is_zero() { groups.remove(&j); }
        }
        debug_assert!(queue.is_empty());
        self.queue = queue; // Reuse the empty leaf across sessions.
        for ((j,slot),(common,count)) in partial {
            let mut live = 0;
            let mut expired = false;
            for &id in groups[&j].trading() {
                if self.held[&id].slot!=slot { continue; }
                if self.cash_deadline(id,ex.date)==DAY { live += 1; } else { expired = true; }
            }
            if live>0 && (expired || common.is_none() || count!=live)
                && self.repair.insert((j,slot)) { self.journal.broken += 1; }
        }
        // Reuse only the table and id buffers. Discard all intraday prices and pending quotes.
        for group in groups.values_mut() {
            group.ids.clear();
            *group = Group { ids: std::mem::take(&mut group.ids), ..Group::default() };
        }
        self.group_buf = groups;
        if let Some(h) = hedge {
            self.journal.hedge_rejections += h.orders.len();
            self.journal.gaps += h.missing.len();
        }
        Ok(())
    }

    fn entries<M: MoneyOps>(&mut self, ex: &Execution<M>, signal: usize, at: i64,
        queue: &mut Queue, out: &mut Outcome<M>) {
        let r = self.rule;
        let day = ex.day-1;
        let decision = ex.m.days[signal]*DAY+at;
        let fixed = r.hedge_underlying.or(r.underlying);
        let mut by_name = BTreeMap::<usize,Vec<&Candidate>>::new();
        let mut offsets = Vec::new();
        let mut refs = Vec::new();
        let rows;
        if r.legs.iter().any(|leg| leg.id.is_none()) {
            let risk = if r.legs.iter().all(|x| x.delta.is_none()) { 0 } else if r.risk_source=="external" { 2 } else { 1 };
            let f = Filter { underlying:fixed,max_dte:36500,max_age:r.max_age,risk,..Filter::default() };
            rows = self.chain.screen(ex.m,signal,at,&f,self.since,false);
            self.journal.screened += rows.len();
            let name = |item: &Candidate| self.chain.contracts[item.q.id].underlying;
            if fixed.is_some() {
                refs.extend(&rows);
            } else if rows.len()>=ex.m.n {
                // Count into one buffer. Filling backwards turns end offsets
                // into starts and keeps the original contract order per name.
                offsets.resize(ex.m.n+1,0usize);
                for item in &rows { offsets[name(item)] += 1; }
                for j in 1..offsets.len() { offsets[j] += offsets[j-1]; }
                refs.extend(&rows);
                for item in rows.iter().rev() {
                    let start = &mut offsets[name(item)];
                    *start -= 1;
                    refs[*start] = item;
                }
            } else {
                for item in &rows { by_name.entry(name(item)).or_default().push(item); }
            }
        }
        let mut taken = BTreeMap::new();
        let expiry = |id: usize| { let c = &self.chain.contracts[id]; (c.underlying,c.expiry) };
        // After a fold lowers the limit, retiring slots keep their expiries
        // until they actually exit.
        if r.tranches>1 || self.held.values().any(|p| p.slot!=0) {
            taken.extend(self.held.iter().map(|(&id,p)| (expiry(id),p.slot)));
        }
        let mut orders = [(0,0);MAX_LEGS];
        let mut signalled = false;
        for index in 0..self.signals.len() {
            let (j,slot,earliest,launch) = self.signals[index];
            if ex.delist.blocked(j) {
                if earliest.is_none() { continue; }
                self.journal.rejected += 1;
                if ex.day==ex.m.t { self.journal.blocked.push((j,None,0,"delisted")); }
                continue;
            }
            let k = day*ex.m.n+j;
            if (ex.m.in_universe[k]==0 && r.hedge_underlying.is_none()) || ex.m.close_atoms[k]<=0 { continue; }
            let candidates = if fixed==Some(j) { &refs[..] }
                else if !offsets.is_empty() { &refs[offsets[j]..offsets[j+1]] }
                else { by_name.get(&j).map_or(&[][..],Vec::as_slice) };
            let Some(legs) = self.choose(ex,(j,slot),(signal,at),candidates,&taken,&mut orders) else {
                if earliest.is_none() { continue; }
                if r.entry_at.is_some() { self.journal.gaps += 1; }
                if ex.day==ex.m.t { self.journal.blocked.push((j,None,0,"no_eligible_contract")); }
                continue;
            };
            // Siblings choose at signal time, before either side of a roll can fill.
            if r.tranches>1 { taken.extend(legs.iter().map(|&(i,_)| (expiry(i),slot))); }
            let Some(earliest) = earliest else { continue };
            if ex.day==ex.m.t && r.execution=="legged" && legs.len()>1 {
                self.journal.blocked.push((j,None,0,"intraday_path_required"));
                continue;
            }
            signalled = true;
            let earliest = earliest.max(r.entry_at.map_or(34200,|t| t+1));
            let requested = if r.size_by=="fixed" { r.units } else { 1 };
            if let Some(mut order) = self.ticket(ex,legs,requested,"entry",earliest,decision) {
                order.launch = launch;
                queue.insert((order.at,true,j,slot,0),order);
            } else { self.journal.rejected += 1; }
        }
        if signalled && !r.stock { out.n_signal_days += 1; }
    }
}
