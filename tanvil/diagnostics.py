"""Forward IC decay, persistence and cross-sectional candidate comparisons."""
from collections.abc import Sequence

import numpy as np

from . import _engine, sdk
from .expr import Factor, _display

_IC = ("horizon", "sessions", "ic", "ic_std", "icir", "rank_ic", "rank_ic_std", "rank_icir",
       "long_short_spread", "monotonicity")


def _periods(name, values):
    if (isinstance(values, (str, bytes, bytearray)) or not isinstance(values, (Sequence, np.ndarray))
            or isinstance(values, np.ndarray) and values.ndim != 1 or not 1 <= len(values) <= 16):
        raise ValueError(f"{name} requires 1..16 integers")
    return sorted({sdk._bounded_integer(name, x, 1, 252) for x in values})


def _info(src, f):
    return dict(factor=_display(f.code) if isinstance(src, Factor) else str(src), digest=f.digest, lookback=f.lookback)


def _provenance(data,inputs):
    tier = "VERIFIED_CAUSAL" if data.price_mode == "raw" else "SINGLE_SERIES_ADJUSTED"
    warnings = list(data.warnings)
    if data.delist_price_atoms is not None and "delist_price_ignored" not in warnings:
        warnings.append("delist_price_ignored")
    return sdk._disclose(dict(dataset_sha256=data.dataset_sha256, audit_tier=tier, warnings=warnings,
                              user_attested_features=sdk._feature_names(inputs), engine_version=_engine.__version__))


def _study_groups(groups, mode):
    groups = sdk._bounded_integer("groups", groups, 5, 10)
    if groups not in (5, 10) or not isinstance(mode, str) or mode not in ("open_to_open", "close_to_close"):
        raise ValueError("invalid groups or return_mode")
    return groups


def _batch(m, factor, factors, controls, groups, horizons, lags, mode):
    if factors is not None and factor is not sdk._DEFAULT_FACTOR:
        raise ValueError("provide factor or factors, not both")
    if factors is None:
        if factor is sdk._DEFAULT_FACTOR:
            factor = "momentum(20)"
        factors = factor if isinstance(factor, (list, tuple)) else [factor]
    if not isinstance(factors, (list, tuple)) or not 1 <= len(factors) <= 32:
        raise ValueError("factors requires 1..32 expressions")
    if controls is None:
        controls = ()
    if not isinstance(controls, (list, tuple)) or len(controls) > 8:
        raise ValueError("controls requires up to 8 reference factors")
    compiled = [m._factor(f) for f in factors]
    refs = [m._factor(f) for f in controls]
    unique = list(dict.fromkeys(compiled))
    programs = [f.code for f in (*unique, *dict.fromkeys(refs))]
    inputs = [op for program in programs for op in program]
    sdk._register(m, inputs)
    rows, matrix = _engine.factor_batch(m.handle, programs, len(unique), groups, horizons, lags, mode)
    index = {f:i for i, f in enumerate(unique)}
    order = [index[f] for f in compiled]

    results = []
    for i, (src, f) in enumerate(zip(factors, compiled)):
        decay, persistence = rows[order[i]]
        item = dict(index=i, **_info(src, f), stability=[])
        metrics = []
        for h, (sessions, ic, rank, strata, spread, mono, residual, stability) in zip(horizons, decay):
            # Duplicate inputs share computation, never mutable result slots.
            if len(unique) < len(compiled):
                stability = {k:v.copy() if isinstance(v, list) else v for k,v in stability.items()}
                if not lags:
                    strata = strata.copy()
            item["stability"].append(stability)
            r = dict(horizon=h, sessions=sessions, ic=ic[1], ic_std=ic[2], icir=ic[3],
                     rank_ic=rank[1], rank_ic_std=rank[2], rank_icir=rank[3],
                     long_short_spread=spread, monotonicity=mono)
            if refs:
                r.update(residual_ic=residual[0], residual_sessions=residual[1])
            if not lags:
                item.update(r, group_returns=strata)
            else:
                metrics.append(r)
        if lags:
            item.update(ic_decay=metrics, autocorrelation=[
                dict(lag=lag, sessions=a[0], pearson=a[1], pearson_std=a[2], spearman=b[1], spearman_std=b[2])
                for lag, (a,b) in zip(lags, persistence)])
        results.append(item)
    return dict(_provenance(m.data,inputs),
                groups=groups, return_mode=mode, results=results, controls=[_info(s,f) for s,f in zip(controls, refs)],
                correlation=[[matrix[i][j][0] for j in order] for i in order],
                correlation_sessions=[[matrix[i][j][1] for j in order] for i in order])


def factor_diagnostics(market, factor=sdk._DEFAULT_FACTOR, *, factors=None, controls=None, horizons=(1, 5, 10, 20),
                       lags=(1, 5, 10, 20), return_mode="close_to_close", groups=10):
    """Return IC decay, stability by horizon and autocorrelation.

    Stability partitions the possible signal dates into up to four equal
    periods, including warm-up. Missing or flat days contribute no rank IC.
    Disjoint holding windows can share endpoints and may remain dependent.
    The leave-one-period-out range describes sensitivity to each period.
    """
    horizons = _periods("horizons", horizons)
    lags = _periods("lags", lags)
    groups = _study_groups(groups, return_mode)
    result = _batch(sdk.prepare_market(market), factor, factors, controls, groups, horizons, lags, return_mode)
    if factors is None and controls is None and not isinstance(factor, (list, tuple)):
        # Keep the single-factor return shape without maintaining a second numerical path.
        row, = result.pop("results")
        for field in ("controls", "correlation", "correlation_sessions"):
            del result[field]
        del row["index"]
        result.update(row)
    return result
