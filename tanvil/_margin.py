"""Shared bounds and public field names for SDK, MCP and report projections."""
from sys import maxsize

USIZE_MAX = 2 * maxsize + 1
ACCOUNT = {
    "initial_margin_bps": (1000, 10_000),
    "long_maintenance_margin_bps": (1, 10_000),
    "short_maintenance_margin_bps": (1, 10_000),
    "margin_rate_bps": (0, 50_000),
    "short_rebate_bps": (0, 50_000),
    "borrow_rate_bps": (0, 50_000),
}
LEGS = {
    "bottom_k": (0, USIZE_MAX),
    "short_buffer_k": (1, USIZE_MAX),
    "long_weight_bps": (0, 100_000),
    "short_weight_bps": (0, 100_000),
}
PORTFOLIO = {"max_group_weight_bps": (1, 100_000), "max_group_net_weight_bps": (0, 100_000),
             "target_vol_bps": (100, 50_000), "target_vol_window": (5, 1000),
             "target_vol_max_scale_bps": (1000, 50_000), "max_turnover_bps": (1, 100_000)}
FEATURES = ("group_feature", "borrow_rate_feature", "spread_feature", "volume_feature")
SWITCHES = ("odd_lot_exit_only", "t_plus_one_sell_lock")
_NONNEG_I64 = (0, 2**63 - 1)
CONTROLS = {**PORTFOLIO, "delist_haircut_bps": (0, 10_000), "delist_stale_days": (1, 1000),
            "rebalance_every": (1, USIZE_MAX), "buffer_k": (1, USIZE_MAX),
            "max_weight_bps": (1, 100_000), "cash_rate_bps": (0, 50_000),
            **ACCOUNT, **LEGS, "vol_window": (2, 10_000),
            "limit_offset_bps": (-5000, 5000), "carry_unfilled_days": (0, 20),
            "max_participation_bps": (1, 10_000), "impact_bps": (0, 10_000),
            "impact_vol_window": (2, 10_000), "impact_vol_fallback_bps": (0, 100_000),
            "initial_cash_atoms": (0, 2**127 - 1), "slippage_bps": (0, 9999), "both_side_fee_bps": (0, 10_000),
            "min_commission_atoms": _NONNEG_I64, "commission_per_share_atoms": _NONNEG_I64,
            "min_price_atoms": _NONNEG_I64, "min_dollar_volume_usd": _NONNEG_I64,
            "sell_tax_bps": (0, 10_000), "dividend_tax_bps": (0, 10_000),
            "settlement_days": (0, USIZE_MAX), "dividend_delay_days": _NONNEG_I64,
            "buy_lot_size": (1, 2**63 - 1), "price_limit_bps": (1, 10_000)}
PERCENTAGES = ("top_pct", "bottom_pct")
WEIGHTING = ("equal", "inv_vol", "rank", "zscore")
OPTIONAL = frozenset((
    "initial_margin_bps", "long_maintenance_margin_bps", "short_maintenance_margin_bps",
    "short_buffer_k", "buffer_k", "vol_window", "max_participation_bps", "limit_offset_bps",
    "impact_vol_window", "impact_vol_fallback_bps", "delist_haircut_bps", "delist_stale_days",
    "price_limit_bps", *PORTFOLIO,
))
METRICS = ("margin_interest_atoms", "short_rebate_atoms", "borrow_fee_atoms", "n_margin_calls",
           "bankruptcy_writeoff_atoms", "avg_gross_exposure", "avg_net_exposure")
