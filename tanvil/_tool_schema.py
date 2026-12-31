"""Closed JSON schemas shared by MCP tool discovery and dispatch."""
from . import _margin


def _object(*required, **fields):
    return dict(type="object", properties=fields, required=list(required), additionalProperties=False)


def _choice(*values):
    return dict(type="string", enum=list(values))


def _integer(low, high=None):
    return dict(type="integer", minimum=low, **({} if high is None else {"maximum": high}))


_TEXT = dict(type="string")
_BOOL = dict(type="boolean")
_NUMBER = dict(type="number")
_NONNEG = _integer(0)
_POS = _integer(1)
_FACTOR = dict(type="string", maxLength=2048)
_RULES = dict(
    top_k=_integer(0, _margin.USIZE_MAX),
    **{k: dict(_integer(*bounds), type=["integer", "null"]) if k in _margin.OPTIONAL else _integer(*bounds)
       for k, bounds in _margin.CONTROLS.items()},
    **{k: dict(_NUMBER, minimum=.01, maximum=100, description="Percent points, 5 means 5%") for k in _margin.PERCENTAGES},
    **{k: dict(type=["string", "null"], minLength=1) for k in _margin.FEATURES},
    **dict.fromkeys(_margin.SWITCHES, _BOOL),
    weighting=_choice(*_margin.WEIGHTING), delist_mode=_choice("explicit", "haircut", "off"),
    execution_price=_choice("open", "close", "vwap"),
)
_STUDY = dict(factor=_FACTOR, factors=dict(type="array", items=_FACTOR, minItems=1, maxItems=32),
              controls=dict(type="array", items=_FACTOR, minItems=1, maxItems=8),
              groups=dict(type="integer", enum=[5, 10]))
_LEG = _object("quantity",contract=dict(_TEXT,maxLength=100),quantity=_integer(-100,100),right=_choice("call","put"),
               dte=_integer(0,36500),strike_atoms=_integer(1,10**15),moneyness_bps=_integer(-9999,10**6),delta=dict(_NUMBER,minimum=-1,maximum=1))
_OPTIONS = dict(underlying=_TEXT,stock=_BOOL,hedge_underlying=_TEXT,legs=dict(type="array",minItems=1,maxItems=8,items=_LEG),
    tranches=_integer(1,52),tranche_days=_integer(1,365),exercise_fee_atoms=_integer(0,10**15),assignment_fee_atoms=_integer(0,10**15),early_assignment=_BOOL,
    units=dict(oneOf=[_integer(1,10**6),_choice("covered"),_object(nav_bps=_integer(1,100000),
        max_loss_bps=_integer(1,10000),portfolio_bps=_integer(1,100000),gross_bps=_integer(1,100000),beta_bps=_integer(1,100000),beta_window=_integer(2,10000))]),
    fee_atoms=_integer(0,10**15),all_or_none=_BOOL,allow_naked=_BOOL,naked_margin_bps=_integer(0,10000),
    stale_days=_integer(0,5),execution=_choice("combo","legged"),net_limit_atoms=_integer(-10**18,10**18),
    **dict.fromkeys(("max_net_delta","max_net_gamma","max_net_vega","max_net_theta"),dict(_NUMBER,minimum=0)),
    hedge_band=_integer(0,10**9),entry_at=_integer(34200,86398),exit_unselected=_BOOL,exit_dte=_integer(0,36500),roll_dte=_integer(0,36500),
    hold_days=_integer(1,10**6),take_profit_bps=_integer(1,10**8),stop_loss_bps=_integer(1,10**8),
    wheel=_BOOL,risk_source=_choice("model","external"),max_age=_integer(0,86399),max_spread_bps=_integer(0,20000),
    min_open_interest=_integer(0,2**53),min_volume=_integer(0,2**53),dte_tolerance=_integer(0,36500))
_SCREEN = dict(underlying=_TEXT,right=_choice("call","put"),risk=_choice("model","external"),min_dte=_integer(0,36500),
               max_dte=_integer(0,36500),moneyness_bps=_integer(0,10**6),max_age=_integer(0,86399))
_SIGNAL = dict(factor=_FACTOR, expected_factor_digest=dict(_TEXT, minLength=64, maxLength=64,
    description="Pin factor to validate_factor results[i].digest (lowercase hex)."))
