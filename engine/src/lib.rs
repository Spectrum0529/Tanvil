#![forbid(unsafe_code)]

mod analysis;
mod attribution;
mod config;
use config::{Config, Rules};
use ledger::{options, TargetSegment, Targets};
mod error;
pub use error::EngineError;
mod factor;
mod ledger;
mod market;
mod money_ops;
mod summary;
mod risk;
mod wide_int;
use wide_int::WideInt;
use std::sync::atomic::AtomicU32;
pub use market::MarketBuffer;
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyBytes, PyDict},
};
use rayon::prelude::*;
use std::{
    collections::{HashMap, HashSet, VecDeque},
    ops::Range,
    sync::{Arc, Mutex, OnceLock},
};

#[pyclass(frozen)]
struct Prepared {
    options: Option<Arc<options::Chain>>,
    m: Arc<MarketBuffer>,
    cache: Arc<Mutex<factor::Cache>>,
    groups: factor::Groups,
    features: factor::Features,
    borrow: Mutex<HashMap<String, Arc<[i32]>>>,
    spreads: Mutex<HashMap<String, Arc<[i32]>>>,
    volumes: Mutex<HashMap<String, Arc<[i64]>>>,
    limit: usize,
    prefix: String,
}

impl Prepared {
    // One static row or a complete day-by-symbol panel. Decode before taking the registry lock.
    fn column<T, const W: usize>(&self, name: &str, data: &[u8], kind: &str,
        decode: fn([u8; W])->T, valid: impl Fn(T) -> bool) -> PyResult<Arc<[T]>> {
        let cells = data.len()/W;
        if name.is_empty() || data.len()%W!=0 || cells!=self.m.n && cells!=self.m.n*self.m.t {
            return Err(PyValueError::new_err(format!("invalid {kind} dimensions")));
        }
        let values = data.chunks_exact(W).map(|x| decode(x.try_into().unwrap()));
        if !values.clone().all(valid) {
            return Err(PyValueError::new_err(format!("invalid {kind}")));
        }
        Ok(values.collect())
    }

    fn compile(&self, code: &[(String, String)], reset: usize) -> Result<factor::Node, EngineError> {
        factor::compile_registered(code, &self.m, &self.prefix, reset, Some(&self.groups), Some(&self.features), self.options.as_ref())
    }

    fn scores(&self, code: &[(String, String)], reset: usize) -> Result<Arc<Vec<f64>>, EngineError> {
        let node = self.compile(code, reset)?;
        Ok(pool(0)?.install(|| factor::scores(&self.m, &node, &self.cache, self.limit, true)))
    }
}

#[pymethods]
impl Prepared {
    #[getter]
    fn cache_limit(&self) -> usize { self.limit }

    // The precise benchmark shares the ordinary universe and missing-mark
    // rule. Consecutive closes cancel all earlier adjustment factors.
    fn benchmark_day(&self, day: usize) -> PyResult<Vec<(usize,u128,u128)>> {
        let m = &self.m;
        if day>=m.t.saturating_sub(1) { return Err(PyValueError::new_err("invalid benchmark day")); }
        let mut out = Vec::new();
        for j in 0..m.n {
            let i = day*m.n+j;
            if !m.benchmark_member(i) { continue; }
            let (a,b) = m.benchmark_ratio(i);
            out.push((j,a,b));
        }
        Ok(out)
    }

    fn has_feature(&self, name: &str) -> bool {
        self.m.features.contains_key(name) || self.features.lock().unwrap().contains_key(name)
    }

    #[pyo3(signature=(name, array, mask=None))]
    fn register_feature(&self, name: String, array: &Bound<'_, PyAny>, mask: Option<&Bound<'_, PyAny>>) -> PyResult<()> {
        if self.has_feature(&name) { return Ok(()); }
        let values = market::numeric_feature(array, mask, self.m.t, self.m.n, &self.m.close_atoms)?;
        self.features.lock().unwrap().entry(name).or_insert(values);
        Ok(())
    }

    fn has_group(&self, name: &str) -> bool { self.groups.lock().unwrap().contains_key(name) }

    fn register_group(&self, name: String, codes: &[u8], count: usize) -> PyResult<()> {
        if !(1..=4096).contains(&count) { return Err(PyValueError::new_err("invalid group dimensions")); }
        let ids = self.column(&name, codes, "group code", u16::from_le_bytes, |id| id < count as u16)?;
        self.groups.lock().unwrap().entry(name).or_insert((ids, count));
        Ok(())
    }

    fn has_borrow(&self, name: &str) -> bool { self.borrow.lock().unwrap().contains_key(name) }

    fn register_borrow(&self, name: String, codes: &[u8]) -> PyResult<()> {
        let values = self.column(&name, codes, "borrow rate", i32::from_le_bytes, |v| (-1..=50_000).contains(&v))?;
        self.borrow.lock().unwrap().entry(name).or_insert(values);
        Ok(())
    }

    fn has_spread(&self, name: &str) -> bool { self.spreads.lock().unwrap().contains_key(name) }

    fn register_spread(&self, name: String, data: &[u8]) -> PyResult<()> {
        let values = self.column(&name, data, "spread", i32::from_le_bytes, |v| (-1..=19_998).contains(&v))?;
        self.spreads.lock().unwrap().entry(name).or_insert(values);
        Ok(())
    }

    fn has_volume(&self, name: &str) -> bool { self.volumes.lock().unwrap().contains_key(name) }

