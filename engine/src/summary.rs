use crate::{Config, ledger::{Outcome, Result}, money_ops::MoneyOps};
use pyo3::{prelude::*, types::{PyBytes, PyDict, PyInt, PyList}};

pub struct Statistics {
    net: f64,
    annual: f64,
    sharpe: f64,
    drawdown: f64,
    turnover: f64,
    constant_returns: bool,
    skew: f64,
    kurtosis: f64,
    autocorrelation: [f64; 5],
    pub returns: Vec<f64>,
}

pub fn statistics<M: MoneyOps>(o: &Outcome<M>, c: &Config, start: usize) -> Result<Statistics> {
    let initial = M::from(c.initial_cash_atoms);
    let zero = M::default();
    let mut prev = &initial;
    let mut peak = &initial;
    let mut drawdown = 0_f64;
    let mut r = Vec::with_capacity(o.nav.len().saturating_sub(1));
    let mut nav_sum = 0.;
    let mut wide_sum = M::default();
    let length = o.bankruptcy_day.map_or(o.nav.len(), |day| day - start + 1);
    let ratio = |a: &M, b: &M| {
        if M::IS_WIDE { a.ratio(b).min(f64::MAX) } else { a.to_f64() / b.to_f64() }
    };
    for (i, nav) in o.nav[..length].iter().enumerate() {
        if i > 0 {
            r.push(nav.return_since(prev));
            if M::IS_WIDE {
                wide_sum = wide_sum.checked_add(nav).ok_or_else(|| crate::wide_limit(start + i, "NAV sum"))?;
            } else {
                nav_sum += nav.to_f64();
            }
        }
        peak = peak.max(nav);
        if nav < peak { drawdown = drawdown.max(-nav.return_since(peak)); }
        prev = nav;
    }
    let net = prev.return_since(&initial);
    let annual = if r.is_empty() { 0. } else {
        let power = 252. / r.len() as f64;
        if net < -0.5 {
            ratio(prev, &initial).powf(power) - 1.
        } else {
            (net.ln_1p() * power).exp_m1().min(f64::MAX)
        }
    };
    let turnover = if M::IS_WIDE {
        if wide_sum > zero { (ratio(&o.traded, &wide_sum) * 252.).min(f64::MAX) } else { 0. }
    } else if nav_sum > 0. {
        o.traded.to_f64() / nav_sum * 252.
    } else {
        0.
    };
    let (sharpe, constant_returns, skew, kurtosis, autocorrelation) = moments(&r, M::IS_WIDE);
    Ok(Statistics { net, annual, drawdown, turnover, sharpe, constant_returns, skew,
                    kurtosis, autocorrelation, returns: r })
}

fn moments(r: &[f64], scale_extremes: bool) -> (f64, bool, f64, f64, [f64; 5]) {
    use crate::analysis::ExactSum;
    if r.is_empty() { return (0., true, 0., 0., [0.; 5]); }
    let (mut lo, mut hi) = r.iter().fold((r[0], r[0]), |(a,b), &x| (a.min(x), b.max(x)));
    let scale = lo.abs().max(hi.abs());
    let scaled;
    let r = if scale_extremes && (scale > 1e100 || (scale > 0. && scale < 1e-100)) {
        let unit = crate::factor::magnitude(scale);
        lo /= unit;
        hi /= unit;
        scaled = r.iter().map(|v| v / unit).collect::<Vec<_>>();
        &scaled
    } else {
        r
    };
    let n = r.len() as f64;
    // Translate only if the differences are exact. Choosing the origin
    // from the range keeps permutations of the same observations tied.
    let base = if lo > hi/2. || hi < lo/2. { lo } else { 0. };
    let mut sum = ExactSum::default();
    for &v in r { sum.add(v - base); }
    let mean_delta = sum.take() / n;
    let centered = |v: f64| (v - base) - mean_delta;
    let mean = base + mean_delta;
    for &v in r { sum.add(centered(v).powi(2)); }
    let var_sum = sum.take();
    let sd = if r.len() > 1 { (var_sum / (n - 1.)).sqrt() } else { 0. };
    let mut fourth = ExactSum::default();
    let mut autocorrelation = [0.; 5];
    if sd > 0. {
        let pop_sd = (var_sum / n).sqrt();
        for &v in r {
            let z = centered(v) / pop_sd;
            sum.add(z.powi(3));
            fourth.add(z.powi(4));
        }
        for (idx, value) in autocorrelation.iter_mut().enumerate() {
            *value = r.iter().skip(idx + 1).zip(r)
                .map(|(a, b)| centered(*a) * centered(*b)).sum::<f64>() / var_sum;
        }
    }
    let skew = sum.take() / n;
    let kurtosis = if n >= 2. { (fourth.take() / n).max(1. + skew * skew) } else { 0. };
    let sharpe = if sd > 0. { mean / sd * 252_f64.sqrt() } else { 0. };
    (sharpe, sd == 0., skew, kurtosis, autocorrelation)
}

