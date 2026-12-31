"""Reconstruct Brinson effects from integer postings when binary64 cannot reconcile them."""
from decimal import Context, Decimal, localcontext
from math import log10

import numpy as np

from .attribution import _effects


def _check(error):
    if abs(error) > Decimal("1e-10"):
        raise ArithmeticError(f"Brinson reconciliation residual {error:g}")


def _market_rows(m, codes, start, supplied, wb, split=False, days=None):
    """Rebuild weights, sector returns and cash from the same eligible observations."""
    explicit = supplied is not None and supplied.ndim == 1
    if supplied is not None and supplied.shape == m.data.close_atoms.shape:
        supplied = supplied[start:]
    sectors = (wb.shape[1]-1)//(2 if split else 1)
    # A binary64 weight is an integer multiple of 2**-1074. Keep every
    # decimal place through the subtraction from one, including exact zero.
    ledger = Context(prec=1075)
    for i in range(len(wb)) if days is None else days:
        t = start+i
        ids = codes if codes.ndim == 1 else codes[t]
        with localcontext() as ctx:
            ctx.prec += 16
            weights = np.full(wb.shape[1], Decimal(0))
            pnl = weights.copy()
            fallback = {}
            for j, a, b in m.handle.benchmark_day(t):
                g = ids[j]
                if explicit:
                    weights[g] += 1
                    continue
                w = Decimal(1) if supplied is None else Decimal.from_float(float(supplied[i,j]))
                r = Decimal(a-b)/b
                weights[g] = ledger.add(weights[g], w)
                pnl[g] += w*r
                if supplied is not None and not wb[i,g]:
                    gain, count = fallback.get(g, (0, 0))
                    fallback[g] = gain+r, count+1
            # Equal weights use counts. An external book leaves its uninvested
            # fraction in cash. Never renormalize with a rounded cash weight.
            with localcontext(ledger):
                invested = weights.sum()
                weights[-1] = max(Decimal(0), 1-invested)
            scale = max(Decimal(1), invested)
            total = Decimal.from_float(float(supplied[i])) if explicit else pnl.sum()/scale
            weights, pnl = weights/scale, pnl/scale
        # Round the quotient in the same context as the portfolio return.
        returns = np.full(len(weights), total)
        if not explicit:
            if split or supplied is not None:
                returns[:sectors] = 0
            for g, (gain, count) in fallback.items():
                returns[g] = gain/count
            np.divide(pnl, weights, out=returns, where=weights != 0)
            if split:
                returns[sectors:-1] = returns[:sectors]
        yield weights, total, returns


def _carino_domain(source, wb, split):
    """Resolve an ambiguous minimum before a later recovery can conceal it."""
    floor = Decimal.from_float(float(np.finfo(float).tiny))
    # Preserve the exact binary64 floor, including products of powers of two.
    with localcontext(Context(prec=1075)):
        level = Decimal(1)
        for _, change, _ in _market_rows(*source, wb, split):
            level *= 1 + change
            if level < floor:
                return "frongello"
    return "carino"


def _day(nav, daily, interest, margin, i, weights, total, returns):
    """Use the same unrounded effects for one recovered day and a full link."""
    n = len(weights)
    one = Decimal(1)
    base = Decimal(nav[i])
    gp = Decimal(nav[i+1])/base if base > 0 else one
    amounts = daily[i].tolist()
    earned = 0 if interest is None else interest[i+1]
    _check(nav[i+1]-nav[i]-sum(amounts[n-1:])-earned)
    postings = np.array(list(map(Decimal, amounts)), dtype=object)/base if base > 0 else np.zeros(2*n, dtype=object)
    balance = Decimal(nav[i]-sum(amounts[:n-1]))/base if base > 0 else one
    wp = np.append(postings[:n-1], balance)
    cash = earned/base if base > 0 else 0
    xp = np.append(postings[n-1:-2], cash)
    rp, a, s, interaction, timing = _effects(wp, xp, weights, returns, total, margin)
    return gp, one+total, (rp, a, s, interaction, postings[-2]+timing, postings[-1])


def _recover(source, split, days, portfolio, benchmark, effects):
    """Correct only days where the float gross return or a group P&L lost precision."""
    wb, rb, gb, rb_total = benchmark
    rp, alloc, sel, interaction, timing, cost, active = effects
    with localcontext(Context(prec=80)):
        rows = _market_rows(*source, wb, split, days)
        for i, (weights, total, returns) in zip(days, rows, strict=True):
            p, b, result = _day(*portfolio, i, weights, total, returns)
            wb[i], rb[i], gb[i], rb_total[i] = weights, returns, b, total
            rp[i], alloc[i], sel[i], interaction[i], timing[i], cost[i] = result
            active[i] = p-b


def _precise_link(nav, daily, interest, wb, xb, rb, margin, peak, method, source, split, lost):
    """Rebuild daily ratios before linking large or strongly offsetting effects."""
    def exact(row):
        return np.array([Decimal.from_float(float(x)) for x in row], dtype=object)

    def log_mean(a, b):
        low = min(a, b)
        ratio = max(a, b)/low
        return low if ratio == 1 else low*(ratio-1)/ratio.ln()

    n = wb.shape[1]
    # A large single-day shock may disappear from the linked totals.
    # Retain guard digits for both the daily effects and their multipliers.
    largest = max(1., np.abs(xb).max(), np.abs(rb).max())
    digits = 40+int(log10(peak))+int(log10(largest))
    if lost:
        # Distinguish unity from unity plus even the smallest binary64 return.
        digits += 324
    with localcontext(Context(prec=max(64, digits))):
        pp = bp = Decimal(1)
        path = [nav[0]]
        daily_active = np.empty(len(daily))
        market = _market_rows(*source,wb,split) if source is not None else None
        left = right = np.zeros(3*n+2, dtype=object)
        for i in range(len(daily)):
            if market is not None:
                weights, total, returns = next(market)
            else:
                weights = exact(wb[i])
                weights /= weights.sum()
                if xb.ndim == 1:
                    total = Decimal.from_float(float(xb[i]))
                    returns = np.full(n, total)
                else:
                    pnl = exact(xb[i])
                    total = pnl.sum()
                    returns = np.divide(pnl, weights, out=exact(rb[i]), where=weights != 0)
            gp, gb, result = _day(nav, daily, interest, margin, i, weights, total, returns)
            daily_active[i] = gp-gb
            _, a, s, interaction, timing, cost = result
            effects = np.concatenate((a, s, interaction, [timing, cost]))
            # Opposing errors on different days must not cancel at the end.
            _check(gp-gb-effects.sum())
            if method == "carino":
                if min(gp, gb) <= 0:
                    return None
                left += effects/log_mean(gp, gb)
            else:
                # Each running sum applies the opposite portfolio's suffix
                # to earlier terms without storing a Decimal weight path.
                left = gb*left + pp*effects
                right = gp*right + bp*effects
            pp, bp = pp*gp, bp*gb
            path.append(float(bp*nav[0]))
        linked = left*log_mean(pp,bp) if method == "carino" else (left+right)/2
        components = linked[:-2].reshape(3,n)
        by_group = components.sum(axis=0)
        _check(pp-bp-by_group.sum()-linked[-2]-linked[-1])
        return (float(pp-bp), np.asarray(path,dtype=float), by_group.astype(float),
                components.astype(float), float(linked[-2]), float(linked[-1]), daily_active)
