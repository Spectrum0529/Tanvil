use crate::ledger::{Money, Result};
use pyo3::{prelude::*, types::PyDict};
use std::collections::BTreeMap;

pub(crate) type Rules<T> = BTreeMap<String, T>;

#[derive(Clone, Copy, Eq, Hash, PartialEq)]
pub enum ExecutionPrice { Open, Close, Vwap }

#[derive(Clone, Copy, Eq, Hash, PartialEq)]
pub enum DelistMode { Explicit, Haircut, Off }

#[derive(Clone, Copy, Eq, Hash, PartialEq)]
pub enum Weighting { Equal, InvVol, Rank, Zscore }

impl Weighting {
    fn label(self) -> &'static str {
        match self { Self::Equal => "equal", Self::InvVol => "inv_vol", Self::Rank => "rank", Self::Zscore => "zscore" }
    }

    pub fn by_score(self) -> bool { matches!(self, Self::Rank | Self::Zscore) }
}

// The panel limit bounds n. Round a nonempty fractional seat up, then resolve leg overlap.
pub fn seats(n: usize, fixed: usize, pct_bps: usize) -> usize {
    if pct_bps == 0 { fixed.min(n) } else { (n * pct_bps).div_ceil(10_000) }
}

impl DelistMode {
    fn label(self) -> &'static str {
        match self { Self::Explicit => "explicit", Self::Haircut => "haircut", Self::Off => "off" }
    }
}

impl ExecutionPrice {
    pub fn label(self) -> &'static str {
        match self { Self::Open => "open", Self::Close => "close", Self::Vwap => "vwap" }
    }
}

macro_rules! emit {
    ($py:ident, $dict:ident, $cfg:ident, $($field:ident),+) => {
        $($dict.set_item(pyo3::intern!($py, stringify!($field)), &$cfg.$field)?;)+
    }
}

