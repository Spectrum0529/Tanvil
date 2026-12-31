//! Buy one actual contract at the next firm ask. The label ends at the first
//! executable exit or settlement publication, never at another strike's mark.
use super::*;
use crate::{analysis,Prepared};
use screen::Filter;
use std::collections::HashSet;

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub(crate) struct Study {
    start: usize,
    stop: usize,
    end: usize,
    horizon: usize,
    groups: usize,
    score: usize,
    fee: i64,
    exercise_fee: i64,
    sample: usize,
    exclude: Vec<(usize,usize)>,
}

type Label = (usize,Money,Money,&'static str);
type Observation = (usize,usize,usize,Money,f64,f64);
type Stats = (usize,usize,usize,usize,BTreeMap<&'static str,usize>,Vec<(Option<f64>,usize)>,Vec<Observation>);

impl Chain {
    fn label(&self, m: &MarketBuffer, id: usize, entry: usize, s: &Study, delisted: usize, stop: usize) -> std::result::Result<Label,&'static str> {
        let c = &self.contracts[id];
        let j = c.underlying;
        let fee = s.fee as Money;
        let blocked = stop<s.end;
        if entry>=stop { return Err(if blocked { "purged" } else { "censored" }); }
        if entry>=delisted { return Err("delisted"); }
        let buy = self.quotes(entry,id).find(|q| q.at==q.known && q.at>=34200 && q.asks>0)
            .ok_or("missing_entry")?;
        let cost = buy.ask as Money*c.terms(m.days[entry]).unwrap().multiplier as Money+fee;
        let (mut units,mut paid,mut exercised) = (1_i128,0_i128,false);
        for day in entry..=(entry+s.horizon).min(stop-1) {
            let date = m.days[day];
            let v = c.terms(date).unwrap();
            if day>entry && v.effective>m.days[day-1] {
                let ratio = c.ratio(m,day).ok_or("contract_ratio")?;
                units = units.checked_mul(ratio.into()).filter(|&n| n<=100_000_000).ok_or("contract_ratio")?;
            }
            let k = day*m.n+j;
            let event = c.events.iter().find(|x| x.0==date);
            let notice = event.map(|x| x.1.as_str());
            if day>=delisted && !c.cash_settled && !(date==c.expiry && notice==Some("lapse")) { return Err("delisted"); }
            if c.missing_adjustment(m,day,v) { return Err("missing_adjustment"); }
            if date>=c.expiry || notice==Some("exercise") {
                let (end,spot) = if c.cash_settled {
                    let e = c.events.iter().take_while(|x| x.0<=m.days[stop-1]).find(|x| x.1=="settle")
                        .ok_or(if blocked { "purged" } else { "pending_settlement" })?;
                    (m.days[..stop].partition_point(|&d| d<e.0),e.2)
                } else {
                    if date>c.expiry || m.close_atoms[k]==0 && notice!=Some("lapse") || date==c.expiry && c.expiry_at!=self.closes[day]
                        && !matches!(notice,Some("exercise"|"lapse")) { return Err("missing_settlement"); }
                    (day,m.close_atoms[k])
                };
                let intrinsic = v.delivery(spot)*if c.put { -1 } else { 1 };
                let count = match notice {
                    Some("lapse") => 0,
                    Some("exercise") => event.unwrap().2 as Money,
                    _ if intrinsic>=v.exercise_threshold(c.cash_settled) => units,
                    _ => 0,
                };
                if count>units { return Err("invalid_exercise"); }
                exercised |= count>0;
                paid += count*(intrinsic-s.exercise_fee as Money);
                units -= count;
                if units==0 || date>=c.expiry {
                    return Ok((end,cost,paid,if exercised { "settled" } else { "expired" }));
                }
            }
            if day==entry+s.horizon {
                let sell = self.quotes(day,id).find(|q| q.at==q.known && q.at>=34200 && q.bids>=units as i64 && q.bid>0)
                    .ok_or("missing_exit")?;
                return Ok((day,cost,paid+units*(sell.bid as Money*v.multiplier as Money-fee),"trade"));
            }
        }
        Err(if blocked { "purged" } else { "censored" })
    }
}

#[pyfunction]
pub(crate) fn option_study(py: Python<'_>, p: &Prepared, s: Study, mut filter: Filter, threads: usize) -> PyResult<Stats> {
    let chain = p.options.as_ref().ok_or_else(|| pyo3::exceptions::PyValueError::new_err("expected an option chain"))?;
    if s.start>=s.stop || s.stop>s.end || s.end>p.m.t || !(1..=3650).contains(&s.horizon)
        || !(2..=20).contains(&s.groups) || s.sample>10000 || s.score>8 || !(0..=MAX_PRICE).contains(&s.fee)
        || !(0..=MAX_PRICE).contains(&s.exercise_fee)
        || !filter.valid(p.m.n) || s.exclude.len()>1024 || s.exclude.iter().any(|&(a,b)| a>=b || b>p.m.t) {
        return Err(pyo3::exceptions::PyValueError::new_err("invalid option study"));
    }
    if s.score>=6 { filter.risk = 0; }
    let pool = crate::pool(threads)?;
    Ok(py.detach(|| pool.install(|| {
        let mut terminal = vec![p.m.t;p.m.n];
        for &(day,j,_) in &p.m.delist_events { terminal[j] = day; }
        let mut names = HashSet::new();
        let mut contracts = HashSet::new();
        let mut sessions = 0;
        let mut count = 0;
        let mut outcomes = BTreeMap::new();
        let mut sample = Vec::new();
        let mut sums = vec![(0.,0usize);3+s.groups];
        let mut add = |i:usize,v:f64| { sums[i].0+=v; sums[i].1+=1; };
        for day in s.start..s.stop {
            if s.exclude.iter().any(|&(a,b)| (a..b).contains(&day)) { continue; }
            let mut grouped = BTreeMap::<usize,(f64,f64,usize)>::new();
            let stop = s.exclude.iter().filter(|x| x.0>day).fold(s.end,|d,x| d.min(x.0));
            let reset = s.exclude.iter().filter(|x| x.1<=day).fold(s.start,|d,x| d.max(x.1));
            for item in chain.screen(&p.m,day,chain.closes[day],&filter,p.m.days[reset]*DAY,true) {
                let q = item.q;
                let c = &chain.contracts[q.id];
                if contracts.insert(q.id) { names.insert(c.underlying); }
                let score = match s.score {
                    6 => Some(20000.*(q.ask-q.bid) as f64/(q.ask+q.bid) as f64),
                    7|8 => item.obs[s.score-6].and_then(|i| c.observations[i].3[s.score-1]),
                    idx => item.risk[idx],
                };
                let status = if let Some(x) = score {
                    match chain.label(&p.m,q.id,day+1,&s,terminal[c.underlying],stop) {
                        Ok((end,cost,value,kind)) => {
                            let ret = (value-cost) as f64/cost as f64;
                            let row = grouped.entry(c.underlying).or_default();
                            row.0 += x; row.1 += ret; row.2 += 1;
                            count += 1;
                            if sample.len()<s.sample { sample.push((q.id,day,end,value-cost,ret,x)); }
                            kind
                        },
                        Err(reason) => reason,
                    }
                } else { "missing_score" };
                *outcomes.entry(status).or_default() += 1;
            }
            if grouped.is_empty() { continue; }
            sessions += grouped.len();
            let (x,y): (Vec<_>,Vec<_>) = grouped.into_values().map(|(a,b,n)| (a/n as f64,b/n as f64)).unzip();
            add(0,y.iter().sum::<f64>()/y.len() as f64);
            if let Some(ic) = analysis::corr(&x,&y) { add(1,ic); }
            let (mut ids,mut rx,mut ry) = (vec![],vec![],vec![]);
            analysis::ranks(&x,&mut ids,&mut rx);
            analysis::ranks(&y,&mut ids,&mut ry);
            if let Some(ic) = analysis::corr(&rx,&ry) { add(2,ic); }
            if y.len()>=s.groups {
                let mut bins = vec![(0.,0usize);s.groups];
                for (r,v) in rx.iter().zip(y) {
                    let b = ((*r+0.5)*s.groups as f64/rx.len() as f64) as usize;
                    bins[b].0+=v; bins[b].1+=1;
                }
                for (i,(sum,n)) in bins.into_iter().enumerate() {
                    if n>0 { add(i+3,sum/n as f64); }
                }
            }
        }
        let means = sums.into_iter().map(|(v,n)| ((n>0).then(|| v/n as f64),n)).collect();
        (names.len(),contracts.len(),sessions,count,outcomes,means,sample)
    })))
}
