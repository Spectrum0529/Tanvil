//! Sparse option snapshots and positions on the stock ledger's trading calendar.
pub(crate) mod screen;
pub(crate) mod study;
mod strategy;
mod hedge;
mod collateral;
mod sizing;
use collateral::{Reserve, Security};
use strategy::Execution;
use super::*;
use std::sync::Mutex;
use crate::factor::Cache;
use pyo3::{prelude::*, pybacked::PyBackedBytes};

const DAY: i64 = 86_400;
const ROW: usize = 64;
const CLOSE: i64 = 57_600;
const MAX_LEGS: usize = 8;
const MAX_PRICE: i64 = 1_000_000_000_000_000;

#[derive(FromPyObject, Clone, Copy)]
pub(super) struct Terms {
    pub effective: i64,
    pub known: i64,
    pub multiplier: i64,
    pub shares: i64,
    pub cash: i64,
    pub strike: i64,
    pub contract_ratio: i64,
}

impl Terms {
    fn exercise_threshold(self, cash: bool) -> Money {
        // OCC 805 uses one cent per unit. 1804 tests the cash amount per listed contract.
        let units = if !cash { self.multiplier } else if self.multiplier==1 { 1 } else { 100 };
        100*units as Money
    }

    fn delivery(self, spot: i64) -> Money {
        self.shares as Money * spot as Money + self.cash as Money - self.strike as Money * self.multiplier as Money
    }
}

#[derive(FromPyObject, Clone)]
pub(super) struct Contract {
    pub id: String,
    pub underlying: usize,
    pub put: bool,
    pub european: bool,
    pub cash_settled: bool,
    pub expiry: i64,
    pub expiry_at: i64,
    pub last_trade: i64,
    pub lag: usize,
    pub broad_index: bool,
    pub events: Vec<(i64, String, i64, i64)>,
    pub terms: Vec<Terms>,
    #[pyo3(from_py_with = publications)]
    pub observations: Vec<Publication>,
}

type Fields = [Option<f64>;8];
type Publication = (i64,i64,[usize;3],Fields);
type Observed = [Option<usize>;3];

// Keep one-based indices of the latest Greek vector, volume and open interest
// at each publication. Python retains source names for provenance.
fn publications(rows: &Bound<'_, PyAny>) -> PyResult<Vec<Publication>> {
    let mut last = [0;3];
    let mut stamp = [i64::MIN;2];
    let mut vector = (i64::MIN,false,i64::MIN);
    rows.extract::<Vec<(i64,i64,String,Fields)>>()?.into_iter().enumerate().map(|(i,(known,when,source,fields))| {
        if source.is_empty() || source.chars().count()>100 {
            return Err(pyo3::exceptions::PyValueError::new_err("invalid observation source"));
        }
        // Prefer a complete vector within one observation date. Keep partial
        // feeds usable, without mixing clocks or reviving yesterday's Greeks.
        let risk = (when.div_euclid(DAY),fields[..6].iter().all(Option::is_some),when);
        if risk>=vector && fields[..6].iter().any(Option::is_some) {
            last[0] = i+1;
            vector = risk;
        }
        for (k,t) in stamp.iter_mut().enumerate() {
            if fields[k+6].is_some() && when>=*t {
                last[k+1] = i+1;
                *t = when;
            }
        }
        Ok((known,when,last,fields))
    }).collect()
}

impl Contract {
    fn pending(&self, date: i64, at: i64) -> bool {
        self.cash_settled && (self.expiry,self.expiry_at)<=(date,at)
    }

    fn observation(&self, since: i64, at: i64) -> Observed {
        let end = self.observations.partition_point(|x| x.0<=at);
        if end==0 { return [None;3]; }
        self.observations[end-1].2.map(|n| n.checked_sub(1).filter(|&i| self.observations[i].1>=since))
    }

    // Several corporate actions can take effect between consecutive sessions.
    fn ratio(&self, m: &MarketBuffer, day: usize) -> Option<i64> {
        let previous = m.days[day.saturating_sub(1)];
        self.terms[1..].iter().rev().take_while(|v| v.effective>previous)
            .filter(|v| v.effective<=m.days[day]).try_fold(1i64,|n,v| n.checked_mul(v.contract_ratio))
    }

    fn missing_adjustment(&self, m: &MarketBuffer, day: usize, v: Terms) -> bool {
        let k = day*m.n+self.underlying;
        m.days[day]<=self.expiry && m.split_num[k]!=m.split_den[k] && v.effective<=m.days[day.saturating_sub(1)]
    }

    fn terms(&self, date: i64) -> Option<Terms> {
        self.terms.iter().rev().find(|v| v.effective <= date && v.known <= date).copied()
    }
}

#[derive(Clone, Copy)]
struct Quote {
    id: usize,
    at: i64,
    known: i64,
    bid: i64,
    ask: i64,
    bids: i64,
    asks: i64,
    spot: i64,
}

impl Quote {
    // A published empty book supersedes previous observations. A positive
    // offer can still supply a mark even if neither side has execution size.
    fn live(self) -> bool { self.ask > 0 }

    fn mid(self) -> i64 {
        let sum = self.bid + self.ask;
        sum / 2 + i64::from(sum % 4 == 3)
    }
}

type Curve = (i64,f64,f64,f64,Vec<(i64,f64)>);
type StockQuote = (i64,i64,i64,i64,i64,i64);

struct QuoteDay {
    first_known: i64,
    // Present only for one row per consecutive contract on this day.
    first_id: Option<usize>,
}

pub(crate) struct Chain {
    pub(super) contracts: Vec<Contract>,
    by_stock: BTreeMap<usize,Vec<(usize,usize)>>,
    surface: Option<(BTreeMap<String,usize>,screen::Filter,i64,i64,f64)>,
    offsets: Vec<usize>,
    quotes: PyBackedBytes,
    days: Vec<QuoteDay>,
    closes: Vec<i64>,
    curves: Vec<Vec<Curve>>,
    dividends: Vec<Vec<(i64,i64,i64,i64)>>,
    stock_quotes: Vec<Vec<StockQuote>>,
    cache: Arc<Mutex<Cache>>,
    limit: usize,
}

fn clock(t: i64) -> bool { t.div_euclid(DAY).unsigned_abs()<=10_000_000 }

fn decode(quotes: &[u8], i: usize) -> Quote {
    let b = &quotes[i*ROW..][..ROW];
    let get = |j: usize| i64::from_le_bytes(b[j*8..][..8].try_into().unwrap());
    Quote { id: get(0) as usize, at: get(1), known: get(2), bid: get(3), ask: get(4),
        bids: get(5), asks: get(6), spot: get(7) }
}

fn validate_rows(days: &[i64], offsets: &[usize], quotes: &[u8],
    window: impl Fn(usize)->Option<(i64,i64)>) -> Result<Vec<QuoteDay>> {
    let bytes = quotes.len();
    if bytes % ROW != 0 || offsets.len() != days.len()+1 || offsets[0] != 0 || offsets[days.len()] != bytes/ROW
        || offsets.windows(2).any(|w| w[0] > w[1]) || days.iter().any(|d| d.unsigned_abs() > 10_000_000) {
        return Err("invalid option calendar or quote boundaries".into());
    }
    let mut sessions = Vec::with_capacity(days.len());
    for (day, &date) in days.iter().enumerate() {
        let mut session = QuoteDay { first_known:DAY, first_id:None };
        let mut previous = None;
        for row in offsets[day]..offsets[day+1] {
            let q = decode(quotes,row);
            let (listed,last) = window(q.id).ok_or("unknown option contract")?;
            // Terms are ordered and validated as known by their effective date.
            if !(0..DAY).contains(&q.at) || !(q.at..DAY).contains(&q.known)
                || date*DAY + q.at > last || date < listed
                || !(0..=MAX_PRICE).contains(&q.bid) || !(q.bid..=MAX_PRICE).contains(&q.ask)
                || !q.live() && (q.bids!=0 || q.asks!=0)
                || !(0..=MAX_PRICE).contains(&q.bids) || !(0..=MAX_PRICE).contains(&q.asks) || !(0..=MAX_PRICE).contains(&q.spot)
                || previous.is_some_and(|p| p >= (q.id, q.at)) {
                return Err(format!("invalid, duplicate or out-of-order option quote on day {day}").into());
            }
            session.first_known = session.first_known.min(q.known);
            if row==offsets[day] { session.first_id = Some(q.id); }
            else if previous.is_some_and(|(id,_)| q.id!=id+1) { session.first_id = None; }
            previous = Some((q.id, q.at));
        }
        sessions.push(session);
    }
    Ok(sessions)
}

