"""Numerical helpers for exact observations, extreme folds and tied winners."""
from fractions import Fraction
from functools import lru_cache
from itertools import chain, repeat
from math import frexp, fsum, inf, isfinite, isqrt, lcm, prod

import numpy as np

from ._numeric import exact_sharpe


def net_score(total, n, sd, unit):
    """Divide the net return in binary units by n*sd in one rounding."""
    bits = 1074 if unit is None else 1073 + frexp(unit)[1]
    a, b = float(sd).as_integer_ratio()
    return (total*b)/((n*a) << bits)


def cancelled_scores(x, funding, scores, sd, unit, cancelled):
    scores, sd = np.asarray(scores), np.asarray(sd)
    for j in np.flatnonzero(cancelled):
        values = x if x.ndim == 1 else x[:, j]
        if unit is None:
            terms = chain(values, repeat(-funding, len(x))) if funding else values
            scores.flat[j] = fsum(terms)/(len(x)*sd.flat[j])
        else:
            total = sum(map(binary_units, values)) - len(x)*binary_units(funding)
            scores.flat[j] = net_score(total, len(x), sd.flat[j], unit.flat[j])
    return scores


def binary_units(value):
    """Integer coefficient of the smallest binary64 subnormal."""
    a, d = float(value).as_integer_ratio()
    return a << (1075-d.bit_length())


def block_moments(x):
    """Round the stored centered sum once when individual squares lost range."""
    n = len(x)
    total = squares = 0
    for v in map(binary_units, x):
        total += v
        squares += v*v
    try:
        spread = (n*squares-total*total)/(n << 2148)
    except OverflowError as exc:
        raise ValueError("cannot compress returns with overflowing block variance") from exc
    if not spread:
        raise ValueError("cannot compress returns with underflowing block variance")
    return total/(n << 1074), spread


def _tiled_totals(blocks, trims, j, squared):
    """Keep per-trial scratch bounded on long or uneven calendars."""
    from .stats import _compact_totals, _PANEL_CELLS
    cells = _PANEL_CELLS//6
    result = [np.zeros((len(trims), len(blocks)), dtype=object) for _ in range(1+squared)]
    bits = start = 0
    while start < len(blocks):
        width = len(blocks[start])
        end = min(len(blocks), start+cells)
        # array_split puts all longer blocks first.
        while len(blocks[end-1]) != width:
            end -= 1
        step = cells//(end-start)
        for a in range(0, width, step):
            b = min(a+step, width)
            x = np.array([block[a:b, j] for block in blocks[start:end]])
            edges = tuple((max(0, l-a), min(b-a, max(0, r+b-width))) for l,r in trims)
            totals = _compact_totals(x, edges, squared)
            if totals is None:
                return
            shift = totals[2]-bits
            for power, out in enumerate(result, 1):
                if shift > 0:
                    out <<= power*shift
                out[:, start:end] += totals[power-1] << (power*max(0, -shift))
            bits = max(bits, totals[2])
        start = end
    return result[0], result[1] if squared else None, bits


def block_totals(blocks, trims, j, squared):
    """Handle off-grid means, long series and arbitrary exponent ranges."""
    if isinstance(blocks, list):
        fast = _tiled_totals(blocks, trims, j, squared)
    elif not squared:
        from .stats import _compact_totals
        fast = _compact_totals(blocks[:, :, j], trims, False)
    else:
        fast = None  # The caller already tried compact Sharpe moments.
    if fast is not None:
        return fast

    def moments(v):
        total = square = 0
        for value in map(binary_units, v):
            total += value
            if squared:
                square += value*value
        return total, square

    pairs = {t: [moments(b[t[0]:len(b)-t[1], j]) for b in blocks] for t in set(trims)}
    sums, squares = np.array([pairs[t] for t in trims], dtype=object).transpose(2, 0, 1)
    return sums, squares if squared else None, 1074


def scale_folds(parts, variants, indices, trims, metric):
    # Each fold can omit the global maximum. Merge its blocks in their
    # largest local unit to avoid erasing smaller, still varying folds.
    units = variants[trims, indices, 4].swapaxes(0, 1)
    unit = units.max(axis=0)
    with np.errstate(under="ignore"):
        units /= unit
        parts[:2] *= units
        if metric == "sharpe":
            parts[2] *= units*units
    return unit


