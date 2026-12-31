"""Market projections and DSL preflight. No trial registration or model callbacks."""
from dataclasses import fields, replace

import numpy as np

from . import expr, sdk
from ._holdout import _list, _offsets, _present, _sealed
from ._memory_db import read_db, saved_ancestors
from ._tool_schema import _RULES


def _rules():
    segment = sdk._segment_rules({})
    defaults = dict(sdk._engine.effective_rules({}), top_k=10)
    result = {}
    for key, default in defaults.items():
        level = "strategy" if key == "top_k" else "segment" if key in segment else "account"
        rule = dict(_RULES[key], default=default, level=level)
        if key in ("max_weight_bps", "max_group_weight_bps", "max_group_net_weight_bps", "target_vol_max_scale_bps"):
            rule["cash_maximum"] = 10000
        if key in ("short_maintenance_margin_bps", "long_maintenance_margin_bps"):
            rule["bounded_by"] = "initial_margin_bps"
        result[key] = rule
    for key, alternative in (("top_k", "top_pct"), ("bottom_k", "bottom_pct")):
        result[key]["alternative"] = dict(name=alternative, **_RULES[alternative])
    return result


def _dsl():
    arities = {**dict.fromkeys(expr._UNARY | {"feature"}, 1),
               **dict.fromkeys(expr._BINARY | {"cs_neutralize"}, 2),
               **dict.fromkeys(expr._TERNARY | expr._PAIRS, 3),
               **dict.fromkeys(expr._WINDOWS, [1, 2])}
    operators = []
    for name, arity in sorted(arities.items()):
        extra = "0"
        if name in expr._WINDOWS | expr._PAIRS:
            extra = "w" if name in {"lag", "delta", "momentum", "volatility"} else "w-1"
        operators.append(dict(name=name, arity=arity, lookback=extra, commutative=name in expr._COMMUTE))
    return dict(inputs=sorted(expr._INPUTS), operators=operators, max_nodes=256, max_chars=2048,
                windows="w=1..100000 (pairs 2..100000). Omitted series means hfq. "
                        "Add the listed lookback to the longest operand lookback.")


def describe_contract(section="all", *, tool=None, research_only=False):
    if section == "guide":
        from ._mcp_guide import guide
        return dict(guide=guide(tool, research_only))
    if tool is not None:
        raise ValueError("tool requires section=guide")
    sections = {}
    if section in ("rules", "all"):
        sections["rules"] = _rules()
    if section in ("options","all"):
        from ._tool_schema import _OPTIONS
        sections["options"] = dict(rules=_OPTIONS,clock="New York seconds from midnight",price_atoms_per_usd=10000,
            selection="One underlying or factor. Use contract or right+dte and at most one of strike_atoms, moneyness_bps (default 0) or signed delta.",
            execution="Prior close signal, later firm quote. Combo requires synchronized sizes. Stock is opt-in.",
            research="inspect_market.option_screen, factor_analysis.option_study, overlay_features.option_features",
            sizing="Fixed package count, covered, or one budget in bps of NAV, max loss or portfolio value. Optional trailing beta.",
            risk="Pre-trade net limits in shares or USD, vega per unit volatility, theta per year. Missing data blocks an opening.",
            margin="FINRA 4210 strategy model with explicit uncovered permission and optional house floor. Offline simulation.")
    if section in ("dsl", "all"):
        sections["dsl"] = _dsl()
    if section in ("limits", "all"):
        from . import data, staging
        sections["limits"] = dict(panel_cells=data.PANEL_LIMIT, import_bytes=data.IMPORT_BYTES,
                                  input_bytes=staging.LIMIT, max_files=staging.MAX_FILES,
                                  max_cols=staging.MAX_COLS, duckdb_memory_mb=512, duckdb_threads=2)
    return sections