#[pyfunction]
pub(crate) fn validate_option_quotes(days: Vec<i64>, offsets: Vec<usize>, quotes: PyBackedBytes,
    windows: Vec<(i64,i64)>) -> PyResult<()> {
    validate_rows(&days,&offsets,&quotes,|i| windows.get(i).copied())?;
    Ok(())
}

impl Chain {
    pub(crate) fn read(data: &Bound<'_, PyAny>, m: &MarketBuffer, cache: &Arc<Mutex<Cache>>, limit: usize) -> PyResult<Option<Arc<Self>>> {
        let obj = data.getattr("options")?;
        if obj.is_none() { return Ok(None); }
        let quotes: PyBackedBytes = obj.getattr("quotes")?.extract()?;
        let mut chain = Self::new(obj.getattr("contracts")?.extract()?, obj.getattr("offsets")?.extract()?,
            quotes, m)?;
        chain.surface = obj.getattr("surface_spec")?.extract()?;
        chain.closes = obj.getattr("closes")?.extract()?;
        chain.curves = obj.getattr("curves")?.extract()?;
        chain.dividends = obj.getattr("dividends")?.extract()?;
        chain.stock_quotes = obj.getattr("stock_quotes")?.extract()?;
        if chain.surface.as_ref().is_some_and(|(cols,f,at,t,w)| cols.values().any(|&i| i>=6)
            || !f.valid_surface(m.n,*at,*t,*w))
            || chain.stock_quotes.len()!=m.n || chain.stock_quotes.iter().any(|rows|
            rows.windows(2).any(|w| w[0].0>=w[1].0) || rows.iter().any(|&(at,known,bid,ask,bids,asks)|
                !clock(at) || !clock(known) || known<at || known.div_euclid(DAY)!=at.div_euclid(DAY)
                || m.days.binary_search(&at.div_euclid(DAY)).is_err() || !(1..=MAX_PRICE).contains(&bid) || !(bid..=MAX_PRICE).contains(&ask)
                || !(0..=MAX_PRICE).contains(&bids) || !(0..=MAX_PRICE).contains(&asks)))
            || chain.curves.iter().any(|r| r.windows(2).any(|w| w[0].0>=w[1].0)
                || r.iter().any(|(t,a,b,c,nodes)| !clock(*t) || !(0.0..=1.0).contains(&(a.abs()+b.abs()+c.abs()))
                    || nodes.len()>64 || nodes.windows(2).any(|w| w[0].0>=w[1].0)
                    || nodes.iter().any(|(d,v)| *a!=0. || !(1..=36500).contains(d) || !(0.0..=1.0).contains(&(v.abs()+b.abs()+c.abs())))))
            || chain.dividends.iter().any(|r| r.windows(2).any(|w| w[0].0>w[1].0)
                || r.iter().any(|&(t,ex,n,d)| !clock(t) || !clock(ex) || t>=ex || !(1..=MAX_PRICE).contains(&n)
                    || !(ex.div_euclid(DAY)-10..ex.div_euclid(DAY)).contains(&d)))
            || chain.closes.len()!=m.t || chain.curves.len()!=m.n || chain.dividends.len()!=m.n
            || chain.closes.iter().any(|x| !(34200..DAY).contains(x)) {
            return Err(pyo3::exceptions::PyValueError::new_err("invalid option clock or curve dimensions"));
        }
        chain.cache = cache.clone();
        chain.limit = limit;
        Ok(Some(Arc::new(chain)))
    }

    pub(super) fn new(contracts: Vec<Contract>, offsets: Vec<usize>, quotes: PyBackedBytes, m: &MarketBuffer) -> Result<Self> {
        let mut ids = std::collections::HashSet::new();
        let mut settlements = BTreeMap::new();
        for c in &contracts {
            if c.id.is_empty() || c.id.chars().count()>100 || !ids.insert(&c.id)
                || c.observations.windows(2).any(|w| w[0].0>=w[1].0) || c.observations.iter().any(|x|
                    !clock(x.0) || !clock(x.1) || x.0<x.1
                    || x.3.iter().all(Option::is_none) || x.3.iter().enumerate().any(|(i,n)| n.is_some_and(|v|
                        !v.is_finite() || match i {
                            0 => v<=0. || v>crate::risk::MAX_OBSERVED_IV, 1 => v.abs()>100.,
                            6|7 => !(0.0..=9007199254740992.).contains(&v) || v.fract()!=0.,
                            _ => v.abs()>1e15,
                        })))
                || c.broad_index && !c.cash_settled || c.underlying >= m.n || c.terms.is_empty() || c.lag > 10 || c.expiry.unsigned_abs() > 10_000_000
                || !clock(c.last_trade) || !(0..DAY).contains(&c.expiry_at) || c.last_trade > c.expiry*DAY+c.expiry_at
                || c.terms.windows(2).any(|w| w[0].effective >= w[1].effective)
                || c.terms.iter().any(|v| v.known.unsigned_abs()>10_000_000 || v.known > v.effective || v.effective > c.expiry
                    || !(1..=1_000_000).contains(&v.multiplier) || !(1..=1_000_000).contains(&v.shares)
                    || !(1..=10000).contains(&v.contract_ratio) || !(1..=MAX_PRICE).contains(&v.strike) || v.cash.unsigned_abs() > MAX_PRICE as u64)
                || c.terms[0].contract_ratio!=1 || c.terms.windows(2).any(|w| w[1].contract_ratio!=1
                    && w[0].delivery(0)!=w[1].delivery(0)*w[1].contract_ratio as Money) {
                return Err("invalid option contract terms".into());
            }
            let mut prior = None;
            for (index,&(date,ref kind,n,observed)) in c.events.iter().enumerate() {
                let valid = match kind.as_str() {
                    "settle" => c.cash_settled && date>=c.expiry && observed<=c.expiry && index+1==c.events.len()
                        && (0..=MAX_PRICE).contains(&n) && *settlements.entry((c.underlying,c.expiry,c.expiry_at))
                            .or_insert((observed,n))==(observed,n),
                    "mark" => (0..=MAX_PRICE).contains(&n) && m.days.binary_search(&observed).is_ok(),
                    "assign"|"exercise" => !c.cash_settled && date<=c.expiry && (date==c.expiry || !c.european)
                        && (1..=100_000_000).contains(&n) && observed==date,
                    "lapse" => !c.cash_settled && date==c.expiry && n==0 && observed==date,
                    _ => false,
                };
                if !valid || observed<c.terms[0].effective || observed>date || m.days.binary_search(&date).is_err()
                    || prior.is_some_and(|d| d>=date) { return Err("invalid option event".into()); }
                prior = Some(date);
            }
        }
        // One half-open range per contiguous run. No per-quote index.
        let mut by_stock = BTreeMap::<_,Vec<(usize,usize)>>::new();
        for (id,c) in contracts.iter().enumerate() {
            let runs = by_stock.entry(c.underlying).or_insert_with(|| Vec::with_capacity(1));
            match runs.last_mut() {
                Some((_,end)) if *end==id => *end += 1,
                _ => runs.push((id,id+1)),
            }
        }
        let mut chain = Chain { contracts, by_stock, surface: None, offsets, quotes,
            days: Vec::new(), closes: vec![CLOSE; m.t], curves: vec![vec![];m.n],
            dividends: vec![vec![];m.n], stock_quotes:vec![vec![];m.n], cache: Arc::default(), limit: 0 };
        chain.days = validate_rows(&m.days,&chain.offsets,&chain.quotes,
            |i| chain.contracts.get(i).map(|c| (c.terms[0].effective,c.last_trade)))?;
        Ok(chain)
    }

    // Flat extrapolation beyond the observed tenors, linear in the rate between them.
    fn rates(&self, j: usize, now: i64, end: i64, since: i64) -> (f64,f64,f64) {
        let rows = &self.curves[j];
        let n = rows.partition_point(|r| r.0<=now);
        let Some((_,flat,y,b,nodes)) = rows[..n].last().filter(|r| r.0>=since) else { return (0.,0.,0.); };
        let days = (end-now) as f64/DAY as f64;
        let i = nodes.partition_point(|x| (x.0 as f64)<days);
        let rate = match (nodes[..i].last(),nodes.get(i)) {
            (Some(&(lo,a)),Some(&(hi,z))) => a+(z-a)*(days-lo as f64)/(hi-lo) as f64,
            (Some(x),_) | (_,Some(x)) => x.1,
            _ => *flat,
        };
        (rate,*y,*b)
    }