def repair_means(mean, count, m2, unit, suspect, totals, variants, trims, indices, aliases):
    # When opposing returns cancel across blocks, recover the mean from
    # the original binary returns. Cache block sums independently of folds.
    if m2 is not None:
        suspect &= m2 > 0.
    else:
        suspect &= (variants[trims, indices, 1:4] != 0.).any(axis=(1, 2))
    if suspect.any():
        edges = np.broadcast_to(trims, indices.shape)
        columns = np.flatnonzero(suspect.any(axis=0))
        originals = aliases() if len(columns) > 1 else None
        for j in columns:
            if originals is not None and originals[j] != j:
                # The original appears earlier in the same reduction.
                mean[:, j] = mean[:, originals[j]]
                suspect[:, j] = suspect[:, originals[j]]
                continue
            rows = np.flatnonzero(suspect[:, j])
            sums, _, bits = totals(j)
            if not sums.any():
                mean[rows, j] = 0.
                suspect[rows, j] = False
                continue
            values = sums[edges[rows], indices[rows]].sum(axis=1)
            if unit is not None and m2 is not None:
                bits += np.frexp(unit[rows, j])[1]-1
            mean[rows, j] = values/(count[rows, 0].astype(int).astype(object) << bits)
            # A nonzero total may round to zero before division by a small
            # standard deviation. Recheck the final Sharpe from both moments.
            if m2 is not None:
                suspect[rows, j] = (np.abs(mean[rows, j]) < np.finfo(float).tiny) & (values != 0)
        if m2 is not None and suspect.any():
            return suspect


def identical_columns(x, rows):
    """Share work across the same observed series without retaining a copy."""
    seen, aliases = {}, []
    if x.size:
        for j, v in enumerate(x.T):
            # Treat either sign of zero alike. Verify every hash match.
            k = seen.setdefault(hash((v+0.).tobytes()), j)
            aliases.append(k if k == j or np.array_equal(v, x[:, k]) else j)
    else:
        for j, row in enumerate(rows):
            key = row["block_start_day"], (np.asarray(row["return_blocks"], dtype=float)+0.).tobytes()
            aliases.append(seen.setdefault(key, j))
    return np.array(aliases)


def _column(x, funding=0.):
    # Use the smallest necessary common power of two for all observations.
    a, d = float(funding).as_integer_ratio()
    bits = max(d.bit_length()-1, min(1074, 53-int(np.frexp(x)[1].min())))
    values = [v << (bits + 1 - q.bit_length()) for v, q in
              (float(xi).as_integer_ratio() for xi in x)]
    total = sum(values)
    spread = len(x)*sum(v*v for v in values) - total*total
    return values, total-len(x)*(a << (bits+1-d.bit_length())), spread


def projected_iid(skew, kurt, level, n):
    """Preserve cancellation in the quadratic form of stored binary64 moments."""
    from decimal import Context, Decimal, localcontext
    half = Fraction(float(level))/2
    var = 1 - 2*half*Fraction(float(skew)) + half*half*(Fraction(float(kurt))-1)
    with localcontext(Context(prec=60)):
        error = float((Decimal(max(0, var.numerator))/(n*var.denominator)).sqrt())
    if not isfinite(error):
        raise ValueError("summary standard error exceeds floating-point range")
    return error


def cluster_moments(x, j, groups, rate):
    """Resolve tiny spreads even when a common funding term dominates both scores."""
    from decimal import Context, Decimal, localcontext
    n = len(x)

    def score(col):
        _, total, spread = _column(col, rate)
        return total*(Decimal(n-1)/(n*spread)).sqrt()

    # A binary64 score can approach 1e308 while a representable variance
    # can have a standard deviation near 1e-162. Keep both scales.
    with localcontext(Context(prec=500)):
        scores = [score(v) for v in x.T]
        means = [sum(scores[k]-scores[j] for k in g)/len(g) for g in groups if g]
        center = sum(means)/len(means)
        variance = sum((v-center)**2 for v in means)/(len(means)-1)
        if not isfinite(float(variance)):
            raise ValueError("cluster variance exceeds floating-point range")
        return variance