def validate_factor(ws, factors=None, market=None, action="validate", **args):
    from ._workspace import _formula_snapshot

    if action != "validate":
        if market is not None or factors is not None:
            raise ValueError("registry actions do not accept a market or factor batch")
        ws.check()
        from ._mcp_research import _fields
        from .formulas import FormulaRegistry
        library = FormulaRegistry(ws.root)
        if action == "list":
            _fields(args, optional=("name",))
            return library.list(**args)
        if action == "register":
            _fields(args, ("name", "expression"), ("parameters",))
            return library.register(**args)
        if action != "remove":
            raise ValueError("unknown registry action")
        _fields(args, ("name",))
        return library.remove(**args)
    if args or not factors:
        raise ValueError("validation requires factors and optionally market_id")
    definitions = _formula_snapshot(ws.root)
    results = []
    seen = {}
    for i, text in enumerate(factors):
        row = dict(factor=text, valid=False, digest=None, lookback=None, node_count=None, features=[], error=None)
        try:
            compiled = expr._compile(text, definitions)
            row.update(digest=compiled.digest, lookback=compiled.lookback, node_count=len(compiled.code),
                       features=sdk._feature_names(compiled.code))
            if market is not None:
                for op, name in compiled.code:
                    if op in ("feature", "cs_neutralize"):
                        column = market.data.features.get(name)
                        if column is None:
                            raise ValueError(f"missing {op} column: {name}")
                        if op == "feature" and column.dtype.kind not in "iufb":
                            raise ValueError(f"expected a numeric feature: {name}")
                if compiled.lookback >= len(market.data.dates):
                    row["warning"] = "lookback reaches or exceeds market length"
            first = seen.setdefault(compiled.digest, i)
            if first != i:
                row["duplicate_of"] = first
            row["valid"] = True
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            row["error"] = str(exc)[:512]
            syntax = exc.__cause__
            if isinstance(syntax, SyntaxError) and syntax.lineno and syntax.offset and syntax.offset > 0:
                # The parser strips surrounding whitespace. Point into the caller's source.
                leading = text[:len(text)-len(text.lstrip())]
                indent = len(leading.rpartition("\n")[2]) if syntax.lineno == 1 else 0
                row["location"] = dict(line=syntax.lineno+leading.count("\n"), column=syntax.offset+indent)
        results.append(row)
    invalid = [i for i,row in enumerate(results) if not row["valid"]]
    if invalid:
        columns = market is not None and any(results[i]["features"] for i in invalid)
        next_call = (dict(name="inspect_market", arguments=dict(market_id=market.data.dataset_sha256))
                     if columns else dict(name="describe_contract", arguments=dict(section="dsl")))
        return dict(results=results, invalid_indices=invalid, next=next_call)
    return dict(results=results)


def study(market, name, args):
    if name == "option_study":
        from .options import option_study
        if len(args)!=1:
            raise ValueError("choose a stock factor study or option_study")
        return option_study(market, **args["option_study"])
    if name == "factor_diagnostics":
        from .diagnostics import factor_diagnostics
        return factor_diagnostics(market, **args)
    if not {"factor", "factors"} & args.keys():
        raise ValueError("factor_analysis requires factor or factors")
    return sdk.factor_analysis(market, **args)


def study_summary(result):
    """Keep candidate order and every matrix cell in a single MCP reply."""
    from ._diagnostic_file import _STABILITY

    def compact(v):
        if isinstance(v, float):
            return float(format(v, ".8g"))
        if isinstance(v, list):
            return [compact(x) for x in v]
        if isinstance(v, dict):
            return {k: compact(x) for k, x in v.items() if k != "factor" or len(x.encode()) <= 96}
        return v

    out = compact(result)
    out["precision"] = "8 significant digits; index follows input order"
    rows = out["results"]
    for field in ("ic_decay", "autocorrelation", "stability"):
        if field in rows[0]:
            columns = out[field+"_columns"] = list(_STABILITY if field == "stability" else rows[0][field][0])
            for row in rows:
                row[field] = [[x[k] for k in columns] for x in row[field]]
    return out