    // Assignment is a deterministic scenario at today's close. The cum-date
    // and every dividend must already have been announced. Never inspect t+1.
    fn ex_dividend(&self, m: &MarketBuffer, day: usize, id: usize, v: Terms, since: i64) -> Result<bool> {
        let c = &self.contracts[id];
        let j = c.underlying;
        let date = m.days[day];
        let now = date*DAY+self.closes[day];
        let expiry = c.expiry*DAY+c.expiry_at;
        let dividend = self.dividends[j].iter().take_while(|x| x.0<=now)
            .filter(|x| x.0>=since && x.3==date && x.1<expiry)
            .try_fold(0,|n,x| add(&n,&(x.2 as Money*v.shares as Money)))?;
        let spot = m.close_atoms[day*m.n+j];
        let intrinsic = v.delivery(spot);
        if dividend==0 || spot<=0 || intrinsic<=0 { return Ok(false); }
        let Some(q) = self.quotes(day,id).next_back() else { return Ok(false); };
        // The cum-dividend call already reflects the announced dividend.
        // Compare the unrounded closing midpoint with immediate exercise.
        if q.at!=self.closes[day] || q.bid==0 || (q.bid+q.ask) as Money*v.multiplier as Money>2*intrinsic {
            return Ok(false);
        }
        let rate = self.rates(j,now,expiry,since).0.max(0.);
        let carry = -v.delivery(0) as f64*(1.-(-rate*(expiry-now) as f64/(365.*DAY as f64)).exp());
        Ok(dividend as f64>carry.max(0.))
    }

    // The immutable byte string is shared with Python. Decode only requested rows.
    fn row(&self, i: usize) -> Quote { decode(&self.quotes,i) }

    // Signals can wait for publication. Orders can hit only live, firm quotes.
    fn snapshots<T, const SIGNAL: bool>(&self, day: usize, ids: impl ExactSizeIterator<Item=usize>, earliest: i64, paper: bool, sync: bool,
        mut observe: impl FnMut(&[Quote])->Option<T>) -> Option<T> {
        let mut streams = ids.map(|id| {
            let mut rows = self.quotes(day,id);
            let mut last = if paper { rows.next_back() } else { None };
            std::iter::from_fn(move || if paper { last.take() } else { rows.next() })
                .filter(move |q| q.live() && q.at>=earliest && q.at>=34200 && (SIGNAL || q.known==q.at) && (!sync || q.spot>0))
        });
        let mut first = streams.next()?;
        if streams.len()==0 { return first.find_map(|q| observe(&[q])); }
        let mut rest: Vec<_> = streams.map(Iterator::peekable).collect();
        let mut batch = Vec::with_capacity(rest.len()+1);
        'time: for q in first {
            batch.clear();
            batch.push(q);
            for stream in &mut rest {
                while stream.next_if(|v| v.at<q.at).is_some() {}
                let other = stream.peek()?;
                if other.at!=q.at || sync && other.spot!=q.spot { continue 'time; }
                batch.push(*other);
            }
            if let Some(value) = observe(&batch) { return Some(value); }
        }
        None
    }

    fn partition(&self, mut a: usize, mut b: usize, before: impl Fn(Quote)->bool) -> usize {
        while a<b {
            let i = a+(b-a)/2;
            if before(self.row(i)) { a = i+1; } else { b = i; }
        }
        a
    }

    fn first_row(&self, day: usize, id: usize) -> usize {
        let (a,b) = (self.offsets[day],self.offsets[day+1]);
        if id==0 || a==b { return a; }
        if id>=self.contracts.len() { return b; }
        if let Some(first) = self.days[day].first_id { return a+id.saturating_sub(first).min(b-a); }
        // A uniform tape lands exactly on the cut. Check both neighbours even on equal counts.
        let i = a+id.saturating_mul(b-a)/self.contracts.len();
        if (i==a || self.row(i-1).id<id) && self.row(i).id>=id { return i; }
        self.partition(a,b,|q| q.id<id)
    }

    fn range(&self, day: usize, id: usize) -> Range<usize> {
        self.first_row(day,id)..self.first_row(day,id+1)
    }

    fn stock_ranges<'a>(&'a self, day: usize, runs: &'a [(usize,usize)]) -> impl Iterator<Item=Range<usize>> + 'a {
        runs.iter().map(move |&(lo,end)| self.first_row(day,lo)..self.first_row(day,end))
    }

    // The spot belongs to the underlying, including when the quoting option never fills.
    fn stock_spot(prior: (i64,i64), rows: impl Iterator<Item=Quote>) -> Result<(i64,i64)> {
        let last = rows.filter(|q| q.at>=34200 && q.spot>0).fold(prior,|(at,px),q| {
            if q.at>at { (q.at,q.spot) }
            else if q.at==at && q.spot!=px { (at,-1) }
            else { (at,px) }
        });
        if last.1<0 { return Err("conflicting underlying spot at the same observation time".into()); }
        Ok(last)
    }

    fn quoted_spot(&self, day: usize, j: usize, at: i64, fallback: i64) -> Result<i64> {
        let rows = self.stock_ranges(day,&self.by_stock[&j]).flatten().map(|i| self.row(i));
        Ok(Self::stock_spot((0,fallback),rows.filter(|q| q.known<=at))?.1)
    }

    // A funding probe at the deadline and the settled position must use the same fixing.
    fn fixing(&self, m: &MarketBuffer, day: usize, at: i64, id: usize, since: i64) -> Result<Option<i64>> {
        let c = &self.contracts[id];
        if !c.cash_settled || day==m.t || (m.days[day],at)<(c.expiry,c.expiry_at) { return Ok(None); }
        let date = m.days[day];
        let j = c.underlying;
        let k = day*m.n+j;
        let px = if date>c.expiry || c.expiry_at<34200 { 0 }
            else if c.expiry_at>=self.closes[day] { m.close_atoms[k] }
            else { self.quoted_spot(day,j,c.expiry_at,m.open_atoms[k])? };
        Ok(Some(if px>0 { px } else {
            let first = m.days.partition_point(|&d| d*DAY<since);
            let prior = last_price::<Money>(m,j,first,day)?;
            let reference = if date==c.expiry { ex_price(m,k,&prior)? } else { prior };
            i64::try_from(reference).map_err(|_| "expiry reference overflow")?
        }))
    }

    // Publication order can differ from quote order.
    // Reverse indices of quotes that become the latest observation at least once.
    // Equal publication times prefer the newer observation. Consumers advance
    // from the back and never expose a quote before its publication.
    fn publications(&self, day: usize, id: usize) -> Vec<usize> {
        let mut deadline = self.closes[day]+1;
        self.range(day,id).rev().filter(|&i| {
            let q = self.row(i);
            if q.known>=deadline { return false; }
            deadline = q.known;
            true
        }).collect()
    }

    fn visible(&self, mut rows: Range<usize>, at: i64) -> Option<(usize,Quote)> {
        let last = rows.next_back()?;
        let q = self.row(last);
        if q.known<=at { return Some((last,q)); }
        if q.at>at { rows.end = self.partition(rows.start,rows.end,|q| q.at<=at); }
        rows.rev().map(|i| (i,self.row(i))).find(|(_,q)| q.known<=at)
    }

    // The stock auction must reserve a short's visible premium before allocating
    // equity. A withdrawal freezes the last premium that actually became visible.
    fn opening_premium(&self, day: usize, id: usize, mut at: i64, p: &mut Position, multiplier: i64) {
        let mut rows = self.range(day,id);
        while let Some((i,q)) = self.visible(rows.clone(),at) {
            p.premium_at = p.premium_at.max(q.at);
            if q.live() {
                p.premium = q.mid() as Money*multiplier as Money;
                break;
            }
            rows.end = i;
            at = q.known-1;
        }
    }

    // Bracket one contiguous contract at a time. Publication can lag but never precedes observation.
    #[inline]
    fn next_published(&self, rows: &mut Range<usize>, at: i64) -> Option<(usize,Quote)> {
        while let Some(first) = rows.next() {
            let q = self.row(first);
            if rows.start==rows.end || self.row(rows.start).id!=q.id {
                if q.known<=at { return Some((first,q)); }
                continue;
            }
            let mut step = 2;
            while first+step<rows.end && self.row(first+step).id==q.id { step *= 2; }
            rows.start = self.partition(first+step/2+1, (first+step).min(rows.end), |v| v.id==q.id);
            if q.at>at { continue; }
            if let Some(pair) = self.visible(first..rows.start,at) { return Some(pair); }
        }
        None
    }

    fn quotes(&self, day: usize, id: usize) -> impl DoubleEndedIterator<Item=Quote> + '_ {
        self.range(day,id).map(|i| self.row(i)).filter(move |q| q.known <= self.closes[day])
    }
}