    fn register_volume(&self, name: String, data: &[u8]) -> PyResult<()> {
        let values = self.column(&name, data, "volume", i64::from_le_bytes, |v| v >= -1)?;
        self.volumes.lock().unwrap().entry(name).or_insert(values);
        Ok(())
    }

    fn cache_info(&self) -> (usize, u64) { self.cache.lock().unwrap().info() }
}

#[pyfunction]
#[pyo3(signature=(data, limit, prefix, lazy_features=false))]
fn prepare_market(data: &Bound<'_, PyAny>, limit: usize, prefix: String, lazy_features: bool) -> PyResult<Prepared> {
    let m = Arc::new(market::prepare_market(data, lazy_features)?);
    let cache = Arc::default();
    Ok(Prepared {
        options: options::Chain::read(data, &m, &cache, limit)?, m, cache,
        groups: Mutex::default(),
        features: Mutex::default(),
        borrow: Mutex::default(), spreads: Mutex::default(), volumes: Mutex::default(),
        limit,
        prefix,
    })
}

fn thread_limit() -> usize {
    static LIMIT: OnceLock<usize> = OnceLock::new();
    *LIMIT.get_or_init(|| {
        let env = |key, default| std::env::var(key).ok().and_then(|v| v.parse().ok()).unwrap_or(default);
        let available = std::thread::available_parallelism().map(usize::from).unwrap_or(1);
        available.saturating_sub(env("TANVIL_RESERVED_THREADS", 1)).max(1).min(env("TANVIL_MAX_THREADS", 64).max(1))
    })
}

fn build_pool(n: usize) -> Result<Arc<rayon::ThreadPool>, EngineError> {
    rayon::ThreadPoolBuilder::new().num_threads(n).build().map(Arc::new)
        .map_err(|e| EngineError::Runtime(e.to_string()))
}

fn pool(threads: usize) -> Result<Arc<rayon::ThreadPool>, EngineError> {
    static GLOBAL: OnceLock<Result<Arc<rayon::ThreadPool>, EngineError>> = OnceLock::new();
    let max = thread_limit();
    if threads > 0 && threads < max { limited_pool(threads) } else { GLOBAL.get_or_init(|| build_pool(max)).clone() }
}

#[pyclass(frozen)]
struct PreparedMatrix {
    first_day: usize,
    shape: (usize, usize),
    values: Arc<Vec<f64>>,
}

#[pymethods]
impl PreparedMatrix {
    #[getter]
    fn nbytes(&self) -> usize { self.values.len() * std::mem::size_of::<f64>() }

    fn window(&self, start: usize, end: usize) -> PyResult<Self> {
        let n = self.shape.1;
        if start < self.first_day || start >= end || end > self.shape.0 || n == 0
            || end - self.first_day > self.values.len() / n {
            return Err(PyValueError::new_err("matrix does not contain the requested window"));
        }
        let cells = (start - self.first_day) * n..(end - self.first_day) * n;
        Ok(Self { shape: self.shape, first_day: start, values: Arc::new(self.values[cells].to_vec()) })
    }

    #[pyo3(signature=(margin=false))]
    fn valid_weights(&self, py: Python<'_>, margin: bool) -> bool {
        let bound = if margin { 10. } else { 1. };
        // Signals can contain arbitrary scores. Only scan a snapshot used as weights.
        py.detach(|| self.shape.1 > 0 && self.values.chunks_exact(self.shape.1).all(|row| {
            let (mut sum, mut correction) = (0., 0.);
            for &w in row {
                let w = if margin { w.abs() } else { w };
                if !(0.0..=bound).contains(&w) { return false; }
                let x = w - correction;
                let next = sum + x;
                correction = (next - sum) - x;
                sum = next;
            }
            sum <= bound + 1e-12
        }))
    }
}

#[pyfunction]
fn prepare_matrix(array: &Bound<'_, PyAny>) -> PyResult<PreparedMatrix> {
    let buffer = pyo3::buffer::PyBuffer::<f64>::get(array)?;
    let shape = buffer.shape();
    if shape.len() != 2 || !buffer.is_c_contiguous() {
        return Err(PyValueError::new_err("invalid matrix dimensions or stride"));
    }
    Ok(PreparedMatrix { first_day: 0, shape: (shape[0], shape[1]), values: Arc::new(buffer.to_vec(array.py())?) })
}

struct Job {
    options: Option<Box<options::Strategy>>,
    first_matrix_day: usize,
    code: Option<factor::Node>,
    volatility: Option<Arc<factor::Volatility>>,
    impact_volatility: Option<Arc<factor::Volatility>>,
    spread: Option<Arc<[i32]>>,
    volume: Option<Arc<[i64]>>,
    matrix: Arc<Vec<f64>>,
    reset_day: usize,
    target: bool,
    k: usize,
    cfg: Arc<Config>,
    groups: Option<(Arc<[u16]>, usize)>,
    borrow: Option<Arc<[i32]>>,
    tier: String,
    range: Range<usize>,
}
type Spec = (
    Vec<(String, String)>,
    usize,
    Option<Py<PreparedMatrix>>,
    bool,
    usize,
    Rules<i128>,
    String,
    usize,
    usize,
    Rules<String>,
    Option<options::Rule>,
);

// Normalize before interning: equal fixed widths share the unbuffered account.
fn normalize_buffer(rules: &mut Rules<i128>, k: usize, target: bool) -> Result<(), EngineError> {
    if let Some(&width) = rules.get("buffer_k") {
        if target { return Err("buffer_k cannot be used with target_weights".into()); }
        if k == 0 && !rules.contains_key("top_pct") { return Err("buffer_k requires a positive top_k".into()); }
        if width < k as i128 { return Err("buffer_k must be at least top_k".into()); }
        if k > 0 && width == k as i128 { rules.remove("buffer_k"); }
    }
    Ok(())
}

