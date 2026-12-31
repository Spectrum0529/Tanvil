"""Bounded, offline diagnostic projections shared by the SDK, MCP and dashboard."""
from collections.abc import Mapping
from math import fsum

from . import _engine
from ._local_json import _atomic_write, encode_json, read_json
from ._workspace import Workspace, _SHA, _workspace_lock
from .report import TIERS


_LIMIT = 2 << 20
_KINDS = ("factor_diagnostics", "factor_analysis", "attribution", "option_study")
_FACTOR = ("factor","digest","lookback","groups","return_mode","user_attested_features")
_SUMMARY = (*_FACTOR, "sessions", "horizon", "ic", "ic_std", "icir", "rank_ic",
            "rank_ic_std", "rank_icir", "group_returns", "long_short_spread", "monotonicity")
_ANALYSIS = (*_SUMMARY, "stability", "dataset_sha256", "engine_version", "audit_tier", "warnings")
_STABILITY = ("horizon", "possible_sessions", "ic_sessions", "rank_ic_sessions", "mean_names",
              "paired_spread_sessions", "paired_spread", "rank_ic_positive_rate", "block_sessions",
              "block_rank_ic", "leave_one_out_min", "leave_one_out_max", "disjoint_rank_ic_sessions")
_TERMS = ("linked_allocation", "linked_selection", "linked_interaction")
_LINKED = ("benchmark", "linking_used", "active_return", "linked_trading_timing", "linked_costs_drag",
           "brinson_residual", "max_daily_residual", "first_return_day", "n_active", "linked_by_group", *_TERMS)


def _fields(row, keys):
    return {k:row[k] for k in keys if k in row}


def replay_fields(data):
    return _fields(data, ("trial_id","trial_key","scope","start_day","end_day","reset_day","has_exact_returns",
                          "returns_sha256","source_sha256","verification_scope","verified",
                          "upstream_pit_verified","source_lineage_verified"))


def attribution_summary(data):
    """Read linked aggregates without materializing the day-by-group atom panels."""
    symbols = sorted((_fields(s, ("symbol","sector","net_pnl_atoms","borrow_fee_atoms"))
                      for s in data["symbols"]), key=lambda row: row["net_pnl_atoms"])
    totals = {"top_losers": sum(s["net_pnl_atoms"] < 0 for s in symbols),
              "top_winners": sum(s["net_pnl_atoms"] > 0 for s in symbols)}
    if hasattr(data, "_brinson_fields"):
        brinson = data._brinson_fields(*_LINKED)
    else:
        brinson = _fields(data.get("brinson") or {}, _LINKED) or None
    if brinson:
        for key in _TERMS:
            if isinstance(brinson.get(key), Mapping):
                brinson[key] = fsum(brinson[key].values())
    fields = _fields(data, ("breakdown",))
    if "trial_key" in data:
        fields.update(replay_fields(data))
    if "option_risk" in data:
        fields["option_risk"] = {k:v for k,v in data["option_risk"].items() if k!="daily"}
    return dict(fields, brinson=brinson, top_losers=[s for s in symbols[:10] if s["net_pnl_atoms"] < 0],
                top_winners=[s for s in reversed(symbols[-10:]) if s["net_pnl_atoms"] > 0],
                truncated_fields={k: n for k, n in totals.items() if n > 10},
                concentration={k:v for k,v in data["concentration"].items() if not k.endswith("_shares")}), symbols


def _factor_fields(data, keys):
    payload = _fields(data, keys)
    if "stability" in data:
        payload["stability"] = [_fields(row, _STABILITY) for row in data["stability"]]
    return payload


def _project(data):
    if "correlation_sessions" in data and data.get("results"):
        payload = _fields(data, ("groups", "return_mode", "user_attested_features", "correlation",
                                 "correlation_sessions"))
        payload["controls"] = [_fields(r, ("factor", "digest", "lookback")) for r in data["controls"]]
        payload["results"] = []
        for r in data["results"]:
            kind, fields = _project(r)
            fields.update(_fields(r, ("index", "digest", "lookback", "residual_ic", "residual_sessions")))
            payload["results"].append(fields)
        return kind, payload
    if "symbols" in data and "concentration" in data:
        payload, _ = attribution_summary(data)
        payload.update(_fields(data, ("group_by","accounting_residual_atoms","net_return","spec_hash")))
        if "trial_key" in data:
            payload.update(_fields(data, ("user_attested_features",)))
        if "daily" in data.get("option_risk",{}):
            payload["portfolio_risk_daily"] = data["option_risk"]["daily"]
        return "attribution", payload
    if "ic_decay" in data and "autocorrelation" in data:
        from .diagnostics import _IC
        payload = _factor_fields(data, _FACTOR)
        payload["ic_decay"] = [_fields(r, (*_IC, "residual_ic", "residual_sessions")) for r in data["ic_decay"]]
        fields = ("lag","sessions","pearson","pearson_std","spearman","spearman_std")
        payload["autocorrelation"] = [_fields(r, fields) for r in data["autocorrelation"]]
        return "factor_diagnostics", payload
    if "outcomes" in data and "underlying_sessions" in data:
        return "option_study", _fields(data, ("score","horizon","observations","valid","coverage","contracts",
            "underlyings","underlying_sessions","outcomes","weighting","denominator","mean_return","sessions",
            "ic","rank_ic","ic_sessions","rank_ic_sessions","group_returns","group_sessions",
            "start_day","signal_end_day","end_day","exclude","fee_atoms","exercise_fee_atoms","filters"))
    if "group_returns" in data and "ic" in data:
        return "factor_analysis", _factor_fields(data, _SUMMARY)
    raise ValueError("expected a Tanvil attribution, option_study, factor_analysis or factor_diagnostics result")