// One schema defines the defaults, validated integer conversion and the public
// config returned with every backtest. Flags and optional limits retain
// their distinct Python types.
macro_rules! account_rules {
    (
        $($name:ident: $ty:ty = $default:expr),+;
        flags: $($flag:ident),+;
        columns: $($column:ident),+;
        optional: $($key:ident: $value:ty),+
    ) => {
        #[derive(Clone, Eq, Hash, PartialEq)]
        pub struct Config {
            $(pub $name: $ty,)+
            $(pub $flag: bool,)+
            $(pub $column: Option<String>,)+
            $(pub $key: Option<$value>,)+
            pub execution_price: ExecutionPrice,
            pub delist_mode: DelistMode,
            pub weighting: Weighting,
            pub vol_window: Option<usize>,
            pub top_pct: usize,
            pub bottom_pct: usize,
            // Internal attribution scenarios only. Never accepted as a rule.
            pub spread_scale: i64,
            pub paper_date: Option<i64>,
        }

        impl Default for Config {
            fn default() -> Self {
                Self {
                    $($name: $default,)+ $($flag: false,)+
                    $($column: None,)+ $($key: None,)+
                    execution_price: ExecutionPrice::Open, delist_mode: DelistMode::Explicit,
                    weighting: Weighting::Equal, vol_window: None, top_pct: 0, bottom_pct: 0,
                    spread_scale: 1, paper_date: None,
                }
            }
        }

        impl Config {
            pub fn parse(rules: Rules<i128>, mut text: Rules<String>) -> Result<Self> {
                let mut cfg = Self::default();
                let mut window = None;
                let mut unknown = Vec::new();
                // Only visit supplied overrides. Cross-field checks run after the complete account is known.
                for (name, v) in rules {
                    match name.as_str() {
                        $(stringify!($name) => cfg.$name = v.try_into().map_err(|_| concat!("invalid ", stringify!($name)))?,)+
                        $(stringify!($key) => cfg.$key = Some(v.try_into().map_err(|_| concat!("invalid ", stringify!($key)))?),)+
                        $(stringify!($flag) => cfg.$flag = match v {
                            0 => false, 1 => true, _ => return Err(concat!("invalid ", stringify!($flag)).into()),
                        },)+
                        "execution_price" => cfg.execution_price = match v {
                            0 => ExecutionPrice::Open, 1 => ExecutionPrice::Close, 2 => ExecutionPrice::Vwap,
                            _ => return Err("invalid execution_price".into()),
                        },
                        "delist_mode" => cfg.delist_mode = match v {
                            0 => DelistMode::Explicit, 1 => DelistMode::Haircut, 2 => DelistMode::Off,
                            _ => return Err("invalid delist_mode".into()),
                        },
                        "weighting" => cfg.weighting = match v {
                            0 => Weighting::Equal, 1 => Weighting::InvVol, 2 => Weighting::Rank, 3 => Weighting::Zscore,
                            _ => return Err("invalid weighting".into()),
                        },
                        "vol_window" => window = Some(v),
                        "top_pct" => cfg.top_pct = percent(v, "top_pct")?,
                        "bottom_pct" => cfg.bottom_pct = percent(v, "bottom_pct")?,
                        _ => unknown.push(name),
                    }
                }
                $(cfg.$column = text.remove(stringify!($column));)+
                if cfg.spread_feature.as_ref().is_some_and(String::is_empty)
                    || cfg.volume_feature.as_ref().is_some_and(String::is_empty) {
                    return Err("execution features require nonempty names".into());
                }
                if !text.is_empty() { return Err("unknown text rule".into()); }
                if cfg.delist_mode == DelistMode::Haircut {
                    cfg.delist_stale_days.get_or_insert(20);
                    if !matches!(cfg.delist_haircut_bps, Some(0..=10_000))
                        || !matches!(cfg.delist_stale_days, Some(1..=1000)) {
                        return Err("invalid or missing haircut or stale days".into());
                    }
                } else if cfg.delist_haircut_bps.is_some() || cfg.delist_stale_days.is_some() {
                    return Err("haircut controls require delist_mode=haircut".into());
                }
                if cfg.top_pct + cfg.bottom_pct > 10_000 || cfg.bottom_k != 0 && cfg.bottom_pct != 0 {
                    return Err("overlapping percentages or conflicting bottom_k and bottom_pct".into());
                }
                cfg.vol_window = match (cfg.weighting == Weighting::InvVol, window) {
                    (false, None) => None,
                    (false, Some(_)) => return Err("vol_window requires weighting='inv_vol'".into()),
                    (true, None) => Some(20),
                    (true, Some(v @ 2..=10_000)) => Some(v as usize),
                    _ => return Err("invalid vol_window".into()),
                };
                if cfg.max_participation_bps.is_some_and(|v| !(1..=10_000).contains(&v)) {
                    return Err("invalid max_participation_bps".into());
                }
                if !(0..=10_000).contains(&cfg.impact_bps) { return Err("invalid impact_bps".into()); }
                if let Some(window) = cfg.impact_vol_window {
                    if !(2..=10_000).contains(&window) || cfg.impact_bps <= 0 {
                        return Err("impact_vol_window requires 2..10000 and positive impact_bps".into());
                    }
                    let fallback = *cfg.impact_vol_fallback_bps.get_or_insert(200);
                    if !(0..=100_000).contains(&fallback) {
                        return Err("invalid impact_vol_fallback_bps".into());
                    }
                } else if cfg.impact_vol_fallback_bps.is_some() {
                    return Err("impact_vol_fallback_bps requires impact_vol_window".into());
                }
                if cfg.short_buffer_k == Some(cfg.bottom_k) && cfg.bottom_k > 0 { cfg.short_buffer_k = None; }
                if !unknown.is_empty() { return Err(format!("unknown market rules {unknown:?}").into()); }
                cfg.configure_portfolio()?;
                cfg.validate()?;
                Ok(cfg)
            }

            pub fn dict(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
                let d = PyDict::new(py);
                emit!(py, d, self, $($name,)+ $($flag,)+
                    max_group_weight_bps, max_group_net_weight_bps, target_vol_bps,
                    target_vol_window, target_vol_max_scale_bps, max_turnover_bps,
                    $($column,)+ impact_vol_window, impact_vol_fallback_bps);
                d.set_item(pyo3::intern!(py, "execution_price"), self.execution_price.label())?;
                d.set_item(pyo3::intern!(py, "delist_mode"), self.delist_mode.label())?;
                emit!(py, d, self, delist_haircut_bps, delist_stale_days, limit_offset_bps, price_limit_bps, buffer_k);
                d.set_item(pyo3::intern!(py, "weighting"), self.weighting.label())?;
                emit!(py, d, self, vol_window, max_participation_bps, initial_margin_bps,
                    long_maintenance_margin_bps, short_maintenance_margin_bps, short_buffer_k);
                // Sparse extensions keep fixed-count trial identities byte-for-byte stable.
                if self.top_pct != 0 { d.set_item("top_pct", self.top_pct as f64 / 100.)?; }
                if self.bottom_pct != 0 { d.set_item("bottom_pct", self.bottom_pct as f64 / 100.)?; }
                Ok(d.unbind())
            }
        }
    }
}

