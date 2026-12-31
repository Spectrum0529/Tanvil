//! Size a complete package once, at the executable snapshot. Funding and BBO
//! capacity can still reduce the order. No premium credits are spent here.
use super::*;

impl Rule {
    pub(super) fn valid_size(&self, chain: &Chain) -> bool {
        let leg = &self.legs[0];
        let contract = leg.id.and_then(|i| chain.contracts.get(i));
        let put = contract.map(|c| c.put).or(leg.put);
        if self.size_by!="fixed" && (self.wheel || self.execution!="combo" || self.units>100_000)
            || self.beta_window.is_some_and(|n| !(2..=10000).contains(&n) || self.beta_bps.is_some())
            || self.beta_bps.is_some_and(|n| !(1..=100000).contains(&n))
            || self.size_by!="portfolio_bps" && (self.beta_window.is_some() || self.beta_bps.is_some()) {
            return false;
        }
        match self.size_by.as_str() {
            "fixed" | "nav_bps" => true,
            "covered" => self.stock && self.hedge_underlying.is_none() && self.legs.len()==1
                && put==Some(false) && leg.quantity<0 && contract.is_none_or(|c| !c.cash_settled),
            "portfolio_bps" | "gross_bps" => self.stock && self.hedge_underlying.is_some() && self.legs.len()==1
                && put==Some(true) && leg.quantity>0,
            "max_loss_bps" => self.units<=10000,
            _ => false,
        }
    }

    // Return the full charge and its included sell tax from a single calculation.
    pub(super) fn delivery_cost(&self, cfg: &Config, c: &Contract, v: Terms, qty: i64) -> Result<(Money,Money)> {
        let rate = if qty<0 { self.assignment_fee_atoms } else { self.exercise_fee_atoms };
        let n = qty.abs() as Money;
        let tax = if !c.cash_settled && (qty<0)!=c.put {
            portion(&(n*(-v.delivery(0)).max(0)),&(cfg.sell_tax_bps as Money),Rounding::Ceiling)?
        } else { 0 };
        Ok((tax+n*rate as Money*cfg.spread_scale as Money,tax))
    }
}

// The ratio of successive total-return prices cancels earlier adjustment
// factors. Require a complete window strictly before today's execution.
fn beta(m: &MarketBuffer, day: usize, j: usize, index: usize, window: usize, since: i64) -> Option<Money> {
    if day<=window || m.days[day-window-1]*DAY<since { return None; }
    let ret = |k: usize| {
        let (a,b) = (m.close_atoms[k-m.n],m.close_atoms[k]);
        (a>0 && b>0).then(|| (b as f64+m.dividend_atoms[k] as f64)*m.split_num[k] as f64
            /(a as f64*m.split_den[k] as f64)-1.)
    };
    let (mut x,mut y,mut var,mut cov) = (0.,0.,0.,0.);
    for (n,t) in (day-window..day).enumerate() {
        let r = ret(t*m.n+index)?;
        let s = ret(t*m.n+j)?;
        let d = r-x;
        x += d/(n+1) as f64;
        y += (s-y)/(n+1) as f64;
        var += d*(r-x);
        cov += d*(s-y);
    }
    let scaled = (cov/var*1e6).round();
    (var>0. && scaled.abs()<=i64::MAX as f64).then_some(scaled as Money)
}

// Closings precede every entry at a timestamp. Entries commit only their actual fills.
#[derive(Default)]
pub(super) struct Allocated<M> {
    at: i64,
    valid: bool,
    total: M,
    names: BTreeMap<usize,(Money,usize)>,
}

