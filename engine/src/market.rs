use crate::wide_int::Ratio::Small;
use pyo3::{exceptions::PyValueError, prelude::*, buffer::{Element, PyBuffer}};
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

pub struct MarketBuffer {
    pub days: Vec<i64>,
    pub symbols: Vec<String>,
    pub t: usize,
    pub n: usize,
    pub high_atoms: Vec<i64>,
    pub low_atoms: Vec<i64>,
    pub open_atoms: Vec<i64>,
    pub close_atoms: Vec<i64>,
    pub vwap_atoms: Vec<i64>,
    pub delist_price_atoms: Vec<i64>,
    pub delist_events: Vec<(usize, usize, i64)>,
    pub volume: Vec<i64>,
    pub action_days: Vec<bool>,
    pub split_num: Vec<i64>,
    pub split_den: Vec<i64>,
    pub dividend_atoms: Vec<i64>,
    pub pay_days: Vec<i64>,
    pub in_universe: Vec<u8>,
    pub raw_f64: Arc<Vec<f64>>,
    pub hfq_f64: Arc<Vec<f64>>,
    pub features: HashMap<String, Arc<Vec<f64>>>,
}


impl MarketBuffer {

    // The reset observation is a new unadjusted anchor, exactly like day zero.
    pub fn hfq_from(&self, reset_day: usize) -> Arc<Vec<f64>> {
        let first = reset_day * self.n;
        let mut out = Vec::with_capacity(self.t * self.n);
        out.resize(first, f64::NAN);
        let mut scale = vec![1.; self.n];
        // Store cash entitlements per current share until a quoted reinvestment price exists.
        let mut pending = vec![0.; self.n];
        let mut anchored = vec![false; self.n];
        let mut settled = false;
        for (d, row) in self.raw_f64.chunks_exact(self.n).enumerate().skip(reset_day) {
            // A day without actions can still settle a pending dividend.
            if settled && !self.action_days[d] {
                out.extend(row.iter().zip(&scale).map(|(&p,&s)| p*s));
                continue;
            }
            settled = true;
            for (j, &price) in row.iter().enumerate() {
                let k = d * self.n + j;
                if !anchored[j] {
                    anchored[j] = price.is_finite();
                } else {
                    if self.split_num[k] != self.split_den[k] {
                        let ratio = self.split_num[k] as f64 / self.split_den[k] as f64;
                        scale[j] *= ratio;
                        pending[j] /= ratio;
                    }
                    pending[j] += self.dividend_atoms[k] as f64;
                    if pending[j] != 0. && price.is_finite() {
                        scale[j] *= 1. + pending[j] / self.close_atoms[k] as f64;
                        pending[j] = 0.;
                    }
                }
                settled &= anchored[j] && pending[j]==0.;
                out.push(price * scale[j]);
            }
        }
        Arc::new(out)
    }

    pub fn tradable(&self, k: usize) -> bool {
        self.volume[k] > 0 && self.in_universe[k] != 0
    }

    pub fn benchmark_member(&self, i: usize) -> bool {
        self.tradable(i) && self.close_atoms[i]>0
    }

    // Consecutive closes cancel earlier adjustments, even when their
    // cumulative factor has overflowed or rounded to zero. A missing next
    // quote keeps the beginning weight and earns a zero return.
    pub fn benchmark_ratio(&self, i: usize) -> (u128,u128) {
        let k = i+self.n;
        if self.close_atoms[k]==0 { return (1,1); }
        ((self.close_atoms[k] as u128 + self.dividend_atoms[k] as u128)*self.split_num[k] as u128,
         self.close_atoms[i] as u128*self.split_den[k] as u128)
    }

    #[inline]
    pub fn benchmark_return(&self, i: usize, quiet: bool) -> f64 {
        let k = i+self.n;
        if quiet || self.split_num[k]==self.split_den[k] && self.dividend_atoms[k]==0 {
            return close_return(self.close_atoms[i], self.close_atoms[k]);
        }
        self.adjusted_return(i)
    }

    #[cold]
    fn adjusted_return(&self, i: usize) -> f64 {
        let (a,b) = self.benchmark_ratio(i);
        Small(a,b).net()
    }
}