// Run the same checks before lazy-column registration and in the native job.
fn validate_config(cfg: &Config, k: usize, target: bool, has_vwap: bool, options: Option<&options::Rule>) -> Result<(),EngineError> {
    cfg.validate_legs(k, target)?;
    if cfg.execution_price == config::ExecutionPrice::Vwap && !has_vwap {
        return Err("execution_price='vwap' requires a vwap column".into());
    }
    if target && cfg.vol_window.is_some() { return Err("inv_vol cannot be used with target_weights".into()); }
    if let Some(r) = options {
        cfg.check_option_open(cfg.limit_offset_bps, cfg.max_participation_bps, cfg.impact_bps)?;
        if r.hedge_band.is_some_and(|band| !(0..=1_000_000_000).contains(&band)
            || r.entry_at.is_none() || r.stock || r.wheel || r.execution!="combo"
            || cfg.initial_margin_bps.is_none() || cfg.group_feature.is_some() || cfg.max_turnover_bps.is_some()
            || cfg.max_participation_bps.is_some() || cfg.spread_feature.is_some() || cfg.impact_bps!=0
            || cfg.price_limit_bps.is_some() || cfg.t_plus_one_sell_lock) {
            return Err("delta hedge requires margin and synchronized stock BBO execution".into());
        }
        if (target || cfg.bottom_k!=0 || cfg.bottom_pct!=0) && (!r.stock || r.underlying.is_some())
            || r.hedge_underlying.is_some() && !r.stock {
            return Err("stock overlays require a stock portfolio".into());
        }
        if r.allow_naked && cfg.initial_margin_bps.is_none() {
            return Err("uncovered options require a margin account".into());
        }
    }
    Ok(())
}

#[pyfunction(signature=(rules, text_rules=None, *, top_k=None, target=false, has_vwap=true, options=None))]
fn effective_rules(py: Python<'_>, mut rules: Rules<i128>, text_rules: Option<Rules<String>>,
        top_k: Option<usize>, target: bool, has_vwap: bool, options: Option<options::Rule>) -> PyResult<Py<PyDict>> {
    if let Some(k) = top_k { normalize_buffer(&mut rules, k, target)?; }
    let cfg = Config::parse(rules, text_rules.unwrap_or_default())?;
    if let Some(k) = top_k { validate_config(&cfg,k,target,has_vwap,options.as_ref())?; }
    cfg.dict(py)
}

#[derive(Default)]
struct BatchInputs {
    programs: Option<HashMap<(Vec<(String, String)>, usize), factor::Node>>,
    volatility: HashMap<(usize, usize), Arc<factor::Volatility>>,
    configs: HashSet<Arc<Config>>,
}

impl BatchInputs {
    fn parse(&mut self, rules: Rules<i128>, text: Rules<String>) -> Result<Arc<Config>, EngineError> {
        let cfg = Config::parse(rules, text)?;
        if let Some(shared) = self.configs.get(&cfg) { return Ok(shared.clone()); }
        let cfg = Arc::new(cfg);
        self.configs.insert(cfg.clone());
        Ok(cfg)
    }
}

fn job(m: &Prepared, (code, reset_day, matrix, target, k, mut rules, tier, start, end, text, options): Spec,
       batch: &mut BatchInputs) -> Result<Job, EngineError> {
    normalize_buffer(&mut rules, k, target)?;
    let options = options.map(|r| options::Strategy::new(r, m.options.as_ref()).map(Box::new)).transpose()?;
    let cfg = batch.parse(rules, text)?;
    validate_config(&cfg,k,target,!m.m.vwap_atoms.is_empty(),options.as_ref().map(|s| &s.rule))?;
    let groups = cfg.group_feature.as_ref().map(|name|
        factor::group(&m.m,m.options.as_ref(),Some(&m.groups),name,reset_day)).transpose()?;
    let spread = cfg.spread_feature.as_ref().map(|name|
        m.spreads.lock().unwrap().get(name).cloned().ok_or("unregistered spread_feature")).transpose()?;
    let volume = cfg.volume_feature.as_ref().map(|name|
        m.volumes.lock().unwrap().get(name).cloned().ok_or("unregistered volume_feature")).transpose()?;
    let borrow = cfg.borrow_rate_feature.as_ref().map(|name|
        m.borrow.lock().unwrap().get(name).cloned().ok_or("unregistered borrow_rate_feature")).transpose()?;
    if reset_day > start || start >= end || end > m.m.t { return Err("invalid backtest range".into()); }
    if target && matrix.is_none() { return Err("missing target matrix".into()); }
    let mut panel = |window| -> Result<Arc<factor::Volatility>, EngineError> {
        use std::collections::hash_map::Entry;
        Ok(match batch.volatility.entry((reset_day, window)) {
            Entry::Occupied(entry) => entry.get().clone(),
            Entry::Vacant(entry) => {
                let panel = factor::Volatility::new(&m.m, &m.prefix, reset_day, window)?;
                entry.insert(Arc::new(panel)).clone()
            }
        })
    };
    let volatility = cfg.vol_window.map(&mut panel).transpose()?;
    let impact_volatility = cfg.impact_vol_window.map(panel).transpose()?;
    let compile = |code: &[_]| m.compile(code, reset_day);
    let node = if matrix.is_some() || options.as_ref().is_some_and(|s| s.rule.underlying.is_some()) { None }
    else if let Some(programs) = &mut batch.programs {
        use std::collections::hash_map::Entry;
        let compiled = match programs.entry((code, reset_day)) {
            Entry::Occupied(entry) => entry.into_mut(),
            Entry::Vacant(entry) => {
                let node = compile(&entry.key().0)?;
                entry.insert(node)
            }
        };
        Some(compiled.clone())
    } else { Some(compile(&code)?) };
    let (matrix, first_matrix_day) = match matrix {
        Some(b) => {
            let prepared = b.get();
            if prepared.shape != (m.m.t, m.m.n) || start < prepared.first_day ||
                (end - prepared.first_day) * m.m.n > prepared.values.len() {
                return Err("invalid matrix dimensions".into());
            }
            (prepared.values.clone(), prepared.first_day)
        }
        None => (Arc::default(), 0),
    };
    Ok(Job {
        options,
        first_matrix_day,
        code: node,
        volatility,
        reset_day,
        matrix,
        target,
        k,
        cfg, groups, borrow, spread, volume, impact_volatility,
        tier,
        range: start..end,
    })
}