#[derive(FromPyObject, Default)]
#[pyo3(from_item_all)]
pub(crate) struct Leg {
    pub id: Option<usize>,
    pub quantity: i64,
    pub put: Option<bool>,
    pub dte: Option<i64>,
    pub strike_atoms: Option<i64>,
    pub moneyness_bps: Option<i64>,
    pub delta: Option<f64>,
}

#[derive(FromPyObject, Default)]
#[pyo3(from_item_all)]
pub(crate) struct Rule {
    pub underlying: Option<usize>,
    pub stock: bool,
    pub units: i64,
    pub size_by: String,
    pub tranches: usize,
    pub tranche_days: Option<i64>,
    pub beta_window: Option<usize>,
    pub beta_bps: Option<i64>,
    pub legs: Vec<Leg>,
    pub fee_atoms: i64,
    pub exercise_fee_atoms: i64,
    pub assignment_fee_atoms: i64,
    pub early_assignment: bool,
    pub all_or_none: bool,
    pub allow_naked: bool,
    pub naked_margin_bps: i64,
    pub stale_days: u8,
    pub hedge_underlying: Option<usize>,
    pub risk_source: String,
    pub execution: String,
    pub wheel: bool,
    pub net_limit_atoms: Option<i64>,
    pub exit_unselected: bool,
    pub exit_dte: Option<i64>,
    pub roll_dte: Option<i64>,
    pub hold_days: Option<usize>,
    pub take_profit_bps: Option<i64>,
    pub stop_loss_bps: Option<i64>,
    pub max_age: Option<i64>,
    pub max_spread_bps: Option<i64>,
    pub min_volume: Option<i64>,
    pub min_open_interest: Option<i64>,
    pub dte_tolerance: Option<i64>,
    pub entry_at: Option<i64>,
    pub hedge_band: Option<i64>,
    pub limits: [Option<f64>;4],
}

pub(crate) struct Strategy {
    pub chain: Arc<Chain>,
    pub rule: Rule,
}

impl Strategy {
    pub(crate) fn new(rule: Rule, chain: Option<&Arc<Chain>>) -> Result<Self> {
        let chain = chain.ok_or("option strategy requires a chain")?;
        if !(1..=MAX_LEGS).contains(&rule.legs.len()) || !rule.valid_size(chain) || rule.stale_days > 5
            || rule.limits.iter().flatten().any(|v| !v.is_finite() || *v<0.)
            || !(1..=52).contains(&rule.tranches) || (rule.tranches>1)!=rule.tranche_days.is_some()
            || rule.tranche_days.is_some_and(|d| !(1..=365).contains(&d) || rule.wheel || rule.legs.iter().any(|l| l.id.is_some()))
            || rule.wheel && (rule.stock || rule.underlying.is_none() || rule.allow_naked || rule.legs.len()!=2
                || rule.legs[0].put==rule.legs[1].put || rule.legs.iter().any(|l| l.put.is_none() || l.quantity != -1))
            || rule.naked_margin_bps!=0 && (!rule.allow_naked || !(1000..=10000).contains(&rule.naked_margin_bps))
            || rule.entry_at.is_some_and(|at| !(34200..DAY-1).contains(&at))
            || !(1..=1_000_000).contains(&rule.units) || [rule.fee_atoms,rule.exercise_fee_atoms,rule.assignment_fee_atoms].iter().any(|n| !(0..=MAX_PRICE).contains(n))
            || [rule.underlying,rule.hedge_underlying].into_iter().flatten().any(|j| j>=chain.curves.len())
            || !matches!(rule.risk_source.as_str(),"model"|"external")
            || !matches!(rule.execution.as_str(),"combo"|"legged")
            || rule.execution=="legged" && (rule.all_or_none || rule.net_limit_atoms.is_some())
            || rule.roll_dte.is_some() && (rule.exit_dte.is_some() || rule.legs.iter().any(|x| x.id.is_some()))
            || rule.hold_days.is_some_and(|n| !(1..=1_000_000).contains(&n))
            || [rule.take_profit_bps,rule.stop_loss_bps].into_iter().flatten().any(|n| !(1..=100_000_000).contains(&n))
            || [rule.exit_dte,rule.roll_dte,rule.dte_tolerance].into_iter().flatten().any(|n| !(0..=36500).contains(&n))
            || rule.max_spread_bps.is_some_and(|n| !(0..=20000).contains(&n))
            || rule.max_age.is_some_and(|n| !(0..DAY).contains(&n))
            || rule.net_limit_atoms.is_some_and(|n| n.unsigned_abs()>1_000_000_000_000_000_000)
            || [rule.min_volume,rule.min_open_interest].into_iter().flatten().any(|n| !(0..=1<<53).contains(&n))
            || rule.legs.iter().any(|leg| !(1..=100).contains(&leg.quantity.unsigned_abs()) || match leg.id {
                Some(id) => leg.put.is_some() || leg.dte.is_some() || leg.strike_atoms.is_some() || leg.delta.is_some()
                    || leg.moneyness_bps.is_some() || chain.contracts.get(id).is_none_or(|c| Some(c.underlying)!=rule.hedge_underlying.or(rule.underlying)),
                None => leg.put.is_none() || leg.dte.is_none_or(|d| !(0..=36500).contains(&d))
                    || [leg.delta.is_some(),leg.strike_atoms.is_some(),leg.moneyness_bps.is_some()].into_iter().filter(|x| *x).count()!=1
                    || leg.strike_atoms.is_some_and(|k| !(1..=MAX_PRICE).contains(&k))
                    || leg.delta.is_some_and(|v| !v.is_finite() || v==0. || v.abs()>1. || Some(v<0.)!=leg.put)
                    || leg.moneyness_bps.is_some_and(|v| !(-9999..=1_000_000).contains(&v)),
            }) {
            return Err("invalid option strategy".into());
        }
        Ok(Self { rule, chain: chain.clone() })
    }
}

