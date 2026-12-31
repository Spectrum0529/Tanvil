"""Validation and statistics for trials without exact return series."""
from functools import lru_cache, reduce
from math import fsum

import numpy as np

from ._numeric import _finite, exact_sharpe
from .stats import ROOT_252, _RECHECK, _combine, _contenders, _moment_unit


def summary_trials(rows, active_start):
    if len({(r.get("start_day"), r.get("end_day")) for r in rows}) > 1:
        raise ValueError("summary Sharpe statistics require the same calendar interval")
    kept = []
    for i, row in enumerate(rows):
        count = row.get("n_obs", row.get("n_active", 0))
        if not _finite(count) or not _finite(row.get("n_active", count)):
            raise ValueError("summary observation counts must be finite")
        if (row.get("bankrupt") or min(count, row.get("n_active", count)) < 2
                or "sharpe" not in row or row.get("constant_returns", False)):
            continue
        if "first_trade_day" in row:
            first = row.get("start_day", -1) + 1
            if active_start(row, first, row.get("end_day", first + count)) is None:
                continue
        if not _finite(row["sharpe"]):
            raise ValueError("summary Sharpe must be finite")
        kept.append(i)
    return kept


def block_record(row):
    data = np.asarray(row["return_blocks"])
    if (data.shape != (16, 3) or data.dtype.kind not in "iuf"
            or np.ma.is_masked(row["return_blocks"]) or not np.isfinite(data).all()):
        raise ValueError("invalid compressed return moments")
    if data.dtype.kind == "f" and data.itemsize < 8:
        data = data.astype(float)
    count, _, m2 = data.T
    if (count < 0).any() or (count != np.floor(count)).any() or (m2 < 0).any():
        raise ValueError("invalid compressed count or variance")
    first = row["block_start_day"]
    end = first + int(count.sum())
    return first, end, data


def block_varies(row, data, first, left, right):
    if row.get("last_change_day", right) <= left:
        return False
    bounds = first + np.r_[0, np.cumsum(data[:, 0])]
    part = data[(bounds[:-1] < right) & (bounds[1:] > left) & (data[:, 0] > 0)]
    return len(part) and (part[:, 2].any() or part[:, 1].min() != part[:, 1].max())


def stored_sharpe(rows, eligible, start, end, risk_free_bar, warnings):
    if start is None:  # Summary-only rows report an annualized Sharpe.
        index = max(eligible, key=lambda i: rows[i]["sharpe"])
        row = rows[index]
        n = row.get("n_obs", row.get("n_active"))
        if row.get("n_active", n) < n:
            warnings.append("summary_only_includes_warmup_zeros")
        return float(row["sharpe"])/ROOT_252, index, n, None

    n = end-start
    scores = _block_sharpes([rows[i] for i in eligible], start, end, risk_free_bar)
    if scores is None:
        return None, None, n, "common_window_sharpe_unavailable_from_partial_or_constant_blocks"
    sr, index = max(zip(scores, eligible))
    row = rows[index]
    unavailable = None
    if (start != row["block_start_day"] or end != row["end_day"]
            or row.get("n_obs") != n or "skewness" not in row or "kurtosis" not in row):
        unavailable = "common_window_higher_moments_unavailable_from_blocks"
    return sr, index, n, unavailable


def _stored_moments(hits, means, m2, fractions):
    peaks = np.maximum(np.abs(means), np.sqrt(m2))
    unit = _moment_unit(np.where(hits, peaks, 0.).max(axis=0))
    anchors = np.where(hits, means, 0.)
    if unit is not None:
        with np.errstate(under="ignore"):
            anchors = anchors/unit
            m2 = np.where(hits, m2, 0.)/unit/unit
    return _combine(hits, anchors, 0., fractions*m2), unit


def _block_sharpes(rows, start, end, risk_free_bar):
    count, mean, m2 = np.asarray([r["return_blocks"] for r in rows], dtype=float).T
    first = np.array([r["block_start_day"] for r in rows])
    stops = first + count.cumsum(axis=0)
    hits = np.maximum(0, np.minimum(stops, end) - np.maximum(stops-count, start))
    used = hits > 0
    if np.any(used & (hits < count) & (m2 > 0)):
        return None  # the prefix/suffix of a varying stored block is unobservable
    (n, anchor, delta, spread), unit = _stored_moments(hits, mean, m2, used)
    if (spread == 0).any():
        return None
    with np.errstate(over="ignore"):
        rate = risk_free_bar if unit is None else risk_free_bar/unit
        excess = anchor+delta
        if risk_free_bar:
            terms = zip(anchor, delta, np.broadcast_to(-rate, anchor.shape))
            excess = np.fromiter(map(fsum, terms), float, count=len(anchor))
        cancelled = np.abs(excess) < np.maximum(np.sqrt(spread)*_RECHECK, np.abs(rate)/2)
        sd = np.sqrt(spread/(n-1))
        scores = excess/sd
        if cancelled.any():
            from ._stats_precision import binary_units, net_score
            for j in np.flatnonzero(cancelled):
                total = sum(int(h)*binary_units(v) for h,v in zip(hits[:, j], mean[:, j]) if h)
                total -= int(n[j])*binary_units(risk_free_bar)
                scores[j] = net_score(total, int(n[j]), sd[j], None if unit is None else unit[j])
    if np.max(np.abs(scores)) > np.finfo(float).max/ROOT_252:
        raise ValueError("annualized Sharpe exceeds floating-point range")
    # The selected trial must have the same reported value when requested
    # alone. A packed trial has at most sixteen moments to reconstruct.
    from ._stats_precision import binary_units
    near = _contenders(scores)
    for j in near if len(near) else (scores.argmax(),):
        total = squares = 0
        # A partially included block here is constant. Every positive
        # within-block M2 is therefore counted in full.
        for h, v, s in zip(hits[:, j], mean[:, j], m2[:, j]):
            if h:
                value = binary_units(v)
                total += int(h)*value
                squares += int(h)*value*value + (binary_units(s) << 1074)
        k = int(n[j])
        scores[j] = exact_sharpe(k, total-k*binary_units(risk_free_bar), k*squares-total*total)
    return scores.tolist()


