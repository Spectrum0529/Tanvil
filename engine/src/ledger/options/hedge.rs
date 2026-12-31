//! Delta decisions use exact-time option risk. Each hedge trades only on a later
//! stock BBO. The merged clock has at most one cursor per active name.
use super::*;
use std::collections::BTreeSet;

pub(super) struct Hedge<'a,M,S> {
    pub sink: &'a mut S,
    pub held: &'a mut Vec<usize>,
    pub flags: &'a mut [bool],
    pub capital: M,
    pub ticks: BTreeMap<(i64,usize),usize>,
    pub orders: BTreeMap<usize,(i64,Money)>,
    pub missing: BTreeSet<usize>,
}

impl<M,S> Hedge<'_,M,S> {
    pub(super) fn watch(&mut self, chain: &Chain, day: usize, date: i64, j: usize, at: i64) {
        self.missing.insert(j);
        let rows = &chain.stock_quotes[j];
        let i = rows.partition_point(|r| r.0<date*DAY+at);
        self.advance(chain,day,date,j,i);
    }

    fn advance(&mut self, chain: &Chain, day: usize, date: i64, j: usize, i: usize) {
        if let Some(&(stamp,..)) = chain.stock_quotes[j].get(i) {
            let t = stamp-date*DAY;
            if t<=chain.closes[day] { self.ticks.insert((t,j),i); }
        }
    }
}

