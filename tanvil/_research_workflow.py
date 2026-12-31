"""Bounded handoff from an observed stock screen to registered strategy trials."""
import json

from ._holdout import _check_existing
from ._memory_db import UNALIGNED
from ._screen_result import program, result_hash
from ._workspace import _workspace_lock


def _candidates(row, slots):
    if row["status"] != "ok" or row["kind"] not in ("factor_analysis", "factor_diagnostics"):
        raise ValueError("expected a successful stock factor screen")
    if row.get("replay_matched", True) is not True:
        raise ValueError("cannot use a mismatched screen replay")
    body = row["result"]
    try:
        items = body["slots"]
        if (row["start_day"] != 0 or row["end_day"] != row["dataset_days"]
                or body["n_days"] != row["dataset_days"] or result_hash(body) != row["result_sha256"]
                or any(type(item["index"]) is not int or item["index"] != i for i,item in enumerate(items))):
            raise ValueError("corrupt screen result")
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("corrupt screen result") from exc
    if (not 1 <= len(slots) <= 32 or
            any(type(i) is not int or not 0 <= i < len(items) for i in slots)):
        raise ValueError(f"choose 1..32 zero-based slots from this screen (0..{len(items)-1})")
    return [program(row, items[i]) for i in slots]


class ScreenCandidates:
    """Bind the observed programs and the exact data used to choose them."""

    def __init__(self, root, market, row, slots, name, options, limits):
        from ._mcp_market import slice_market
        data = market.data
        wf = name == "validate"
        start = 0 if wf else options.get("start_day", 0)
        end = options["train_days"] if wf else options.get("end_day", len(data.dates))
        slots = list(slots)
        factors = _candidates(row, slots)
        self._root, self._mode, self._days = root, data.price_mode, row["end_day"]
        if self._days > end:
            cutoff = "first train_days" if wf else "end_day"
            raise ValueError(f"screen ends after {cutoff}; screen a shorter prefix with slice_market")
        if self._days > len(data.dates) or self._mode != row["price_mode"]:
            raise ValueError("screen requires the same market or its exact prefix")

        # An equal calendar or a common parent cannot establish equal price and feature panels.
        self._target = data
        self._inputs = {data.dataset_sha256:market._parents}
        source = row["dataset_sha256"]
        self._inputs[source] = (*self._inputs.get(source, ()), *row.get("ancestors", ()))
        self.before_save()
        prefix = slice_market(data, 0, self._days, limits, parents=market._parents)
        if any(row[k] != getattr(prefix,k) for k in
               ("dataset_sha256", "calendar_sha256", "universe_mask_hash")):
            raise ValueError("screen data differs from the target market prefix")

        self.strategies = [dict(factor=f, expected_factor_digest=f.digest) for f in factors]
        self.summary = dict(screen_id=row["screen_id"], screen_dataset_sha256=source,
                            result_sha256=row["result_sha256"], screen_end_day=self._days,
                            screen_slots=len(row["result"]["slots"]), slots=slots,
                            factor_digests=[f.digest for f in factors],
                            market_id=data.dataset_sha256, method="walk_forward" if wf else name,
                            scope="wf_train" if wf else "full", start_day=start, end_day=end,
                            screen_overlaps_evaluation=not wf and start < self._days,
                            screen_replay_matched=row.get("replay_matched"), upstream_pit_verified=False)

    def before_save(self):
        # Recheck both ends under the publication lock. The trial's reset may omit the
        # screen, and a seal on a shorter source need not cover its longer parent.
        axes = []
        with _workspace_lock(self._root, read=True):
            for key, parents in self._inputs.items():
                resolved = _check_existing(self._root, key, self._mode, [(0,self._days)],
                                           parents=parents, require_memory=False)
                if key == self._target.dataset_sha256:
                    resolved = self._target._portable_parents(resolved)
                if any(n >= UNALIGNED for _,n in resolved):
                    raise ValueError("cannot align screen and market ancestry")
                axes.append({key:0, **dict(resolved)})
        shared = axes[0].keys() & axes[-1].keys()
        if not shared or any(axes[0][k] != axes[-1][k] for k in shared):
            raise ValueError("screen a linked prefix of this market with slice_market(start_day=0)")


def _preview_specs(market, candidates, windows, prefix, train, active, purge):
    from . import sdk
    from .validation import _wf_templates
    defaults = sdk._engine.effective_rules({})
    specs, minimum, settlement = _wf_templates(
        market, candidates, windows[0], train, active, purge, defaults["settlement_days"], {})
    pending, accounts = {}, []
    for spec in specs:
        # Staging a group or cost column may inspect the entire panel. Never
        # commit staged columns or touch a sealed tail in a read-only plan.
        if prefix < len(market.data.dates) and (spec.text or sdk._feature_names(spec.code)):
            raise ValueError("use slice_market on the visible prefix before checking feature columns")
        sdk._stage_columns(market, spec, pending)
        config = sdk._check_config(market, spec) or defaults
        segment = sdk._segment_rules(spec.rules, spec.text)
        accounts.append({k:v for k,v in config.items() if k not in segment})
    mixed = len(windows) > 1 and any(row != accounts[0] for row in accounts[1:])
    return specs, minimum, max(1, settlement), mixed


