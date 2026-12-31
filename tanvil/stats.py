"""Sharpe deflation and combinatorially symmetric validation."""
from functools import lru_cache
from itertools import combinations
from math import comb, erfc, expm1, floor, frexp, fsum, isfinite, log1p, pi, sqrt

import numpy as np

from ._numeric import _finite, _float_input, _integer, exact_sharpe
from .report import ResearchResult, _IDENTITY, provenance

ROOT_252 = sqrt(252)
ROOT_2 = sqrt(2)
_TWO_TRIALS = 1. / sqrt(pi)
_PBO_PLAN_BYTES = 128 * 1024**2
_PANEL_CELLS = 32_768  # A full temporary float panel can occupy at most 256 KiB.
# Recheck a small mean relative to its inputs, then close scores relative
# to each other. Together the two checks cover 64 eps of the input scale.
_RECHECK = 2.**-23


def _midranks(values):
    """Stable midranks along the last axis, including one-ULP chains."""
    order = np.argsort(values, axis=-1, kind="stable")
    sorted_values = np.take_along_axis(values, order, axis=-1)
    from ._stats_precision import tied_ranks
    ranks = tied_ranks(sorted_values)
    result = np.empty_like(ranks)
    np.put_along_axis(result, order, ranks, axis=-1)
    return result


def _winner_ranks(scores, folds, columns):
    # A small set of winners needs only counts. A one-ULP chain must still
    # use the full ranking, including across a power-of-two boundary.
    # Check every sorted adjacency when underflow is observable.
    if np.geterr()["under"] != "ignore":
        return _midranks(scores)[folds, columns]
    if len(columns) > 2*len(scores):
        if (scores == scores[:, :1]).all():
            return np.full(len(columns), (scores.shape[1]-1)*.5)
    elif np.isfinite(scores).all():
        values = scores[folds]
        target = scores[folds, columns, None]
        equal = values == target
        with np.errstate(over="ignore"):
            near = np.abs(values-target) <= 2*np.spacing(np.abs(target))
        if not (near & ~equal).any():
            return (values < target).sum(axis=1) + (equal.sum(axis=1)-1)*.5
    return _midranks(scores)[folds, columns]


def _cdf(x):
    return .5 * erfc(-x / ROOT_2)


def _moment_unit(peak, block=False):
    """Use exact binary units for columns at risk of overflow or underflow when squared."""
    if block or ((peak > 1e100) | ((peak > 0) & (peak < 1e-100))).any():
        return np.ldexp(1., np.frexp(np.maximum(peak, np.finfo(float).tiny))[1]-1)


def _moment_inputs(x, *, block=False):
    peak = np.abs(x).max(axis=0) if x.size <= _PANEL_CELLS else np.maximum(-x.min(axis=0), x.max(axis=0))
    unit = _moment_unit(peak, block)
    if unit is None:
        return x, None
    with np.errstate(under="ignore"):
        return x/unit, unit


def _center(x):
    """Return the mean and centered moments, including nearly constant columns."""
    mean = x.mean(axis=0)
    delta = x-mean
    m2 = np.square(delta).sum(axis=0)
    scale = np.sqrt(m2)
    close = np.abs(mean) > scale / sqrt(len(x)*np.finfo(float).eps)
    if close.any():
        # Center nearly constant columns on an observed value. A rounded
        # sample mean can lie even outside the range of adjacent floats.
        mean = np.where(close, x[0], mean)
        np.subtract(x, mean, out=delta)
        residual = np.where(close, delta.mean(axis=0), 0.)
        mean += residual
        delta -= residual
        m2 = np.square(delta).sum(axis=0)
    return mean, delta, m2


def _sample_sharpe(raw, funding=0.):
    x, unit = _moment_inputs(raw)
    mean, delta, m2 = _center(x)
    sd = np.sqrt(m2/(len(x)-1))
    with np.errstate(over="ignore", under="ignore"):
        rate = funding if unit is None else funding/unit
        excess = mean-rate
        scores = excess/sd
        # Financing can cancel the mean even when the spread is small.
        cancelled = np.abs(excess) < np.maximum(np.sqrt(m2)*_RECHECK, np.abs(rate)/2)
        if cancelled.any():
            from ._stats_precision import cancelled_scores
            scores = cancelled_scores(raw, funding, scores, sd, unit, cancelled)
    return scores, delta, m2, unit


def hac(returns, lag=None, *, reference=None):
    """Return the bar Sharpe, standard error, standardized HAC matrix and lag."""
    x = _float_input(returns)
    if x.ndim != 1 or len(x) < 2 or not np.isfinite(x).all() or x.min() == x.max():
        raise ValueError("HAC requires at least two finite, non-constant returns")
    if reference is not None and not _finite(reference):
        raise ValueError("HAC requires a finite reference")
    score, delta, m2, _ = _sample_sharpe(x)
    cov, lags, _ = _hac(delta, m2, lag)
    value, _, error = _hac_estimates(x, float(score), cov, lags, None if reference is None else float(reference))
    return value, error, cov, lags


def _project_se(cov, reference, n):
    if reference == 0.:
        return sqrt(max(0., float(cov[0, 0])) / n)
    unit = abs(reference) if abs(reference) > 1e100 and cov[1, 1] else 1.
    gradient = np.array([1./unit, -reference/unit/2])
    return unit*sqrt(max(0., float(gradient @ cov @ gradient)) / n)


def _hac_estimates(x, score, cov, lag, reference, funding=0.):
    se = _project_se(cov, score, len(x))
    null = se if reference is None else _project_se(cov, reference, len(x))
    # A near-null projection loses its small residual when the covariance
    # entries are rounded separately. Even one score ULP can exceed its SE.
    if min(se, null) <= sqrt(_RECHECK*max(0., float(cov[0, 0]))/len(x)) or se < abs(score)*_RECHECK:
        from ._stats_precision import projected_hac
        return projected_hac(x, lag, reference, funding)
    return score, se, null


def _hac(delta, m2, lag=None):
    """Use the same centered sample for selection and the HAC projection."""
    n = len(delta)
    lags = min(n - 1, floor(4 * (n / 100)**(2/9))) if lag is None else lag
    lags = _integer(lags, 0, "HAC lag")
    if lags >= n:
        raise ValueError("invalid HAC lag")
    # Project only the selected column. A residual offset in z can
    # dominate the otherwise constant z*z regressor at a large reference.
    residual = fsum(memoryview(delta))/n
    if residual:
        delta = delta-residual
        m2 = np.square(delta).sum()
    z = delta / np.sqrt(m2/n)
    u = np.empty((n, 2))
    u[:, 0], u[:, 1] = z, z*z - 1
    u -= u.sum(axis=0)/n
    cov = u.T @ u
    for k in range(1, lags + 1):
        cross = u[k:].T @ u[:-k]
        cov += (1. - k / (lags + 1)) * (cross + cross.T)
    cov /= n
    return cov, lags, z


