//! Filter the visible snapshot before solving implied volatility.
use super::*;
use crate::{factor, risk::Model, Prepared};
use rayon::prelude::*;
use pyo3::types::PyBytes;

const STATUS: [&str;11] = ["ok","missing_spot","unsupported_terms","expired","out_of_bounds",
    "low_vega","non_unique","above_vol_limit","no_convergence","unstable","outside_grid"];

pub(super) struct Candidate {
    pub row: usize,
    pub q: Quote,
    pub obs: Observed,
    pub risk: [Option<f64>;6],
    pub status: &'static str,
}

#[derive(FromPyObject, Default)]
#[pyo3(from_item_all)]
pub(crate) struct Filter {
    pub underlying: Option<usize>,
    pub put: Option<bool>,
    pub min_dte: i64,
    pub max_dte: i64,
    pub moneyness_bps: Option<i64>,
    pub max_age: Option<i64>,
    pub risk: u8,
}

impl Filter {
    pub(super) fn valid(&self, names: usize) -> bool {
        self.risk<=2 && self.underlying.is_none_or(|j| j<names)
            && self.min_dte>=0 && (self.min_dte..=36500).contains(&self.max_dte)
            && self.max_age.is_none_or(|v| (0..DAY).contains(&v))
            && self.moneyness_bps.is_none_or(|v| (0..=1_000_000).contains(&v))
    }

    pub(super) fn valid_surface(&self, names: usize, at: i64, tenor: i64, wing: f64) -> bool {
        self.valid(names) && (0..DAY).contains(&at) && (1..=36500).contains(&tenor) && 0.<wing && wing<1.
    }
}

impl Chain {
    pub(super) fn estimate(&self, m: &MarketBuffer, day: usize, q: Quote, since: i64) -> [f64;7] {
        let date = m.days[day];
        let now = date*DAY+q.at;
        let c = &self.contracts[q.id];
        let j = c.underlying;
        let v = c.terms(date).unwrap();
        let spot = if q.spot==0 && q.at==self.closes[day] { m.close_atoms[day*m.n+j] } else { q.spot };
        let failure = |code: usize| { let mut result = [f64::NAN;7]; result[0] = code as f64; result };
        if spot <= 0 { return failure(1); }
        let k = -(v.delivery(0) as f64)/v.shares as f64/10000.;
        if k<=0. { return failure(2); }
        let end = c.expiry*DAY+c.expiry_at;
        let (r,y,b) = self.rates(j,now,end,since);
        let years = |when| (when-now) as f64/(365.*DAY as f64);
        let mut divs: Vec<_> = self.dividends[j].iter().take_while(|x| x.0<=now)
            .filter(|x| x.0>=since && x.1>now && x.1<end).map(|x| (years(x.1),x.2 as f64/10000.)).collect();
        divs.sort_by(|a,b| a.0.total_cmp(&b.0));
        crate::risk::merge_cash(&mut divs);
        if divs.len()>200 || years(end)>50. { return failure(2); }
        let model = Model { spot:spot as f64/10000.,strike:k,years:years(end),rate:r,carry_cost:y+b,
            put:c.put,american:!c.european,forward:false,dividends:&divs };
        let scale = v.shares as f64/v.multiplier as f64;
        match model.solve(q.mid() as f64/10000./scale,true) {
            Ok((iv,[_,d,g,vega,theta,rho])) => [0.,iv,d*scale,g*scale,vega*scale,theta*scale,rho*scale],
            Err(reason) => failure(STATUS.iter().position(|&x| x==reason).unwrap_or(9)),
        }
    }