@lru_cache(maxsize=16)
def _normal_maximum(count):
    """Integrate both normal tails when rounding the penalty would move the decision."""
    from decimal import Context, Decimal, localcontext
    from math import ceil, log, sqrt
    with localcontext(Context(prec=72)):
        n, half = Decimal(count), Decimal('.5')
        pi = Decimal('3.14159265358979323846264338327950288419716939937510582097494459230781640628620899')
        # Exact shortcuts for the same integral.
        if count in (2, 3):
            return n/(2*pi.sqrt())
        # The integrand is even and changes on scale 1/sqrt(2 log n).
        density = ceil(16*max(3., sqrt(2*log(count))))
        upper = ceil(density*sqrt(2*(log(count)+100)))
        h = 1/Decimal(density)
        step2 = h*h
        area = h*(-(upper-half)**2*step2/2).exp()/(2*pi).sqrt()
        step, decay = ((upper-1)*step2).exp(), (-step2).exp()
        total = q = Decimal(0)
        for k in range(upper-1, 0, -1):
            # Integrate phi on [kh, (k+1)h] by its midpoint power series.
            # phi' = -x*phi gives both coefficients, only even powers contribute.
            x, y = -(k+half)*step2/2, -step2/4
            s = a = Decimal(1)
            b = x
            for j in range(2, 25, 2):
                a = (y*a+x*b)/j
                b = (y*b+x*a)/(j+1)
                s += a/(j+1)
            q += area*s
            if n*q > 100:  # The remaining integrand differs from 1 by < 2 exp(-100).
                return (total+k+half)*h
            if n < 10**22:
                total += 1-(1-q)**n-q**n
            else:
                # Avoid losing 1-q. The omitted terms contribute O(1/n**2).
                total += 1-(-n*q*(1+q/2)).exp()
            area *= step
            step *= decay
        return (total+half-half**n)*h


def adjusted_scores(sr, ref, se, null_se, penalty, variance, count):
    """Use one published daily excess and one penalty for both projections."""
    from decimal import Context, Decimal, localcontext
    from .stats import _cdf, _RECHECK

    with localcontext(Context(prec=80)):
        excess = Decimal(sr) - Decimal(ref)
        # A nonpositive excess cannot cancel the multiple-testing penalty.
        factor = _normal_maximum(count) if sr > ref else Decimal(penalty)

        def project(error):
            charge = error*factor
            gap = excess-charge
            # Reserve ~12 digits for z from the 40-digit quadrature budget.
            if max(abs(gap), Decimal(se)) < charge*Decimal(_RECHECK**4):
                raise ValueError("adjusted Sharpe gap is unresolved at floating-point precision")
            value = _cdf(float(gap/Decimal(se))) if se else (float(gap > 0) if gap else .5)
            return float(Decimal(ref)+charge), value

        base = project(Decimal(null_se))
        if variance is None or (level := variance.sqrt()) <= Decimal(null_se):
            return *base, *base
        return *base, *project(level)


def projected_hac(x, lag, reference, funding):
    """Evaluate Bartlett covariance as squared rolling sums with zero-padded edges."""
    from decimal import Context, Decimal, localcontext
    values, excess, spread = _column(x, funding)
    total, n = sum(values), len(values)
    # z = d/sqrt(spread). Accumulate the Gram matrix of the moving
    # sums of d and d²-spread as integers before projecting either score.
    u = v = a = b = c = 0
    for i in range(n+lag):
        if i < n:
            d = n*values[i]-total
            u += d
            v += d*d-spread
        if i > lag:
            d = n*values[i-lag-1]-total
            u -= d
            v -= d*d-spread
        a += u*u
        b += u*v
        c += v*v

    def error(level):
        p, q = level.as_integer_ratio()
        diagonal = 4*q*q*spread*a + p*p*c
        cross = 4*p*q*b
        # Rationalize the difference before rounding the square root.
        product = cross*Decimal(spread).sqrt()
        if cross > 0:
            energy = (diagonal**2-cross**2*spread)/(diagonal+product)
        else:
            energy = diagonal-product
        return float((energy/(lag+1)).sqrt()/(2*q*spread*n))

    score = exact_sharpe(n, excess, spread)
    with localcontext(Context(prec=60)):
        se = error(score)
        return score, se, se if reference is None else error(reference)


def refine_sharpes(x, funding, scores, near):
    aliases = identical_columns(x, ())
    for j in near:
        if aliases[j] == j:
            _, total, spread = _column(x[:, j], funding)
            scores[j] = exact_sharpe(len(x), total, spread)
        else:
            scores[j] = scores[aliases[j]]


def compound_loss(blocks, indices, column):
    factors = (1 + Fraction(float(v)) for i in indices for v in blocks[i][:, column])
    return prod(factors) < 1


