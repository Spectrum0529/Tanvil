use super::*;
use options::*;

const USD: i128 = 10_000;

fn tape(rows: impl IntoIterator<Item = [i64; 8]>) -> pyo3::pybacked::PyBackedBytes {
    let bytes: Vec<_> = rows.into_iter().flatten().flat_map(i64::to_le_bytes).collect();
    pyo3::Python::initialize();
    pyo3::Python::attach(|py| pyo3::types::PyBytes::new(py, &bytes).into())
}

fn market(prices: &[i64]) -> MarketBuffer {
    let t = prices.len();
    let px: Vec<_> = prices.iter().map(|p| p * 10_000).collect();
    MarketBuffer {
        days: (0..t as i64).collect(), symbols: vec!["ABC".into()], t, n: 1, action_days: vec![false; t],
        vwap_atoms: vec![], delist_price_atoms: vec![], delist_events: vec![],
        open_atoms: px.clone(), close_atoms: px.clone(), high_atoms: px.clone(), low_atoms: px,
        volume: vec![500; t], split_num: vec![1; t], split_den: vec![1; t],
        dividend_atoms: vec![0; t], pay_days: vec![-1; t], in_universe: vec![1; t],
        raw_f64: Arc::default(), hfq_f64: Arc::default(), features: Default::default(),
    }
}

fn covered() -> Strategy {
    let contract = Contract {
        id: String::from("C"), underlying: 0, put: false, european: false, cash_settled: false,
        expiry: 2, expiry_at: 57600, last_trade: 2 * 86400 + 57600, lag: 1, broad_index: false, events: vec![], observations: vec![],
        terms: vec![Terms { effective: 0, known: 0, multiplier: 100, shares: 100, contract_ratio: 1, cash: 0, strike: 1_000_000 }],
    };
    let rows = [[0_i64, 57000, 57000, 20_000, 20_000, 10, 10, 1_000_000]; 2];
    let chain = Chain::new(vec![contract], vec![0, 1, 2, 2, 2], tape(rows), &market(&[100; 4])).unwrap();
    Strategy { chain: Arc::new(chain), rule: Rule { underlying: Some(0), stock: true, units: 1, tranches: 1, size_by: "fixed".into(),
        legs: vec![Leg { id: Some(0), quantity: -1, ..Leg::default() }], ..Rule::default() } }
}

fn segment(strategy: &Strategy) -> TargetSegment<'_> {
    TargetSegment { range: 0..3, rows: Targets::Equal { offsets: vec![0,1,2,3], ids: vec![0;3] }, top_k: 1, bottom_k: 0,
        short_buffer_k: None, long_weight_bps: 10000, short_weight_bps: 0, options: Some(strategy),
        buffer_k: None, rebalance_every: 30, sizing: None, top_pct: 0, bottom_pct: 0, max_participation_bps: None,
        portfolio: None, max_turnover_bps: None, borrow: None,
        pricing: Pricing::default(), impact_bps: 0, limit_offset_bps: None, carry_unfilled_days: 0 }
}

fn run(m: &MarketBuffer, s: &[TargetSegment<'_>], dollars: Money) -> Result<Outcome> {
    let c = Config { initial_cash_atoms: dollars * USD, ..Config::default() };
    run_range(m, s, &c, true, 0..m.t, 0, &mut NoopSink)
}

#[test]
fn covered_call_marks_premium_once_and_settles_after_expiry() {
    let strategy = covered();
    for (end, expected, obligation) in [(80, 8200, 0), (105, 10200, 10_000)] {
        let result = run(&market(&[100, 100, end, end]), &[segment(&strategy)], 10_000).unwrap();
        assert_eq!(result.nav, [10_000, 10_000, expected, expected].map(|n| n * USD));
        assert_eq!(result.cash, [10_000, 0, 200, 200+obligation].map(|n| n * USD));
        assert_eq!(result.unsettled, [0, 200, obligation, 0].map(|n| n * USD));
        assert_eq!(result.trades.len(), 1);
        let journal = result.options.unwrap();
        assert_eq!(journal.fills, 1);
        assert_eq!(journal.events.len(), 2);
        assert_eq!(journal.marks, [0, -200 * USD, 0, 0]);
    }
}

#[test]
fn insufficient_or_already_pledged_shares_cannot_back_another_call() {
    let mut s = covered();
    s.rule.units = 2;
    for (dollars, contracts) in [(9900, 0), (10_000, 1)] {
        let result = run(&market(&[100, 100, 105, 105]), &[segment(&s)], dollars).unwrap();
        let journal = result.options.unwrap();
        assert_eq!(journal.marks[1], -200 * USD * contracts);
        assert_eq!(journal.fills, contracts as usize);
    }
}

#[test]
fn option_only_long_call_closes_worthless_without_buying_shares() {
    let mut s = covered();
    s.rule.stock = false;
    s.rule.legs[0].quantity = 1;
    let result = run(&market(&[100,100,80,80]), &[segment(&s)], 1000).unwrap();
    assert_eq!(result.nav, [1000,1000,800,800].map(|n| n*USD));
    assert!(result.trades.is_empty());
    assert_eq!(result.first_trade_day, Some(1));
    assert_eq!(result.options.unwrap().fills, 1);
}

#[test]
fn a_gap_carries_the_contract_and_missing_marks_are_never_zero() {
    let mut s = covered();
    let mut seg = segment(&s);
    seg.range = 0..1;
    let m = market(&[100,100,105,105]);
    let result = run(&m, &[seg], 10_000).unwrap();
    assert_eq!(result.nav[3], 10200*USD);
    Arc::get_mut(&mut s.chain).unwrap().contracts[0].expiry = 3;
    assert!(matches!(run(&m, &[segment(&s)], 10_000), Err(EngineError::InvalidInput(reason))
        if reason.contains("mark")));
}

#[test]
fn opposite_intraday_paths_cannot_use_the_trigger_as_a_fill() {
    let m = market(&[100,100,100]);
    for (first, next, reason) in [(11, 9, "take_profit"),(9, 11, "stop_loss")] {
        let mut s = covered();
        let mut c = s.chain.contracts[0].clone();
        c.expiry = 1;
        c.last_trade = 86400 + 57600;
        let rows = [10,10,first,next,10].into_iter().enumerate().map(|(i,p)| {
            let t = 36000 + 60*i as i64;
            [0,t,t,p*10000,p*10000,5,5,p*100000]
        });
        s.chain = Arc::new(Chain::new(vec![c],vec![0,0,5,5],tape(rows),&m).unwrap());
        s.rule.entry_at = Some(36000);
        s.rule.stock = false;
        s.rule.legs[0].quantity = 1;
        s.rule.take_profit_bps = Some(500);
        s.rule.stop_loss_bps = Some(500);
        let o = run(&m,&[segment(&s)],10_000).unwrap();
        let journal = o.options.unwrap();
        assert_eq!(journal.fills,2);
        assert_eq!((journal.events[0].9,journal.events[1].9,journal.events[1].11),(36060,36180,reason));
        assert_eq!(o.nav[2],(10000+(next as Money-10)*100)*USD);
    }
}