pub(crate) fn money_object<'py, M: MoneyOps>(py: Python<'py>, value: &M) -> PyResult<Bound<'py, PyInt>> {
    if let Some(small) = value.as_i128() {
        return Ok(small.into_pyobject(py)?);
    }
    let bytes = PyBytes::new(py, &value.magnitude_le_bytes());
    let magnitude = py.get_type::<PyInt>().call_method1("from_bytes", (bytes, "little"))?;
    let signed = if value < &M::default() { magnitude.neg()? } else { magnitude };
    Ok(signed.cast_into::<PyInt>()?)
}

pub(crate) fn money_list<M: MoneyOps>(py: Python<'_>, amounts: Vec<M>) -> PyResult<Bound<'_, PyList>> {
    let values = amounts.iter().map(|value| money_object(py, value)).collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, values)
}

/// Disjoint ledgers need only the endpoint and extrema to link wealth and drawdown.
pub(crate) fn nav_bounds<'py, M: MoneyOps>(py: Python<'py>, nav: &[M]) -> PyResult<Bound<'py, PyList>> {
    let mut low = &nav[0];
    let mut high = low;
    for value in &nav[1..] {
        low = low.min(value);
        high = high.max(value);
    }
    PyList::new(py, [money_object(py, nav.last().unwrap())?, money_object(py, low)?, money_object(py, high)?])
}

pub(crate) fn trade_list<'py, M: MoneyOps>(py: Python<'py>, trades: &[(usize, usize, M, M, M)]) -> PyResult<Bound<'py, PyList>> {
    let rows = trades.iter().map(|(day, stock, qty, price, cost)| {
        Ok((*day, *stock, money_object(py, qty)?, money_object(py, price)?, money_object(py, cost)?))
    }).collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, rows)
}

pub fn execution_notes<M>(d: &Bound<'_, PyDict>, o: &Outcome<M>) -> PyResult<()> {
    if o.estimated_volume { d.set_item("estimated_volume", true)?; }
    if o.missing_volume { d.set_item("missing_volume", true)?; }
    Ok(())
}