_STRATEGY_PUBLIC = dict(oneOf=[_FACTOR,dict(type="object",properties=dict(**_SIGNAL,underlying=_TEXT,
    legs=dict(type="array",minItems=1,maxItems=8,items=dict(type="object"))),
    oneOf=[dict(required=["factor"]),dict(required=["underlying"])],
    dependentRequired=dict(underlying=["legs"], expected_factor_digest=["factor"]),additionalProperties=True,
    description="DSL factor or underlying with legs. Only describe_contract rules/options may override.")])
_STRATEGY_STRICT = dict(oneOf=[_FACTOR, _object(**_SIGNAL, **_RULES, **_OPTIONS)])
_SHARED_PUBLIC = dict(type=["object", "null"], description="Shared overrides as described by describe_contract(section='rules').")


def _array(items, low, high):
    return dict(type="array", minItems=low, maxItems=high, items=items)


_PERIODS = _array(_integer(1, 252), 1, 16)
_BATCH = _array(_STRATEGY_PUBLIC, 1, 256)
_CANDIDATES = dict(strategies=_BATCH, screen_id=_TEXT, slots=_array(_integer(0,31),1,32))
_METRIC = _choice("sharpe", "net_return", "annualized_return", "max_drawdown")
_DAYS = dict(start_day=_NONNEG, end_day=_POS)
_RECEIPT = dict.fromkeys(("dataset_sha256 universe_mask_hash price_mode engine_version calendar_sha256 scope spec_hash "
                         "finding_id finding_created_at finding_sha256 evidence_hash trial_key pool_sha256 screen_sha256 "
                         "captured_at statistics_sha256 sha256").split(), _TEXT)
_RECEIPT.update(**_DAYS,reset_day=_NONNEG,n_blocks=_integer(4,16),n_raw=_POS,eval_count=_POS,n_screens=_NONNEG,
                stored_packed=_NONNEG,session_packed=_NONNEG,selection_id=dict(type=["string","null"]))
_RUN = dict(**_RULES, **_DAYS, reset_day=_NONNEG)
_DIAGNOSTIC = dict(type="string", description="Relative .json file under workspace/diagnostics/")
_REPORT = dict(type="string", description="Relative .html file under workspace/reports/")
_SYMBOL_MAP = dict(symbol_map=dict(_TEXT, description="With path only. Local ticker,symbol[,start_date,end_date] table before dedup."),
                   unmapped_symbol=dict(_choice("keep","error"), description="Requires symbol_map. Default keep."))


def _market(*required, **fields):
    return _object("market_id", *required, market_id=_TEXT, **fields)


