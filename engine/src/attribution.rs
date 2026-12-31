use crate::{
    ledger::{add, mul, options::OptionAmounts, sub, Action, Fill, LedgerSink, Result},
    money_ops::MoneyOps, summary, EngineError, MarketBuffer,
};
use pyo3::{prelude::*, types::{PyBytes, PyDict, PyList}};
use std::sync::Arc;

type Trade<M> = (usize, usize, M, M, M);

trait TradeBatch: Send + Sync {
    fn unpack<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>>;
}

impl<M: MoneyOps> TradeBatch for Vec<Trade<M>> {
    fn unpack<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        summary::trade_list(py, self)
    }
}

// Keep the native row type and transfer ownership, even when a posting exceeds i128.
#[pyclass(frozen)]
struct TradeRows(Box<dyn TradeBatch>);

#[pymethods]
impl TradeRows {
    fn unpack<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        self.0.unpack(py)
    }
}

pub struct AttributionSink<M: MoneyOps = i128> {
    ids: Arc<[u8]>,
    count: usize,
    actions: Vec<Action<M>>,
    fills: Vec<Fill<M>>,
    extra: std::collections::BTreeMap<usize,Vec<Fill<M>>>,
    options: Vec<OptionAmounts>,
    touched: Vec<bool>,
    totals: Vec<[M; 8]>,
    loan_totals: Vec<M>,
    borrow: Vec<M>,
    split: bool,
    holding: Vec<usize>,
    weights: Vec<f64>,
    daily: Vec<f64>,
    groups: Vec<M>,
    ratios: Vec<f64>,
    concentrated: f64,
    cash_interest: M,
    daily_cash_interest: Vec<(M, f64)>,
}

impl<M: MoneyOps> AttributionSink<M> {
    pub fn new(m: &MarketBuffer, ids: Arc<[u8]>, count: usize, days: usize) -> Result<Self> {
        let n = m.n;
        if !(1..=4096).contains(&count) || m.t > 10_000_000 / count
            || (!ids.is_empty() && ids.len() != n * 2 && ids.len() != n * m.t * 2) {
            return Err("invalid attribution group dimensions".into());
        }
        if ids.chunks_exact(2).any(|b| u16::from_le_bytes([b[0], b[1]]) as usize >= count) {
            return Err("invalid attribution group id".into());
        }
        Ok(Self {
            ids, count, touched: vec![false; n], actions: vec![Action::default(); n], fills: vec![Fill::default(); n],
            extra: Default::default(), options: vec![], totals: vec![std::array::from_fn(|_| M::default()); n], holding: vec![0; n], weights: vec![0.; n],
            daily: Vec::with_capacity((days-1)*n), groups: Vec::with_capacity((days-1)*(2*count+2)),
            ratios: Vec::with_capacity((days-1)*(2*count+3)), concentrated: 0., borrow: vec![], loan_totals: vec![], split: false,
            cash_interest: M::default(), daily_cash_interest: Vec::new(),
        })
    }
}

// Per-stock postings historically convert i128 operands separately. Wide-ledger
// ratios divide the exact integers before rounding, even outside binary64's range.
fn posting_ratio<M: MoneyOps>(value: &M, base: &M) -> f64 {
    if M::IS_WIDE { value.ratio(base) } else { value.to_f64() / base.to_f64() }
}

impl<M: MoneyOps> LedgerSink<M> for AttributionSink<M> {
    const ENABLED: bool = true;

    fn option(&mut self, j: usize, amounts: OptionAmounts) {
        if self.options.is_empty() { self.options.resize(self.touched.len(), OptionAmounts::default()); }
        self.touched[j] = true;
        self.options[j] = amounts;
    }

    fn borrow(&mut self, j: usize, amount: &M) {
        if self.borrow.is_empty() {
            self.borrow.resize(self.actions.len(), M::default());
            self.loan_totals.resize(self.actions.len(), M::default());
        }
        self.touched[j] = true;
        self.borrow[j] = amount.clone();
    }

    fn short_position(&mut self) {
        if self.split { return; }
        // Convert prior days once, on the first actual short fill. Keep
        // the cash/long-only group layout until then, even in margin mode.
        fn expand<T: Default + Clone>(data: &mut Vec<T>, n: usize, tail: usize) {
            let old = 2*n + tail;
            let new = 4*n + tail;
            let rows = data.len() / old;
            data.resize(rows*new, T::default());
            for r in (0..rows).rev() {
                for i in (0..old).rev() {
                    let pos = i + (i/n).min(2)*n;
                    data.swap(r*old+i, r*new+pos);
                }
            }
        }
        expand(&mut self.groups, self.count, 2);
        expand(&mut self.ratios, self.count, 3);
        self.count *= 2;
        self.split = true;
    }