// day, contract, event, signed contract change, price, fees, cash flow, delivered shares, settlement day
type Mark = (usize,usize,usize,i64,i64,&'static str,usize,Option<(i64,i64,i64)>);
pub(crate) type Posting = (usize, (usize,usize), &'static str, i64, i64, Money, Money, Money, usize, i64, i64, &'static str);

#[derive(Clone, Default)]
pub(crate) struct Journal {
    pub fills: usize,
    pub rejected: usize,
    pub shortfalls: usize,
    pub sizing_rejections: usize,
    pub limit_rejections: usize,
    pub limit_missing: usize,
    pub stale: usize,
    pub failed: usize,
    pub broken: usize,
    pub screened: usize,
    pub gaps: usize,
    pub hedge_fills: usize,
    pub hedge_rejections: usize,
    pub hedges: Vec<(usize,usize,i64,i64,Money,Money,Money,Money)>,
    pub calls: usize,
    pub open_risk: bool,
    pub pnl: Money,
    pub events: Vec<Posting>,
    pub marks: Vec<Money>,
    pub collateral: Vec<Money>,
    pub account: Vec<(Option<f64>,Money)>,
    pub positions: Vec<(usize, usize, i64, i64)>,
    pub blocked: Vec<(usize,Option<usize>,i64,&'static str)>,
    pub history: Vec<Mark>,
}

#[derive(Clone, Default)]
struct Position {
    slot: usize,
    qty: i64,
    mark: i64, // closing quote, per quoted unit
    premium: Money, // latest visible amount per contract, in its own quote units
    value: Money,
    last: usize,
    opened: usize,
    filled_at: (usize,i64),
    premium_at: i64,
    opening_credit: Money, // usable against this covered liability only, until the close
    expiry_spot: Option<i64>,
    entry: Money, // signed total basis of the remaining contracts
}

impl Position {
    fn reduce(&mut self, n: i64) -> Result<()> {
        let left = self.qty-n;
        self.entry = if left==0 { 0 } else {
            let basis = mul(&self.entry.abs(),&(left.abs() as Money))?;
            rounded(&basis,&(self.qty.abs() as Money),Rounding::HalfEven)?*left.signum() as Money
        };
        self.qty = left;
        Ok(())
    }
}

type Holdings = BTreeMap<usize, Position>;

fn accumulate(x: &mut Money, delta: Money) -> Result<()> {
    *x = add(x,&delta)?;
    Ok(())
}

fn credit<M: MoneyOps>(qty: &M, price: &M, initial: i64) -> Result<M> {
    let value = mul(qty,price)?;
    sub(&value,&portion(&margin::abs(&value)?, &M::from(initial.into()), Rounding::Ceiling)?)
}

fn gcd(mut a: i64,mut b: i64) -> i64 {
    while b!=0 { (a,b)=(b,a%b); }
    a
}

struct FillLeg {
    id: usize,
    ratio: i64,
    price: i64,
    mid: i64,
    multiplier: Money,
}

struct Ticket {
    at: i64,
    spot: i64,
    decision: i64,
    fills: Vec<FillLeg>,
    rest: Vec<(usize,i64)>,
    size: i64,
    requested: i64,
    launch: bool,
    reason: &'static str,
}

#[derive(Default)]
struct Group {
    ids: Vec<usize>,
    claims: usize,
    slots: u64,
    pending: Option<Vec<usize>>,
    spot: i64,
    spot_at: i64,
    reserved: Reserve,
}

#[derive(Clone, Default)]
pub(crate) struct OptionAmounts {
    pub gross: Money,
    pub fees: Money,
    pub sell_tax: Money, // Included in fees, reported separately by attribution.
    pub spread: Money,
    pub turnover: Money,
}

#[derive(Default)]
struct Clearing {
    // Positive credits are not buying power before settlement.
    payments: BTreeMap<usize,Money>,
    risk: Option<(i64,[f64;4])>,
    reserved: Reserve,
    amounts: BTreeMap<usize,OptionAmounts>,
    total: Option<OptionAmounts>, // Only attribution needs a row for each name.
    traded: Money,
    fees: Money,
    debits: Money,
}

impl Clearing {
    fn post(&mut self, day: usize, value: Money) -> Result<()> {
        accumulate(self.payments.entry(day).or_default(),value)
    }
}

impl Config {
    pub(crate) fn check_option_open(&self, limit: Option<i64>, cap: Option<i64>, impact: i64) -> Result<()> {
        if self.execution_price!=ExecutionPrice::Open || limit.is_some() {
            return Err("option strategies require open equity execution without intraday equity limits".into());
        }
        if (cap.is_some() || impact!=0) && self.volume_feature.is_none() {
            return Err("option strategies with participation or impact require opening volume_feature".into());
        }
        Ok(())
    }
}

pub(super) struct Stock<'a,M> {
    pub delist: &'a Delistings,
    pub receivable: &'a M,
    pub sides: &'a [i8],
    pub shares: &'a mut [M],
    pub held: &'a mut Vec<usize>,
    pub flags: &'a mut [bool],
    pub marks: &'a mut [M],
}

pub(super) struct Book<'a> {
    chain: &'a Chain,
    rule: &'a Rule,
    since: i64,
    held: Holdings,
    queue: strategy::Queue,
    fills: Vec<FillLeg>,
    group_buf: BTreeMap<usize,Group>,
    signals: Vec<(usize,usize,Option<i64>,bool)>,
    payments: BTreeMap<usize,Money>,
    locks: Security,
    repair: std::collections::BTreeSet<(usize,usize)>,
    launched: BTreeMap<usize,i64>,
    pub net: Money,
    pub gross: Money,
    pub reserved: Money,
    debt: BTreeMap<usize,Money>,
    delivered: BTreeMap<usize,Money>,
    pub journal: Journal,
    detail: bool,
}

impl<'a> Book<'a> {
    pub(super) fn new(strategy: &'a Strategy, detail: bool, first: i64) -> Self {
        Self { since: first*DAY, chain: &strategy.chain, rule: &strategy.rule, held: BTreeMap::new(),
            queue: BTreeMap::new(), fills: Vec::new(), group_buf: BTreeMap::new(),
            signals: Vec::new(), payments: BTreeMap::new(), locks: Security::default(), repair: Default::default(), launched: BTreeMap::new(),
            net: 0, gross: 0, reserved: 0, debt: BTreeMap::new(), delivered: BTreeMap::new(), journal: Journal::default(), detail }
    }

    pub(super) fn select_rule(&mut self, segment: Option<&TargetSegment<'a>>) {
        if let Some(s) = segment.and_then(|s| s.options) { self.rule = &s.rule; }
    }

    pub(super) fn active(&self) -> bool { !self.held.is_empty() || !self.debt.is_empty() || !self.delivered.is_empty() }

    // A halt does not erase collateral. Carry the same ex-price as the stock
    // ledger, even for a short option with no shares in that underlying.
    fn spot<M: MoneyOps>(&self, m: &MarketBuffer, day: usize, j: usize, raw: i64, shares: &[M], marks: &[M]) -> Result<i64> {
        if raw>0 { return Ok(raw); }
        // Only held shares carry an updated mark, including actual intraday hedges.
        let value = if shares[j].is_zero() {
            let reset = m.days.partition_point(|&d| d*DAY<self.since);
            let p = last_price::<Money>(m,j,reset,day)?;
            if day==m.t { p } else { ex_price(m,day*m.n+j,&p)? }
        } else { marks[j].as_i128().ok_or("option reference overflow")? };
        Ok(i64::try_from(value).map_err(|_| "option reference overflow")?)
    }

    fn order_spot<M: MoneyOps>(&self, ex: &Execution<M>, j: usize, tick: i64) -> Result<i64> {
        let price = if tick>0 { tick } else { ex.prices[j] };
        self.spot(ex.m,ex.day,j,price,ex.shares,ex.marks)
    }

    fn freeze(&mut self, m: &MarketBuffer, day: usize, at: i64) -> Result<()> {
        if self.rule.allow_naked {
            for (&id,p) in &mut self.held {
                if p.qty<0 && p.expiry_spot.is_none() {
                    p.expiry_spot = self.chain.fixing(m,day,at,id,self.since)?;
                }
            }
        }
        Ok(())
    }

    fn payable(&self) -> Result<Money> { self.debt.values().try_fold(0,|a,v| add(&a,v)) }

    pub(super) fn reserve<M: MoneyOps>(&mut self, m: &MarketBuffer, day: usize, shares: &[M], marks: &[M], prices: &[i64], margin: bool) -> Result<()> {
        self.freeze(m,day,34200)?;
        let date = m.days[day.min(m.t-1)];
        self.debt.remove(&day);
        // A settled payable does not close the shares delivered into the next fold.
        if day<m.t {
            for (&id,p) in &mut self.held {
                let c = &self.chain.contracts[id];
                let ratio = c.ratio(m,day).ok_or("contract ratio overflow")?;
                if ratio!=1 {
                    let old = p.qty;
                    p.qty = old.checked_mul(ratio).filter(|n| n.unsigned_abs()<=100_000_000)
                        .ok_or("contract count after split exceeds limit")?;
                    p.premium = rounded(&p.premium,&(ratio as Money),Rounding::Ceiling)?;
                    if self.detail { self.journal.events.push((day,(id,p.slot),"split",p.qty-old,0,0,0,0,day,0,-1,"adjustment")); }
                }
                if margin && p.qty<0 && date<=c.expiry {
                    let at = if date==c.expiry { c.expiry_at.min(34200) } else { 34200 };
                    self.chain.opening_premium(day,id,at,p,c.terms(date).unwrap().multiplier);
                }
            }
        }
        for (&j,n) in &mut self.delivered {
            let matched = shares[j].clone().clamp(M::from((*n).min(0)),M::from((*n).max(0)));
            *n = matched.as_i128().ok_or_else(|| overflow("delivery"))?;
        }
        self.delivered.retain(|_,n| *n!=0);
        self.locks = self.security(self.held.iter(),shares,|j| self.spot(m,day,j,prices[j],shares,marks),date,margin)?;
        // Margin equity already includes each signed unsettled payment.
        self.reserved = if margin { self.locks.charge(true)? } else { add(&self.locks.cash,&self.payable()?)? };
        Ok(())
    }

    // NAV already includes unsettled debits. Encumber them only in spendable cash.
    pub(super) fn locked_cash(&self) -> Money { self.locks.cash }

    pub(super) fn margin_base<M: MoneyOps>(&self, gross: &M, invested: &M) -> Result<(M,M)> {
        let called = M::from(self.locks.called);
        Ok((sub(gross,&called)?,sub(invested,&called)?))
    }

    pub(super) fn unfunded_delivery<M: MoneyOps>(&self, free: &M) -> bool {
        !self.delivered.is_empty() && free < &M::from(-self.locks.cash)
    }

    pub(super) fn cash_gap<M: MoneyOps>(&self, free: &M, unsettled: &M) -> Result<M> {
        // free already excludes payables. Proceeds prevent repeated liquidation
        // during settlement, but never enter an opening order's budget.
        sub(&M::default(),&add(&add(free,unsettled)?,&M::from(self.payable()?))?)
    }