TOOLS = {
    "list_workspace": ("Inspect datasets, trial counts and active market IDs without writing.", _object()),
    "demo_market": ("Open synthetic data in memory. Defaults to 300 stocks, 8 years, seed 42.",
                    _object(stocks=_integer(1, 2000), years=_integer(1, 20), seed=_NONNEG)),
    "load_market": ("Open a local path (persists by default) or dataset_sha256. Supply option_manifest and option_quotes together.",
                    _object(path=_TEXT, dataset_sha256=_TEXT,option_manifest=_TEXT,option_quotes=_TEXT, price_mode=_choice("raw", "adjusted"),
                            dedup=_choice("error", "keep_last"), persist=_BOOL, compact_static_features=_BOOL, synthetic=_BOOL,
                            max_panel_cells=_integer(1, 2_000_000_000), max_import_mb=_integer(1, 16384),
                            max_input_mb=_integer(1, 8192), max_files=_integer(1, 65536), **_SYMBOL_MAP)),
    "factor_diagnostics": ("Record IC decay and persistence on an unsealed slice. Use factors for correlations, controls for residual IC.",
                           _market(**_STUDY,
                                   horizons=_PERIODS, lags=_PERIODS, export_diagnostic=_DIAGNOSTIC,
                                   return_mode=_choice("close_to_close", "open_to_open"))),
    "factor_analysis": ("Record IC and group returns on an unsealed slice. Choose factor, factors, option_study or a saved screen_id to replay.",
                        _market(**_STUDY, horizon=_POS, screen_id=_TEXT,
                                option_study=_object(score=_TEXT,horizon=_integer(1,3650),groups=_integer(2,20),
                                    fee_atoms=_integer(0,10**15),exercise_fee_atoms=_integer(0,10**15),signal_end_day=_POS,exclude=_array(_array(_NONNEG,2,2),0,1024),**_SCREEN,**_DAYS),
                                export_diagnostic=_DIAGNOSTIC,
                                return_mode=_choice("close_to_close", "open_to_open"))),
    "evaluate_batch": ("Save strategies or screen_id + zero-based slots. Report handoff overlap. Local rules win. Dates are batch-wide. "
                       "Use compact=true for a ranked table with shared values and get_trial drilldown.",
                       _market(**_CANDIDATES, metric=_METRIC, compact=_BOOL, **_RUN)),
    "validate": ("Save walk_forward (train_days, test_days) or purged_cv. Training screen_id + slots needs walk_forward. "
                 "Use preview=true to check fixed stock walk_forward without writing. Or audit selection_id with limit/offset.",
                 _market(**_CANDIDATES, method=_choice("walk_forward", "purged_cv"),
                         selection_id=_TEXT, preview=_BOOL, limit=_integer(1,50), offset=_NONNEG,
                         metric=_METRIC, train_days=_integer(2), test_days=_POS, step_days=_POS,
                         expanding=_BOOL, purge_days=_POS, min_active_bars=_POS,
                         n_splits=_integer(2), embargo_days=_NONNEG, **_RULES)),
    "overfit_audit": ("Audit saved trials, default scope full. Or pass finding_id for a cited trial's DSR and its pool's PBO. "
                      "Only evidence_hash, previous receipt and even n_blocks 4..16 apply. Keep warnings and precision flags.",
                      _market(method=_choice("both", "dsr", "pbo"),
                              finding_id=_TEXT, evidence_hash=_TEXT, previous=_object(*_RECEIPT,**_RECEIPT),
                              scope=_choice("full", "wf_train", "wf_oos", "cv_train", "cv_test"), **_DAYS,
                              benchmark_sharpe=_NUMBER, risk_free_rate=_NUMBER, prior_trials=_NONNEG,
                              n_blocks=_integer(4, 32), purge_bars=_NONNEG, embargo_bars=_NONNEG,
                              metric=_choice("sharpe", "mean"), max_combinations=_integer(1, 100000),
                              seed=_NONNEG, allow_approximate=_BOOL)),
    "attribution": ("Reconcile P&L. Choose strategy (breakdown adds years, regimes, recovery and 1-3x costs) "
                    "or replay one saved trial_id without overrides, cost reruns or a new trial.",
                    _market(strategy=_STRATEGY_PUBLIC, trial_id=_TEXT, group_by=_TEXT,
                            linking=_choice("carino", "frongello"), counterfactual_zero_cost=_BOOL, breakdown=_BOOL,
                            stress_grid=dict(oneOf=[dict(_BOOL,enum=[False]),
                                _object(spot_pct=_array(_NUMBER,1,11),iv_points=_array(_NUMBER,1,11),day=_NONNEG)]),
                            option_risk=_BOOL,shocks=_array(_object(spot=_NUMBER,volatility=_NUMBER,
                                rate=_NUMBER,days=_NUMBER),0,16),
                            export_html=_REPORT, export_diagnostic=_DIAGNOSTIC, **_RUN)),
    "export_report": ("Write offline HTML, or kind=orders with a strategy for paper-only next-session orders.",
                      _market("name", name=dict(_TEXT, description="Relative reports/*.html or orders/*.json filename"),
                              strategy=_STRATEGY_PUBLIC, kind=_choice("html", "orders"), next_date=_TEXT,
                              source=_choice("latest", "combined", "validate", "overfit_audit", "attribution"), **_RUN)),
    "describe_contract": ("Start with section=guide for access and first calls. Add tool for examples. Other sections cover offline contracts.",
                          _object(section=_choice("guide", "rules", "dsl", "limits", "options", "all"), tool=_TEXT)),
    "inspect_market": ("Read dates, features and seals. Check prefix_end_day before slicing. Option screens need a fully unsealed market.",
                       _market(option_screen=_object("day",day=_NONNEG,at=_integer(0,86399),limit=_integer(0,20),**_SCREEN))),
    "slice_market": ("Slice unsealed local days [start_day,end_day), at least two. Use the returned market_id.",
                     _market("start_day", "end_day", start_day=_NONNEG, end_day=_POS)),
    "validate_factor": ("Preflight DSL factors like momentum(20), up to 2048 characters each. Add market_id to check columns. Or query named formulas.",
                        _object(factors=_array(_TEXT, 1, 32), market_id=_TEXT,
                                action=_choice("validate", "list", "register", "remove"),
                                name=dict(_TEXT, maxLength=48), expression=_FACTOR,
                                parameters=_array(dict(_TEXT, maxLength=48), 0, 16))),
    "overlay_features": ("Choose path or option_features on an unsealed slice. Persists only on request.",
                         _market(path=_TEXT,option_features=_object(at=_integer(0,86399),tenor=_POS,wing_bps=_integer(1,9999),**_SCREEN),
                                 features=dict(_array(_TEXT, 1, 4096), type=["array", "null"]),
                                 on_conflict=_choice("error", "keep_existing", "replace"),
                                 dedup=_choice("error", "keep_last"), persist=_BOOL, **_SYMBOL_MAP)),
    "list_trials": ("Filter by a hex spec or experiment fingerprint prefix. Reuse view_id with next_offset. "
                    "On change restart at the first page. Use trial_id for replay and spec_hash for evidence.",
                    _object(fingerprint=dict(_TEXT, minLength=1, maxLength=64), view_id=_TEXT,
                            dataset_sha256=_TEXT, scope=_choice("full", "wf_train", "wf_oos", "cv_train", "cv_test"),
                            **_DAYS, audit_tier=_choice("VERIFIED_CAUSAL", "SINGLE_SERIES_ADJUSTED", "EXTERNAL_MATRIX"),
                            sort_by=_choice("sharpe", "net_return", "annualized_return", "max_drawdown", "turnover",
                                            "cash_interest_atoms", "eval_count", "borrow_fee_atoms", "n_margin_calls",
                                            "avg_gross_exposure", "avg_net_exposure"),
                            order=_choice("asc", "desc"), limit=_integer(1, 50), offset=_NONNEG)),
    "get_trial": ("Retrieve metadata by trial_id or unambiguous spec_hash.",
                  _object(trial_id=_TEXT, spec_hash=_TEXT)),
    "compare_trials": ("Compare distinct trial IDs, changed rules and exact-return correlations.",
                       _object("trial_ids", trial_ids=_array(_TEXT, 2, 10))),
    "record_hypothesis": ("Create with title and statement.",
                          _object("action", action=_choice("create", "update"), hypothesis_id=_TEXT,
                                  title=dict(_TEXT, maxLength=200), statement=dict(_TEXT, maxLength=4000),
                                  rationale=dict(_TEXT, maxLength=4000), status=_choice("proposed", "testing",
                                      "supported", "refuted", "inconclusive", "stale", "archived"),
                                  tags=_array(dict(_TEXT, maxLength=40), 0, 128), dataset_sha256=_TEXT,
                                  stale_reason=dict(type=["string", "null"], maxLength=500))),
    "record_finding": ("Create with summary and recorded trial or peek evidence_hashes.",
                       _object("action", action=_choice("create", "mark_stale"), finding_id=_TEXT,
                               reason=_TEXT, summary=dict(_TEXT, maxLength=4000), hypothesis_id=_TEXT,
                               evidence_hashes=_array(dict(oneOf=[_TEXT,_object("hash","scope",hash=_TEXT,
                                   scope=_choice("full","wf_train","wf_oos","cv_train","cv_test","holdout"))]), 1, 128),
                               kind=_choice("supporting", "refuting",
                                   "observation", "pitfall", "decision"), confidence=_choice("low", "medium", "high"),
                               relation=_choice("supports", "refutes", "context"))),
    "query_memory": ("Page claims, screens, selections and reviews. Singular kinds need their ID. Use screen with section=compare and horizon, "
                     "selection with section=screens for sources. Reuse view_id and next_offset, then next_fold.",
                     _object("kind", kind=_choice("hypotheses", "findings", "screens", "screen", "selections",
                                                  "selection","reviews","review","finding","digest","refresh_staleness"),
                             finding_id=_TEXT, view_id=_TEXT, section=_choice("changes","basis","screens","compare"), horizon=_POS,
                             status=_TEXT, tag=_TEXT, query=_TEXT, dataset_sha256=_TEXT, hypothesis_id=_TEXT,
                             screen_id=_TEXT, factor_digest=_TEXT, selection_id=_TEXT, fold=_NONNEG, offset=_NONNEG,
                             limit=_integer(1, 50), write=_BOOL, current_dataset_sha256=_TEXT,
                             require_registered_dataset=_BOOL)),
    "lock_holdout": ("Seal [start_day,end_day) on one original market_id or dataset_sha256.",
                     _object("start_day", "end_day", market_id=_TEXT, dataset_sha256=_TEXT,
                             start_day=_NONNEG, end_day=_POS, price_mode=_choice("raw", "adjusted"),
                             max_peeks=_integer(1, 5), reason=dict(_TEXT, maxLength=1000),
                             label=dict(type=["string", "null"], maxLength=120))),
    "list_holdouts": ("Read seals and optionally their event history.",
                      _object(dataset_sha256=_TEXT, include_inactive=_BOOL, include_audit_log=_BOOL)),
    "evaluate_holdout": ("Spends a peek. Only after explicit owner consent with confirm_consume=true and reason. Never retry automatically.",
                         _market("holdout_id", "strategies", "reason", holdout_id=_TEXT,
                                 strategies=_array(_STRATEGY_PUBLIC, 1, 16), reason=dict(_TEXT, maxLength=1000),
                                 confirm_consume=_BOOL, rules=_SHARED_PUBLIC)),
}