pub fn report<M: MoneyOps>(py: Python<'_>, o: Outcome<M>, c: &Config, s: Statistics, detail: bool, tier: &str,
              start: usize, include_returns: bool, config: Py<PyDict>) -> PyResult<Py<PyDict>> {
    let d = PyDict::new(py);
    d.set_item(pyo3::intern!(py, "audit_tier"), tier)?;
    d.set_item(pyo3::intern!(py, "net_return"), s.net)?;
    d.set_item(pyo3::intern!(py, "annualized_return"), s.annual)?;
    d.set_item(pyo3::intern!(py, "sharpe"), s.sharpe)?;
    d.set_item(pyo3::intern!(py, "max_drawdown"), s.drawdown)?;
    d.set_item(pyo3::intern!(py, "turnover"), s.turnover)?;
    d.set_item(pyo3::intern!(py, "fees_atoms"), money_object(py, &o.fees)?)?;
    d.set_item(pyo3::intern!(py, "cash_interest_atoms"), money_object(py, &o.cash_interest)?)?;
    d.set_item(pyo3::intern!(py, "margin_interest_atoms"), money_object(py, &o.margin_interest)?)?;
    d.set_item(pyo3::intern!(py, "short_rebate_atoms"), money_object(py, &o.short_rebate)?)?;
    d.set_item(pyo3::intern!(py, "borrow_fee_atoms"), money_object(py, &o.borrow_fee)?)?;
    d.set_item(pyo3::intern!(py, "bankruptcy_writeoff_atoms"), money_object(py, &o.writeoff)?)?;
    d.set_item(pyo3::intern!(py, "n_margin_calls"), o.n_margin_calls)?;
    d.set_item(pyo3::intern!(py, "avg_gross_exposure"), o.avg_gross_exposure)?;
    d.set_item(pyo3::intern!(py, "avg_net_exposure"), o.avg_net_exposure)?;
    d.set_item(pyo3::intern!(py, "constant_returns"), s.constant_returns)?;
    d.set_item(pyo3::intern!(py, "skewness"), s.skew)?;
    d.set_item(pyo3::intern!(py, "kurtosis"), s.kurtosis)?;
    d.set_item(pyo3::intern!(py, "autocorrelation"), s.autocorrelation)?;
    d.set_item(pyo3::intern!(py, "dividend_delay_days"), c.dividend_delay_days)?;
    let n_active = o.first_trade_day.map_or(0, |day| s.returns.len().saturating_sub(day - start - 1));
    d.set_item(pyo3::intern!(py, "n_obs"), s.returns.len())?;
    d.set_item(pyo3::intern!(py, "n_active"), n_active)?;
    d.set_item(pyo3::intern!(py, "n_signal_days"), o.n_signal_days)?;
    execution_notes(&d, &o)?;
    d.set_item(pyo3::intern!(py, "n_delistings"), o.n_delistings)?;
    d.set_item(pyo3::intern!(py, "delist_cash_atoms"), money_object(py, &o.delist_cash_atoms)?)?;
    d.set_item(pyo3::intern!(py, "first_trade_day"), o.first_trade_day)?;
    d.set_item(pyo3::intern!(py, "bankrupt"), o.bankruptcy_day.is_some())?;
    d.set_item(pyo3::intern!(py, "bankruptcy_day"), o.bankruptcy_day)?;
    d.set_item(pyo3::intern!(py, "config"), config)?;
    if let Some(j) = o.options {
        d.set_item("option_fills", j.fills)?;
        d.set_item("option_rejections", j.rejected)?;
        d.set_item("option_funding_shortfalls", j.shortfalls)?;
        d.set_item("option_sizing_rejections", j.sizing_rejections)?;
        d.set_item("option_limit_rejections", j.limit_rejections)?;
        d.set_item("option_limit_missing", j.limit_missing)?;
        d.set_item("option_broken_combos", j.broken)?;
        d.set_item("option_candidates", j.screened)?;
        d.set_item("option_path_gaps", j.gaps)?;
        d.set_item("hedge_fills", j.hedge_fills)?;
        d.set_item("hedge_rejections", j.hedge_rejections)?;
        d.set_item("option_pnl_atoms", j.pnl)?;
        d.set_item("option_stale_marks", j.stale)?;
        d.set_item("option_open_risk", j.open_risk)?;
        d.set_item("option_margin_calls", j.calls)?;
        d.set_item("option_liquidation_failures", j.failed)?;
        d.set_item("open_contracts", j.positions.len())?;
        if detail {
            d.set_item("option_events", j.events)?;
            d.set_item("option_marks", j.history)?;
            d.set_item("hedge_events", j.hedges)?;
            d.set_item("option_mark_atoms", j.marks)?;
            d.set_item("collateral_atoms", j.collateral)?;
            if !j.account.is_empty() { d.set_item("audit_option_account",j.account)?; }
            d.set_item("option_positions", j.positions)?;
        }
    }
    if include_returns {
        d.set_item(pyo3::intern!(py, "returns_bytes"), crate::bytes_f64(py, s.returns.iter().copied())?)?;
    }
    if detail {
        for (name, series) in [(pyo3::intern!(py, "daily_margin_interest_atoms"), o.daily_margin_interest),
                               (pyo3::intern!(py, "daily_short_rebate_atoms"), o.daily_short_rebate),
                               (pyo3::intern!(py, "daily_borrow_fee_atoms"), o.daily_borrow_fee)] {
            let values = if series.is_empty() {
                PyList::new(py, std::iter::repeat_n(0_i32, o.nav.len()))?
            } else { money_list(py, series)? };
            d.set_item(name, values)?;
        }
        d.set_item(pyo3::intern!(py, "nav_atoms"), money_list(py, o.nav)?)?;
        d.set_item(pyo3::intern!(py, "cash_atoms"), money_list(py, o.cash)?)?;
        d.set_item(pyo3::intern!(py, "daily_cash_interest_atoms"), money_list(py, o.daily_cash_interest)?)?;
        d.set_item(pyo3::intern!(py, "receivable_atoms"), money_list(py, o.receivable)?)?;
        d.set_item(pyo3::intern!(py, "unsettled_atoms"), money_list(py, o.unsettled)?)?;
        d.set_item(pyo3::intern!(py, "trades"), trade_list(py, &o.trades)?)?;
    }
    Ok(d.unbind())
}