def compare_screen(record, horizon):
    """Project one recorded horizon without reloading the market or recalculating scores."""
    body = record["result"]
    if not body or "slots" not in body:
        raise ValueError("section=compare requires a successful stock factor screen")
    slots = body["slots"]
    periods = [r["horizon"] for r in slots[0]["ic_decay"]]
    if horizon is None and len(periods) == 1:
        horizon, = periods
    if horizon not in periods:
        raise ValueError(f"choose a recorded horizon from {periods}")
    position = periods.index(horizon)
    corr = body.pop("correlation", None)
    counts = body.pop("correlation_sessions", None)
    rows = []
    for index, slot in enumerate(slots):
        decay = slot["ic_decay"][position]
        stability = slot["stability"][position]
        if slot["index"] != index or decay["horizon"] != horizon or stability["horizon"] != horizon:
            raise ValueError("inconsistent screen index or horizon")
        # max() keeps the lowest input index on an exact tie, including duplicate signals.
        peers = corr[index] if corr else ()
        peer = max((i for i,c in enumerate(peers) if i != index and c is not None and counts[index][i]),
                   key=lambda i:abs(peers[i]), default=None)
        row = {k:slot[k] for k in ("index","digest","factor","lookback")}
        row.update(factor_truncated=slot.get("factor_truncated", False), **decay)
        row.update(stability)
        del row["horizon"]
        row.update(nearest_peer_index=peer, peer_corr=None if peer is None else peers[peer],
                   peer_sessions=None if peer is None else counts[index][peer])
        rows.append(row)
    columns = list(rows[0])
    record["section"] = "compare"
    body.update(horizon=horizon, available_horizons=periods, slot_count=len(rows), columns=columns,
                slots=[[row[k] for k in columns] for row in rows],
                peer_rule="Largest absolute signal correlation with another slot, then lowest input index. "
                          "Signed correlation across the screen, independent of the label horizon.")


def compact_batch(result, market_id, start_day, end_day):
    """Project the already ranked response. No rerun, second sort or new trial state."""
    rows = result["results"]
    notes = {text:i for i,text in enumerate(dict.fromkeys(result["warnings"]))}
    for row in rows:
        row["warning_ids"] = [notes.setdefault(w,len(notes)) for w in row["warnings"]]

    columns = ["candidate", "spec_hash", "sharpe", "net_return", "annualized_return", "max_drawdown", "turnover"]
    shared = {}
    for key in ("n_obs", "n_active", "bankrupt", "n_margin_calls", "option_margin_calls", "option_open_risk",
                "option_liquidation_failures", "audit_tier", "warning_ids"):
        first = rows[0].get(key)
        if any(row.get(key) != first for row in rows[1:]):
            columns.append(key)
        elif first is not None:
            shared[key] = first
    metric = result["metric"]
    lookup = dict(dataset_sha256=market_id, scope="full", start_day=start_day, end_day=end_day, sort_by=metric,
                  order="asc" if metric == "max_drawdown" else "desc")
    result.update(compact=True, total=len(rows), shared=shared, warnings=list(notes), columns=columns,
                  results=[[row.get(key) for key in columns] for row in rows],
                  next=dict(name="list_trials", arguments=lookup),
                  details="Combine columns with shared. candidate and warning_ids index inputs and warnings from zero. "
                          "Use get_trial by spec_hash. Next lists the whole window. Match spec_hash or set fingerprint to it.")
    return result


def lineage(ws, dataset, mode, parents=(), *, stored=False):
    if _present(ws.root):
        with read_db(ws) as db:
            if db is None:
                raise ValueError("missing research memory database")
            return _offsets(ws, db, dataset, mode, parents)
    if stored:
        saved = saved_ancestors(ws, dataset, mode)
        return _offsets(ws, None, dataset, mode, saved.items())
    return {dataset: 0, **dict(parents)}


def _visibility(ws, m, parents, *, incoming=None):
    if not _present(ws.root):
        return [], []
    return _sealed_view(ws, m, parents, incoming)[:2]


def _sealed_view(ws, m, parents, incoming):
    with read_db(ws) as db:
        if db is None:
            raise ValueError("missing research memory database")
        keys = _offsets(ws, db, m.dataset_sha256, m.price_mode, parents, incoming=incoming)
        locks = [r for r in _list(db,None,True,False) if r["dataset_sha256"] in keys and r["price_mode"]==m.price_mode]
        hidden = [(a,b) for _,a,b in _sealed(db,keys,m.price_mode) if a<len(m.dates) and b>0]
        return locks, hidden, keys