_READS = ("describe_contract", "list_workspace", "list_holdouts", "demo_market", "inspect_market",
          "slice_market", "list_trials", "get_trial", "compare_trials", "overfit_audit")

# Some model clients reject top-level unions for the entire tool catalogue.
# Publish these logical choices through the guide, leaving the root an object.
_ALTERNATIVES = {
    "load_market": ("path", "dataset_sha256"),
    "factor_analysis": ("factor", "factors", "option_study", "screen_id"),
    "validate": ("strategies", "screen_id", "selection_id"),
    "evaluate_batch": ("strategies", "screen_id"),
    "attribution": ("strategy", "trial_id"),
    "overlay_features": ("path", "option_features"),
    "get_trial": ("trial_id", "spec_hash"),
    "lock_holdout": ("market_id", "dataset_sha256"),
}

# Restrict discovery and dispatch together. A mixed tool stays available for
# the permitted operations. Never modify the shared owner schema in place.
_OWNER_ONLY = ("lock_holdout", "evaluate_holdout")
_RESEARCH = {
    "validate_factor": dict(action=("validate", "list"), expression=(), parameters=()),
    "record_hypothesis": dict(action=("create",), status=("proposed", "testing"), hypothesis_id=(), stale_reason=()),
    "record_finding": dict(action=("create",), kind=("supporting", "refuting", "observation", "pitfall"),
                           finding_id=(), reason=()),
    "query_memory": dict(kind=tuple(k for k in TOOLS["query_memory"][1]["properties"]["kind"]["enum"]
                                    if k != "refresh_staleness"), current_dataset_sha256=(), require_registered_dataset=()),
}