fn percent(value: i128, key: &str) -> Result<usize> {
    if !(1..=10_000).contains(&value) { return Err(format!("invalid {key}").into()); }
    Ok(value as usize)
}

account_rules! {
    initial_cash_atoms: Money = 1_000_000_000, slippage_bps: i64 = 0, both_side_fee_bps: i64 = 0,
    min_commission_atoms: i64 = 0, commission_per_share_atoms: i64 = 0, min_price_atoms: i64 = 0,
    min_dollar_volume_usd: i64 = 0, sell_tax_bps: i64 = 0, dividend_tax_bps: i64 = 0,
    settlement_days: usize = 1, dividend_delay_days: i64 = 14, buy_lot_size: i64 = 1,
    rebalance_every: usize = 1, max_weight_bps: i64 = 10_000, cash_rate_bps: i64 = 0,
    carry_unfilled_days: u8 = 0, impact_bps: i64 = 0, margin_rate_bps: i64 = 0, short_rebate_bps: i64 = 0,
    borrow_rate_bps: i64 = 0, bottom_k: usize = 0, long_weight_bps: i64 = 10_000, short_weight_bps: i64 = 0;
    flags: odd_lot_exit_only, t_plus_one_sell_lock;
    columns: group_feature, borrow_rate_feature, spread_feature, volume_feature;
    optional: max_group_weight_bps: i64, max_group_net_weight_bps: i64, target_vol_bps: i64,
    target_vol_window: usize, target_vol_max_scale_bps: i64, max_turnover_bps: i64,
    impact_vol_window: usize, impact_vol_fallback_bps: i64, delist_haircut_bps: i64,
    delist_stale_days: u32, limit_offset_bps: i64, price_limit_bps: i64, buffer_k: usize,
    max_participation_bps: i64, initial_margin_bps: i64, long_maintenance_margin_bps: i64,
    short_maintenance_margin_bps: i64, short_buffer_k: usize
}

impl Config {
    fn configure_portfolio(&mut self) -> Result<()> {
        let margin = self.initial_margin_bps.is_some();
        let ceiling = if margin { 100_000 } else { 10_000 };
        let grouped = self.max_group_weight_bps.is_some() || self.max_group_net_weight_bps.is_some();
        if grouped != self.group_feature.is_some() || self.group_feature.as_ref().is_some_and(String::is_empty) {
            return Err("group_feature and at least one group constraint must be set together".into());
        }
        if self.borrow_rate_feature.as_ref().is_some_and(|s| s.is_empty() || !margin) {
            return Err("borrow_rate_feature requires a margin account and a feature name".into());
        }
        if self.max_group_weight_bps.is_some_and(|x| !(1..=ceiling).contains(&x))
            || self.max_group_net_weight_bps.is_some_and(|x| !(0..=ceiling).contains(&x)) {
            return Err("invalid group weight limit".into());
        }
        if self.max_turnover_bps.is_some_and(|x| !(1..=100_000).contains(&x)) {
            return Err("invalid max_turnover_bps".into());
        }
        if let Some(target) = self.target_vol_bps {
            let window = *self.target_vol_window.get_or_insert(20);
            let scale = *self.target_vol_max_scale_bps.get_or_insert(10_000);
            let max = if margin { 50_000 } else { 10_000 };
            if !(100..=50_000).contains(&target) || !(5..=1000).contains(&window)
                || !(1000..=max).contains(&scale) { return Err("invalid target volatility setting".into()); }
        } else if self.target_vol_window.is_some() || self.target_vol_max_scale_bps.is_some() {
            return Err("target_vol_window and target_vol_max_scale_bps require target_vol_bps".into());
        }
        Ok(())
    }