def _market_view(ws, m, parents):
    from ._memory_db import UNALIGNED
    if _present(ws.root):
        locks, hidden, offsets = _sealed_view(ws, m, parents, None)
    else:
        # The catalog can acquire new links after this handle was loaded,
        # including before the first memory database exists.
        locks, hidden = [], []
        offsets = _offsets(ws, None, m.dataset_sha256, m.price_mode, parents)
    # The lock rows belong to their source datasets. Only resolved offsets
    # describe this market, including a slice of a slice and consumed seals.
    prefix = None
    if all(n < UNALIGNED for _,n in m._portable_parents(offsets.items())):
        prefix = max(0, min((a for a,_ in hidden), default=len(m.dates)))
    return locks, hidden, prefix


def inspect_market(ws, m, parents):
    from ._overlay import _coverage
    from ._workspace import _workspace_lock
    locks, hidden, prefix = _market_view(ws, m, parents)
    coverage = _coverage(m, sorted(m.features), hidden)
    features = [dict(name=k, shape=list(m.features[k].shape), dtype=str(m.features[k].dtype),
                     quoted_coverage=info["quoted_coverage"]) for k, info in coverage.items()]
    events = m.delist_price_atoms
    extra = {}
    if events is not None and hidden:
        events = events.copy()
        for a,b in hidden:
            events[max(a,0):b] = -1
    if m.options is not None:
        extra["options"] = dict(sealed=True) if hidden else dict(contracts=len(m.options.contracts),quotes=m.options.offsets[-1])
    result = dict(**extra,market_id=m.dataset_sha256, dataset_sha256=m.dataset_sha256, days=len(m.dates),
                start_date=str(np.datetime64(int(m.dates[0]), "D")), end_date=str(np.datetime64(int(m.dates[-1]), "D")),
                stocks=len(m.symbols), symbols=list(m.symbols[:20]), price_mode=m.price_mode,
                has_vwap=m.vwap_atoms is not None, has_delist_price=events is not None,
                delist_count=0 if events is None else int(np.count_nonzero(events >= 0)),
                features=features, warnings=list(m._notices(hidden=hidden)[0]), holdouts=locks, prefix_end_day=prefix)
    # Coverage can scan a large panel. Do not block writers during the scan or
    # publish aggregates if the seal changed in the meantime.
    with _workspace_lock(ws.root, read=True):
        current_locks, current_hidden, current_prefix = _market_view(ws, m, parents)
        if (locks, hidden) != (current_locks, current_hidden):
            raise ValueError("holdouts changed during inspect_market. Read list_holdouts before inspecting again.")
        if prefix != current_prefix:
            raise ValueError("market ancestry changed during inspect_market. Check the market again.")
    return result


def slice_market(m, start_day, end_day, limits, *, parents=None):
    if not 0 <= start_day < end_day <= len(m.dates) or end_day-start_day < 2:
        raise ValueError("expected a market slice of at least two days within the calendar")
    if start_day == 0 and end_day == len(m.dates):
        return m
    span = slice(start_day, end_day)
    # Core arrays all have a leading day dimension. Static feature panels and
    # their validity masks are indexed by symbol only, regardless of T vs N.
    arrays = {}
    for field in fields(m):
        if field.init and isinstance(value := getattr(m, field.name), np.ndarray):
            arrays[field.name] = value[span]
    for key in ("features", "feature_validity"):
        arrays[key] = {k: a if a.ndim == 1 else a[span] for k, a in getattr(m, key).items()}
    if m.options is not None:
        arrays["options"] = m.options.slice(m.dates,start_day,end_day)
    notes, spans = m._notices(start_day,end_day)
    result = replace(m, **arrays, warnings=notes, _gaps=spans, limits=limits, **m._derived(parents,start_day,end_day))
    if start_day and result.options is not None and result.options.surface:
        return result.options.surface.refresh(result,limits)
    return result