impl Book<'_> {
    fn live_spot<M: MoneyOps>(&self, ex: &Execution<M>, j: usize, at: i64) -> Result<i64> {
        let px = if ex.day==ex.m.t { ex.prices[j] } else if at==self.chain.closes[ex.day] {
            ex.m.close_atoms[ex.day*ex.m.n+j]
        } else if self.chain.by_stock.contains_key(&j) {
            self.chain.quoted_spot(ex.day,j,at,ex.prices[j])?
        } else { ex.prices[j] };
        self.spot(ex.m,ex.day,j,px,ex.shares,ex.marks)
    }

    fn portfolio<M: MoneyOps>(&self, ex: &Execution<M>, index: usize, at: i64) -> Result<M> {
        let gross = self.rule.size_by=="gross_bps";
        let mut total = M::default();
        for (j,qty) in ex.shares.iter().enumerate().filter(|(_,n)| !n.is_zero()) {
            let px = self.live_spot(ex,j,at)?;
            if px<=0 { return Ok(M::default()); }
            let value = mul(qty,&M::from(px.into()))?;
            let exposure = if let Some(w) = self.rule.beta_window {
                let Some(b) = beta(ex.m,ex.day,j,index,w,self.since) else { return Ok(M::default()); };
                mul(&value,&M::from(b))?
            } else {
                let value = if gross { margin::abs(&value)? } else { value };
                mul(&value,&M::from(self.rule.beta_bps.unwrap_or(10000) as Money*100))?
            };
            total = add(&total,&exposure)?;
        }
        div(&total,&M::from(1_000_000))
    }

    // No cross-expiry protection. Include the full signed debit and a
    // conservative allowance for every deliverable's exercise costs.
    fn max_loss(&self, cfg: &Config, date: i64, legs: impl Iterator<Item=(usize,i64,Money)>) -> Result<Option<Money>> {
        let mut payoff = collateral::Payoff::default();
        let mut terms = None;
        let mut cost = 0;
        for (id,n,basis) in legs {
            let c = &self.chain.contracts[id];
            let v = c.terms(date).ok_or("missing contract terms")?;
            let class = (c.expiry,c.expiry_at,c.european,c.cash_settled,c.lag,v.shares,v.multiplier,v.cash);
            if *terms.get_or_insert(class)!=class { return Ok(None); }
            payoff.leg(c,v,n as Money,true)?;
            accumulate(&mut cost,basis)?;
            accumulate(&mut cost,n.abs() as Money*self.rule.fee_atoms as Money*cfg.spread_scale as Money)?;
            accumulate(&mut cost,self.rule.delivery_cost(cfg,c,v,n)?.0)?;
        }
        payoff.loss(&mut |_| {})?.map(|loss| add(&loss,&cost)).transpose()
    }

    // Value a filled slot once at this clock, including any partial close or split.
    pub(super) fn charge_slot<M: MoneyOps>(&self, ex: &Execution<M>, book: &mut Allocated<M>,
        j: usize, ids: impl Iterator<Item=usize>) -> Result<()> {
        let date = ex.m.days[ex.day.min(ex.m.t-1)];
        let cost = if self.rule.size_by=="max_loss_bps" {
            let legs = ids.map(|i| (i,self.held[&i].qty,self.held[&i].entry));
            let Some(loss) = self.max_loss(ex.c,date,legs)? else { book.valid = false; return Ok(()) };
            loss.max(0)
        } else {
            let shares = ids.map(|i| self.chain.contracts[i].terms(date).unwrap().shares as Money
                *self.held[&i].qty.abs() as Money).max().unwrap();
            if self.rule.size_by=="covered" { shares } else { shares*self.live_spot(ex,j,book.at)? as Money }
        };
        let (used,count) = book.names.entry(j).or_default();
        accumulate(used,cost)?;
        *count += 1;
        book.total = add(&book.total,&M::from(cost))?;
        Ok(())
    }

    pub(super) fn size<M: MoneyOps>(&self, ex: &Execution<M>, order: &Ticket, j: usize,
        names: usize, nav: &M, book: &mut Allocated<M>) -> Result<i64> {
        let r = self.rule;
        let date = ex.m.days[ex.day.min(ex.m.t-1)];
        let lot = order.fills.iter().map(|f| self.chain.contracts[f.id].terms(date).unwrap().shares as Money
            *f.ratio.abs() as Money).max().unwrap();
        let covered = r.size_by=="covered";
        let unit = if covered {
            if self.chain.contracts[order.fills[0].id].cash_settled { return Ok(0); }
            lot
        } else if r.size_by=="max_loss_bps" {
            self.max_loss(ex.c,date,order.fills.iter().map(|f|
                (f.id,f.ratio,f.ratio as Money*f.price as Money*f.multiplier)))?.unwrap_or(0)
        } else {
            let spot = if order.spot>0 { order.spot } else { self.live_spot(ex,j,order.at)? };
            lot*spot as Money
        };
        if unit<=0 { return Ok(0); }
        if book.at!=order.at {
            *book = Allocated { at:order.at, valid:true, ..Allocated::default() };
            let mut active = BTreeMap::<_,Vec<_>>::new();
            for (&id,p) in &self.held {
                let c = &self.chain.contracts[id];
                if p.qty!=0 && !c.pending(ex.date,order.at) {
                    active.entry((c.underlying,p.slot)).or_default().push(id);
                }
            }
            for ((k,_),ids) in active { self.charge_slot(ex,book,k,ids.into_iter())?; }
        }
        if !book.valid { return Ok(0); }
        let (used,count) = book.names.get(&j).copied().unwrap_or_default();
        let free = if covered {
            sub(&ex.shares[j],&M::from(used))?
        } else {
            let base = if matches!(r.size_by.as_str(),"portfolio_bps"|"gross_bps") { self.portfolio(ex,j,order.at)? } else { nav.clone() };
            let budget = div(&mul(&base,&M::from(r.units.into()))?,&M::from(BASIS))?;
            let per_name = div(&budget,&M::from(names.max(1) as Money))?;
            sub(&budget,&book.total)?.min(sub(&per_name,&M::from(used))?)
        };
        // Round down to affordable whole lots before spreading them across vacant slots.
        let remaining = r.tranches.saturating_sub(count).max(1);
        let lots = div(&free.max(M::default()),&M::from(unit))?;
        let n = rounded(&lots,&M::from(remaining as Money),Rounding::Ceiling)?;
        Ok(n.min(M::from(1_000_000)).as_i128().ok_or_else(|| overflow("option lots"))? as i64)
    }
}