    pub(super) fn protect<M: MoneyOps>(&self, flow: &mut Flow<M>, shares: &[M]) -> Result<()> {
        for q in &mut flow.ready {
            if let Some(&lock) = self.locks.shares.get(&q.j) {
                let limit = sub(&M::from(lock),&shares[q.j])?;
                q.delta = if lock>0 { q.delta.clone().max(limit.min(M::default())) }
                    else { q.delta.clone().min(limit.max(M::default())) };
            }
        }
        Ok(())
    }

    pub(super) fn bankrupt(&mut self, day: usize) {
        // The day's signed mark remains a P&L voucher, never live inventory.
        self.held.clear();
        self.repair.clear();
        self.launched.clear();
        self.delivered.clear();
        self.debt.clear();
        self.locks = Security::default();
        self.net = 0;
        self.gross = 0;
        self.reserved = 0;
        self.journal.open_risk = false;
        while self.journal.history.last().is_some_and(|x| x.0 == day) { self.journal.history.pop(); }
        if let Some(last) = self.journal.collateral.last_mut() { *last = 0; }
        if let Some(last) = self.journal.account.last_mut() { *last = (Some(0.),0); }
    }

    pub(super) fn at_close(&self) -> Box<Journal> {
        let mut closed = Box::new(self.journal.clone());
        closed.positions = self.held.iter().map(|(&id,p)| (id,p.slot,p.qty,p.mark)).collect();
        closed
    }

    pub(super) fn finish(mut self, len: usize) -> Box<Journal> {
        if self.detail {
            self.journal.marks.resize(len,0);
            self.journal.collateral.resize(len,0);
            if !self.journal.account.is_empty() { self.journal.account.resize(len,(Some(0.),0)); }
        }
        self.journal.positions = self.held.into_iter().map(|(id,p)| (id,p.slot,p.qty,p.mark)).collect();
        Box::new(self.journal)
    }

    // A synthetic complex fill requires one common timestamp. A quoted side
    // with no price or no size cannot participate, even in a zero-cost replay.
    fn match_legs<M>(&mut self, ex: &Execution<M>, legs: &[(usize,i64)], earliest: i64, limit: Option<i64>, asof: i64) -> Option<(Vec<FillLeg>,i64,i64,i64)> {
        let result = &mut self.fills;
        let paper = ex.day==self.chain.closes.len();
        let day = ex.day-usize::from(paper);
        self.chain.snapshots::<_,false>(day, legs.iter().map(|l| l.0), earliest, paper, self.rule.entry_at.is_some(), |quotes| {
            let mut size = i64::MAX;
            let mut spot = 0;
            result.clear();
            result.reserve_exact(legs.len());
            for (&(id,ratio),&q) in legs.iter().zip(quotes) {
                let (px, n) = if ratio > 0 { (q.ask,q.asks) } else { (q.bid,q.bids) };
                if px == 0 || n < ratio.abs() { return None; }
                size = size.min(n/ratio.abs());
                let mid = q.mid();
                let price = (mid + ex.c.spread_scale*(px-mid)).max(1);
                let c = &self.chain.contracts[id];
                if ex.date*DAY+q.at>c.last_trade { return None; }
                let multiplier = c.terms(asof)?.multiplier as Money;
                if q.spot>0 {
                    if spot!=0 && q.spot!=spot { return None; }
                    spot = q.spot;
                }
                result.push(FillLeg { id, ratio, price, mid, multiplier });
            }
            if limit.is_some_and(|cap| result.iter().map(|f| f.ratio as Money * f.price as Money * f.multiplier)
                .sum::<Money>() > cap as Money) { return None; }
            Some((std::mem::take(result),size,quotes[0].at,spot))
        })
    }

    // Match first, then let the shared account consume tickets in exchange order.
    fn ticket<M: MoneyOps>(&mut self, ex: &Execution<M>, legs: &[(usize,i64)], requested: i64,
        reason: &'static str, earliest: i64, decision: i64) -> Option<Ticket> {
        let paper = ex.day==ex.m.t;
        let opening = reason=="entry";
        let (legs,rest) = if opening && self.rule.execution=="legged" { legs.split_at(1) } else { (legs,&[][..]) };
        let limit = if opening { self.rule.net_limit_atoms } else { None };
        let block = |book: &mut Self,why| {
            if paper {
                for &(id,qty) in legs {
                    book.journal.blocked.push((book.chain.contracts[id].underlying,Some(id),qty*requested,why));
                }
            }
            None
        };
        let asof = ex.m.days[ex.day.min(ex.m.t-1)];
        if paper && legs.iter().any(|&(id,_)| self.chain.contracts[id].terms.iter().any(|v|
            v.known<=asof && v.effective>asof && v.effective<=ex.date)) {
            return block(self,"contract_adjustment");
        }
        let matched = self.match_legs(ex,legs,earliest,limit,asof);
        let Some((fills,size,at,spot)) = matched else { return block(self,"no_executable_quote"); };
        if self.rule.all_or_none && size<requested && !matches!(reason,"margin_call"|"repair") {
            return block(self,"all_or_none");
        }
        Some(Ticket { at,spot,decision,fills,rest:rest.to_vec(),size,requested,launch:false,reason })
    }