    fn action(&mut self, j: usize, event: Action<M>) { self.touched[j] = true; self.actions[j] = event; }
    fn fill(&mut self, j: usize, event: Fill<M>) {
        self.touched[j] = true;
        if self.fills[j].qty.is_zero() { self.fills[j] = event; }
        else { self.extra.entry(j).or_default().push(event); }
    }

    fn close(&mut self, day: usize, prev: &M, nav: &M, writeoff: &M,
             shares: &[M], marks: &[M], interest: &M) -> Result<()> {
        let n = shares.len();
        let base = self.groups.len();
        self.groups.resize(base + 2*self.count, M::default());
        let (invested, passive) = self.groups[base..].split_at_mut(self.count);
        let first = self.daily.len();
        self.daily.resize(first + n, 0.);
        let positive_base = !prev.is_zero() && !prev.is_negative();
        let positive_nav = !nav.is_zero() && !nav.is_negative();
        let (mut timing, mut costs, mut total) = (writeoff.clone(), M::default(), writeoff.clone());
        let earned_interest = !interest.is_zero();
        if earned_interest {
            self.cash_interest = add(&self.cash_interest, interest)?;
            total = add(&total, interest)?;
            if self.daily_cash_interest.is_empty() {
                self.daily_cash_interest.resize(base / (2*self.count+2), (M::default(), 0.));
            }
        }
        if earned_interest || !self.daily_cash_interest.is_empty() {
            let ratio = if earned_interest && positive_base { posting_ratio(interest, prev) } else { 0. };
            self.daily_cash_interest.push((interest.clone(), ratio));
        }
        for (j, touched) in self.touched.iter_mut().enumerate() {
            if !std::mem::take(touched) { continue; }
            let g = if self.ids.is_empty() { 0 } else {
                let k = if self.ids.len() == 2*n { j } else { (day-1)*n+j };
                u16::from_le_bytes([self.ids[2*k], self.ids[2*k+1]]) as usize
            };
            let a = std::mem::take(&mut self.actions[j]);
            let g = if a.was_short { g + self.count / 2 } else { g };
            let mut f = std::mem::take(&mut self.fills[j]);
            let borrow = self.borrow.get_mut(j).map(std::mem::take).unwrap_or_default();
            let buy_hold = add(&sub(&mul(&a.post_split, &marks[j])?, &a.pre)?, &a.cash_in_lieu)?;
            let mut trade_effect = mul(&f.qty, &sub(&marks[j], &f.px)?)?;
            let mut extra_turnover = M::default();
            if let Some(fills) = self.extra.remove(&j) {
                for v in fills {
                    let effect = mul(&v.qty,&sub(&marks[j],&v.px)?)?;
                    trade_effect = add(&trade_effect,&effect)?;
                    f.commission = add(&f.commission,&v.commission)?;
                    f.sell_tax = add(&f.sell_tax,&v.sell_tax)?;
                    f.slippage = add(&f.slippage,&v.slippage)?;
                    let qty = v.qty.checked_abs().ok_or(EngineError::WideOverflow { day, context:"hedge quantity" })?;
                    extra_turnover = add(&extra_turnover,&mul(&qty,&v.px)?)?;
                }
            }
            // Delivery is valued at the same close as the newly acquired shares.
            // Attribute the overlay to its underlying without forging a stock fill.
            if let Some(row) = self.options.get_mut(j) {
                let amounts = std::mem::take(row);
                trade_effect = add(&trade_effect, &M::from(amounts.gross))?;
                let commission = sub(&amounts.fees, &amounts.sell_tax)?;
                f.commission = add(&f.commission, &M::from(commission))?;
                f.sell_tax = add(&f.sell_tax, &M::from(amounts.sell_tax))?;
                f.slippage = add(&f.slippage, &M::from(amounts.spread))?;
                extra_turnover = add(&extra_turnover, &M::from(amounts.turnover))?;
            }
            let fee = add(&f.commission, &f.sell_tax)?;
            let price = add(&buy_hold, &trade_effect)?;
            let mut net = sub(&add(&price, &a.net_div)?, &fee)?;
            if !borrow.is_zero() {
                self.loan_totals[j] = add(&self.loan_totals[j], &borrow)?;
                net = sub(&net, &borrow)?;
                costs = sub(&costs, &borrow)?;
            }
            let quantity = f.qty.checked_abs().ok_or(EngineError::WideOverflow { day, context: "absolute quantity" })?;
            let traded = add(&mul(&quantity, &f.px)?, &extra_turnover)?;
            let values = [&price, &a.net_div, &fee, &f.commission, &f.sell_tax, &a.div_tax, &f.slippage, &traded];
            for (sum, x) in self.totals[j].iter_mut().zip(values) { *sum = add(sum, x)?; }
            total = add(&total, &net)?;
            invested[g] = add(&invested[g], &a.pre)?;
            passive[g] = add(&passive[g], &add(&buy_hold, &a.net_div)?)?;
            timing = add(&timing, &add(&trade_effect, &f.slippage)?)?;
            costs = sub(&costs, &add(&fee, &f.slippage)?)?;
            if positive_base {
                let w = posting_ratio(&a.pre, prev);
                self.concentrated += w*w;
                self.daily[first + j] = posting_ratio(&net, prev);
            }
            if positive_nav && !shares[j].is_zero() {
                self.holding[j] += 1;
                self.weights[j] += posting_ratio(&mul(&shares[j], &marks[j])?, nav);
            }
        }
        if sub(nav, prev)? != total {
            return Err(EngineError::Runtime(format!("attribution mismatch on day {day}")));
        }
        self.groups.extend([timing, costs]);
        if positive_base {
            self.ratios.extend(self.groups[base..].iter().map(|x| x.ratio(prev)));
            self.ratios.push(total.ratio(prev));
        } else {
            self.ratios.resize(self.ratios.len() + 2*self.count + 3, 0.);
        }
        Ok(())
    }
}