#[inline]
pub(crate) fn close_return(entry: i64, exit: i64) -> f64 {
    if exit == 0 { return 0.; }
    if entry <= 1 << 53 && exit <= 1 << 53 {
        // Both positive closes and their signed difference are exact in binary64.
        return (exit - entry) as f64 / entry as f64;
    }
    Small(exit as u128, entry as u128).net()
}

#[test]
fn adjacent_closes_round_the_return_once() {
    let edge = 1_i64 << 53;
    assert_eq!(close_return(edge, edge - 1), -1. / edge as f64);
    assert_eq!(close_return(edge + 1, 1), -1. + f64::EPSILON / 2.);
    assert_eq!(close_return(3, edge + 4), 3_002_399_751_580_331.);
    assert_eq!(close_return(edge, 0), 0.);
}

fn array_values<T: Element>(array: &Bound<'_, PyAny>, shape: &[usize]) -> PyResult<Vec<T>> {
    let buffer = PyBuffer::<T>::get(array)?;
    if buffer.shape() != shape || !buffer.is_c_contiguous() {
        return Err(PyValueError::new_err("invalid market array shape or stride"));
    }
    buffer.to_vec(array.py())
}
pub fn numeric_feature(array: &Bound<'_, PyAny>, mask: Option<&Bound<'_, PyAny>>,
                       t: usize, n: usize, close: &[i64]) -> PyResult<Arc<Vec<f64>>> {
    let dtype = array.getattr("dtype")?;
    let kind: String = dtype.getattr("kind")?.extract()?;
    if !["i", "u", "f", "b"].contains(&kind.as_str()) {
        return Err(PyValueError::new_err("expected a numeric feature"));
    }
    let values = if dtype.str()?.extract::<String>()? == "float64" {
        array.clone()
    } else {
        array.call_method1("astype", ("float64",))?
    };
    let single = values.getattr("ndim")?.extract::<usize>()? == 1;
    let shape: &[usize] = if single { &[n] } else { &[t, n] };
    let mut panel = array_values::<f64>(&values, shape)?;
    if let Some(valid) = mask {
        let bytes = valid.call_method1("view", ("uint8",))?;
        for (x, ok) in panel.iter_mut().zip(array_values::<u8>(&bytes, shape)?) {
            if ok == 0 { *x = f64::NAN; }
        }
    }
    if single { panel = panel.repeat(t); }
    for (x, &price) in panel.iter_mut().zip(close) {
        if price == 0 { *x = f64::NAN; }
    }
    Ok(Arc::new(panel))
}

// Replace daily shocks with the alpha contribution, preserving the order of
// the two recurrences. The Python generator owns both the RNG and the panel.
#[pyfunction]
pub fn demo_alpha(shocks: &Bound<'_, PyAny>, initial: &Bound<'_, PyAny>, rho: f64) -> PyResult<()> {
    use pyo3::types::{PyMemoryView, PySlice};
    let py = shocks.py();
    let view = PyMemoryView::from(shocks)?;
    let panel = PyBuffer::<f64>::get(&view)?;
    let dims = panel.shape();
    if dims.len() != 2 || dims.contains(&0) || !panel.is_c_contiguous() || panel.readonly() {
        return Err(PyValueError::new_err("invalid demo shocks"));
    }
    let (t, n) = (dims[0], dims[1]);
    let mut alpha = array_values::<f64>(initial, &[n])?;
    let mut crowd = vec![0.; n];
    // Bound temporary copies to 256 KiB or one very wide row.
    let rows = (32_768 / n).max(1);
    for start in (0..t).step_by(rows) {
        let end = (start + rows).min(t);
        let part = view.get_item(PySlice::new(py, start as isize, end as isize, 1))?;
        let block = PyBuffer::<f64>::get(&part)?;
        let mut data = block.to_vec(py)?;
        for day in data.chunks_exact_mut(n) {
            for ((shock, a), c) in day.iter_mut().zip(&mut alpha).zip(&mut crowd) {
                *a = *a * rho + *shock;
                *shock = *a - 0.6 * *c;
                *c += 0.01 * (*a - *c);
            }
        }
        block.copy_from_slice(py, &data)?;
    }
    Ok(())
}