@lru_cache(maxsize=4)
def _quadrature(order, start):
    # Golub-Welsch. Group even and odd Legendre degrees to obtain the
    # off-diagonal Jacobi block B. The nodes are +/- singular values of B.
    k = np.arange(1., order)
    b = k / np.sqrt(4*k*k - 1)
    u, s, _ = np.linalg.svd(np.diag(b[::2]) + np.diag(b[1::2], -1))
    nodes = np.concatenate((-s, s[::-1]))
    weights = np.concatenate((u[0], u[0, ::-1]))**2
    # Large trial counts concentrate the transition near sqrt(2 log n).
    # Even the largest finite double has negligible mass beyond 39 sigma.
    width, end = (order/32, 12) if start == 1 else (order/128, 39)
    x = (np.arange(0., end, width)[:, None] + (1 + nodes)*(width/2)).ravel()
    q = np.fromiter(map(erfc, memoryview(x/ROOT_2)), float, len(x)) * .5
    q = q[q > 0]  # erfc can round the final tail to zero
    w = np.tile(weights * (width / weights.sum()), len(x)//order)[:len(q)]
    logs = np.concatenate((np.log1p(-q), np.log(q)))
    return np.concatenate((w, w))*np.exp(start*logs), logs


def expected_max(count, order=64):
    """Expected maximum of standard Gaussians, with the CDF extended to real counts."""
    order = _integer(order, 1, "quadrature order")
    if not _finite(count) or count < 1 or order not in (32, 64):
        raise ValueError("expected_max requires a finite count >= 1 and 32 or 64 quadrature points")
    count = float(count)
    if count == 1:
        return 0.
    if count == 2:
        return _TWO_TRIALS
    # Integrate p^start - p^count for both normal tails. Anchor the refined
    # grid at the last coarse result so rounding cannot reverse the penalty.
    start = 10**6 if count > 10**6 else 1
    base = expected_max(start, order) if start > 1 else 0.
    with np.errstate(under="ignore", over="ignore"):
        weights, logs = _quadrature(order, start)
        value = base - float((weights * np.expm1((count-start)*logs)).sum())
    # Each integrand 1-p**n-(1-p)**n increases concavely in n. The chord
    # through M(2) and M(3) = 1.5*M(2) bounds M from above below 2 and
    # from below on [2, 3]. Beyond 3 monotonicity keeps the lower bound.
    bound = min(count, 3.) * (.5*_TWO_TRIALS)
    return min(value, bound) if count < 2 else max(value, bound)


def _trial_record(row):
    """Promote external scalars before comparing summaries or adding day offsets."""
    changed = {k: float(v) for k, v in row.items() if isinstance(v, np.floating)}
    for field in ("start_day", "end_day", "first_trade_day", "bankruptcy_day",
                  "block_start_day", "last_change_day", "n_obs", "n_active"):
        value = row.get(field)
        minimum = -1 if field == "start_day" else 0
        if value is not None and (type(value) is not int or value < minimum):
            changed[field] = _integer(value, minimum, field)
    return {**row, **changed} if changed else row


def _pool(source):
    if hasattr(source, "_stat_records"):
        rows = source._stat_records()
    elif isinstance(source, ResearchResult):
        rows = source.records
        if pruned := getattr(source, "_pruned_records", None):
            rows = rows + pruned  # Keep integer selectors for completed records stable.
    elif isinstance(source, dict):
        rows = [source]
    elif isinstance(source, (list, tuple)) and (not source or isinstance(source[0], dict)):
        rows = list(source)
    else:
        # One numeric matrix supplies a single user-attested positional clock.
        x = _float_input(source)
        if x.ndim == 1:
            x = x[:, None]
        if x.ndim != 2 or not x.size or not np.isfinite(x).all():
            raise ValueError("provide finite returns as bars by trials or backtest records")
        rows = [{"audit_tier": "EXTERNAL_MATRIX"}] * x.shape[1]
        return rows, "exact", [[i] for i in range(len(rows))], x.copy(order="F")
    rows = [_trial_record(row) for row in rows]
    kinds = {"exact" if r.get("returns_bytes") is not None else
             "blocks" if r.get("return_blocks") is not None else "summary" for r in rows}
    if len(kinds) > 1:
        raise ValueError("cannot mix exact returns, compressed blocks and summary-only trials")
    if len(rows) > 1:
        calendar = rows[0].get("calendar_sha256")
        if (not isinstance(calendar, str) or len(calendar) != 64
                or any(c not in "0123456789abcdef" for c in calendar)
                or any(r.get("calendar_sha256") != calendar for r in rows)):
            raise ValueError("trials require the same verified calendar_sha256 date axis")
        version = rows[0].get("engine_version")
        if (not isinstance(version, str) or not version.strip()
                or any(r.get("engine_version") != version for r in rows)):
            raise ValueError("cannot mix different or missing engine versions")
        if any("start_day" not in r or "end_day" not in r for r in rows):
            raise ValueError("calendar alignment requires start_day and end_day")
    from .session import _key, _check_repeats

    groups = {}
    for i, row in enumerate(rows):
        scope = row.get("scope", "wf_oos" if row.get("experiment_hash") else "full")
        market = tuple(map(row.get, _IDENTITY))
        key = (market, _key(row, scope)) if row.get("spec_hash") or row.get("experiment_hash") else i
        groups.setdefault(key, []).append(i)
    sources = list(groups.values())
    trials = [rows[g[0]] for g in sources]
    for j, group in enumerate(sources):
        if len(group) > 1:
            repeats = [rows[i] for i in group]
            _check_repeats(repeats)
            # Give first-seen warning deduplication a stable source order.
            # Keep the original trial and its positional selectors intact.
            repeats.sort(key=lambda r: (tuple(r.get("market_warnings", ())), tuple(r.get("warnings", ()))))
            trials[j] = {**trials[j], **provenance(repeats)}
    return trials, next(iter(kinds), "summary"), sources, None


def _stat_provenance(rows, warnings):
    result = provenance(rows, (), warnings)
    note = "external_matrix_history_and_signal_timing_are_unverified"
    # Empty pools and mixed native markets also receive the conservative tier.
    if (result["audit_tier"] == "EXTERNAL_MATRIX" and note not in result["warnings"]
            and any(r.get("audit_tier", "EXTERNAL_MATRIX") == "EXTERNAL_MATRIX" for r in rows)):
        result["warnings"].append(note)
    return result


def _pbo_returns(row):
    raw = row["returns_bytes"]
    x = np.frombuffer(raw, "<f8") if isinstance(raw, bytes) else _float_input(raw)
    if x.ndim != 1:
        raise ValueError("each trial must provide one-dimensional returns")
    if row.get("bankrupt"):
        start = row.get("start_day", -1) + 1
        end = row.get("end_day", start + len(x))
        day = row.get("bankruptcy_day")
        if not len(x) and day == start - 1:
            # No invested capital at the baseline: there is no realized loss to pad.
            return x
        index = len(x) - 1 if day is None else day - start
        if not 0 <= index < len(x) or end - start < len(x):
            raise ValueError("invalid bankruptcy return interval")
        padded = np.zeros(end - start)
        padded[:index] = x[:index]
        padded[index] = -1.
        return padded
    return x


def _aligned(rows, kind, matrix, *, bankruptcy=False, blocks=None):
    """Use the same active clock and candidate filter for raw and packed returns."""
    empty = np.empty((0, 0))
    if matrix is not None:
        dropped = len(matrix) % blocks if blocks else 0
        v = matrix[dropped:]
        kept = (v.min(axis=0) != v.max(axis=0)).nonzero()[0].tolist() if len(v) else []
        return (v if len(kept) == len(rows) else v[:, kept]), kept, 0, len(matrix), dropped

    def active_start(row, first, end):
        # A missing field leaves the supplied clock intact. An explicit None
        # means no trade, even when weekend interest makes returns vary.
        trade = row.get("first_trade_day", first)
        if trade is None:
            return None
        active = max(first, trade)
        return active if end - active >= 2 else None

    if kind == "summary":
        from ._stats_packed import summary_trials
        return empty, summary_trials(rows, active_start), None, None, 0

    if kind == "blocks":
        from ._stats_packed import block_record, block_varies

    def varies(row, data, first, left, right):
        if right-left < 2:
            return False
        if kind == "exact":
            v = data[left-first:right-first]
            # Different endpoints prove variation after the full finiteness check.
            return v[0] != v[-1] or v.min() != v.max()
        return block_varies(row, data, first, left, right)

    series = {}
    for i, row in enumerate(rows):
        failed = row.get("bankrupt")
        if (failed and not bankruptcy) or (not failed and row.get("n_active", row.get("n_obs", 2)) < 2):
            continue
        first = row.get("start_day", -1) + 1
        if kind == "exact":
            data = _pbo_returns(row)
            if not np.isfinite(data).all():
                raise ValueError("returns must be finite")
            end = first + len(data)
        else:
            first, end, data = block_record(row)
        if failed and end == first and row.get("bankruptcy_day") == first-1:
            continue
        if first != row.get("start_day", first-1)+1 or end != row.get("end_day", end):
            raise ValueError("returns do not cover declared calendar interval")
        active = first if failed else active_start(row, first, end)
        if active is not None and varies(row, data, first, active, end):
            series[i] = first, active, end, data
    if not series:
        return empty, [], None, None, 0
    failures = [rows[i].get("bankruptcy_day") for i in series if rows[i].get("bankrupt")]
    left = max(first if failures else active for first, active, _, _ in series.values())
    right = min(end for _, _, end, _ in series.values())
    if any(day is None for day in failures):
        raise ValueError("bankruptcy requires a calendar day")
    if any(not left <= day < right for day in failures):
        raise ValueError("bankruptcy outside shared return period")
    if right-left < 2:
        raise ValueError("trials have fewer than two shared active returns")
    dropped = (right-left) % blocks if blocks and not failures else 0
    begin = left + dropped
    kept, columns = [], []
    for i, (first, active, end, data) in series.items():
        # Keep the bankruptcy day in the scoring clock, but cash interest
        # before a normal strategy's first trade cannot qualify it for entry.
        observed = max(begin, active)
        if (active != observed or end != right) and not varies(rows[i], data, first, observed, right):
            continue
        if kind == "exact":
            columns.append(data[begin-first:right-first])
        kept.append(i)
    return np.asarray(columns).T if columns else empty, kept, left, right, dropped


def _mean_correlation(u):
    count = u.shape[1]
    return float((np.square(u.sum(axis=1)).sum() - count) / (count * (count - 1)))


def _contenders(scores):
    if len(scores) < 2:
        return ()
    peak = float(scores.max())
    if not peak:
        return ()
    near = (scores >= peak-abs(peak)*_RECHECK).nonzero()[0]
    return near if len(near) > 1 else ()


def _dependence(u, scores, raw):
    count = u.shape[1]
    if count == 1:
        return 1., 1, 1., scores, None
    z = u if count <= len(u) else u.T
    gram = z.T @ z
    participation = min(count, count**2 / float(np.square(gram).sum()))
    avg = _mean_correlation(u)
    if count > 512:
        return participation, None, avg, None, None
    distance = np.maximum(0., 1. - (gram if count <= len(u) else u.T @ u))
    np.fill_diagonal(distance, np.inf)
    groups = [[i] for i in range(count)]
    margin = 4*(len(u)+count+8)*np.finfo(float).eps
    centroid = scores.copy()
    boundary = None
    while True:
        i, j = divmod(int(distance.argmin()), count)
        if distance[i, j] > .25+margin:
            break
        if distance[i, j] >= .25-margin:
            if boundary is None:
                from ._stats_precision import linkage_candidates
                boundary = linkage_candidates(raw, groups, distance, margin)
            pair = next(boundary, None)
            if pair is None:
                break
            i, j = pair
        a, b = len(groups[i]), len(groups[j])
        distance[i] = distance[:, i] = (a*distance[i] + b*distance[j]) / (a+b)
        distance[j] = distance[:, j] = np.inf
        distance[i, i] = np.inf
        centroid[i] += (centroid[j]-centroid[i]) * (b/(a+b))
        groups[i].extend(groups[j])
        groups[j].clear()
    live = [i for i, group in enumerate(groups) if group]
    return participation, len(live), avg, centroid[live], groups


def _score(sr, threshold, se):
    if se > 0:
        gap = sr-threshold
        if not isfinite(gap) and se >= 2:
            # Overflow here requires two integral floats. Divide their exact
            # difference once. For smaller SE the normal tail already vanishes.
            a, b = se.as_integer_ratio()
            return _cdf((int(sr) - int(threshold))*b/a)
        return _cdf(gap/se)
    return float(sr > threshold) if sr != threshold else .5


def _threshold(reference, error, penalty):
    value = reference + error*penalty
    if isfinite(value):
        return value
    # A negative benchmark can offset a product larger than binary64.
    from fractions import Fraction
    try:
        return float(Fraction(reference) + Fraction(error)*Fraction(penalty))
    except (OverflowError, ValueError):
        raise ValueError("adjusted Sharpe threshold exceeds floating-point range") from None


def _stat_result(source, rows, title, data):
    result = ResearchResult(title, data)
    if hasattr(source, "_stat_records") and hasattr(source, "_audit"):
        return source._audit(result, rows)
    return result


def deflated_sharpe(source, *, trial=None, benchmark_sharpe=0., risk_free_rate=0., prior_trials=0):
    """Deflate an annual Sharpe on the common active bar clock, exposing both thresholds."""
    if trial is not None and not isinstance(trial, str):
        trial = _integer(trial, 0, "trial", np.iinfo(np.intp).max)
    if not all(map(_finite, (benchmark_sharpe, risk_free_rate, prior_trials))) or prior_trials < 0 or risk_free_rate <= -1:
        raise ValueError("invalid Sharpe benchmark, risk-free rate or prior trial count")
    # A NumPy scalar can narrow even a Python int on addition. Preserve
    # integer counts exactly and allow fractional independent-trial estimates.
    prior_trials = int(prior_trials) if isinstance(prior_trials, (int, np.integer)) else float(prior_trials)
    risk_free_rate = float(risk_free_rate)
    rows, kind, sources, matrix = _pool(source)
    warnings = []
    compressed = kind == "blocks"
    x, retained, start, end, _ = _aligned(rows, kind, matrix)
    ref = float(benchmark_sharpe) / ROOT_252
    risk_free_bar = expm1(log1p(risk_free_rate)/252)
    lag, covariance, autocorrelation = None, None, None
    unavailable = refined = None
    eligible = [j for j, i in enumerate(retained) if trial is None or trial in sources[i]
                or trial in (rows[i].get("spec_hash"), rows[i].get("experiment_hash"))]
    if x.size:
        selected, centered, m2, unit = _sample_sharpe(x, risk_free_bar)
        if unit is not None and np.max(np.abs(selected)) > np.finfo(float).max/ROOT_252:
            raise ValueError("annualized Sharpe exceeds floating-point range")
        if not eligible:
            raise ValueError("trial was unavailable or excluded as degenerate")
        near = _contenders(selected)
        if len(near):
            from ._stats_precision import refine_sharpes
            refine_sharpes(x, risk_free_bar, selected, near)
        j = max((selected[j], j) for j in eligible)[1]
        n_obs = len(x)
        cov, lag, z = _hac(centered[:, j], m2[j])
        sr, se, null_se = _hac_estimates(x[:, j], float(selected[j]), cov, lag, ref, risk_free_bar)
        selected[j] = sr
        covariance = cov.tolist()
        squared = z*z
        skew = float((squared*z).sum()/n_obs)
        kurt = max(float((squared*squared).sum()/n_obs), skew*skew + 1)
        autocorrelation = float((z[1:] @ z[:-1])/len(z))
        centered /= np.sqrt(m2)
        participation, clusters, avg, centroids, groups = _dependence(centered, selected, x)
        n_eff = max(participation, clusters or 1) + prior_trials
        cluster_var = 0.
        if centroids is not None and len(centroids) > 1:
            values, scale = _moment_inputs(centroids) if unit is not None and risk_free_bar else (centroids, None)
            cluster_var = float(np.var(values, ddof=1))
            if scale is not None:
                cluster_var = cluster_var * float(scale) * float(scale)
            # Distinct observations can share the same rounded Sharpe, even
            # after centering the cluster scores on a nearby value.
            if not isfinite(cluster_var) or sqrt(cluster_var) < _RECHECK*float(np.abs(selected).max()):
                from ._stats_precision import cluster_moments
                refined = cluster_moments(x, j, groups, risk_free_bar)
                cluster_var = float(refined)
        index = retained[j]
        if clusters is None:
            warnings.append("large_trial_pool_uses_exact_participation_rate_without_average_linkage_clustering")
        if lag and abs(autocorrelation) >= .1:
            warnings.append("serial_correlation_lo_annualization_warning")
    else:
        sr = index = None
        n_obs = end-start if start is not None else None
        if not eligible:
            unavailable = "selected_trial_excluded" if retained else "no_eligible_trials"
        elif kind == "summary" and risk_free_rate:
            unavailable = "risk_free_rate_unavailable_for_summary_only_inputs"
        else:
            from ._stats_packed import stored_sharpe
            sr, index, n_obs, unavailable = stored_sharpe(
                rows, [retained[j] for j in eligible], start, end, risk_free_bar, warnings)
        if unavailable is None:
            row = rows[index]
            skew, kurt = row.get("skewness", 0.), row.get("kurtosis", 3.)
            if not _finite(skew) or not _finite(kurt):
                raise ValueError("summary moments must be finite")
            from ._stats_precision import projected_iid
            se, null_se = (projected_iid(skew, kurt, value, n_obs) for value in (sr, ref))
            n_eff, participation, clusters, avg = len(retained) + prior_trials, None, None, None
            cluster_var = 0.
            warnings.append("summary_only_iid_moments_and_independent_trial_bound")

    # All columns of a numeric matrix share a single provenance record.
    metadata = rows if matrix is None else rows[:1]
    cash_rates = {(row.get("config") or {}).get("cash_rate_bps", 0) for row in metadata}
    if any(cash_rates) and sr is not None:
        if len(cash_rates) != 1 or abs(next(iter(cash_rates)) / 10_000 - risk_free_rate) > 1e-12:
            warnings.append("risk_free_rate_mismatch_with_ledger_cash_rate")
    elif risk_free_rate and sr is not None:
        warnings.append("risk_free_adjusted_statistics_while_ledger_cash_earns_zero")
    if unavailable:
        warnings.append(unavailable)
    row = rows[index] if index is not None else {}
    result = _stat_provenance(metadata, warnings)
    result.update(trial=None if index is None else sources[index][0], trial_spec_hash=row.get("spec_hash"),
                  trial_experiment_hash=row.get("experiment_hash"), n_raw=len(rows), n_obs=n_obs,
                  common_start_day=start, common_end_day=end, sr_bar=sr, sharpe_annualized=None if sr is None else sr*ROOT_252,
                  degraded_by_compression=compressed, n_degenerate_excluded=len(rows)-len(retained))
    if unavailable:
        result.update(dsr=None, dsr_null=None, psr=None, n_eff=None)
    else:
        emax = expected_max(n_eff)
        null_star = _threshold(ref, null_se, emax)
        error = max(null_se, sqrt(cluster_var))
        cluster_star = _threshold(ref, error, emax)
        # A rounded threshold can swallow the whole adjustment, or lose
        # the small difference that determines the tail probability.
        # The gap cutoff is at least 64 SE when the SE check passes.
        if emax and max(se, min(abs(sr-null_star), abs(sr-cluster_star))/64) < _RECHECK*max(abs(sr), abs(ref)):
            from ._stats_precision import adjusted_scores, cluster_moments
            if refined is None and clusters and clusters > 1:
                refined = cluster_moments(x, j, groups, risk_free_bar)
                cluster_var = float(refined)
            null_star, dsr_null, cluster_star, dsr = adjusted_scores(
                sr, ref, se, null_se, emax, refined, n_eff)
        else:
            dsr, dsr_null = _score(sr, cluster_star, se), _score(sr, null_star, se)
        verified = result["audit_tier"] == "VERIFIED_CAUSAL" and "execution" not in result["causal_scope"]
        result.update(verified=verified, dsr=dsr, dsr_null=dsr_null, psr=_score(sr, ref, se), n_eff=n_eff,
                      se_hac=se, se_null=null_se, lag_l=lag, hac_covariance=covariance,
                      participation_rate=participation, average_linkage_clusters=clusters, mean_correlation=avg,
                      cluster_variance=cluster_var, expected_max=emax, sr_star_null=null_star, sr_star_cluster=cluster_star,
                      skewness_population=skew, kurtosis_population=kurt, autocorrelation_lag1=autocorrelation)
    return _stat_result(source, rows, "Deflated Sharpe", result)


dsr = deflated_sharpe


def _combinations(n, limit, seed, count):
    if limit is None or limit >= count:
        return list(combinations(range(n), n // 2)), count, False
    rng = np.random.default_rng(seed)
    if count <= 100_000:
        draws = rng.choice(count, limit, replace=False)
        needed = set(draws)
        selected = {i: row for i, row in enumerate(combinations(range(n), n // 2)) if i in needed}
        return [selected[i] for i in draws], count, True
    sampled = set()
    while len(sampled) < limit:
        sampled.add(tuple(sorted(rng.choice(n, n // 2, replace=False).tolist())))
    return sorted(sampled), count, True


def _blocks(x, n):
    # Keep square and product scratch local to one block on large panels.
    # Bankruptcy can also require an uneven last block.
    if x.size > _PANEL_CELLS or len(x)%n:
        return np.array_split(x, n)
    return x.reshape(n, -1, x.shape[1])


def _block_batches(x, n):
    """Group adjacent equal-length blocks without padding or reordering days."""
    days, extra = divmod(len(x), n)
    cut = extra * (days + 1)
    for panel, width in ((x[:cut], days+1), (x[cut:], days)):
        if not len(panel):
            continue
        rows = panel.reshape(-1, width, x.shape[1])
        count = max(1, _PANEL_CELLS // (width*x.shape[1]))
        for start in range(0, len(rows), count):
            yield rows[start:start+count]


def _moments(x, scaled=False):
    if scaled:
        x, unit = _moment_inputs(x, block=True)
    # Store the mean in two pieces to preserve sub-ULP shifts around a large level.
    anchor = x[0]
    # Keep the reduction axis contiguous for long series in either input layout.
    delta = np.subtract(x, anchor, order="F" if len(x) > 64 else "K")
    shift = delta.mean(axis=0)
    delta -= shift
    np.square(delta, out=delta)
    parts = (np.full(anchor.shape, len(x)), anchor, shift, delta.sum(axis=0))
    return np.stack((*parts, unit) if scaled else parts, axis=-2)


def _combine(count, anchor, shift, m2=None, *, origin=None):
    """Merge centered block moments along axis 0 by within/between group variance."""
    total = count.sum(axis=0)
    if origin is None:
        origin = np.take_along_axis(anchor, (count > 0).argmax(axis=0)[None], axis=0)[0]
    # Above 64 terms the linear error bound exceeds _RECHECK**2.
    offsets = np.subtract(anchor, origin, order="F" if len(count) > 64 else "K")
    offsets += shift
    center = (count*offsets).sum(axis=0)/total
    spread = None
    if m2 is not None:
        # Preserve promotion of compressed float16/32 moments before reuse.
        offsets = offsets - center
        np.square(offsets, out=offsets)
        offsets *= count
        offsets += m2
        spread = offsets.sum(axis=0)
    return total, origin, center, spread


def _exact_sums(x):
    """Can every subset sum be formed exactly in binary64, in any order?"""
    # Allow enough bits for all observations to have the same sign. Every
    # partial sum then has an integer coefficient of at most 53 bits.
    _, exponent = np.frexp(max(-x.min(), x.max()))
    step = 2.**(int(exponent)+(len(x)-1).bit_length()-53)
    rows = max(1, _PANEL_CELLS//x.shape[1])
    return all(not np.fmod(x[i:i+rows], step).any() for i in range(0, len(x), rows))


def _compact_totals(x, trims, squared):
    """Exact sums and optional square sums from short signed binary digits."""
    n = x.shape[1]
    # Every partial sum of at most n digits (or n digit products) must
    # fit an int64. Recombine the digits with unbounded Python integers.
    k = (63-(n-1).bit_length())//(2 if squared else 1)
    exponent = frexp(np.abs(x).max())[1]
    if exponent > k:
        return  # Never scale down and risk discarding subnormal bits.
    step = 1 << k
    residual = np.ldexp(x, k-exponent)
    parts = []
    for _ in range(6):
        digit = residual.astype(np.int64)
        parts.append(digit)
        if len(parts) >= 2 and (residual == digit).all():
            break
        residual = (residual-digit)*step
    else:
        return  # Recompute the column in full binary64 units.

    digits = np.array(parts).swapaxes(0, 1)
    weights = np.array([step**i for i in reversed(range(len(parts)))], dtype=object)
    sums, squares = {}, {}
    for t in dict.fromkeys(trims):
        if t[0]+t[1] == 1 and (0, 0) in sums:
            # Remove one exact endpoint without reducing the whole block again.
            edge = digits[:, :, 0 if t[0] else -1] @ weights
            sums[t] = sums[0, 0]-edge
            if squared:
                squares[t] = squares[0, 0]-edge*edge
            continue
        z = digits[:, :, t[0]:n-t[1]]
        sums[t] = z.sum(axis=2) @ weights
        if squared:
            squares[t] = (z @ z.swapaxes(1, 2)) @ weights @ weights
    return (np.array([sums[t] for t in trims]),
            np.array([squares[t] for t in trims]) if squared else None, len(parts)*k-exponent)


def _cscv_inputs(x, rows, bounds, purge, embargo, used, scaled=False, *, mean_only=False):
    # Indexed by OOS neighbors: bit 0 follows OOS, bit 1 precedes OOS.
    trims = ((0, 0), (embargo, 0), (0, purge), (embargo, purge))
    n = len(bounds) - 1
    if bounds[-1] - bounds[-2] <= purge + embargo:
        raise ValueError("blocks are too short after purge and embargo")
    if x.size:
        # Every trim retains this bar. Scan for tiny returns only if a
        # whole block could live below the safe range for squared moments.
        if not scaled and np.min(np.abs(x[bounds[:-1]+embargo])) < 1e-100:
            scaled = np.any((x < 1e-100) & (x > -1e-100) & (x != 0))
        blocks = _blocks(x, n)
        def trim(b, t):
            return b[t[0]:len(b)-t[1]]

        exact = mean_only and not scaled and _exact_sums(x)
        def prepare(b, t):
            values = trim(b, t)
            if not exact:
                return _moments(values, scaled)
            sums = values.sum(axis=0)
            return np.stack((np.full_like(sums, len(values)), sums), axis=-2)

        if isinstance(blocks, np.ndarray):
            days = blocks.swapaxes(0, 1)
            unique = {t: prepare(days, t) for t in set(trims)}
        else:
            batches = [b.swapaxes(0, 1) for b in _block_batches(x, n)]
            unique = {t: np.concatenate([prepare(b, t) for b in batches]) for t in set(trims)}
        raw = unique[0, 0]
        variants = np.broadcast_to(raw, (4, *raw.shape)) if len(unique) == 1 else np.stack([unique[t] for t in trims])
        if exact:
            return variants, None

        # Moment preparation observes the whole panel. The exact replay
        # below only needs a bounded slice of one selected trial at a time.
        if len(x) <= _PANEL_CELLS//6 and len(x) % n == 0:
            blocks = x.reshape(n, -1, x.shape[1])
        elif isinstance(blocks, np.ndarray):
            blocks = list(blocks)

        def totals(j):
            # Ordinary Sharpe folds use compact integer moments. Off-grid
            # means, irregular blocks and extreme ranges share the replay path.
            if not mean_only and isinstance(blocks, np.ndarray):
                fast = _compact_totals(blocks[:, :, j], trims, True)
                if fast is not None:
                    return fast
            from ._stats_precision import block_totals
            return block_totals(blocks, trims, j, not mean_only)

    else:
        from ._stats_packed import block_inputs
        variants, totals = block_inputs(rows, bounds, trims, used, not mean_only)
        raw = variants[0]

    # Consecutive split batches visit the same trials in column order.
    # Keep a bounded prefix instead of evicting it on every long scan.
    capacity = max(1, min(128, 4096//n))
    memo = {}
    def cached(j, value=None):
        if j in memo:
            return memo[j]
        if value is None:
            value = totals(j)
        if len(memo) < capacity:
            memo[j] = value
        return value

    # Limit both digit buffers and their Gram matrices. A group whose
    # exponent span is too large is retried one column at a time.
    width = 1
    if x.size and isinstance(blocks, np.ndarray):
        width = _PANEL_CELLS//(12*(len(x)+6*n))

    def gather(columns):
        if not isinstance(columns, np.ndarray):
            return cached(columns)

        prepared = {}
        if width > 1:
            pending = [j for j in columns if j not in memo]
            for start in range(0, len(pending)-1, width):
                group = pending[start:start+width]
                data = x[:, group].T.reshape(-1, blocks.shape[1])
                packed = _compact_totals(data, trims, not mean_only)
                if packed is not None:
                    sums, squares, bits = packed
                    for i, j in enumerate(group):
                        cells = slice(i*n, (i+1)*n)
                        prepared[j] = sums[:, cells], None if mean_only else squares[:, cells], bits
        return zip(*(cached(j, prepared.get(j)) for j in columns))

    @lru_cache(maxsize=1)
    def aliases():
        from ._stats_precision import identical_columns
        return identical_columns(x, rows)

    limit = (np.abs(raw[:, 1]) + np.sqrt(raw[:, 3])).max(axis=0) * _RECHECK
    return variants, (limit, gather, aliases)


def _close_scores(scores):
    # A change in reduction order can split a mathematical tie. This
    # window only triggers recomputation, never a wider ranking tolerance.
    ordered = np.sort(scores, axis=1)
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        return np.diff(ordered, axis=1) < np.abs(ordered[:, 1:])*_RECHECK


def _repair_scores(scores, count, totals, indices, trims, metric, aliases, chosen, replay, plan):
    """Round published winners and close contenders from exact block totals."""
    values, affected = scores, chosen
    near = _close_scores(values)
    unique = None

    def sharpe(n, total, squares):
        return exact_sharpe(n, total, n*squares-total*total, 252)

    if near.any() or np.count_nonzero(chosen) > len(scores):
        sharpe = lru_cache(maxsize=512)(sharpe)
        originals = aliases()
        unique = np.flatnonzero(np.bincount(originals))
        if len(unique) < len(originals):
            values = scores[:, unique]
            near = _close_scores(values)
            affected = chosen[:, unique]

    if near.any():
        close = np.zeros_like(values, dtype=bool)
        close[:, :-1] = near
        close[:, 1:] |= near
        if not close.all():
            order = np.argsort(values, axis=1)
            np.put_along_axis(close, order, close.copy(), axis=1)
        affected = affected | close

    if replay is not None:
        rows, columns = np.nonzero(affected)
        if unique is not None:
            columns = unique[columns]
        # Each trial has four possible edge trims for every block.
        keys = plan[rows] + (8*indices.shape[1])*columns[:, None]
        scores[rows, columns] = np.frombuffer(replay.scores(keys.astype("<u4").tobytes()), "<f8")
        if values is not scores:
            scores[:] = scores[:, originals]
        return

    edges = np.broadcast_to(trims, indices.shape)
    selected = np.flatnonzero(affected.any(axis=0))
    # Bound the fold gathers and four exact trim tables for each column.
    width = max(1, _PANEL_CELLS//(8*(len(scores)+8)*indices.shape[1]))
    for start in range(0, len(selected), width):
        group = selected[start:start+width]
        k, rows = np.nonzero(affected[:, group].T)
        columns = group if unique is None else unique[group]
        sums, squares, bits = totals(columns)
        blocks = k[:, None], edges[rows], indices[rows]
        sums = np.asarray(sums)[blocks].sum(axis=1)
        n = count[rows, 0].astype(int)
        if metric == "mean":
            score = sums/(n.astype(object) << np.asarray(bits)[k])
        else:
            squares = np.asarray(squares)[blocks].sum(axis=1)
            score = list(map(sharpe, n.tolist(), sums, squares))
        scores[rows, columns[k]] = score
    if values is not scores:
        scores[:] = scores[:, originals]


def _fold_scores(variants, indices, trims, metric, recheck, winners=None, replay=None):
    if recheck is None:
        # The only rounding is the final division. Equal sums remain tied.
        counts = variants[trims, indices, 0, :1].sum(axis=1)
        return variants[trims, indices, 1].sum(axis=1)/counts
    scaled = variants.shape[2] == 5
    plan = unit = None
    if replay is not None:
        plan = (4*indices + trims).astype("<u4")
        raw = replay.combine(variants.astype("<f8", copy=False).tobytes(), plan.tobytes())
        merged = np.frombuffer(raw, "<f8").reshape(len(indices), -1)
        count = merged[:, :1]
        end = 1 + variants.shape[-1]
        mean = merged[:, 1:end].copy()
        m2 = None if metric == "mean" else merged[:, end:]
    else:
        moments = slice(1, 3 if metric == "mean" else 4)
        # Gather block first so reductions visit contiguous split rows.
        edges = np.asarray(trims).T
        parts = variants[edges, indices.T, moments].transpose(2, 0, 1, 3)
        if scaled:
            from ._stats_precision import scale_folds
            unit = scale_folds(parts, variants, indices, trims, metric)
        count = variants[edges, indices.T, 0, :1]
        count, anchor, shift, m2 = _combine(count, *parts, origin=parts[0, 0])
        mean = anchor+shift
    limit, totals, aliases = recheck
    suspect = np.abs(mean) < limit
    if scaled and m2 is None:
        # Rescaling can round an exact halfway mean to opposite neighbours
        # for two permutations. Recover its last bit from the block sums.
        with np.errstate(under="ignore"):
            mean *= unit
        suspect |= np.abs(mean) <= np.finfo(float).tiny
    force = None
    if suspect.any():
        from ._stats_precision import repair_means
        force = repair_means(mean, count, m2, unit, suspect, totals, variants, trims, indices, aliases)
    if metric == "sharpe":
        sd = np.sqrt(m2/(count-1))
        # Rank nonzero constant folds by the signed zero-volatility limit.
        limit = np.where(mean == 0., 0., np.copysign(np.inf, mean))
        with np.errstate(under="ignore"):
            daily = np.divide(mean, sd, out=limit, where=sd > 0)
        # Annualization can magnify the rounding of a subnormal daily
        # ratio into a spurious rank difference, even for identical folds.
        tiny = (np.abs(daily) < np.finfo(float).tiny) & (mean != 0.)
        if tiny.any():
            force = tiny if force is None else force | tiny
        mean = daily*ROOT_252
    # A losing strategy must not determine the precision of the winning
    # series. Reuse exactly the same IS winners on the holdout side.
    chosen = mean == mean.max(axis=1, keepdims=True) if winners is None else winners
    if metric == "sharpe" and not scaled:
        # Constant folds already have their exact signed limit or zero.
        chosen = chosen & (m2 > 0.)
    if force is not None:
        chosen = chosen | force
    _repair_scores(mean, count, totals, indices, trims, metric, aliases, chosen, replay, plan)
    return mean


def _normal_product(factors, axis):
    """Consume a temporary factor array, rejecting non-normal intermediate products."""
    zero = (factors == 0.).any(axis=axis)
    path = np.cumprod(factors, axis=axis, out=factors)
    last = np.moveaxis(path, axis, 0)[-1].copy()
    # Overflow cannot recover a finite final product. Underflow can.
    np.abs(path, out=path)
    last[~np.isfinite(last) | (path.min(axis=axis) < np.finfo(float).tiny)] = np.nan
    # A genuine zero dominates overflow and underflow elsewhere in the path.
    last[zero] = 0.
    return last


def _exact_losses(x, n):
    blocks = _blocks(x, n)
    def products(b):
        # Every prefix stays between .75**2048 and 1.25**2048. The
        # near-one check below still decides when to replay exactly.
        if b.shape[-2] <= 2048 and b.min() >= -.25 and b.max() <= .25:
            return (1. + b).prod(axis=-2)
        return _normal_product(1. + b, -2)

    with np.errstate(over="ignore", under="ignore", invalid="ignore"):
        gross = (products(blocks) if isinstance(blocks, np.ndarray) else
                 np.concatenate([products(b) for b in _block_batches(x, n)]))
    # At most 3*N normal rounded additions/multiplications per path. Near
    # one, 8*N*eps bounds their relative error. A non-normal intermediate
    # product or a final result in the uncertainty interval needs exact sign.
    margin = 8 * len(x) * np.finfo(float).eps

    def losses(outside, folds, columns, counts):
        indices = outside[folds]
        with np.errstate(over="ignore", under="ignore", invalid="ignore"):
            product = _normal_product(gross[indices, columns[:, None]], 1)
        loss = product < 1.
        certain = (product <= 0) | ((np.abs(product-1.) > margin) & (margin < .25))
        for j in np.flatnonzero(~certain):
            from ._stats_precision import compound_loss
            loss[j] = compound_loss(blocks, indices[j], columns[j])
        return np.bincount(folds, weights=loss, minlength=len(counts)) / counts

    return losses


def _finite_mean(values):
    """Keep small residuals of cancelling scores, even if the sum itself overflows."""
    try:
        return fsum(values)/len(values)
    except OverflowError:
        from fractions import Fraction
        return float(sum(map(Fraction, values))/len(values))


def _median(values):
    lo, hi = (len(values)-1)//2, len(values)//2
    return _finite_mean(np.partition(values, (lo,hi))[lo:hi+1])


def _quantiles(values, q):
    # The finite sample is one-dimensional. Select adjacent ranks in place.
    rank = (len(values)-1)*q
    lo = rank.astype(int)
    if not isfinite(float(values.max())-float(values.min())):
        hi = np.ceil(rank).astype(int)
        values.partition(np.concatenate((lo, hi)))
        weight = rank-lo
        return (1-weight)*values[lo] + weight*values[hi]
    # Match NumPy linear interpolation, including its upper endpoint and
    # rounding from the nearer observation.
    hi = lo+1
    top = hi == len(values)
    lo[top] = hi[top] = -1
    values.partition(np.concatenate(([0, -1], lo, hi)))
    a, b, weight = values[lo], values[hi], rank-lo
    delta = b-a
    return np.where(weight < .5, a + weight*delta, b - (1-weight)*delta)


def _winner_quantiles(oos, counts, means, quantiles):
    """Linear sample quantiles with equal fold mass, divided among its winners."""
    if counts.max() == 1:
        return _quantiles(means, quantiles)
    from ._stats_precision import tied_quantiles
    return tied_quantiles(oos, counts.tolist(), means, quantiles)


def pbo(source, *, n_blocks=10, purge_bars=1, embargo_bars=0, metric="sharpe", max_combinations=None, seed=42,
        allow_approximate=False):
    """CSCV using complete OOS blocks and edge-purged IS blocks.

    prob_oos_loss averages the fraction of tied IS winners with OOS gross
    wealth below one. It is None if stored moments leave any sign unresolved.
    Winner-tail quantiles give every split equal mass, divided equally among
    its tied winners. Linear interpolation uses their minimal integer frequencies.
    Partial use of a stored bankruptcy block requires exact returns.
    Split-dependent storage has a 128 MiB planning budget, charged at
    8*eligible_strategies + 64*n_blocks + 512 bytes per evaluated split.
    This covers the exact OOS table and an allowance for split metadata, not
    process RSS, input returns, block moments or scoring scratch arrays.
    Use max_combinations for reproducibly sampled splits within the budget.
    The seed must be a nonnegative integer even for exhaustive enumeration.
    Only a Python boolean can opt in to approximate block statistics.
    """
    n = _integer(n_blocks, 4, "n_blocks")
    if n % 2 or n > 16 and max_combinations is None:
        raise ValueError("n_blocks must be even, >= 4, and > 16 requires max_combinations")
    purge_bars = _integer(purge_bars, 0, "purge_bars")
    embargo_bars = _integer(embargo_bars, 0, "embargo_bars")
    if max_combinations is not None:
        max_combinations = _integer(max_combinations, 1, "max_combinations")
    seed = _integer(seed, 0, "seed")
    if type(allow_approximate) is not bool:
        raise ValueError("allow_approximate must be a boolean")
    if not isinstance(metric, str) or metric not in ("sharpe", "mean"):
        raise ValueError("CSCV metric must be sharpe or mean")
    rows, kind, _, matrix = _pool(source)
    approximate = kind == "blocks"
    if approximate and (not allow_approximate or n != 16):
        raise ValueError("compressed ledger supports only 16-block approximate CSCV; "
                         "set n_blocks=16 and allow_approximate=True")
    if kind == "summary":
        raise ValueError("PBO needs aligned returns or stored block statistics")
    x, kept, start, end, dropped = _aligned(rows, kind, matrix, bankruptcy=True, blocks=n)
    m = len(kept)
    if m < 2:
        raise ValueError("PBO requires at least two eligible strategies")
    eligible = [rows[i] for i in kept]
    if n > end-start-dropped:
        raise ValueError("blocks are too short after purge and embargo")
    total = comb(n, n // 2)
    split_count = min(total, max_combinations) if max_combinations is not None else total
    per_split = 8*m + 64*n + 512
    if split_count * per_split > _PBO_PLAN_BYTES:
        raise ValueError(f"PBO split plan exceeds 128 MiB; use max_combinations <= {_PBO_PLAN_BYTES // per_split}")
    selections, total, sampled = _combinations(n, max_combinations, seed, total)
    mask = np.zeros((len(selections), n), dtype=bool)
    np.put_along_axis(mask, np.array(selections), True, axis=1)
    edge = np.zeros_like(mask, dtype=np.int8)
    edge[:, 1:] = ~mask[:, :-1]
    edge[:, :-1] += 2 * (~mask[:, 1:])
    outside = ~mask
    used = None
    if approximate:
        # Only compressed bankruptcy blocks depend on the sampled edges.
        used = np.array([(mask & (edge == i)).any(axis=0) for i in range(4)])
        used[0] |= outside.any(axis=0)
    inside, outside = (np.nonzero(side)[1].reshape(-1, n//2) for side in (mask, outside))
    trims = np.take_along_axis(edge, inside, axis=1)
    step, extra = divmod(end-start-dropped, n)
    offset = np.arange(n + 1)
    base = start+dropped if approximate else 0  # Exact scores only need block lengths.
    bounds = base + step*offset + np.minimum(offset, extra)
    normalized, unit = _moment_inputs(x) if x.size else (x, None)
    variants, recheck = _cscv_inputs(x, eligible, bounds, purge_bars, embargo_bars, used,
                                     unit is not None, mean_only=metric == "mean")
    # A wide panel can amortize replay even with fewer sampled splits.
    # Cap both the four centered input arrays and the 64-byte integer
    # moments at 256 KiB each. Empty edge trims share a table entry.
    replay = None
    trims_per_block = (1 + bool(purge_bars)) * (1 + bool(embargo_bars))
    if ((split_count >= 128 or split_count*m >= 4096) and 0 < len(x) <= _PANEL_CELLS
            and not extra and variants.shape[2] == 4 and n <= 128
            and n*m <= 2048 and n*m*trims_per_block <= 4096):
        from . import _engine
        replay = _engine.pbo_blocks(x.T, n//2, purge_bars, embargo_bars, metric == "mean")
    if x.size:
        compound_loss = _exact_losses(x, n)
    else:
        from ._stats_packed import _packed_losses
        compound_loss = _packed_losses(eligible, bounds)
    signed = x.size and x.min() < -1.
    avg = None
    if x.size:
        # Keep the original binary64 values for exact OOS wealth comparisons.
        _, centered, m2 = _center(normalized)
        centered /= np.sqrt(m2)
        avg = _mean_correlation(centered)
        del centered
    # Keep one contiguous OOS table for exact pooled quantiles. IS scores
    # and winner masks are consumed immediately, with equal weight per tie.
    oos = np.empty((len(mask), m))
    width = n//2 if recheck is None else n
    size = max(1, 65536 // (width*m))  # Limit block gathers and centered scratch together.
    logits, flags, a, b = np.empty((4, len(mask)))
    winner_counts = np.empty(len(mask), dtype=int)

    finite_scores = finite_pool = True
    losses = []
    for i in range(0, len(mask), size):
        batch = slice(i, i+size)
        ins = _fold_scores(variants, inside[batch], trims[batch], metric, recheck, replay=replay)
        a[batch] = ins.max(axis=1)
        chosen = ins == a[batch, None]
        scores = oos[batch]
        scores[:] = _fold_scores(variants, outside[batch], 0, metric, recheck, chosen, replay)
        finite_scores &= np.isfinite(ins).all()
        finite_pool &= np.isfinite(scores).all()
        folds, columns = np.nonzero(chosen)
        count = np.bincount(folds, minlength=len(scores))
        winner_counts[batch] = count
        ranks = (_winner_ranks(scores, folds, columns) + 1.) / (m + 1.)
        odds = np.log(ranks / (1-ranks))
        last = count.cumsum()-1
        logits[batch] = odds[last]
        indicators = np.where(np.abs(odds) <= np.finfo(float).eps*8, .5, odds < 0.)
        flags[batch] = np.bincount(folds, weights=indicators, minlength=len(scores)) / count
        losses.extend(compound_loss(outside[batch], folds, columns, count))
        b[batch] = scores[folds[last], columns[last]]
        if len(columns) > len(scores):
            from ._stats_precision import tied_averages
            tied_averages(scores, chosen, count, last, odds, b[batch], logits[batch])
    finite_is, finite_oos = np.isfinite(a).all(), np.isfinite(b).all()
    slope = intercept = None
    if finite_is and finite_oos:
        # Cancellation can make either score series tiny even for ordinary returns.
        train, x_unit = _moment_inputs(a)
        test, y_unit = _moment_inputs(b)
        x_unit, y_unit = float(x_unit or 1.), float(y_unit or 1.)
        xmean, dx, denominator = _center(train)
        ymean, dy, _ = _center(test)
        slope = float((dx*dy).sum()/denominator) if denominator else 0.
        intercept = float(ymean-slope*xmean)*y_unit
        if x_unit != y_unit:
            slope = float(np.ldexp(slope, np.frexp(y_unit)[1]-np.frexp(x_unit)[1]))
        if not isfinite(intercept) or not isfinite(slope):
            raise ValueError("PBO regression exceeds floating-point range")
    quantiles = np.linspace(.05, .95, 19)
    warnings = [message for applies, message in (
        (signed, "returns_below_minus_one_use_signed_products_without_portfolio_interpretation"),
        (None in losses, "compressed_moments_do_not_determine_oos_compound_loss"),
        (not (finite_scores and finite_pool), "constant_nonzero_fold_ranked_by_signed_limit_affected_score_diagnostics_unavailable"),
        (m < 10, "fewer_than_10_strategies"),
        (avg is not None and avg > .90, "mean_pairwise_return_correlation_above_0.90"),
        (approximate, "compressed_chan_blocks_use_16_blocks_and_approximate_edge_trimming"),
    ) if applies]
    dominance = None
    if finite_pool:
        if winner_counts.min() == m:
            dominance = [0.] * len(quantiles)
        else:
            winners = _winner_quantiles(oos, winner_counts, b, quantiles)
            pooled = _quantiles(oos.ravel(), quantiles)
            with np.errstate(over="ignore"):
                gap = winners-pooled
            if not np.isfinite(gap).all():
                raise ValueError("PBO quantile difference exceeds floating-point range")
            dominance = gap.tolist()
    info = _stat_provenance(rows if matrix is None else rows[:1], warnings)
    return _stat_result(source, rows, "Probability of backtest overfitting", dict(**info,
        pbo=float(flags.mean()), prob_oos_loss=None if None in losses else float(np.mean(losses)), degradation_slope=slope,
        degradation_intercept=intercept, median_is=_median(a) if finite_is else None,
        median_oos=_median(b) if finite_oos else None, quantiles=quantiles.tolist(),
        stochastic_dominance_quantile_difference=dominance,
        n_bankrupt_included=sum(bool(row.get("bankrupt")) for row in eligible),
        n_degenerate_excluded=len(rows)-m, logits=logits.tolist(), n_strategies=m, n_blocks=n, requested_n_blocks=n,
        n_combinations=len(selections), total_combinations=total, sampled=sampled,
        mc_standard_error=(float(flags.std(ddof=1))/sqrt(len(flags)) *
                           sqrt((total-len(flags))/(total-1)) if sampled and len(flags) > 1 else None),
        dropped_leading_bars=dropped, purge_bars=purge_bars, embargo_bars=embargo_bars,
        common_start_day=start, common_end_day=end, approximate=approximate, mean_correlation=avg, metric=metric))