fn packed_amounts<'py, M: MoneyOps>(py: Python<'py>, values: &[M]) -> PyResult<(usize, Bound<'py, PyBytes>)> {
    let width = values.iter().try_fold(8_usize, |width, x| x.as_i128().map(|v| {
        if i64::try_from(v).is_ok() { width } else { 16 }
    })).unwrap_or(0);
    if width > 0 {
        let data = PyBytes::new_with(py, values.len()*width, |buf| {
            if width == 8 {
                for (dst, v) in buf.chunks_exact_mut(8).zip(values) {
                    dst.copy_from_slice(&(v.as_i128().unwrap() as i64).to_le_bytes());
                }
            } else {
                for (dst, v) in buf.chunks_exact_mut(16).zip(values) {
                    dst.copy_from_slice(&v.as_i128().unwrap().to_le_bytes());
                }
            }
            Ok(())
        })?;
        return Ok((width, data));
    }
    // A huge posting need not widen every other posting. Each signed length
    // prefixes one little-endian magnitude; zero has an empty payload.
    let mut data = Vec::new();
    for x in values {
        let mag = x.magnitude_le_bytes();
        let len = mag.len() as i64;
        data.extend_from_slice(&(if x.is_negative() { -len } else { len }).to_le_bytes());
        data.extend_from_slice(&mag);
    }
    Ok((0, PyBytes::new(py, &data)))
}

impl<M: MoneyOps> AttributionSink<M> {
    pub fn write(self, py: Python<'_>, d: &Bound<'_, PyDict>, trades: Vec<Trade<M>>) -> PyResult<()> {
        let totals = PyList::empty(py);
        for row in &self.totals {
            let amounts = row.iter().map(|x| summary::money_object(py, x)).collect::<PyResult<Vec<_>>>()?;
            totals.append(PyList::new(py, amounts)?)?;
        }
        d.set_item(pyo3::intern!(py, "audit_totals"), totals)?;
        if !self.loan_totals.is_empty() {
            let charges = self.loan_totals.iter().map(|x| summary::money_object(py, x)).collect::<PyResult<Vec<_>>>()?;
            d.set_item(pyo3::intern!(py, "audit_borrow_fees"), PyList::new(py, charges)?)?;
        }
        d.set_item(pyo3::intern!(py, "audit_holding_days"), self.holding)?;
        d.set_item(pyo3::intern!(py, "audit_weight_sum"), self.weights)?;
        let (width, packed) = packed_amounts(py, &self.groups)?;
        d.set_item(pyo3::intern!(py, "audit_group_width"), width)?;
        d.set_item(pyo3::intern!(py, "audit_group_bytes"), packed)?;
        d.set_item(pyo3::intern!(py, "audit_ratio_bytes"), crate::bytes_f64(py, self.ratios.into_iter())?)?;
        d.set_item(pyo3::intern!(py, "audit_hhi_sum"), self.concentrated)?;
        d.set_item(pyo3::intern!(py, "audit_split_legs"), self.split)?;
        if !self.daily_cash_interest.is_empty() {
            let daily = PyList::empty(py);
            daily.append(0)?;
            for (interest, _) in &self.daily_cash_interest {
                daily.append(summary::money_object(py, interest)?)?;
            }
            d.set_item(pyo3::intern!(py, "audit_cash_interest_atoms"), summary::money_object(py, &self.cash_interest)?)?;
            d.set_item(pyo3::intern!(py, "audit_daily_cash_interest_atoms"), daily)?;
            d.set_item(pyo3::intern!(py, "audit_cash_interest_ratio_bytes"), crate::bytes_f64(py,
                self.daily_cash_interest.into_iter().map(|(_, ratio)| ratio))?)?;
        }
        d.set_item(pyo3::intern!(py, "audit_daily_bytes"), crate::bytes_f64(py, self.daily.into_iter())?)?;
        d.set_item(pyo3::intern!(py, "audit_trades"), TradeRows(Box::new(trades)))?;
        Ok(())
    }
}