    pub(super) fn screen(&self, m: &MarketBuffer, day: usize, at: i64, f: &Filter, since: i64, parallel: bool) -> Vec<Candidate> {
        let date = m.days[day];
        let at = at.min(self.closes[day]);
        let mut visible: Vec<Candidate> = Vec::new();
        if at<self.days[day].first_known { return visible; }
        let all = [(0,self.contracts.len())];
        let mut runs = all.as_slice();
        if let Some(j) = f.underlying {
            let Some(parts) = self.by_stock.get(&j) else { return visible };
            // On sparse days a single pass is cheaper than two seeks per run.
            let count = self.offsets[day+1]-self.offsets[day];
            if parts.len()==1 || parts.len()*2*((count+1).ilog2() as usize) < count {
                runs = parts;
            }
        }
        for mut rows in self.stock_ranges(day,runs) {
            while let Some((row,q)) = self.next_published(&mut rows,at) {
                if !q.live() || f.max_age.is_some_and(|age| at-q.at>age) { continue; }
                let c = &self.contracts[q.id];
                let j = c.underlying;
                if f.underlying.is_some_and(|u| u!=j) || f.put.is_some_and(|put| c.put!=put)
                    || !(f.min_dte..=f.max_dte).contains(&(c.expiry-date)) { continue; }
                if let Some(width) = f.moneyness_bps {
                    let spot = if q.spot==0 && q.at==self.closes[day] { m.close_atoms[day*m.n+j] } else { q.spot };
                    let v = c.terms(date).unwrap();
                    if spot<=0 || v.delivery(spot).abs()*BASIS > spot as Money*v.shares as Money*width as Money { continue; }
                }
                let obs = c.observation(since,date*DAY+at);
                let mut item = Candidate { row,q,obs,risk:[None;6],status:"not_requested" };
                if f.risk==2 {
                    if let Some(i) = item.obs[0] { item.risk.copy_from_slice(&c.observations[i].3[..6]); }
                    item.status = if item.risk[0].is_some() { "ok" } else { "missing_external" };
                }
                visible.push(item);
            }
        }
        if f.risk==1 && !visible.is_empty() {
            // Same quote, different reset can imply different funding and dividends.
            let mut hash = blake3::Hasher::new();
            hash.update(b"option-risk");
            hash.update(&since.to_le_bytes());
            for item in &visible { hash.update(&item.row.to_le_bytes()); }
            let key = *hash.finalize().as_bytes();
            let panel = factor::memo(&self.cache,key,self.limit,visible.len()*7,|| {
                let mut results = vec![0.;visible.len()*7];
                let compute = |(chunk,item): (&mut [f64],&Candidate)| chunk.copy_from_slice(&self.estimate(m,day,item.q,since));
                if parallel && visible.len()>=32 {
                    results.par_chunks_exact_mut(7).zip(&visible).for_each(compute);
                } else {
                    results.chunks_exact_mut(7).zip(&visible).for_each(compute);
                }
                Arc::new(results)
            });
            for (item,r) in visible.iter_mut().zip(panel.chunks_exact(7)) {
                item.status = STATUS[r[0] as usize];
                if r[0]==0. && r[1..].iter().all(|v| v.is_finite()) {
                    for (dst,&v) in item.risk.iter_mut().zip(&r[1..]) { *dst = Some(v); }
                } else if r[0]==0. { item.status = "unstable"; }
            }
        }
        visible
    }
}