def preview_walk(research, market, strategies, handoff, options, pair_limit):
    """Use the actual guard, templates and calendar. Never start a trial or update report caches."""
    from . import sdk
    from ._mcp_market import _market_view
    from .validation import _scorer, _wf_settings, _wf_warnings, _wf_windows
    rules = options.copy()
    metric = rules.pop("metric", "sharpe")
    _scorer(metric)
    expanding = rules.pop("expanding", False)
    train, test, step, purge, active = _wf_settings(
        rules.pop("train_days"), rules.pop("test_days"), rules.pop("step_days", None),
        rules.pop("purge_days", 1), expanding, rules.pop("min_active_bars", 2))
    days = len(market.data.dates)
    windows = _wf_windows(days, train, test, step, purge, expanding)
    if not windows:
        raise ValueError(f"market has no complete walk-forward fold (need {train+purge+test} days)")
    if any(isinstance(s, dict) and "legs" in s for s in strategies):
        raise ValueError("preview requires fixed stock factors")
    session = research._session(market)
    ws = research.workspace
    market = session.market._bind(ws.root)
    data = market.data
    stop = windows[-1].test_end
    prefix = _market_view(ws, data, market._parents)[2]
    if prefix is None or stop > prefix:
        raise ValueError("cannot confirm an unsealed prefix for validation")
    specs, min_train, min_purge, mixed = _preview_specs(
        market, sdk._candidates(strategies, rules), windows, prefix, train, active, purge)
    digests = [spec.digest for spec in specs]
    count = len(specs)
    # Each training account loses one baseline bar. Continuous execution
    # starts at the prior signal close and carries inventory over any gaps.
    observations = count * sum(w.train_end-w.train_start-1 for w in windows) + stop - windows[0].test_start
    budget = dict(fold_strategy_pairs=len(windows)*count, max_fold_strategy_pairs=pair_limit,
                  max_continuous_trials=1, return_bytes_upper_bound=8*observations,
                  session_max_return_bytes=session.max_return_bytes, session_exact_return_bytes=session._bytes,
                  compression_possible=session._budget_exceeded or session._bytes + 8*observations > session.max_return_bytes)
    warnings = _wf_warnings(step, test)
    if mixed:
        warnings.append("different_account_rules_may_block_continuous_schedule")
    if budget["compression_possible"]:
        warnings.append("exact_training_returns_may_be_unavailable")
    if sdk._feature_names(op for spec in specs for op in spec.code) or any(spec.text for spec in specs):
        warnings.append("upstream_feature_timing_unverified")
    notes = data._notices(0, stop)[0]
    if "synthetic_market" in notes:
        warnings.append("synthetic_market")
    key = data.dataset_sha256
    result = dict(preview=True, workspace_read_only=True, market_id=key, method="walk_forward", metric=metric,
                  n_candidates=count, n_folds=len(windows), prefix_end_day=prefix, unused_tail_days=days-stop,
                  first_fold=windows[0]._asdict(), last_fold=windows[-1]._asdict(), step_days=step,
                  expanding=expanding, min_train_days=min_train, min_purge_days=min_purge, min_active_bars=active,
                  factor_digests=digests, lookbacks=[s.lookback for s in specs], budget=budget,
                  warnings=warnings, market_warning_count=len(notes), upstream_pit_verified=False,
                  train_slice=dict(name="slice_market", arguments=dict(market_id=key, start_day=0, end_day=train)),
                  details="Read inspect_market warnings. Execution rechecks inputs and writes trials. "
                          "Counts precede deduplication. Activity, bankruptcy and winners require execution.")
    risk_windows = [s.rules.get("target_vol_window") for s in specs]
    if any(risk_windows):
        result["target_vol_windows"] = risk_windows
        # The current execution sees only previous closes. This scale
        # defaults to one until enough history exists, so it is advisory.
        longest = max(filter(None, risk_windows))
        if longest >= train - 1:
            warnings.append("target_vol_window_exceeds_first_train_history")
        if longest >= stop - windows[0].test_start:
            warnings.append("target_vol_window_exceeds_oos_history")
    args = dict(market_id=key, **options)
    if handoff:
        result["handoff"] = handoff.summary
        args.update(screen_id=handoff.summary["screen_id"], slots=handoff.summary["slots"])
    else:
        args["strategies"] = [dict(s if isinstance(s,dict) else {"factor":s}, expected_factor_digest=d)
                              for s,d in zip(strategies,digests)]
    if len(json.dumps(args)) <= 12 << 10:
        result["execution"] = dict(name="validate", arguments=args)
    else:
        result["execution_omitted"] = "Reuse inputs without preview. Pin expected_factor_digest in input order."
    with _workspace_lock(ws.root, read=True):
        market._guard(ws.root, [(0,stop)])
        if handoff:
            handoff.before_save()
        if _market_view(ws, data, market._parents)[2] != prefix:
            raise ValueError("holdouts changed during preview, inspect_market again")
    return result