type Overflow = (usize, &'static str);

enum Run<N = ledger::NoopSink, W = ledger::NoopSink> {
    Narrow(ledger::Outcome<i128>, summary::Statistics, N),
    Wide(ledger::Outcome<WideInt>, summary::Statistics, W, Option<Overflow>),
}

fn job_targets<'a>(p: &Prepared, j: &'a Job, parallel: bool) -> TargetSegment<'a> {
    let volatility = j.volatility.as_ref().map(|v| v.values(&p.m, &p.cache, p.limit, parallel));
    // Only inverse-volatility sizing may filter names during selection.
    let impact_vol = j.impact_volatility.as_ref().map(|v| v.values(&p.m, &p.cache, p.limit, parallel));
    let vol = volatility.as_ref().map(|v| v.as_slice());
    let n = p.m.n;
    let cells = (j.range.start - j.first_matrix_day) * n..(j.range.end - j.first_matrix_day) * n;
    let uncached = p.m.n * p.m.t > p.limit / std::mem::size_of::<f64>();
    let by_score = j.cfg.weighting.by_score();
    let mut sizing = volatility.clone().map(|v| (j.cfg.weighting, v, 0));
    let window = if uncached && !by_score {
        // Uncached pointwise windows can feed ranking one row at a time.
        j.code.as_ref().and_then(|node|
            factor::window_targets(&p.m, node, j.k, &j.range, &j.cfg, vol, parallel))
    } else { None };
    let rows = if let Some(id) = j.options.as_ref().and_then(|s| s.rule.underlying) {
        let mut offsets = Vec::with_capacity(j.range.len()+1);
        let mut ids = Vec::with_capacity(j.range.len());
        offsets.push(0);
        for day in j.range.clone() {
            let k = day*n+id;
            if p.m.in_universe[k]!=0 && p.m.close_atoms[k]>0 && j.cfg.eligible(&p.m,k)
                && (p.m.volume[k]>0 || !j.options.as_ref().unwrap().rule.stock)
                && vol.is_none_or(|v| v[k].is_finite() && v[k]>0.) { ids.push(id); }
            offsets.push(ids.len());
        }
        Targets::Equal { offsets, ids }
    } else if let Some(rows) = window { rows } else if j.target { Targets::Dense(&j.matrix[cells]) } else {
        let scores = match (&j.code, j.volatility.as_ref().or(j.impact_volatility.as_ref())) {
            (None, _) => j.matrix.clone(),
            (Some(node), Some(v)) if uncached => v.uncached_scores(&p.m, node, &p.cache, parallel),
            (Some(node), _) => factor::scores(&p.m, node, &p.cache, p.limit, parallel),
        };
        let rows = factor::select_targets(&p.m, &scores[cells.clone()], j.k, &j.range, &j.cfg, vol, parallel);
        if by_score {
            // A walk-forward plan keeps every segment alive until execution.
            // Retain just its signal rows instead of a whole history per fold.
            sizing = Some(if cells.len() < scores.len() / 2 {
                (j.cfg.weighting, Arc::new(scores[cells].to_vec()), j.range.start)
            } else { (j.cfg.weighting, scores, j.first_matrix_day) });
        }
        rows
    };
    TargetSegment { options: j.options.as_deref(), range: j.range.clone(), rows, top_k: j.k,
        bottom_k: j.cfg.bottom_k, short_buffer_k: j.cfg.short_buffer_k,
        long_weight_bps: j.cfg.long_weight_bps, short_weight_bps: j.cfg.short_weight_bps,
        top_pct: j.cfg.top_pct, bottom_pct: j.cfg.bottom_pct,
        buffer_k: j.cfg.buffer_k, rebalance_every: j.cfg.rebalance_every, sizing,
        pricing: ledger::Pricing { spread: j.spread.clone(), impact_vol, order_keys: None,
            volume: match &j.volume {
                Some(v) => ledger::Volume::Window { sizes: v.clone(), at_open: j.cfg.execution_price==config::ExecutionPrice::Open },
                None if j.cfg.execution_price!=config::ExecutionPrice::Open => ledger::Volume::Session,
                None if j.cfg.max_participation_bps.is_some() || j.cfg.impact_bps!=0 => ledger::Volume::Previous,
                None => ledger::Volume::Uncapped,
            }, fallback_bps: j.cfg.impact_vol_fallback_bps },
        portfolio: ledger::Portfolio::new(&j.cfg, j.groups.clone()), borrow: j.borrow.clone(),
        max_turnover_bps: j.cfg.max_turnover_bps,
        limit_offset_bps: j.cfg.limit_offset_bps, carry_unfilled_days: j.cfg.carry_unfilled_days,
        max_participation_bps: j.cfg.max_participation_bps, impact_bps: j.cfg.impact_bps }
}