type Sample = (usize,Observed,[Option<f64>;6],&'static str);
#[pyfunction]
pub(crate) fn option_chain(py: Python<'_>, p: &Prepared, day: usize, at: i64, filters: Filter,
    limit: usize, threads: usize) -> PyResult<(usize,usize,BTreeMap<&'static str,usize>,Vec<Sample>)> {
    let chain = p.options.as_ref().ok_or_else(|| pyo3::exceptions::PyValueError::new_err("expected an option chain"))?;
    if day>=p.m.t || !(0..DAY).contains(&at) || limit>100000 || !filters.valid(p.m.n) {
        return Err(pyo3::exceptions::PyValueError::new_err("invalid option screen"));
    }
    let pool = crate::pool(threads)?;
    Ok(py.detach(|| pool.install(|| {
        let items = chain.screen(&p.m,day,at,&filters,p.m.days[0]*DAY,true);
        let mut names = std::collections::HashSet::new();
        let mut previous = None;
        let mut counts = BTreeMap::new();
        for x in &items {
            if names.len()<chain.by_stock.len() {
                let j = chain.contracts[x.q.id].underlying;
                if previous!=Some(j) { names.insert(j); previous = Some(j); }
            }
            *counts.entry(x.status).or_default() += 1;
        }
        let rows = items.iter().take(limit).map(|x| (x.row,x.obs,x.risk,x.status)).collect();
        (items.len(),names.len(),counts,rows)
    })))
}

// Interpolate only between observed strikes, averaging both rights at a shared strike.
fn smile(points: &[(f64,f64)], wing: f64) -> [f64;3] {
    [1.-wing,1.,1.+wing].map(|target| {
        let mut left = (f64::NEG_INFINITY,0.,0.);
        let mut right = (f64::INFINITY,0.,0.);
        for &(x,iv) in points {
            let side = if x<=target { &mut left } else { &mut right };
            if x==side.0 {
                side.1 += iv;
                side.2 += 1.;
            } else if (target-x).abs() < (target-side.0).abs() {
                *side = (x,iv,1.);
            }
        }
        let a = left.1/left.2;
        if target==left.0 { return a; }
        if left.2==0. || right.2==0. { return f64::NAN; }
        a + (right.1/right.2-a) * (target-left.0)/(right.0-left.0)
    })
}

#[derive(Default)]
struct Surface {
    count: usize,
    valid: usize,
    spread: f64,
    expiries: BTreeMap<i64,Vec<(f64,f64)>>,
}

impl Surface {
    fn values(&self, tenor: i64, wing: f64) -> [f64;6] {
        let mut out = [f64::NAN,f64::NAN,f64::NAN,self.count as f64,self.valid as f64,self.spread/self.count as f64];
        let Some((&a,near)) = self.expiries.range(..=tenor).next_back() else { return out };
        let Some((&b,far)) = self.expiries.range(tenor..).next() else { return out };
        let x = smile(near,wing);
        let mut iv = x;
        if a!=b {
            let y = smile(far,wing);
            let weight = (tenor-a) as f64/(b-a) as f64;
            for i in 0..3 {
                let variance = (1.-weight)*a as f64*x[i]*x[i]+weight*b as f64*y[i]*y[i];
                iv[i] = (variance/tenor as f64).sqrt();
            }
            out[2] = y[1]-x[1];
        } else if let Some((_,next)) = self.expiries.range(tenor+1..).next() {
            out[2] = smile(next,wing)[1]-x[1];
        } else if let Some((_,prev)) = self.expiries.range(..tenor).next_back() {
            out[2] = x[1]-smile(prev,wing)[1];
        }
        out[0] = iv[1];
        out[1] = iv[0]-iv[2];
        out
    }
}

impl Chain {
    fn panels(&self, m: &MarketBuffer, day: usize, at: i64, filters: &Filter, reset: usize) -> BTreeMap<usize,Surface> {
        let date = m.days[day];
        let mut panels = BTreeMap::<usize,Surface>::new();
        for item in self.screen(m,day,at,filters,m.days[reset]*DAY,false) {
            let q = item.q;
            let c = &self.contracts[q.id];
            let j = c.underlying;
            let panel = panels.entry(j).or_default();
            panel.count += 1;
            panel.spread += 20000.*(q.ask-q.bid) as f64/(q.ask+q.bid) as f64;
            let spot = if q.spot==0 && q.at==self.closes[day] { m.close_atoms[day*m.n+j] } else { q.spot };
            if let Some(iv) = item.risk[0].filter(|_| c.expiry>date && spot>0) {
                let v = c.terms(date).unwrap();
                let ratio = -(v.delivery(0) as f64)/(v.shares as Money*spot as Money) as f64;
                panel.expiries.entry(c.expiry-date).or_default().push((ratio,iv));
                panel.valid += 1;
            }
        }
        panels
    }

    // A derived IV column can depend on a curve or observation outside the fold.
    pub(crate) fn derived(self: &Arc<Self>, name: &str) -> Option<(Arc<Self>,usize)> {
        Some((self.clone(), *self.surface.as_ref()?.0.get(name)?))
    }

    pub(crate) fn surface_column(&self, m: &MarketBuffer, reset: usize, col: usize) -> Arc<Vec<f64>> {
        let (_,f,at,tenor,wing) = self.surface.as_ref().unwrap();
        let mut values = vec![f64::NAN;m.n*m.t];
        for day in reset..m.t {
            for (j,panel) in self.panels(m,day,*at,f,reset) {
                let k = day*m.n+j;
                if m.close_atoms[k]>0 { values[k] = panel.values(*tenor,*wing)[col]; }
            }
        }
        Arc::new(values)
    }
}

// Aggregate directly into a bounded [session, underlying, feature] panel. The
// interactive row limit is independent of the size of the investable universe.
#[pyfunction]
pub(crate) fn option_features<'py>(py: Python<'py>, p: &Prepared, filters: Filter, at: i64,
    tenor: i64, wing: f64, attach: bool, threads: usize) -> PyResult<Bound<'py,PyBytes>> {
    let chain = p.options.as_ref().ok_or_else(|| pyo3::exceptions::PyValueError::new_err("expected an option chain"))?;
    if !filters.valid_surface(p.m.n,at,tenor,wing) {
        return Err(pyo3::exceptions::PyValueError::new_err("invalid option surface"));
    }
    let pool = crate::pool(threads)?;
    let m = &p.m;
    let stride = 6*8;
    PyBytes::new_with(py,m.t*m.n*stride,|buf| {
        py.detach(|| pool.install(|| buf.par_chunks_mut(m.n*stride).enumerate().for_each(|(day,row)| {
            let panels = chain.panels(m,day,at,&filters,0);
            for (j,cell) in row.chunks_exact_mut(stride).enumerate() {
                let fields = panels.get(&j).filter(|_| !attach || m.close_atoms[day*m.n+j]>0)
                    .map_or([f64::NAN;6],|s| s.values(tenor,wing));
                for (dst,value) in cell.chunks_exact_mut(8).zip(fields) { dst.copy_from_slice(&value.to_le_bytes()); }
            }
        })));
        Ok(())
    })
}