def owner_only(name, args):
    return name in _OWNER_ONLY or any(
        (field in args or field in TOOLS[name][1]["required"]) and args.get(field) not in allowed
        for field, allowed in _RESEARCH.get(name, {}).items())


def tool_info(name, research_only):
    description, schema = TOOLS[name]
    if "slots" in schema["properties"]:
        schema = dict(schema, dependentRequired=dict(screen_id=["slots"], slots=["screen_id"]))
    if "symbol_map" in schema["properties"]:
        requires = dict(symbol_map=["path"], unmapped_symbol=["symbol_map"], dedup=["path"])
        if name == "load_market":
            requires.update(option_manifest=["option_quotes"], option_quotes=["option_manifest"],
                            synthetic=["path"], compact_static_features=["path"])
        schema = dict(schema, dependentRequired=requires)
    if not research_only:
        if name == "record_hypothesis":
            description += " Update by hypothesis_id."
        elif name == "record_finding":
            description += " Mark stale with finding_id and reason."
        elif name == "evaluate_holdout":
            schema = dict(schema, required=[*schema["required"], "confirm_consume"])
        elif name == "validate_factor":
            description += " Register with name, expression and optional parameters."
    if research_only and name in _OWNER_ONLY:
        description = "Unavailable in research-only mode. Leave this operation to the owner."
    elif research_only and name in _RESEARCH:
        fields = schema["properties"].copy()
        for key, allowed in _RESEARCH[name].items():
            if allowed:
                fields[key] = _choice(*allowed)
            else:
                del fields[key]
        schema = dict(schema, properties=fields)
        if name == "record_hypothesis":
            schema["required"] = ["action", "title", "statement"]
        elif name == "record_finding":
            schema["required"] = ["action", "summary", "evidence_hashes"]
    return dict(name=name, description=description, inputSchema=schema)