def _validated(doc):
    if (not isinstance(doc, dict) or type(doc.get("schema_version")) is not int or doc["schema_version"] != 1
            or doc.get("kind") not in _KINDS or not isinstance(doc.get("engine_version"),str)
            or not isinstance(doc.get("payload"),dict) or not isinstance(doc.get("warnings"),list)
            or not all(isinstance(w,str) for w in doc["warnings"])
            or "audit_tier" not in doc or doc["audit_tier"] not in (None,*TIERS)
            or "dataset_sha256" not in doc or doc["dataset_sha256"] is not None
            and (not isinstance(doc["dataset_sha256"],str) or not _SHA.fullmatch(doc["dataset_sha256"]))):
        raise ValueError("invalid diagnostic document")
    return doc


def read_diagnostic(path):
    return _validated(read_json(path, _LIMIT))


def save_diagnostic(workspace, name, result, *, dataset_sha256=None, audit_tier=None, warnings=()):
    """Publish a compact diagnostic under workspace/diagnostics and return its absolute path."""
    ws = Workspace(workspace)
    target = ws.diagnostic_path(name)
    raw = _diagnostic_bytes(result,dataset_sha256,audit_tier,warnings)
    with _workspace_lock(ws.root, create=True):
        ws.check()
        return _atomic_write(target,raw)


def _diagnostic_bytes(result,dataset_sha256=None,audit_tier=None,warnings=()):
    data = getattr(result, "_data", result)
    if not isinstance(data, Mapping):
        raise ValueError("expected a Tanvil research result")
    if data.get("engine_version",_engine.__version__) != _engine.__version__:
        raise ValueError("incompatible diagnostic engine version")
    kind, payload = _project(data)
    raw_warnings = data.get("warnings", warnings)
    if any(isinstance(w, (str, bytes, bytearray, Mapping)) for w in (raw_warnings,warnings)):
        raise ValueError("warnings must be a sequence of strings")
    doc = dict(schema_version=1, kind=kind, engine_version=_engine.__version__,
               dataset_sha256=data.get("dataset_sha256",dataset_sha256),
               audit_tier=data.get("audit_tier",audit_tier),
               warnings=list(raw_warnings) if raw_warnings is not None else [], payload=payload)
    raw = _bounded_document(_validated(doc))
    if len(raw)>_LIMIT:
        raise ValueError("oversized JSON file")
    return raw


def _bounded_document(doc):
    payload = doc["payload"]
    daily = payload.get("portfolio_risk_daily")
    if daily is None:
        return encode_json(doc)
    if not isinstance(daily,Mapping) or not isinstance(daily.get("date"),(list,tuple)):
        raise ValueError("invalid daily risk dates")
    n = len(daily["date"])
    if any(not isinstance(v,(list,tuple)) or len(v)!=n for v in daily.values()):
        raise ValueError("unaligned daily risk")
    # Validate even discarded numbers, without materializing a huge JSON string.
    if n<=16384 or sum(len(encode_json(v[i:i+4096]))-2 for v in daily.values()
                       for i in range(0,len(v),4096))<=_LIMIT:
        raw = encode_json(doc)
        if not n or len(raw)<=_LIMIT:
            return raw
    # Only oversized exports lose resolution. Keep aligned dates, extrema and gaps.
    import numpy as np
    from ._render import _risk_points
    keep = {0,n-1}
    for key,values in daily.items():
        if key!="date":
            x = np.asarray(values,dtype=float)
            keep.update(_risk_points(x))
            gaps = np.flatnonzero(~np.isfinite(x))
            keep.update(gaps[::1+len(gaps)//200])
    days = sorted(keep)
    payload["portfolio_risk_days"] = n
    payload["portfolio_risk_daily"] = {k:[v[i] for i in days] for k,v in daily.items()}
    return encode_json(doc)


def export(workspace, name, result, data):
    tier = "VERIFIED_CAUSAL" if data.price_mode == "raw" else "SINGLE_SERIES_ADJUSTED"
    path = save_diagnostic(workspace.root, name, result, dataset_sha256=data.dataset_sha256,
                           audit_tier=tier, warnings=data.warnings)
    return dict(path=path.relative_to(workspace.root).as_posix(), bytes=path.stat().st_size)