def tied_ranks(sorted_values):
    magnitude = np.abs(sorted_values[..., :-1])
    with np.errstate(over="ignore", invalid="ignore"):
        # A direct step also observes the caller's underflow policy at
        # zero on platforms where spacing(0) returns a constant.
        tolerance = np.nextafter(magnitude, np.inf) - magnitude
        exceptional = ~np.isfinite(tolerance)
        if exceptional.any():
            edge_values = magnitude[exceptional]
            tolerance[exceptional] = np.where(np.isinf(edge_values), 0., edge_values - np.nextafter(edge_values, 0))
        breaks = np.diff(sorted_values) > tolerance
    indices = np.arange(sorted_values.shape[-1])
    edge = np.ones_like(sorted_values[..., :1], dtype=bool)
    starts = np.where(np.concatenate((edge, breaks), axis=-1), indices, 0)
    ends = np.where(np.concatenate((breaks, edge), axis=-1), indices, indices[-1])
    return (np.maximum.accumulate(starts, axis=-1) + np.minimum.accumulate(ends[..., ::-1], axis=-1)[..., ::-1])/2


def tied_averages(scores, chosen, count, last, odds, means, logits):
    def average(values):
        # Dividing a rounded sum can move both an OOS mean and a pooled
        # logit by one ULP. Keep the original binary units until division.
        return sum(map(binary_units, values))/(len(values) << 1074)

    # Keep the pooled values intact while sorting only tied winners.
    for row in np.flatnonzero(count > 1):
        k = count[row]
        values = scores[row]
        winners = np.flatnonzero(chosen[row])
        ordered = np.sort(values[winners])
        same = ordered[0] == ordered[-1]
        if not same:
            end = last[row]+1
            logits[row] = average(odds[end-k:end])
        # Identical winners already have their common logit. A signed
        # limit invalidates the score mean only in its own fold.
        if ordered[0] == -inf or ordered[-1] == inf:
            means[row] = np.nan
        else:
            means[row] = ordered[0] if same else average(ordered)
        values[winners[winners >= k]] = values[:k][~chosen[row, :k]]
        values[:k] = ordered


def tied_quantiles(oos, counts, means, quantiles):
    # Express the rational weights as minimal integer frequencies; order
    # statistics match the replicated sample without expanding any score.
    from heapq import merge
    unit = lcm(*set(counts))
    last = unit*len(counts)-1
    ordered = merge(*(zip(row[:k] if k > 1 else (mean,), repeat(unit//k))
                      for row, k, mean in zip(oos, counts, means)))
    mass, value = 0, None
    def at(rank):
        nonlocal mass, value
        while mass <= rank:
            value, weight = next(ordered)
            mass += weight
        return value

    targets = [divmod(Fraction(float(q))*last, 1) for q in quantiles]
    needed = sorted({i for rank, f in targets for i in (rank, rank+bool(f))})
    values = {i: at(i) for i in needed}
    return np.array([(1-float(f))*values[r] + float(f)*values[r+bool(f)] for r, f in targets])


def linkage_candidates(x, groups, distance, margin):
    """Resume after each merge. Caller mutates the same groups and distance."""
    n = len(x)

    from heapq import heappop, heappush

    @lru_cache(maxsize=max(2, min(512, 131072//n)))
    def column(j):
        return _column(x[:, j])

    cutoff = Fraction(3, 4)

    def correlation(i, j):
        u, s, a = column(i)
        v, t, b = column(j)
        dot = n*sum(p*q for p, q in zip(u, v)) - s*t
        den = a*b
        root = isqrt(den)
        if root*root == den:
            return Fraction(dot, root)
        # Bracket an irrational correlation between adjacent multiples
        # of 2**-224. The midpoint keeps its strict side of 3/4.
        level = isqrt((dot*dot << 448)//den)
        value = Fraction(2*level + 1, 1 << 225)
        return value if dot >= 0 else -value

    links = [{} for _ in groups]
    heap = []

    def add(i, j, total=None):
        a, b = groups[i], groups[j]
        if total is None:
            total = sum(correlation(s, t) for s in a for t in b)
        links[i][j] = links[j][i] = total
        score = total/(len(a)*len(b))
        if score >= cutoff:
            heappush(heap, (-score, i, j, len(a), len(b)))

    for i, j in zip(*np.nonzero(np.triu(distance <= .25+margin, 1))):
        add(int(i), int(j))
    while heap:
        _, i, j, a, b = heappop(heap)
        if len(groups[i]) != a or len(groups[j]) != b:
            continue
        yield i, j
        left, right = links[i], links[j]
        for index, row in ((i, left), (j, right)):
            for k in row:
                del links[k][index]
            links[index] = {}
        for item in np.flatnonzero(distance[i] <= .25+margin):
            k = int(item)
            merged = left[k]+right[k] if k in left and k in right else None
            add(min(i, k), max(i, k), merged)