def _strict(schema):
    """Expand shared rule references for validation without publishing duplicate schemas."""
    if schema is _STRATEGY_PUBLIC:
        return _STRATEGY_STRICT
    if schema is _SHARED_PUBLIC:
        return dict(_object(**_RULES), type=["object", "null"])
    if "items" in schema:
        return dict(schema, items=_strict(schema["items"]))
    if "properties" in schema:
        return dict(schema, properties={k: _strict(v) for k, v in schema["properties"].items()})
    return schema


VALIDATORS = {name: _strict(schema) for name, (_, schema) in TOOLS.items()}


class InvalidParams(ValueError):
    pass


def unknown(label, key, fields):
    """Bound both the spelling search and untrusted text returned to the caller."""
    from difflib import get_close_matches
    choices = get_close_matches(key, fields, n=1, cutoff=.79) if len(key) <= 64 else []
    suggestion = f". Did you mean {choices[0]}?" if choices and choices[0] != "confirm_consume" else ""
    token = key if len(key)<=64 and key.isidentifier() else repr(key[:64])
    return InvalidParams(f"unknown {label}{token}{suggestion}")


def validate(value, schema, path="arguments"):
    """Check exactly the schema subset used above. Never coerce JSON booleans to integers."""
    if schema is _STRATEGY_STRICT and isinstance(value,dict):
        if ("factor" in value)==("underlying" in value) or "legs" not in value and value.keys() & _OPTIONS.keys():
            raise InvalidParams(f"{path} needs factor or underlying with option legs")
    if schema is _LEG and isinstance(value,dict):
        if value.get("quantity") == 0:
            raise InvalidParams(f"{path}.quantity must be nonzero")
        if ("contract" in value)==("right" in value):
            raise InvalidParams(f"{path} needs either contract or right with dte")
    if "oneOf" in schema:  # All choices have disjoint JSON types.
        kind = {str:"string",int:"integer",dict:"object",bool:"boolean"}.get(type(value))
        choices = {s["type"]:s for s in schema["oneOf"]}
        schema = choices.get(kind)
        if schema is None:
            raise InvalidParams(f"{path} must be {' or '.join(choices)}")
    kind = schema["type"]
    if isinstance(kind, list) and "null" in kind:
        if value is None:
            return
        kind = next(k for k in kind if k != "null")
    types = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list,
             "number": (float, int)}
    if not isinstance(value, types[kind]) or (type(value) is bool and kind != "boolean"):
        raise InvalidParams(f"{path} must be {kind}")
    if kind == "object":
        fields = schema["properties"]
        for key in schema["required"]:
            if key not in value:
                raise InvalidParams(f"{path}.{key} is required")
        for key, item in value.items():
            if key not in fields:
                raise unknown(f"parameter {path}.", key, fields)
            validate(item, fields[key], f"{path}.{key}")
        if path.endswith(".units"):
            from .options import _units
            try:
                _units(value)
            except ValueError as exc:
                raise ValueError(f"{path} {exc}") from exc
        if schema is _LEG:
            selectors = value.keys() & {"strike_atoms","moneyness_bps","delta"}
            if "contract" in value and (selectors or "dte" in value):
                raise ValueError(f"{path} contract takes quantity only")
            if "right" in value and ("dte" not in value or len(selectors)>1):
                raise ValueError(f"{path} right requires dte and at most one of strike_atoms, moneyness_bps or delta")
    elif kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ValueError(f"{path} requires {schema['minItems']}..{schema['maxItems']} items")
        for i, item in enumerate(value):
            validate(item, schema["items"], f"{path}[{i}]")
    elif "enum" in schema and value not in schema["enum"]:
        from json import dumps
        raise ValueError(f"{path} outside allowed choices {dumps(schema['enum'])}")
    elif "minimum" in schema and value < schema["minimum"] or "maximum" in schema and value > schema["maximum"]:
        upper = f" through {schema['maximum']}" if "maximum" in schema else " or greater"
        raise ValueError(f"{path} outside allowed range, expected {schema['minimum']}{upper}")
    elif "minLength" in schema and len(value) < schema["minLength"]:
        raise ValueError(f"{path} requires at least {schema['minLength']} characters")
    elif "maxLength" in schema and len(value) > schema["maxLength"]:
        raise ValueError(f"{path} allows at most {schema['maxLength']} characters")
