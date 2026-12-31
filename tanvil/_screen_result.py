"""Local half-open bounds include label entry and exit. Observed envelopes cover
qualifying cross sections, which may have gaps and need not have a finite IC.
"""
from hashlib import sha256
import json

import numpy as np

from ._diagnostic_file import _fields, _project
from .diagnostics import _IC
from .report import _plain


def _factor(row):
    item = _fields(row, ("factor", "digest", "lookback"))
    if len(item["factor"]) > 96:
        item.update(factor=item["factor"][:95] + "…", factor_truncated=True)
    return item


def _options(data):
    request = dict(data.pop("filters"), groups=len(data["group_sessions"]))
    for key in ("score", "horizon", "start_day", "signal_end_day", "end_day", "exclude",
                "fee_atoms", "exercise_fee_atoms"):
        request[key] = data.pop(key)
    # Single-element arrays can satisfy SDK string comparisons but would serialize as lists.
    for key in ("score", "risk", "underlying", "right"):
        if isinstance(request[key], np.ndarray):
            request[key] = request[key].item()
    start, end = request["start_day"], request["end_day"]
    # The engine skips the union, resets at its prior end and stops at its next start.
    effective = []
    for a, b in sorted(request["exclude"]):
        a, b = max(start, a), min(end, b)
        if a >= b:
            continue
        if effective and a <= effective[-1][1]:
            effective[-1][1] = max(effective[-1][1], b)
        else:
            effective.append([a, b])
    # A settlement may be published beyond entry + horizon. Samples are optional prefixes.
    return dict(data, request=request, effective_exclude=effective,
                signal_window=[start, request["signal_end_day"]], label_window=[start + 1, end])


def _factors(data, n_days, days):
    controls = [_factor(c) for c in data.get("controls", ())]
    shift = int(data["return_mode"] == "open_to_open")
    slots = []
    for i, row in enumerate(data.get("results", (data,))):
        decay = row.get("ic_decay")
        if decay is None:
            decay = [_fields(row, (*_IC, "group_returns", "residual_sessions", "residual_ic"))]
        for cell in decay:
            delay = shift + cell["horizon"]
            stop = max(0, n_days - delay)
            # A fallback expression can score before its nominal lookback.
            cell.update(signal_window=[0, stop], label_window=[shift, n_days] if stop else [0, 0])
            if days:
                cell.update(observed_signal_window=[days[0], days[-1] + 1],
                            observed_label_window=[days[0] + shift, days[-1] + 1 + delay])
        lags = row.get("autocorrelation", [])
        for item in lags:
            lag = min(n_days, item["lag"])
            item.update(signal_window=[lag, n_days], prior_window=[0, n_days - lag])
        slots.append(dict(_factor(row), index=i, ic_decay=decay, stability=row["stability"], autocorrelation=lags))
    return dict(groups=data["groups"], return_mode=data["return_mode"], controls=controls,
                control_digests=sorted({r["digest"] for r in controls}), slots=slots)


def summarize(kind, result, n_days):
    """Project a successful SDK result before MCP trimming. The caller records request errors."""
    actual, data = _project(result)
    if kind != actual or kind not in ("factor_analysis", "factor_diagnostics", "option_study"):
        raise ValueError("expected a matching factor or option study")
    body = _options(data) if kind == "option_study" else _factors(data, n_days, result.get("signal_days"))
    return _plain(dict(body, n_days=n_days, window_basis="conservative_bounds", upstream_pit_verified=False,
                       audit_tier=result["audit_tier"], warnings=result["warnings"],
                       user_attested_features=result.get("user_attested_features", [])))


def _digest(value):
    raw = json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(",",":"))
    return sha256(raw.encode()).hexdigest()


def result_hash(body):
    """Compare exact scores and settings independently of formula display names."""
    data = body.copy()
    data.pop("programs",None)
    for field in ("slots","controls"):
        if field in data:
            data[field] = [{k:v for k,v in row.items() if k not in ("factor","factor_truncated")} for row in data[field]]
    return _digest(data)


def program(row, item):
    """Restore a frozen primitive program, never a possibly truncated formula label."""
    from .session import _factor
    try:
        digest = item["digest"]
        factor = _factor(tuple(map(tuple,row["programs"][digest])))
        if factor.digest == digest and type(item["lookback"]) is int and factor.lookback == item["lookback"]:
            return factor
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError("corrupt screen program") from exc
    raise ValueError("corrupt screen program")


def recompute(market, row):
    from . import sdk
    from .diagnostics import factor_diagnostics
    body = row["result"]
    if row["kind"]=="option_study":
        from .options import option_study
        return option_study(market,**body["request"])
    factors = [program(row,item) for item in body["slots"]]
    args = dict(groups=body["groups"], return_mode=body["return_mode"])
    if body["batch"]:
        args.update(factors=factors, controls=[program(row,item) for item in body["controls"]])
    else:
        args["factor"], = factors
    first = body["slots"][0]
    periods = [c["horizon"] for c in first["ic_decay"]]
    if row["kind"]=="factor_analysis":
        return sdk.factor_analysis(market,horizon=periods[0],**args)
    return factor_diagnostics(market,horizons=periods,lags=[a["lag"] for a in first["autocorrelation"]],**args)


def profile(kind, body):
    """The checked header stores the two IC axes and lag count, never the score matrix."""
    if kind == "option_study":
        request = dict(body["request"], exclude=tuple(map(tuple, body["effective_exclude"])))
        # The engine disables risk calculation when scoring a quote or an observation.
        if request["score"] in ("spread_bps", "volume", "open_interest"):
            request["risk"] = None
        return [kind], [_digest(request)], 0
    # All batch slots share the same requested periods. Lags only describe persistence.
    first = body["slots"][0]
    settings = (body["control_digests"], body["groups"], body["return_mode"], body["n_days"])
    terms = [_digest((*settings, c["horizon"], c["signal_window"], c["label_window"])) for c in first["ic_decay"]]
    return [r["digest"] for r in body["slots"]], terms, len(first["autocorrelation"])