def block_inputs(rows, bounds, trims, used, squared):
    n = len(bounds)-1
    left, right = np.array(trims).T
    starts, stops = bounds[:-1]+left[:, None], bounds[1:]-right[:, None]
    moments = np.empty((4, n, 5, len(rows)))
    scaled = False

    def overlap(row):
        first, raw = row["block_start_day"], np.asarray(row["return_blocks"], dtype=float)
        counts, means, m2 = raw.T
        bounds = first+np.r_[0, np.cumsum(counts)]
        # Approximate only the partial stored blocks. Their means are unchanged
        # and their within-block M2 is proportional to the retained count.
        hits = np.maximum(0., np.minimum(stops, bounds[1:, None, None])
                          - np.maximum(starts, bounds[:-1, None, None]))
        return counts, means, m2, bounds, hits

    def totals(j):
        from ._stats_precision import binary_units
        counts, means, m2, _, hits = overlap(rows[j])
        # Compute one overlap table for both moments. Only nonzero hits
        # contribute to the exact (possibly rational) within-block variance.
        block, edge, part = np.nonzero(hits)
        retained = hits[block, edge, part].astype(int)

        def collect(weights):
            result = np.zeros(hits.shape[1:], dtype=object)
            np.add.at(result, (edge, part), np.asarray(weights, dtype=object)[block]*retained)
            return result

        weights = [binary_units(v) for v in means]
        squares = None
        if squared:
            from fractions import Fraction
            squares = collect([v*v + Fraction(binary_units(s) << 1074, int(k)) if k else 0
                               for v,s,k in zip(weights, m2, counts)])
        return collect(weights), squares, 1074

    for j, row in enumerate(rows):
        counts, means, m2, bounds, hits = overlap(row)
        if row.get("bankrupt"):
            day = row["bankruptcy_day"]
            crash = np.searchsorted(bounds, day, side="right") - 1
            if np.any(used & (hits[crash] > 0) & (hits[crash] < counts[crash])):
                raise ValueError("partial compressed bankruptcy block requires exact returns")
        fractions = hits / np.maximum(1, counts[:, None, None])
        parts, unit = _stored_moments(hits, means[:, None, None], m2[:, None, None], fractions)
        moments[:, :, :4, j] = np.stack(parts, axis=-1)
        moments[:, :, 4, j] = 1. if unit is None else unit
        scaled |= unit is not None
    return (moments if scaled else moments[:, :, :4]), totals


def _packed_losses(rows, bounds):
    from decimal import Context, Decimal, ROUND_CEILING, ROUND_FLOOR, MAX_EMAX, MIN_EMIN
    down, up = (Context(prec=34, rounding=mode, Emin=MIN_EMIN, Emax=MAX_EMAX)
                for mode in (ROUND_FLOOR, ROUND_CEILING))
    one, zero = Decimal(1), Decimal(0)

    @lru_cache(maxsize=4096)
    def growth(block, trial):
        left, right = bounds[block:block+2]
        row = rows[trial]
        if row.get("bankrupt") and left <= row["bankruptcy_day"] < right:
            return zero, zero
        first, lo, hi = row["block_start_day"], one, one
        for count, mean, m2 in row["return_blocks"]:
            stop = first + int(count)
            hits = min(stop, right) - max(first, left)
            first = stop
            if hits <= 0:
                continue
            mu = Decimal.from_float(float(mean))
            radius = up.next_plus(up.sqrt(Decimal.from_float(float(m2)))) if m2 else zero
            a = down.add(one, down.subtract(mu, radius))
            b = up.add(one, up.add(mu, radius))
            if a < zero:
                return zero, Decimal("Infinity")
            while hits:
                if hits & 1:
                    lo, hi = down.multiply(lo, a), up.multiply(hi, b)
                hits >>= 1
                if hits:
                    a, b = down.multiply(a, a), up.multiply(b, b)
        return lo, hi

    def fraction(blocks, columns):
        losses = 0
        for col in columns:
            low, high = zip(*(growth(block, col) for block in blocks))
            if zero in high or reduce(up.multiply, high, one) < one:
                losses += 1
            elif reduce(down.multiply, low, one) < one:
                return None
        return np.divide(losses, len(columns))

    def losses(outside, _, columns, counts):
        return map(fraction, outside, np.split(columns, counts.cumsum()[:-1]))

    return losses