#[cfg(test)]
mod tests {
    use super::moments;

    #[test]
    fn return_order_preserves_marginal_moments_at_different_scales() {
        // Exact dyadic inputs. Rounding the residuals of the squared
        // deviations into a single accumulator can break this tie.
        let r = [0.1875, -0.375, -0.5625, -0.4375, 0.375, 0.8125, 2_f64.powi(-27), 0., 0., 0., 0., 0.];
        let p = [7, 4, 5, 8, 3, 0, 9, 10, 6, 1, 2, 11].map(|i| r[i]);
        assert_eq!(moments(&r, false).0, moments(&p, false).0);
        for mut values in [
            [0.001, -0.004, 0., 0.],
            [0.25, -0.25, 1e-20, 1e-20],
            [1e-250, f64::from_bits(1e-250_f64.to_bits() + 1), 1e-250, 1e-250],
            [1e250, f64::from_bits(1e250_f64.to_bits() + 1), 1e250, 1e250],
        ] {
            let marginal = |r: &[f64]| {
                let (s, constant, skew, kurt, _) = moments(r, true);
                assert!(!constant && s.is_finite() && s != 0.);
                (s, skew, kurt)
            };
            let expected = marginal(&values);
            for _ in 1..values.len() {
                values.rotate_left(1);
                assert_eq!(marginal(&values), expected);
            }
        }
    }

    #[test]
    fn extreme_returns_preserve_moments_and_constant_series() {
        let mut plain = Vec::new();
        for _ in 0..30 { plain.extend([1., 2., 4., 6.]); }
        let extreme = plain.iter().map(|x| x * 1e250).collect::<Vec<_>>();
        let (s, c, skew, kurt, ac) = moments(&plain, false);
        let (s2, c2, skew2, kurt2, ac2) = moments(&extreme, true);
        assert_eq!(c, c2);
        for (a, b) in [(s, s2), (skew, skew2), (kurt, kurt2)].into_iter().chain(ac.into_iter().zip(ac2)) {
            assert!((a - b).abs() < 1e-12, "{a} vs {b}");
        }
        assert_eq!(moments(&[1e250; 93], true), (0., true, 0., 1., [0.; 5]));
    }
}