pub fn prepare_market(data: &Bound<'_, PyAny>, lazy_features: bool) -> PyResult<MarketBuffer> {
    let dates = data.getattr("dates")?;
    let t = dates.len()?;
    let days = array_values::<i64>(&dates, &[t])?;
    let symbols: Vec<String> = data.getattr("symbols")?.extract()?;
    let n = symbols.len();
    if n == 0 || t == 0 || t.checked_mul(n).is_none() || days.windows(2).any(|d| d[0]>=d[1])
        || symbols.iter().collect::<HashSet<_>>().len()!=n {
        return Err(PyValueError::new_err("invalid market axes"));
    }
    let read = |name| array_values::<i64>(&data.getattr(name)?, &[t,n]);
    let open_atoms = read("open_atoms")?;
    let high_atoms = read("high_atoms")?;
    let low_atoms = read("low_atoms")?;
    let close_atoms = read("close_atoms")?;
    let optional = |name: &str| -> PyResult<Vec<i64>> {
        let a = data.getattr(name)?;
        if a.is_none() { Ok(vec![]) } else { array_values(&a, &[t,n]) }
    };
    let vwap_atoms = optional("vwap_atoms")?;
    if vwap_atoms.iter().any(|&x| x < 0) { return Err(PyValueError::new_err("invalid vwap price")); }
    let delist_price_atoms = optional("delist_price_atoms")?;
    let mut delist_events = Vec::new();
    if !delist_price_atoms.is_empty() {
        let mut seen = vec![false; n];
        for (k, &px) in delist_price_atoms.iter().enumerate() {
            let j = k % n;
            if px < -1 || seen[j] && (px >= 0 || close_atoms[k] > 0) {
                return Err(PyValueError::new_err("invalid delisting or post-delist quote"));
            }
            if px >= 0 {
                seen[j] = true;
                delist_events.push((k / n, j, px));
            }
        }
    }
    let volume = read("volume")?;
    let split_num = read("split_num")?;
    let split_den = read("split_den")?;
    let dividend_atoms = read("dividend_atoms")?;
    let pay_days = read("pay_days")?;
    let in_universe = array_values::<u8>(&data.getattr("in_universe")?, &[t,n])?;
    let mut raw_f64 = Vec::with_capacity(close_atoms.len());
    // Reuse this date mask in every fold and benchmark window.
    let mut action_days = vec![false; t];
    for (k, &price) in close_atoms.iter().enumerate() {
        if split_num[k] != split_den[k] || dividend_atoms[k] != 0 { action_days[k/n] = true; }
        if split_num[k] <= 0 || split_den[k] <= 0 || dividend_atoms[k] < 0 || volume[k] < 0
            || price < 0 || high_atoms[k] < 0 || low_atoms[k] < 0 || open_atoms[k] < 0 {
            return Err(PyValueError::new_err("invalid market row"));
        }
        raw_f64.push(if price == 0 { f64::NAN } else { price as f64 / 10_000. });
    }
    let mut features = HashMap::new();
    if !lazy_features {
        let columns = data.getattr("features")?;
        let masks = data.getattr("feature_validity")?;
        for name in columns.call_method0("keys")?.try_iter()? {
            let name: String = name?.extract()?;
            let array = columns.get_item(&name)?;
            let kind: String = array.getattr("dtype")?.getattr("kind")?.extract()?;
            if ["i", "u", "f", "b"].contains(&kind.as_str()) {
                let mask = masks.call_method1("get", (&name,))?;
                let valid = (!mask.is_none()).then_some(&mask);
                features.insert(name, numeric_feature(&array, valid, t, n, &close_atoms)?);
            }
        }
    }
    let mut m = MarketBuffer{days,symbols,t,n,action_days,open_atoms,high_atoms,low_atoms,close_atoms,vwap_atoms,
        delist_price_atoms,delist_events,volume,split_num,split_den,dividend_atoms,pay_days,in_universe,raw_f64:Arc::new(raw_f64),hfq_f64:Arc::default(),features};
    m.hfq_f64 = if !m.action_days.contains(&true) {
        m.raw_f64.clone()
    } else { m.hfq_from(0) };
    Ok(m)
}