    fn positions<'b>(&'b self, ids: &'b [usize]) -> impl Iterator<Item=(&'b usize,&'b Position)> + Clone {
        ids.iter().map(|id| (id,&self.held[id]))
    }

    fn execute<M: MoneyOps>(&mut self, ex: &Execution<M>, order: &Ticket, group: &mut Group, cl: &mut Clearing, slot: usize) -> Result<i64> {
        let (at,reason,requested) = (order.at,order.reason,order.requested);
        let fills = &order.fills;
        let day = ex.day;
        let asof = ex.m.days[day.min(ex.m.t-1)];
        let closing = reason!="entry";
        let fee = self.rule.fee_atoms as Money * ex.c.spread_scale as Money;
        let debit = |f: &FillLeg| f.ratio as Money * f.price as Money * f.multiplier + f.ratio.abs() as Money * fee;
        let unit_cost: Money = fills.iter().map(debit).sum();
        let mut credit = (-unit_cost).max(0);
        let mut credits = [0;MAX_LEGS];
        if !closing {
            for (f,offset) in fills.iter().zip(&mut credits).filter(|(f,_)| f.ratio<0) {
                *offset = (credit / -(f.ratio as Money)).min(f.price as Money*f.multiplier);
                credit += *offset*f.ratio as Money;
            }
        }
        let mut units = requested.min(order.size);
        let spot = group.spot;
        let previous = group.reserved;
        let other = add(&cl.debits,&sub(&cl.reserved.due,&previous.due)?)?;
        let available = sub(&ex.balance,&M::from(other))?;
        let cost = |n| unit_cost.max(0)*n as Money;
        // A voluntary close may consume cash or remove protection. Test the
        // residual position, including the collateral actually released.
        let flat = closing && units==requested && fills.len()==group.ids.len();
        if flat && (unit_cost<=0 || M::from(cost(units))<=available) {
            group.reserved = Reserve::default();
        } else if reason!="margin_call" {
            // An unaffordable full exit leaves zero collateral in the projection.
            // Only a smaller fill can make that ticket feasible.
            let resize = units>1 && !self.rule.all_or_none;
            let paid = !closing && group.ids.is_empty() && fills.iter().all(|f| f.ratio>0);
            let mut trial = Vec::new();
            if !paid && (!flat || resize) {
                trial.reserve_exact(fills.len());
                for (f,&offset) in fills.iter().zip(&credits) {
                    let mut p = if closing { self.held[&f.id].clone() } else { Position { opening_credit:offset,..Position::default() } };
                    p.premium = f.mid as Money*f.multiplier;
                    if !closing && f.ratio<0 && self.rule.allow_naked {
                        p.expiry_spot = self.chain.fixing(ex.m,day,at,f.id,self.since)?;
                    }
                    trial.push(p);
                }
            }
            let margin = ex.c.initial_margin_bps.is_some();
            let mut funded = |n: i64,unit: i64,path: &mut Vec<i64>| -> Result<(i64,Reserve)> {
                for (p,f) in trial.iter_mut().zip(fills) {
                    let held = if closing { self.held[&f.id].qty } else { 0 };
                    p.qty = held+f.ratio*n;
                }
                let rest = self.positions(&group.ids).filter(|(id,_)| !closing || !fills.iter().any(|f| f.id==**id));
                let changed = fills.iter().zip(&trial).map(|(f,p)| (&f.id,p));
                let price = |j| self.order_spot(ex,j,spot);
                let locks = if paid { Security::default() } else if unit==0 {
                    self.security(rest.chain(changed),ex.shares,price,asof,margin)?
                } else {
                    self.project(rest.chain(changed),ex.shares,price,asof,margin,(unit,|b| path.push(b)))?
                };
                let reserve = locks.initial(ex.c)?;
                let ok = locks.uncovered==0 && M::from(add(&cost(n),&reserve.due)?)<=available;
                if unit!=0 { path.push(i64::from(ok)); }
                Ok(if ok { (n,reserve) } else { (0,previous) })
            };
            let mut fill = if flat { (0,previous) } else { funded(units,0,&mut Vec::new())? };
            if fill.0==0 {
                // A short can be partly naked. Either end may fail funding
                // while an interior quantity releases just enough collateral.
                if resize {
                    let j = self.chain.contracts[fills[0].id].underlying;
                    let (unit,step) = self.cover_step(asof,&ex.shares[j],&group.ids,fills);
                    fill = collateral::minimize(units-1,step,|n,path| {
                        let v = funded(n,unit,path)?;
                        Ok((-v.0,v))
                    })?;
                }
                units = fill.0;
                self.journal.shortfalls += 1;
                if units==0 {
                    if day==ex.m.t {
                        for f in fills {
                            self.journal.blocked.push((self.chain.contracts[f.id].underlying,Some(f.id),
                                f.ratio*requested,"insufficient_collateral"));
                        }
                    }
                    return Ok(0);
                }
            }
            group.reserved = fill.1;
            if !closing {
                if !self.within_limits(ex.m,(day,at),ex.shares,M::default(),Some((order,units)),&mut cl.risk)? {
                    group.reserved = previous;
                    if day==ex.m.t {
                        for f in fills {
                            self.journal.blocked.push((self.chain.contracts[f.id].underlying,Some(f.id),f.ratio*units,"greek_limit"));
                        }
                    }
                    return Ok(0);
                }
                group.ids.extend(fills.iter().map(|f| f.id));
            }
        }
        accumulate(&mut cl.debits,cost(units))?;
        let due = day + usize::from(unit_cost < 0);
        cl.post(due,-unit_cost*units as Money)?;
        for (f,&offset) in fills.iter().zip(&credits) {
            let qty = units*f.ratio;
            let amount = qty.abs() as Money * f.multiplier;
            let cost = qty.abs() as Money * fee;
            let cash = -debit(f)*units as Money;
            let pos = self.held.entry(f.id).or_default();
            if closing { pos.reduce(-qty)?; } else {
                pos.slot = slot;
                pos.opening_credit = offset;
                pos.opened = day;
                pos.entry = qty as Money*f.price as Money*f.multiplier;
                pos.qty = qty;
            }
            pos.premium = f.mid as Money*f.multiplier;
            pos.premium_at = at;
            pos.filled_at = (day,at);
            let row = cl.total.as_mut().unwrap_or_else(|| cl.amounts.entry(self.chain.contracts[f.id].underlying).or_default());
            accumulate(&mut row.gross,cash + cost)?;
            accumulate(&mut row.fees,cost)?;
            accumulate(&mut row.spread,amount*(f.price-f.mid).abs() as Money)?;
            accumulate(&mut row.turnover,amount*f.price as Money)?;
            accumulate(&mut cl.traded,amount*f.price as Money)?;
            accumulate(&mut cl.fees,cost)?;
            self.journal.fills += 1;
            if self.detail { self.journal.events.push((day,(f.id,pos.slot),"fill",qty,f.price,cost,cash,0,due,at,order.decision,reason)); }
        }
        if closing {
            cl.risk = None;
            group.ids.retain(|id| self.held[id].qty!=0);
        }
        cl.reserved = cl.reserved.replace(previous,group.reserved)?;
        Ok(units)
    }

    fn settle<M: MoneyOps>(&mut self, ex: Execution<M>, held: &mut Vec<usize>, flags: &mut [bool], cl: &mut Clearing) -> Result<()> {
        let Execution { m,c:cfg,day,date,delist,shares,.. } = ex;
        self.net = 0;
        self.gross = 0;
        for (&id, pos) in &mut self.held {
            let c = &self.chain.contracts[id];
            let j = c.underlying;
            let k = day*m.n+j;
            let v = c.terms(date).unwrap();
            let row = cl.total.as_mut().unwrap_or_else(|| cl.amounts.entry(j).or_default());
            row.gross = sub(&row.gross,&pos.value)?;
            if c.missing_adjustment(m,day,v) {
                return Err(format!("missing contract adjustment on day {day}").into());
            }
            if pos.qty == 0 { continue; }
            let event = c.events.iter().find(|e| e.0 == date);
            let notice = event.map(|e| (e.1.as_str(),e.2));
            let official = notice.filter(|e| e.0 == "settle");
            let mark = event.filter(|e| e.1 == "mark");
            let exercise = notice.filter(|e| matches!(e.0, "exercise"|"assign"|"lapse"));
            let pending = date >= c.expiry && c.cash_settled && official.is_none();
            if pending && mark.is_none() {
                return Err(format!("pending official settlement without a published mark on day {day}").into());
            }
            let early = self.rule.early_assignment && exercise.is_none() && pos.qty<0 && !c.put
                && !c.european && !c.cash_settled && date<c.expiry
                && !self.chain.dividends[j].is_empty() && self.chain.ex_dividend(m,day,id,v,self.since)?;
            if !pending && (date >= c.expiry || exercise.is_some() || early) {
                let spot = official.map_or(m.close_atoms[k], |e| e.1);
                if !c.cash_settled && (spot == 0 && !matches!(exercise,Some(("lapse",_))) || date > c.expiry
                        || date == c.expiry && exercise.is_none() && c.expiry_at != self.chain.closes[day])
                    || date < c.expiry && c.european {
                    return Err(format!("missing settlement or invalid exercise on day {day}").into());
                }
                let direction = if c.put { -1 } else { 1 };
                let intrinsic = (v.delivery(spot)*direction).max(0);
                let count = match exercise {
                    Some(("assign",n)) if pos.qty < 0 => n,
                    Some(("exercise",n)) if pos.qty > 0 => n,
                    Some(("lapse",_)) if date == c.expiry => 0,
                    Some(_) => return Err("invalid option notice".into()),
                    None if early || intrinsic>=v.exercise_threshold(c.cash_settled) => pos.qty.abs(),
                    None => 0,
                };
                if count < 0 || count > pos.qty.abs() { return Err("invalid exercise quantity".into()); }
                let exercised = pos.qty.signum()*count;
                let delivered = exercised as Money*direction;
                let delta = if c.cash_settled { 0 } else { delivered*v.shares as Money };
                let value = if c.cash_settled { exercised as Money*intrinsic } else { delivered*v.delivery(0) };
                let due = if c.cash_settled {
                    (m.days[..=day].partition_point(|&x| x < c.expiry)+c.lag).max(day)
                } else { day+c.lag };
                if delta != 0 {
                    if delist.blocked(j) { return Err("cannot deliver a delisted underlying".into()); }
                    shares[j] = add(&shares[j], &M::from(delta))?;
                    accumulate(self.delivered.entry(j).or_default(),delta)?;
                    if !flags[j] { held.push(j); flags[j] = true; held.sort_unstable(); }
                }
                let (cost,tax) = self.rule.delivery_cost(cfg,c,v,exercised)?;
                accumulate(cl.payments.entry(due).or_default(),value-cost)?;
                accumulate(&mut row.gross,value + delta*spot as Money)?;
                accumulate(&mut row.fees,cost)?;
                accumulate(&mut row.sell_tax,tax)?;
                accumulate(&mut cl.fees,cost)?;
                if self.detail {
                    if exercised != 0 {
                        let kind = if c.cash_settled { "settlement" } else if exercised < 0 { "assignment" } else { "exercise" };
                        let reason = if early { "ex_dividend" } else { "notice" };
                        self.journal.events.push((day,(id,pos.slot),kind,-exercised,spot,cost,value-cost,delta,due,self.chain.closes[day],-1,reason));
                    }
                    if date >= c.expiry && pos.qty != exercised {
                        self.journal.events.push((day,(id,pos.slot),"expiry",exercised-pos.qty,spot,0,0,0,day,self.chain.closes[day],-1,"expiry"));
                    }
                }
                pos.reduce(if date>=c.expiry { pos.qty } else { exercised })?;
            }
            if pos.qty != 0 {
                // Age follows the observation, even when a notice is published later.
                let quote = if pending { None } else { self.chain.quotes(day,id).next_back().filter(|q| q.live()) };
                let mut source = "stale";
                if let Some(q) = quote {
                    pos.mark = q.mid();
                    pos.last = day;
                    source = "quote";
                }
                if let Some(e) = mark.filter(|e| pending || e.3 >= m.days[pos.last]) {
                    pos.last = m.days[..=day].binary_search(&e.3).map_err(|_| "missing mark date")?;
                    pos.mark = e.2;
                    source = if pending { "pending" } else { "notice" };
                }
                let age = day-pos.last;
                if age>self.rule.stale_days as usize || pos.opened==day && age!=0 || m.days[pos.last]<v.effective {
                    return Err(format!("missing option mark on day {day}").into());
                }
                self.journal.stale += usize::from(age>0);
                if self.detail {
                    let clock = quote.filter(|_| source=="quote").map(|q| (q.at,q.known,q.spot));
                    self.journal.history.push((day,id,pos.slot,pos.qty,pos.mark,source,age,clock));
                }
                pos.premium = pos.mark as Money*v.multiplier as Money;
                pos.premium_at = -1;
                pos.opening_credit = 0;
                pos.value = pos.qty as Money*pos.premium;
                accumulate(&mut self.net,pos.value)?;
                accumulate(&mut self.gross,pos.value.abs())?;
                accumulate(&mut row.gross,pos.value)?;
            }
        }
        self.held.retain(|_,p| p.qty != 0);
        self.repair.retain(|&(j,slot)| self.held.iter().any(|(&id,p)| {
            let c = &self.chain.contracts[id];
            c.underlying==j && p.slot==slot && date<c.expiry
        }));
        Ok(())
    }

    fn available<M: MoneyOps>(&self, c: &Config, cash: &M, unsettled: &M, held: &[usize], shares: &[M], marks: &[M]) -> Result<M> {
        let Some(initial) = c.initial_margin_bps else {
            return sub(cash,&M::from(self.payable()?));
        };
        let mut capital = add(cash,unsettled)?;
        for &j in held { capital = add(&capital,&credit(&shares[j],&marks[j],initial)?)?; }
        Ok(capital)
    }

    pub(super) fn day<M: MoneyOps, S: LedgerSink<M>>(&mut self, m: &MarketBuffer, c: &Config, day: usize, segment: Option<&TargetSegment<'a>>,
        stock: Stock<M>, stock_call: Option<M>, last: bool, cash: &mut M, unsettled: &mut M,
        settlement: &mut BTreeMap<Money,M>, out: &mut Outcome<M>, sink: &mut S) -> Result<BTreeMap<usize,OptionAmounts>> {
        let Stock { delist,receivable,sides,shares,held,flags,marks } = stock;
        let paper = day==m.t;
        self.detail |= paper;
        let date = if paper { c.paper_date.unwrap() } else { m.days[day] };
        let prices = if paper { &m.close_atoms[(day-1)*m.n..] } else { &m.open_atoms[day*m.n..(day+1)*m.n] };
        let mut cl = Clearing { payments:std::mem::take(&mut self.payments),
            total: (!S::ENABLED).then_some(OptionAmounts::default()), ..Clearing::default() };
        let balance = self.available(c,cash,unsettled,held,shares,marks)?;
        let r = self.rule;
        // The stock open may have restored coverage after a delivery.
        if self.locks.uncovered>0 || self.locks.cash>0 && (c.initial_margin_bps.is_some() || stock_call.is_some()) {
            self.locks = self.security(self.held.iter(),shares,|j| self.spot(m,day,j,prices[j],shares,marks),m.days[day.min(m.t-1)],c.initial_margin_bps.is_some())?;
        }
        let margin = c.initial_margin_bps.is_some();
        let called = stock_call.is_some();
        // One maintenance call across both books. Initial margin only gates new risk.
        let gap = if margin && !called && self.locks.uncovered>0 {
            // Coverage may have changed at the auction. Preserve surplus after actual stock fills.
            let liquid = add(&add(cash,unsettled)?,receivable)?;
            let (mut equity,mut gross) = (liquid.clone(),M::default());
            for &j in held.iter() {
                let value = mul(&shares[j],&marks[j])?;
                equity = add(&equity,&value)?;
                gross = add(&gross,&margin::abs(&value)?)?;
            }
            self.margin_gap(c,&equity,&liquid,&gross)?
        } else if margin { stock_call.unwrap_or_default() } else if called || self.locks.cash>0 || self.locks.uncovered>0 {
            mul(&sub(&M::from(self.locks.cash),&add(cash,unsettled)?)?,&M::from(BASIS))?
        } else { M::default() };
        let mut ex = Execution { m,c,day,date,delist,sides,shares,marks,prices,balance };
        if called || self.locks.uncovered>0 || gap>M::default() {
            if !called { out.n_margin_calls += 1; }
            if !margin || self.active() {
                self.journal.calls += 1;
                if let Some(plan) = &mut out.plan { plan.status = "margin_call"; }
                let failed = if self.locks.uncovered>0 || gap>M::default() && (self.locks.cash>0 || !self.locks.shares.is_empty()) {
                    self.liquidate(&mut ex,&mut cl,gap,called && margin)?
                } else { gap>M::default() };
                self.journal.failed += usize::from(failed || !margin && held.iter().any(|&j| ex.shares[j].is_negative()));
            }
        } else if let Some(s) = segment.filter(|s| s.options.is_some()) {
            let hedge = if !paper && r.hedge_band.is_some() {
                Some(hedge::Hedge { sink,held,flags,capital:add(cash,unsettled)?,
                    ticks:BTreeMap::new(),orders:BTreeMap::new(),missing:Default::default() })
            } else { None };
            self.manage(&mut ex,s,&mut cl,out,hedge)?;
        }
        if paper {
            if let Some(plan) = &mut out.plan {
                if plan.status=="off_cycle" && (!self.journal.blocked.is_empty() || !self.journal.events.is_empty()) {
                    plan.status = "rebalance";
                }
            }
            return Ok(cl.amounts);
        }
        self.freeze(m,day,DAY)?;
        self.settle(ex,held,flags,&mut cl)?;
        // Same-close deliveries net by name before classifying new exposure.
        if S::ENABLED && cl.amounts.keys().any(|&j| shares[j].is_negative()) { sink.short_position(); }
        if cl.fees>0 { out.fees = add(&out.fees,&M::from(cl.fees))?; }
        if cl.traded > 0 {
            out.traded = add(&out.traded,&M::from(cl.traded))?;
            out.first_trade_day.get_or_insert(day);
        }
        while let Some((due,value)) = cl.payments.pop_first() {
            if due <= day {
                *cash = add(cash, &M::from(value))?;
            } else {
                enqueue(settlement, due as Money, &M::from(value))?;
                *unsettled = add(unsettled, &M::from(value))?;
                if value < 0 { accumulate(self.debt.entry(due).or_default(),sub(&0,&value)?)?; }
            }
        }
        self.payments = cl.payments; // Reuse the empty settlement table on the next session.
        let net = cl.amounts.values().chain(&cl.total).try_fold(0,|n,row| add(&n,&sub(&row.gross,&row.fees)?))?;
        self.journal.pnl = self.journal.pnl.checked_add(net).ok_or("option attribution overflow")?;
        if self.detail || last {
            self.locks = self.security(self.held.iter(),shares,|j| self.spot(m,day,j,m.close_atoms[day*m.n+j],shares,marks),date,c.initial_margin_bps.is_some())?;
            if last && !margin {
                self.journal.open_risk = self.locks.uncovered>0 || cash.is_negative() || held.iter().any(|&j| shares[j].is_negative())
                    || add(cash,unsettled)? < M::from(self.locks.cash);
            }
            if self.detail {
                if S::ENABLED {
                    let delta = held.iter().try_fold(M::default(),|a,&j| add(&a,&shares[j]))?.to_f64();
                    self.journal.account.push((delta.is_finite().then_some(delta),self.locks.cash));
                }
                self.journal.marks.push(self.net);
                self.journal.collateral.push(add(&self.locks.cash,&self.payable()?)?);
            }
        }
        Ok(cl.amounts)
    }

    fn margin_gap<M: MoneyOps>(&self, c: &Config, stock_equity: &M, liquid: &M, gross: &M) -> Result<M> {
        let (base,net) = self.margin_base(gross,&sub(stock_equity,liquid)?)?;
        let free = sub(stock_equity,&M::from(self.locks.charge(true)?))?;
        sub(&margin::maintenance(c,&base,&net)?,&mul(&free,&M::from(BASIS))?)
    }

    pub(super) fn close_margin<M: MoneyOps>(&mut self, c: &Config, stock_equity: &M, liquid: &M, gross: &M) -> Result<()> {
        self.journal.open_risk = self.locks.uncovered>0 || self.active()
            && self.margin_gap(c,stock_equity,liquid,gross)?>M::default();
        Ok(())
    }
}
