"""On-demand tool examples. This module never opens a workspace or executes a call."""
from ._tool_schema import TOOLS, _ALTERNATIVES, _OWNER_ONLY, _READS, _RULES, tool_info, unknown


def _examples():
    # One synthetic calendar (252 sessions). The first 80 days are the training screen.
    factors = ["cs_rank(-momentum(5))", "cs_rank(-momentum(20))"]
    market = dict(market_id="$market_id")
    screen = dict(market_id="$prefix_id", factors=factors)
    saved = dict(**market, screen_id="$screen_id", slots=[0, 1])
    return {
        "describe_contract": [dict(section="guide", tool="evaluate_batch"), dict(section="dsl")],
        "demo_market": [dict(stocks=24, years=1, seed=42)],
        "load_market": [dict(dataset_sha256="$dataset_sha256"), dict(path="$local_file", persist=False)],
        "inspect_market": [market],
        "slice_market": [dict(**market, start_day=0, end_day=80)],
        "validate_factor": [dict(**market, factors=factors), dict(action="list")],
        "overlay_features": [dict(**market, path="$local_file", persist=False)],
        "factor_analysis": [dict(**screen, horizon=5), dict(market_id="$prefix_id", screen_id="$screen_id")],
        "factor_diagnostics": [dict(**screen, horizons=[1, 5], lags=[1, 5])],
        "evaluate_batch": [dict(**market, strategies=factors, top_k=3, compact=True),
                           dict(**saved, start_day=80, top_k=3, compact=True)],
        "validate": [dict(**saved, train_days=100, test_days=50, top_k=3, preview=True),
                     dict(**market, method="purged_cv", strategies=factors, n_splits=4),
                     dict(**market, selection_id="$selection_id"),
                     dict(**saved, train_days=100, test_days=50, top_k=3)],
        "overfit_audit": [dict(**market, method="both", scope="full", n_blocks=6),
                          dict(**market, finding_id="$finding_id", evidence_hash="$spec_hash")],
        "list_trials": [dict(dataset_sha256="$market_id", scope="full", limit=5),
                        dict(fingerprint="$spec_hash", scope="full")],
        "get_trial": [dict(trial_id="$trial_id")],
        "compare_trials": [dict(trial_ids=["$trial_id", "$other_trial_id"])],
        "attribution": [dict(**market, trial_id="$trial_id")],
        "export_report": [dict(**market, source="attribution", name="$run.html")],
        "record_hypothesis": [dict(action="create", title="Reversal", statement="Does reversal persist after costs?")],
        "record_finding": [dict(action="create", summary="$observation", evidence_hashes=["$spec_hash"])],
        "query_memory": [dict(kind="screens", limit=5), dict(kind="screen", screen_id="$screen_id"),
                         dict(kind="selection", selection_id="$selection_id", fold=0),
                         dict(kind="selection", selection_id="$selection_id", section="screens", limit=20, offset=0),
                         dict(kind="review", hypothesis_id="$hypothesis_id", section="basis"),
                         dict(kind="screen", screen_id="$screen_id", section="compare", horizon=5)],
    }


def guide(name, research_only):
    profile = "research-only" if research_only else "standard"
    if name is None:
        sample = _examples()
        return dict(
            profile=profile, unavailable=list(_OWNER_ONLY) if research_only else [],
            start=[dict(name="list_workspace", arguments={}),
                   dict(name="query_memory", arguments=dict(kind="hypotheses", limit=5)),
                   dict(name="list_holdouts", arguments={})],
            demo=[dict(name=tool, arguments=sample[tool][0])
                  for tool in ("demo_market", "inspect_market", "validate_factor")],
            inputs="Replace $market_id with the active ID returned by demo_market or load_market. Keep at most four active.",
            windows="Use zero-based local [start_day,end_day). Verify seals before slicing. Stop for unknown prefix_end_day or fewer than two days.",
            screen="Check validate_factor on an agreed slice_market training prefix, then factor_diagnostics. Keep screen_id. Read one horizon with query_memory(kind='screen', section='compare').",
            evaluate="Use evaluate_batch or preview a stock walk_forward with validate(preview=true) before writing. Report handoff overlap. Run overfit_audit on the matching scope and window.",
            evidence="Match spec_hash in list_trials. Pass view_id with next_offset. Cite only recorded evidence. Review warnings, audit tier, exclusions and compression.",
            recovery="Follow next only to read. Check records before repeating writes. Never retry a peek or infer consent.",
            help=dict(name="describe_contract", arguments=dict(section="guide", tool="validate")))
    if name not in TOOLS:
        raise unknown("tool ", name, _READS)
    info = tool_info(name, research_only)
    schema = info["inputSchema"]
    result = dict(profile=profile, tool=name, available=not (research_only and name in _OWNER_ONLY),
                  description=info["description"])
    if not result["available"]:
        return result
    result.update(workspace_read_only=name in _READS or research_only and name == "validate_factor",
                  required=schema["required"])
    if name in _ALTERNATIVES:
        result["choose_one"] = list(_ALTERNATIVES[name])
    if "dependentRequired" in schema:
        result["requires"] = schema["dependentRequired"]
    # Keep the common rule table out of each answer. Project the actual enums and
    # numeric/array bounds, including restricted operations in this server profile.
    bounds = {}
    for key, field in schema["properties"].items():
        if key in _RULES:
            result["overrides"] = "See section=rules for flat keys and section=options for strategy legs."
            continue
        if "enum" in field:
            bounds[key] = field["enum"]
        elif "minimum" in field or "maxLength" in field:
            bounds[key] = field
        elif "minItems" in field:
            bounds[key] = dict(minItems=field["minItems"], maxItems=field["maxItems"])
            if "minimum" in field["items"]:
                bounds[key]["items"] = field["items"]
    if bounds:
        result["constraints"] = bounds
    if name in _OWNER_ONLY:
        result["policy"] = "Agree on the window with the owner. Never infer consent or retry a peek."
    else:
        result["examples"] = _examples().get(name, [{}])
        if any("market_id" in example or "screen_id" in example for example in result["examples"]):
            result["inputs"] = ("Replace $ values. Examples assume an unsealed demo $market_id, its [0,80) slice "
                                "$prefix_id and a two-factor $screen_id recorded on that slice.")
    return result