#[cold]
fn wide_limit(day: usize, context: &str) -> EngineError {
    EngineError::Runtime(format!("WideInt exceeds {} bits on day {day} in {context}", WideInt::MAX_BITS))
}

#[cold]
fn run_wide<W: ledger::LedgerSink<WideInt>>(
    p: &Prepared, targets: &[TargetSegment<'_>], cfg: &Config, detail: bool,
    range: Range<usize>, reset_day: usize, mut sink: W,
) -> Result<(ledger::Outcome<WideInt>, summary::Statistics, W), EngineError> {
    let start = range.start;
    let outcome = ledger::run_range::<WideInt, _>(&p.m, targets, cfg, detail, range, reset_day, &mut sink)
        .map_err(|error| match error {
            // Wide division can only fail on a zero denominator.
            EngineError::WideOverflow { day, context: "div" } =>
                EngineError::Runtime(format!("WideInt division by zero on day {day}")),
            EngineError::WideOverflow { day, context } => wide_limit(day, context),
            other => other,
        })?;
    let statistics = summary::statistics(&outcome, cfg, start)?;
    Ok((outcome, statistics, sink))
}

fn run_plan<N: ledger::LedgerSink<i128>, W: ledger::LedgerSink<WideInt>>(
    p: &Prepared, targets: &[TargetSegment<'_>], cfg: &Config, detail: bool,
    range: Range<usize>, reset_day: usize, force_wide: bool,
    narrow_sink: impl FnOnce() -> Result<N, EngineError>,
    wide_sink: impl FnOnce() -> Result<W, EngineError>,
) -> Result<Run<N, W>, EngineError> {
    let overflow = if force_wide {
        None
    } else {
        let mut sink = narrow_sink()?;
        match ledger::run_range::<i128, _>(&p.m, targets, cfg, detail, range.clone(), reset_day, &mut sink) {
            Ok(outcome) => {
                let statistics = summary::statistics(&outcome, cfg, range.start)?;
                return Ok(Run::Narrow(outcome, statistics, sink));
            }
            Err(EngineError::WideOverflow { day, context }) => Some((day, context)),
            Err(error) => return Err(error),
        }
    };
    let (outcome, statistics, sink) = run_wide(p, targets, cfg, detail, range, reset_day, wide_sink()?)?;
    Ok(Run::Wide(outcome, statistics, sink, overflow))
}

fn run(p: &Prepared, j: &mut Job, detail: bool, parallel: bool, force_wide: bool,
       keys: &Option<Arc<[AtomicU32]>>) -> Result<Run, EngineError> {
    let mut target = job_targets(p, j, parallel);
    target.pricing.order_keys = keys.clone();
    let result = run_plan(p, &[target], &j.cfg, detail,
                          j.range.clone(), j.reset_day, force_wide, || Ok(ledger::NoopSink), || Ok(ledger::NoopSink));
    // Release the batch pin as soon as the last consumer of this window finishes.
    j.volatility = None;
    j.impact_volatility = None;
    result
}

fn mark_overflow(py: Python<'_>, result: &Py<PyDict>, overflow: Option<Overflow>) -> PyResult<()> {
    if let Some(value) = overflow { result.bind(py).set_item(pyo3::intern!(py, "wide_overflow"), value)?; }
    Ok(())
}

fn encode(py: Python<'_>, run: Run, cfg: &Config, detail: bool, tier: &str,
          start: usize, include_returns: bool, config: Py<PyDict>) -> PyResult<Py<PyDict>> {
    match run {
        Run::Narrow(o, s, _) => summary::report(py, o, cfg, s, detail, tier, start, include_returns, config),
        Run::Wide(o, s, _, overflow) => {
            let result = summary::report(py, o, cfg, s, detail, tier, start, include_returns, config)?;
            mark_overflow(py, &result, overflow)?;
            Ok(result)
        }
    }
}

fn limited_pool(threads: usize) -> Result<Arc<rayon::ThreadPool>, EngineError> {
    static POOLS: OnceLock<Mutex<VecDeque<Arc<rayon::ThreadPool>>>> = OnceLock::new();
    let mut pools = POOLS.get_or_init(Mutex::default).lock().unwrap();
    if let Some(pool) = pools.iter().find(|p| p.current_num_threads() == threads) {
        return Ok(pool.clone());
    }
    let pool = build_pool(threads)?;
    if pools.len() == 2 { pools.pop_front(); }
    pools.push_back(pool.clone());
    Ok(pool)
}

#[pyfunction]
fn parallelism() -> PyResult<usize> { Ok(pool(0)?.current_num_threads()) }

#[pyfunction(signature=(p, specs, threads, detail, include_returns=false, *, force_wide=false, bounds_count=0))]
fn evaluate_batch(
    py: Python<'_>,
    p: &Prepared,
    specs: Vec<Spec>,
    threads: usize,
    detail: bool,
    include_returns: bool,
    force_wide: bool,
    bounds_count: usize,
) -> PyResult<Vec<Py<PyDict>>> {
    // Share compilation across parameter sweeps and folds, keyed by program and reset day.
    let programs = (specs.len() > 1 && (specs.iter().any(|s| s.1 > 0)
        || specs.windows(2).all(|pair| pair[0].0 == pair[1].0))).then(HashMap::new);
    let mut rules = BatchInputs { programs, ..Default::default() };
    let mut jobs: Vec<_> = specs
        .into_iter()
        .map(|s| job(p, s, &mut rules))
        .collect::<Result<_, _>>()?;
    drop(rules);
    if jobs.len() > 1 && p.m.n * p.m.t <= p.limit / std::mem::size_of::<f64>() {
        factor::share_batch(jobs.iter_mut().filter_map(|j| j.code.as_mut()));
    }
    let results: Vec<Result<Run, EngineError>> = py.detach(|| -> Result<_, EngineError> {
        // A sparse or same-day settlement batch rarely rations buys. Only
        // create scratch if deferred buys could cover at least 1/4 of a panel.
        // At most 4 MiB, released with this call and never retained by Prepared.
        let cells = p.m.n * p.m.t;
        let share = jobs.len() > 1 && cells <= p.limit.min(4 << 20) / 4
            && jobs.iter().filter(|j| j.k > 1 && j.cfg.settlement_days > 0
                && j.cfg.initial_margin_bps.is_none() && j.cfg.impact_bps == 0)
                .map(|j| (j.range.len().div_ceil(j.cfg.rebalance_every) * j.k.min(p.m.n)) as u128)
                .sum::<u128>() >= cells.div_ceil(4) as u128;
        let keys = share.then(|| (0..cells).map(|_| AtomicU32::new(0)).collect());
        if threads == 1 || (jobs.len() <= 1 && p.m.n * p.m.t < 500_000) {
            return Ok(jobs.iter_mut().map(|j| run(p, j, detail, false, force_wide, &keys)).collect());
        }
        let parallel = jobs.len() == 1;
        // Windows can differ greatly in length and reset cost. Keep each
        // trial stealable without changing the ordered collection of results.
        Ok(pool(threads)?.install(|| jobs.par_iter_mut().with_max_len(1)
            .map(|j| run(p, j, detail, parallel, force_wide, &keys)).collect()))
    })?;
    let mut encoded = HashMap::<&Config, Py<PyDict>>::new();
    results.into_iter().zip(&jobs).enumerate().map(|(index, (r, j))| {
        use std::collections::hash_map::Entry;
        let run = match r {
            Ok(run) => run,
            Err(reason) => {
                let error = PyErr::from(reason);
                error.value(py).setattr("trial_index", index)?;
                return Err(error);
            }
        };
        let config = match encoded.entry(&j.cfg) {
            Entry::Occupied(value) => value.get().bind(py).copy()?.unbind(),
            Entry::Vacant(slot) => slot.insert(j.cfg.dict(py)?).clone_ref(py),
        };
        let bounds = (index < bounds_count).then(|| match &run {
            Run::Narrow(o, ..) => summary::nav_bounds(py, &o.nav),
            Run::Wide(o, ..) => summary::nav_bounds(py, &o.nav),
        }).transpose()?;
        let row = encode(py, run, &j.cfg, detail, &j.tier, j.range.start, include_returns, config)?;
        if let Some(bounds) = bounds {
            row.bind(py).set_item("cv_nav_atoms", bounds)?;
        }
        Ok(row)
    }).collect()
}

#[pyfunction(signature=(p, spec, next_date, *, history=false, force_wide=false))]
fn plan_orders(py: Python<'_>, p: &Prepared, spec: Spec, next_date: i64, history: bool, force_wide: bool) -> PyResult<Py<PyDict>> {
    let mut j = job(p, spec, &mut BatchInputs::default())?;
    Arc::make_mut(&mut j.cfg).paper_date = Some(next_date);
    let (mut narrow, mut wide) = (None, None);
    let capture = (ledger::Paper(history.then_some(&mut narrow)), ledger::Paper(history.then_some(&mut wide)));
    let result = py.detach(|| run_plan(p, &[job_targets(p, &j, false)], &j.cfg, false,
        j.range.clone(), j.reset_day, force_wide, || Ok(capture.0), || Ok(capture.1)))?;
    let d = PyDict::new(py);
    d.set_item("config", j.cfg.dict(py)?)?;
    d.set_item("audit_tier", &j.tier)?;
    let overflow = match result {
        Run::Narrow(o, ..) => { order_rows(py, &d, o)?; None }
        Run::Wide(o, _, _, overflow) => {
            order_rows(py, &d, o)?;
            if let Some(v) = overflow { d.set_item("wide_overflow", v)?; }
            overflow
        }
    };
    if history {
        // An overflow only at the projected open must not change the rounding
        // of a completed narrow history during a wide replay.
        let closed = if let Some((o,s)) = narrow {
            Run::Narrow(*o, s, ledger::NoopSink)
        } else {
            let (o,s) = wide.ok_or_else(|| PyValueError::new_err("missing paper history"))?;
            Run::Wide(*o, s, ledger::NoopSink, overflow)
        };
        d.set_item("history", encode(py, closed, &j.cfg, false, &j.tier, j.range.start, true, j.cfg.dict(py)?)?)?;
    }
    Ok(d.unbind())
}

fn order_rows<M: money_ops::MoneyOps>(py: Python<'_>, d: &Bound<'_, PyDict>, o: ledger::Outcome<M>) -> PyResult<()> {
    summary::execution_notes(d, &o)?;
    let plan = o.plan.ok_or_else(|| PyValueError::new_err("missing paper projection"))?;
    let money = |value: &M| summary::money_object(py, value);
    d.set_item("status", plan.status)?;
    d.set_item("unquoted", plan.unquoted)?;
    d.set_item("equity_estimate_atoms", money(&plan.equity)?)?;
    d.set_item("cash_estimate_atoms", money(&plan.cash)?)?;
    let rows = plan.requests.iter().map(|(j, held, desired, limit, volume)| {
        Ok((*j, money(held)?, money(desired)?, limit.as_ref().map(money).transpose()?, *volume))
    }).collect::<PyResult<Vec<_>>>()?;
    if let Some(j) = o.options {
        d.set_item("option_open_risk", j.open_risk)?;
        d.set_item("option_estimates",j.events)?;
        d.set_item("option_blocked",j.blocked)?;
    }
    d.set_item("requests", rows)?;
    d.set_item("estimates", summary::trade_list(py, &o.trades)?)
}

#[pyfunction(signature=(p, segments, detail, tier, *, force_wide=false))]
fn evaluate_schedule(py: Python<'_>, p: &Prepared, segments: Vec<Spec>, detail: bool,
                     tier: &str, force_wide: bool) -> PyResult<Py<PyDict>> {
    let mut shared = BatchInputs::default();
    let jobs: Vec<_> = segments.into_iter().map(|s| job(p, s, &mut shared)).collect::<Result<_, _>>()?;
    drop(shared);
    let first = jobs.first().ok_or_else(|| PyValueError::new_err("empty schedule"))?;
    let cfg = &first.cfg;
    let start = first.range.start;
    let last = jobs.last().unwrap().range.end;
    if jobs.iter().any(|j| j.reset_day != 0) || last >= p.m.t || jobs.windows(2).any(|pair| pair[0].range.end > pair[1].range.start) {
        return Err(PyValueError::new_err("overlapping or invalid schedule"));
    }
    if jobs.iter().any(|j| j.options.as_ref().is_some_and(|s| s.rule.hedge_band.is_some()))
        && jobs.iter().any(|j| j.options.as_ref().is_none_or(|s| s.rule.hedge_band.is_none())) {
        return Err(PyValueError::new_err("continuous delta hedge requires hedge rules in all folds"));
    }
    let mut risk = jobs.iter().filter_map(|j| j.options.as_ref().map(|s| (s.rule.allow_naked,s.rule.naked_margin_bps)));
    if let Some(first) = risk.next() {
        if risk.any(|value| value!=first) {
            return Err(PyValueError::new_err("continuous schedule requires one option margin rule"));
        }
    }
    let account = cfg.account_rules();
    if jobs[1..].iter().any(|j| j.cfg.account_rules() != account) {
        return Err(PyValueError::new_err("continuous schedule requires one set of account rules"));
    }
    let run = py.detach(|| {
        let plan: Vec<_> = jobs.iter().map(|j| job_targets(p, j, false)).collect();
        run_plan(p, &plan, cfg, detail, start..last + 1, 0, force_wide,
                 || Ok(ledger::NoopSink), || Ok(ledger::NoopSink))
    })?;
    encode(py, run, cfg, detail, tier, start, true, cfg.dict(py)?)
}

#[pyfunction(signature=(p, spec, group_ids, n_groups, *, breakdown=false, zero_cost=false, force_wide=false))]
fn attribute(py: Python<'_>, p: &Prepared, spec: Spec, group_ids: Vec<u8>, n_groups: usize,
             breakdown: bool, zero_cost: bool, force_wide: bool) -> PyResult<Py<PyDict>> {
    use attribution::AttributionSink;
    let j = job(p, spec, &mut BatchInputs::default())?;
    let group_ids: Arc<[u8]> = group_ids.into();
    let (run, mut targets) = py.detach(|| -> Result<_, EngineError> {
        // A single attribution has no outer strategy parallelism. Use the
        // same large-factor pool as evaluate, then replay the ledger in order.
        let targets = [if !j.target && j.range.len() * p.m.n >= 500_000 && thread_limit() > 1 {
            pool(0)?.install(|| job_targets(p, &j, true))
        } else {
            job_targets(p, &j, false)
        }];
        let base = run_plan(p, &targets, &j.cfg, true, j.range.clone(), j.reset_day, force_wide,
                 || AttributionSink::<i128>::new(&p.m, group_ids.clone(), n_groups, j.range.len()),
                 || AttributionSink::<WideInt>::new(&p.m, group_ids.clone(), n_groups, j.range.len()))?;
        Ok((base, targets))
    })?;
    let result = match run {
        Run::Narrow(o, s, sink) => report_audit(py, &j, o, s, sink, None, breakdown),
        Run::Wide(o, s, sink, overflow) => report_audit(py, &j, o, s, sink, overflow, breakdown),
    }?;
    if !breakdown && !zero_cost { return Ok(result); }

    // Reuse the immutable signals. Rebuild holdings, funding and all fills for each scenario.
    let scenarios = PyDict::new(py);
    let max_spread = if breakdown && j.range.len() > 1 {
        j.spread.as_ref().map_or(0, |s| {
            let signal = if s.len() == p.m.n { &s[..] }
                else { &s[j.range.start*p.m.n..(j.range.end-1)*p.m.n] };
            py.detach(|| signal.iter().copied().max().unwrap_or(0))
        })
    } else { 0 };
    for multiple in [0, 2, 3] {
        if (multiple == 0 && !zero_cost) || (multiple != 0 && !breakdown) { continue; }
        let cfg = match j.cfg.reprice(multiple) {
            Ok(c) if i64::from(max_spread) * multiple <= 19_998 => c,
            Ok(_) => { scenarios.set_item(multiple, "spread exceeds 19998 bps")?; continue; }
            Err(EngineError::InvalidInput(msg)) => { scenarios.set_item(multiple, msg)?; continue; }
            Err(err) => return Err(err.into()),
        };
        targets[0].impact_bps = cfg.impact_bps;
        let run = py.detach(|| run_plan(p, &targets, &cfg, false, j.range.clone(), j.reset_day,
            force_wide, || Ok(ledger::NoopSink), || Ok(ledger::NoopSink)))?;
        let final_nav = match &run {
            Run::Narrow(o, ..) => summary::money_object(py, o.nav.last().unwrap())?,
            Run::Wide(o, ..) => summary::money_object(py, o.nav.last().unwrap())?,
        };
        if multiple == 0 {
            scenarios.set_item(multiple, final_nav)?;
        } else {
            let row = encode(py, run, &cfg, false, &j.tier, j.range.start, false, cfg.dict(py)?)?;
            row.bind(py).set_item("final_nav_atoms", final_nav)?;
            scenarios.set_item(multiple, row)?;
        }
    }
    result.bind(py).set_item("audit_scenarios", scenarios)?;
    Ok(result)
}

fn report_audit<M: money_ops::MoneyOps>(
    py: Python<'_>, job: &Job, mut o: ledger::Outcome<M>, s: summary::Statistics,
    sink: attribution::AttributionSink<M>, overflow: Option<Overflow>, breakdown: bool,
) -> PyResult<Py<PyDict>> {
    let trades = std::mem::take(&mut o.trades);
    let result = summary::report(py, o, &job.cfg, s, true, &job.tier, job.range.start, true, job.cfg.dict(py)?)?;
    result.bind(py).del_item("trades")?;
    if breakdown {
        let mut daily = vec![M::default(); job.range.len()-1];
        for (day, _, qty, price, _) in &trades {
            let v = &mut daily[*day - job.range.start - 1];
            let q = qty.checked_abs().ok_or(EngineError::WideOverflow { day: *day, context: "quantity" })?;
            *v = ledger::add(v, &ledger::mul(&q, price)?)?;
        }
        result.bind(py).set_item("audit_traded", summary::money_list(py, daily)?)?;
    }
    sink.write(py, result.bind(py), trades)?;
    mark_overflow(py, &result, overflow)?;
    Ok(result)
}

#[pyfunction(signature=(p, code, reset_day=0))]
fn scores<'py>(
    py: Python<'py>,
    p: &Prepared,
    code: Vec<(String, String)>,
    reset_day: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    let node = p.compile(&code, reset_day)?;
    let pool = pool(0)?;
    if let Some(export) = factor::rolling_export(&p.m, &node, &p.cache, p.limit) {
        return PyBytes::new_with(py, p.m.t * p.m.n * 8, |buf| {
            py.detach(|| pool.install(|| export(buf)));
            Ok(())
        });
    }
    let values = py.detach(|| pool.install(|| factor::scores(&p.m, &node, &p.cache, p.limit, true)));
    bytes_f64(py, values.iter().copied())
}

fn bytes_f64(py: Python<'_>, values: impl ExactSizeIterator<Item = f64>) -> PyResult<Bound<'_, PyBytes>> {
    PyBytes::new_with(py, values.len() * std::mem::size_of::<f64>(), |buf| {
        for (b, x) in buf.chunks_exact_mut(8).zip(values) {
            b.copy_from_slice(&x.to_le_bytes())
        }
        Ok(())
    })
}

#[pymodule]
fn _engine(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("__version__", env!("CARGO_PKG_VERSION"))?;
    module.add_class::<Prepared>()?;
    module.add_class::<PreparedMatrix>()?;
    module.add_function(wrap_pyfunction!(prepare_matrix, module)?)?;
    module.add_function(wrap_pyfunction!(effective_rules, module)?)?;
    module.add_function(wrap_pyfunction!(wide_int::sharpe::pbo_blocks, module)?)?;
    module.add_function(wrap_pyfunction!(analysis::benchmark_inputs, module)?)?;
    module.add_function(wrap_pyfunction!(analysis::factor_analysis, module)?)?;
    module.add_function(wrap_pyfunction!(analysis::factor_batch, module)?)?;
    module.add_function(wrap_pyfunction!(market::demo_alpha, module)?)?;
    module.add_function(wrap_pyfunction!(prepare_market, module)?)?;
    module.add_function(wrap_pyfunction!(evaluate_batch, module)?)?;
    module.add_function(wrap_pyfunction!(evaluate_schedule, module)?)?;
    module.add_function(wrap_pyfunction!(attribute, module)?)?;
    module.add_function(wrap_pyfunction!(plan_orders, module)?)?;
    module.add_function(wrap_pyfunction!(options::screen::option_chain, module)?)?;
    module.add_function(wrap_pyfunction!(options::validate_option_quotes, module)?)?;
    module.add_function(wrap_pyfunction!(options::screen::option_features, module)?)?;
    module.add_function(wrap_pyfunction!(options::study::option_study, module)?)?;
    module.add_function(wrap_pyfunction!(risk::option_risk, module)?)?;
    module.add_function(wrap_pyfunction!(risk::option_grid, module)?)?;
    module.add_function(wrap_pyfunction!(scores, module)?)?;
    module.add_function(wrap_pyfunction!(parallelism, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn custom_pool_cache_evicts_oldest() {
        let first = limited_pool(1).unwrap();
        let second = limited_pool(2).unwrap();
        assert!(Arc::ptr_eq(&first, &limited_pool(1).unwrap()));
        let _third = limited_pool(3).unwrap();
        assert!(Arc::ptr_eq(&second, &limited_pool(2).unwrap()));
        assert!(!Arc::ptr_eq(&first, &limited_pool(1).unwrap()));
    }
}

