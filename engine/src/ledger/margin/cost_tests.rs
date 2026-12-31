use super::*;
use crate::{Prepared, Run};

#[test]
fn upper_relief_bounds_every_integer_quantity_with_odd_spreads_and_volatility() {
    for (sell, slip_half_bps, sigma_ppm, impact) in [
        (true, 3, Some(20_000), 5500),
        (false, 7, Some(10_000_000), 450),
        (true, 17, Some(100_000_000), 400),
        (false, 9, Some(0), 1000),
        (true, 999, None, 0),
    ] {
        let cfg = Config { initial_margin_bps: Some(5000), long_maintenance_margin_bps: Some(2500),
            short_maintenance_margin_bps: Some(3000), both_side_fee_bps: 410, sell_tax_bps: 101,
            commission_per_share_atoms: 1, min_commission_atoms: 131,
            impact_bps: impact, ..Config::default() };
        cfg.validate().unwrap();
        let order = Order::<Money> { sell, opening: 10_000, volume: 40, impact, slip_half_bps,
            sigma_ppm, ..Order::default() };
        let exact: Vec<_> = (0..=40).map(|q| order.relief(&cfg, &q).unwrap()).collect();
        for a in 0..=40 {
            for b in a..=40 {
                let high = order.upper_relief(&cfg, &a, &b).unwrap();
                let best = *exact[a as usize..=b as usize].iter().max().unwrap();
                assert!(high >= best, "{sell} {slip_half_bps} {sigma_ppm:?} [{a}, {b}]");
                if a == b { assert_eq!(high, best); }
            }
        }
    }
}

#[test]
fn scaled_impact_overflow_replays_the_plan_in_wide_integers() {
    let cfg = Config { initial_cash_atoms: 10_i128.pow(30), impact_bps: 500, impact_vol_window: Some(2),
        impact_vol_fallback_bps: Some(200), ..Config::default() };
    let raw = MarketBuffer {
        days: vec![0, 1], symbols: vec!["A".into()], t: 2, n: 1, action_days: vec![false; 2],
        vwap_atoms: vec![], delist_price_atoms: vec![], delist_events: vec![],
        open_atoms: vec![100;2], close_atoms: vec![100;2], high_atoms: vec![100;2], low_atoms: vec![100;2],
        volume: vec![i64::MAX;2], split_num: vec![1;2], split_den: vec![1;2],
        dividend_atoms: vec![0;2], pay_days: vec![-1;2], in_universe: vec![1;2],
        raw_f64: Arc::default(), hfq_f64: Arc::default(), features: Default::default(),
    };
    let p = Prepared { options: None, m: Arc::new(raw), borrow: Default::default(), groups: Default::default(),
        cache: Default::default(), features: Default::default(), spreads: Default::default(),
        volumes: Default::default(), limit: 0, prefix: String::new() };
    let segment = TargetSegment { options: None, range: 0..1, rows: Targets::Equal { offsets: vec![0,1], ids: vec![0] },
        top_k: 1, bottom_k: 0, short_buffer_k: None, long_weight_bps: 10000, short_weight_bps: 0,
        buffer_k: None, rebalance_every: 1, sizing: None, top_pct: 0, bottom_pct: 0, max_participation_bps: None,
        portfolio: None, max_turnover_bps: None, borrow: None, impact_bps: cfg.impact_bps,
        limit_offset_bps: None, carry_unfilled_days: 0,
        pricing: Pricing { spread: Some(Arc::from([3])), impact_vol: Some(Arc::new(vec![f64::NAN;2])),
            fallback_bps: cfg.impact_vol_fallback_bps, volume: Volume::Previous, order_keys: None } };
    let plan = |wide| crate::run_plan(&p, std::slice::from_ref(&segment), &cfg, true, 0..2, 0, wide,
        || Ok(NoopSink), || Ok(NoopSink)).unwrap();
    let Run::Wide(retry, _, _, Some((1, "mul"))) = plan(false) else { panic!("no impact overflow") };
    let Run::Wide(reference, _, _, None) = plan(true) else { unreachable!() };
    assert_eq!(retry.trades.len(), 1);
    assert_eq!(retry.trades, reference.trades);
    assert_eq!(retry.nav, reference.nav);
}