    pub fn reprice(&self, multiple: i64) -> Result<Self> {
        let mut c = self.clone();
        for rate in [&mut c.slippage_bps, &mut c.impact_bps, &mut c.both_side_fee_bps,
                     &mut c.sell_tax_bps, &mut c.dividend_tax_bps, &mut c.min_commission_atoms,
                     &mut c.commission_per_share_atoms] {
            *rate = rate.checked_mul(multiple).ok_or("commission exceeds i64")?;
        }
        if c.impact_bps > 10_000 { return Err("impact exceeds 10000 bps".into()); }
        c.spread_scale = multiple;
        c.validate()?;
        Ok(c)
    }

    pub fn validate_margin(&self) -> Result<()> {
        let limit = if self.initial_margin_bps.is_some() { 100_000 } else { 10_000 };
        if !(1..=limit).contains(&self.max_weight_bps) { return Err("invalid max_weight_bps".into()); }
        match (self.initial_margin_bps, self.long_maintenance_margin_bps, self.short_maintenance_margin_bps) {
            (None, None, None) => {
                if self.margin_rate_bps != 0 || self.short_rebate_bps != 0 || self.borrow_rate_bps != 0
                    || !self.default_legs() {
                    return Err("non-default financing or long/short rules require initial_margin_bps".into());
                }
            }
            (Some(initial @ 1000..=10_000), Some(long), Some(short))
                if (1..=initial).contains(&long) && (1..=initial).contains(&short) => {
                if self.both_side_fee_bps + self.sell_tax_bps > 10_000 {
                    return Err("both_side_fee_bps + sell_tax_bps exceeds 10000".into());
                }
                if [self.margin_rate_bps, self.short_rebate_bps, self.borrow_rate_bps]
                    .iter().any(|r| !(0..=50_000).contains(r)) {
                    return Err("invalid margin_rate_bps, short_rebate_bps or borrow_rate_bps".into());
                }
                if self.short_buffer_k.is_some_and(|w| w == 0 || self.bottom_pct == 0 && (self.bottom_k == 0 || w < self.bottom_k))
                    || !(0..=100_000).contains(&self.long_weight_bps)
                    || !(0..=100_000).contains(&self.short_weight_bps)
                    || (self.bottom_k == 0 && self.bottom_pct == 0) != (self.short_weight_bps == 0) {
                    return Err("invalid bottom_k, short_buffer_k or leg weight".into());
                }
            }
            _ => return Err("set initial_margin_bps and both maintenance margins together within bounds".into()),
        }
        Ok(())
    }

    fn default_legs(&self) -> bool {
        self.bottom_k == 0 && self.bottom_pct == 0 && self.short_buffer_k.is_none()
            && self.long_weight_bps == 10_000 && self.short_weight_bps == 0
    }

    pub fn validate_legs(&self, k: usize, target: bool) -> Result<()> {
        let no_long = k == 0 && self.top_pct == 0;
        if target {
            if !self.default_legs() || self.top_pct != 0 || self.weighting.by_score() {
                return Err("target_weights cannot set long/short rules or signal weighting".into());
            }
        } else if k != 0 && self.top_pct != 0 || no_long != (self.long_weight_bps == 0)
            || no_long && (self.bottom_k == 0 && self.bottom_pct == 0 || self.buffer_k.is_some()) {
            return Err("invalid top_k, bottom_k, buffer_k or long_weight_bps".into());
        }
        Ok(())
    }

    pub fn account_rules(&self) -> Self {
        Self { rebalance_every: 1, buffer_k: None, weighting: Weighting::Equal, top_pct: 0, bottom_pct: 0, vol_window: None,
               limit_offset_bps: None, carry_unfilled_days: 0, max_turnover_bps: None,
               group_feature: None, max_group_weight_bps: None, max_group_net_weight_bps: None,
               target_vol_bps: None, target_vol_window: None, target_vol_max_scale_bps: None,
               impact_vol_window: None, impact_vol_fallback_bps: None,
               max_participation_bps: None, impact_bps: 0, bottom_k: 0, short_buffer_k: None,
               long_weight_bps: 10_000, short_weight_bps: 0, ..self.clone() }
    }
}