impl Book<'_> {
    // Orders and hedge ticks require a synchronous quote. At the stock
    // auction the latest visible Delta may come from the preceding close.
    fn greeks(&self, m: &MarketBuffer, day: usize, at: i64, id: usize, auction: bool) -> Option<(i64,[f64;4])> {
        let c = &self.chain.contracts[id];
        let now = m.days[day]*DAY+at;
        if now>=c.expiry*DAY+c.expiry_at { return None; }
        let v = c.terms(m.days[day])?;
        let (day,known,q) = match self.chain.visible(self.chain.range(day,id),at) {
            Some((_,q)) if q.live() && (auction || q.at==at) => (day,now,q),
            None if auction && at==34200 && day>0 && v.effective<=m.days[day-1] => {
                let t = self.chain.closes[day-1];
                let q = self.chain.quotes(day-1,id).next_back().filter(|q| q.live() && q.at>=34200)?;
                (day-1,m.days[day-1]*DAY+t,q)
            }
            _ => return None,
        };
        let stamp = m.days[day]*DAY+q.at;
        if stamp<self.since || self.rule.max_age.is_some_and(|age| now-stamp>age) { return None; }
        let mult = v.multiplier as f64;
        let risk = if self.rule.risk_source=="external" {
            let end = c.observations.partition_point(|x| x.0<=known);
            let obs = c.observations[..end].iter().rev().take_while(|x| x.0>=stamp)
                .find(|x| x.1==stamp && (!auction || x.3[1].is_some()))?;
            std::array::from_fn(|k| obs.3[k+1].unwrap_or(f64::NAN)*mult)
        } else {
            let values = self.chain.estimate(m,day,q,self.since);
            std::array::from_fn(|k| values[k+2]*mult)
        };
        Some((q.spot,risk))
    }

    fn add_risk(&self, m: &MarketBuffer, (day,at): (usize,i64), net: &mut [f64;4], id: usize, qty: i64, auction: bool) {
        let values = self.greeks(m,day,at,id,auction).map_or([f64::NAN;4],|(_,r)| r);
        for (sum,g) in net.iter_mut().zip(values) { *sum += g*qty as f64; }
    }

    fn portfolio_risk<M: MoneyOps>(&self, m: &MarketBuffer, (day,at,auction): (usize,i64,bool), shares: &[M],
        stock_change: M, snapshot: &mut Option<(i64,[f64;4])>) -> Result<[f64;4]> {
        if let Some((_,risk)) = snapshot.filter(|(t,_)| *t==at) { return Ok(risk); }
        let mut net = [0.;4];
        net[0] = shares.iter().try_fold(stock_change,|s,n| add(&s,n))?.to_f64();
        for (&id,p) in &self.held {
            let c = &self.chain.contracts[id];
            if p.qty!=0 && !c.pending(m.days[day],at) {
                self.add_risk(m,(day,at),&mut net,id,p.qty,auction);
            }
        }
        *snapshot = Some((at,net));
        Ok(net)
    }

    pub(in crate::ledger) fn stock_allowed<M: MoneyOps>(&mut self, m: &MarketBuffer, day: usize,
        shares: &[M], change: &M) -> Result<bool> {
        self.within_limits(m,(day,34200),shares,change.clone(),None,&mut None)
    }

    pub(super) fn within_limits<M: MoneyOps>(&mut self, m: &MarketBuffer, (day,at): (usize,i64),
        shares: &[M], stock_change: M, opened: Option<(&Ticket,i64)>, committed: &mut Option<(i64,[f64;4])>) -> Result<bool> {
        let mut caps = self.rule.limits;
        if opened.is_none() { caps[1..].fill(None); } // Stocks change only Delta.
        if caps==[None;4] { return Ok(true); }
        let delta = stock_change.to_f64();
        let auction = at==34200 && !stock_change.is_zero();
        let (day,at) = if day==m.t { (day-1,self.chain.closes[day-1]) } else { (day,at) };
        // The entry queue processes all exits first. Only accepted entries
        // may advance the same-tick exposure used by the next order.
        let mut net = self.portfolio_risk(m,(day,at,auction),shares,stock_change,committed)?;
        if let Some((order,units)) = opened {
            for f in &order.fills { self.add_risk(m,(day,at),&mut net,f.id,units*f.ratio,false); }
        }
        let missing = (0..4).any(|i| caps[i].is_some() && !net[i].is_finite());
        let reducing = opened.is_none() && delta.is_finite() && net[0].abs()<(net[0]-delta).abs();
        if missing || !reducing && (0..4).any(|i| caps[i].is_some_and(|cap| net[i].abs()>cap)) {
            self.journal.limit_rejections += 1;
            self.journal.limit_missing += usize::from(missing);
            return Ok(false);
        }
        *committed = Some((at,net));
        Ok(true)
    }

    pub(super) fn hedge_tick<M: MoneyOps,S: LedgerSink<M>>(&mut self, ex: &mut Execution<M>,
        h: &mut Hedge<M,S>, cl: &mut Clearing, out: &mut Outcome<M>, groups: &mut BTreeMap<usize,Group>) -> Result<()> {
        let tick @ ((at,j),i) = h.ticks.pop_first().unwrap();
        let (stamp,known,bid,ask,..) = self.chain.stock_quotes[j][i];
        let (day,date) = (ex.day,ex.date);
        if !h.missing.contains(&j) && !groups.contains_key(&j) && ex.shares[j].is_zero() { return Ok(()); }
        h.advance(self.chain,day,date,j,i+1);
        if stamp!=known { return Ok(()); }
        h.missing.remove(&j);
        let mut live = false;
        let mut spot = None;
        let mut delta = Some(0.);
        let group = groups.entry(j).or_default();
        for &id in group.trading() {
            let c = &self.chain.contracts[id];
            let expiry = c.expiry*DAY+c.expiry_at;
            if stamp>=expiry {
                if h.orders.get(&j).is_some_and(|&(t,_)| date*DAY+t<expiry) { h.orders.remove(&j); }
                continue;
            }
            live = true;
            delta = delta.and_then(|sum| {
                let (px,risk) = self.greeks(ex.m,day,at,id,false)?;
                if !(bid..=ask).contains(&px) || spot.replace(px).is_some_and(|s| s!=px) { return None; }
                let d = sum+risk[0]*self.held[&id].qty as f64;
                d.is_finite().then_some(d)
            });
        }
        // Market moves change available funds even if a hedge cannot trade.
        let mid = (bid+ask)/2 + i64::from((bid+ask)%4==3);
        let changed = mid!=group.spot;
        group.reprice(ex,j,at,mid)?;
        if changed && !group.ids.is_empty() { self.update_reserve(ex,group,cl)?; }
        self.trade_hedge(ex,h,cl,out,groups,tick)?;
        if live || !ex.shares[j].is_zero() {
            if let Some(d) = delta {
                let wanted = (-d).round_ties_even() as Money;
                let gap = sub(&M::from(wanted),&ex.shares[j])?;
                let band = self.rule.hedge_band.unwrap();
                let mut trade = !live || margin::abs(&gap)?>M::from(band.into());
                if !trade && !gap.is_zero() && groups.len()>1 {
                    // Small residuals in several names can breach the account band together.
                    let net = self.portfolio_risk(ex.m,(day,at,false),ex.shares,M::default(),&mut cl.risk)?[0];
                    if net.is_finite() { trade = net.abs()>band as f64 && gap.is_negative()==(net>0.); }
                    else { self.journal.gaps += 1; }
                }
                if trade { h.orders.insert(j,(at,wanted)); }
            } else { self.journal.gaps += 1; }
        }
        Ok(())
    }

    fn trade_hedge<M: MoneyOps,S: LedgerSink<M>>(&mut self, ex: &mut Execution<M>, h: &mut Hedge<M,S>,
        cl: &mut Clearing, out: &mut Outcome<M>, groups: &mut BTreeMap<usize,Group>, ((at,j),i): ((i64,usize),usize)) -> Result<()> {
        let Some((decision,wanted)) = h.orders.remove(&j) else { return Ok(()) };
        let (day,date,c) = (ex.day,ex.date,ex.c);
        let current = ex.shares[j].clone();
        let sell = M::from(wanted)<current;
        let (..,bid,ask,bids,asks) = self.chain.stock_quotes[j][i];
        let (side,capacity) = if sell { (bid,bids) } else { (ask,asks) };
        let mid = groups[&j].spot;
        let base = (mid+c.spread_scale*(side-mid)).max(1) as Money;
        let size = margin::abs(&sub(&M::from(wanted),&current)?)?.min(M::from(capacity.into()));
        let owned = margin::abs(&current)?;
        let trim = if sell==(current>M::default()) { c.sell_qty(size.clone().min(owned.clone()),&owned)? } else { M::default() };
        let size = add(&trim,&whole_lots(&sub(&size,&trim)?,&M::from(c.buy_lot_size.into()))?)?
            .as_i128().ok_or_else(|| overflow("hedge size"))?;
        let qty = if sell { -size } else { size };
        let next = add(&current,&M::from(qty))?;
        let increasing = margin::abs(&next)?>owned || !next.is_zero() && next.is_negative()!=current.is_negative();
        if qty==0 || increasing && !self.within_limits(ex.m,(day,at),ex.shares,M::from(qty),None,&mut None)? {
            self.journal.hedge_rejections += 1;
            return Ok(());
        }
        let px = execution_price(&base,&size,capacity,c.slippage_bps*2,0,None,sell)?;
        let amount = mul(&size,&px)?;
        let (commission,tax) = fee(&amount,&size,sell,c)?;
        let cost = add(&commission,&tax)?;
        let flow = sub(&(if sell { amount } else { -amount }),&cost)?;
        let initial = c.initial_margin_bps.unwrap();
        let mark = M::from(mid.into());
        let change = sub(&credit(&next,&mark,initial)?,&credit(&current,&mark,initial)?)?;
        let balance = add(&add(&ex.balance,&M::from(flow))?,&change)?;
        let cover = |s: &[M]| self.security(self.positions(&groups[&j].ids),s,|_| Ok(mid),date,true);
        let prior = groups[&j].reserved;
        ex.shares[j] = next.clone();
        let locks = cover(ex.shares)?;
        let reserve = locks.initial(c)?;
        let total = cl.reserved.replace(prior,reserve)?;
        let due = M::from(add(&total.due,&cl.debits)?);
        let capital = add(&h.capital,&M::from(flow))?;
        let value = mul(&next,&mark)?;
        let mut equity = sub(&add(&capital,&value)?,&M::from(add(&total.full,&cl.debits)?))?;
        for &k in h.held.iter().filter(|&&k| k!=j && !ex.shares[k].is_zero()) {
            let price = groups.get(&k).map_or(0,|g| g.spot);
            let p = if price>0 { M::from(price.into()) } else { ex.marks[k].clone() };
            equity = add(&equity,&mul(&ex.shares[k],&p)?)?;
        }
        if locks.uncovered>0 || (increasing || reserve.due>prior.due) && (balance<due ||
            mul(&equity,&M::from(c.max_weight_bps.into()))?<mul(&margin::abs(&value)?,&M::from(BASIS))?) {
            ex.shares[j] = current;
            self.journal.hedge_rejections += 1;
            return Ok(());
        }
        out.post_fill(c,h.sink,day,j,&M::from(qty),&M::from(px),&mark,self.detail)?;
        if S::ENABLED && next.is_negative() { h.sink.short_position(); }
        if !h.flags[j] { h.flags[j]=true; h.held.push(j); h.held.sort_unstable(); }
        ex.marks[j] = mark;
        if let Some((_,net)) = cl.risk.as_mut().filter(|(t,_)| *t==at) { net[0] += qty as f64; }
        ex.balance = balance;
        h.capital = capital;
        cl.reserved = total;
        groups.get_mut(&j).unwrap().reserved = reserve;
        cl.post(if flow>0 { day.saturating_add(c.settlement_days) } else { day },flow)?;
        self.journal.hedge_fills += 1;
        if next!=M::from(wanted) { self.journal.hedge_rejections += 1; }
        if self.detail { self.journal.hedges.push((day,j,decision,at,wanted,qty,px,cost)); }
        Ok(())
    }
}
