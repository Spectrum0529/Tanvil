"""Integer-ledger attribution and multi-period Brinson-Fachler linking."""
from collections.abc import Mapping
from copy import copy, deepcopy
from itertools import chain
from math import fsum, isfinite
from threading import Lock

import numpy as np

from .data import _labels
from .report import ResearchResult, provenance

CASH = "__CASH__"
FIELDS = ("price_pnl_atoms", "dividend_pnl_atoms", "fees_atoms", "commission_atoms",
          "sell_tax_atoms", "dividend_tax_atoms", "slippage_atoms", "traded_atoms")
_BRINSON_ROW_FIELDS = ("beginning_value_atoms", "passive_pnl_atoms")


def _groups(data, column, values=None, *, window=None):
    if values is None:
        values = data.features.get(column)
    if values is None:
        if len(data.dates) > 10_000_000:
            raise ValueError("attribution group budget exceeded")
        return None, ["Unclassified"]
    raw = np.asarray(values)
    valid = data.feature_validity.get(column)
    limited = window is not None and raw.ndim == 2
    if limited:
        if raw.shape != data.close_atoms.shape:
            raise ValueError("invalid attribution group dimensions")
        raw = raw[window]
        if valid is not None:
            valid = valid[window]
            if valid.all():
                valid = None
    if valid is not None:
        raw = raw[valid]
    if raw.dtype.hasobject:
        raw = _labels(raw)
    if raw.dtype.kind in "fc":
        raw = np.where(np.isfinite(raw), raw, np.nan)
    categories, inverse = np.unique(raw, return_inverse=True)
    text = categories.astype(str)
    if categories.dtype.kind in "fc":
        text = np.where(np.isfinite(categories), text, "Unclassified")
    elif categories.dtype.kind not in "biu":
        text = np.where(np.char.strip(text) == "", "Unclassified", text)
    # The cash bucket has a reserved spelling independent of the input taxonomy.
    if CASH in text:
        occupied = set(text)
        alternative = CASH + " (feature)"
        i = 1
        while alternative in occupied:
            i += 1
            alternative = f"{CASH} (feature {i})"
        text = np.where(text == CASH, alternative, text)
    if valid is not None:
        text = np.append(text, "Unclassified")
    names, display_codes = np.unique(text, return_inverse=True)
    if not 1 <= len(names) <= 4096 or len(data.dates) * len(names) > 10_000_000:
        raise ValueError("attribution group budget exceeded")
    codes = display_codes.astype("<u2")[inverse].reshape(raw.shape)
    if valid is not None:
        full = np.full(valid.shape, display_codes[-1], dtype="<u2")
        full[valid] = codes
        codes = full
    if limited:
        # The native interface expects a full panel. Never derive a category
        # name, including a reserved cash alias, from unobserved rows.
        full = np.zeros(data.close_atoms.shape,dtype="<u2")
        full[window] = codes
        codes = full
    return codes, names.tolist()


def _leg_names(names):
    occupied = {*names, CASH}
    result = []
    for side in ("long", "short"):
        for name in names:
            base = f"{name} ({side})"
            label = base
            i = 0
            while label in occupied:
                i += 1
                label = base + (" (feature)" if i == 1 else f" (feature {i})")
            occupied.add(label)
            result.append(label)
    return result


def _group_amounts(raw, count):
    """Each exact row contains beginning values, passive P&L, timing and costs."""
    width = raw.pop("audit_group_width")
    packed = raw.pop("audit_group_bytes")
    if width == 8:
        amounts = np.frombuffer(packed, "<i8")
    elif width == 16:
        words = np.frombuffer(packed, dtype=[("low", "<u8"), ("high", "<i8")])
        amounts = (words["high"].astype(object) << 64) + words["low"].astype(object)
    else:
        def postings():
            data = memoryview(packed)
            offset = 0
            while offset < len(data):
                size = int.from_bytes(data[offset:offset+8], "little", signed=True)
                offset += 8
                end = offset + abs(size)
                magnitude = int.from_bytes(data[offset:end], "little")
                yield -magnitude if size < 0 else magnitude
                offset = end
        amounts = np.fromiter(postings(), dtype=object)
    return amounts.reshape(-1, 2*count+2)


class _AttributionData(Mapping):
    """Share exact postings privately and return detached Brinson rows."""
    def __init__(self, values):
        self._values = dict(values, brinson=None)
        self._pending = values["brinson"]
        self._brinson = None
        self._lock = Lock()

    def __getitem__(self, key):
        if key != "brinson":
            return self._values[key]
        details = self._materialize_brinson()
        if details is None:
            return None
        public = dict(details, groups=details["groups"].copy())
        for field, value in details.items():
            if field in _BRINSON_ROW_FIELDS:
                public[field] = tuple(map(list, value))
            elif isinstance(value, dict):
                public[field] = value.copy()
            elif isinstance(value, np.ndarray):
                # A read-only buffer also prevents re-enabling writes on the public view.
                public[field] = np.asarray(memoryview(value).toreadonly())
        return public

    def _brinson_fields(self, *keys):
        """Copy linked summaries without expanding the exact day-by-group postings."""
        with self._lock:
            details = self._pending if self._pending is not None else self._brinson
            if details is None:
                return None
            return {key: value.copy() if isinstance(value, dict) else value
                    for key in keys if (value := details.get(key)) is not None}

    def _materialize_brinson(self):
        with self._lock:
            if self._pending is not None:
                details = dict(self._pending)
                for field in _BRINSON_ROW_FIELDS:
                    rows = details[field]
                    if isinstance(rows, np.ndarray):
                        rows = rows.tolist()
                    details[field] = tuple(map(tuple, rows))
                self._brinson = details
                self._pending = None
            return self._brinson

    def __getstate__(self):
        return self._values, self._materialize_brinson()

    def __setstate__(self, state):
        self._values, self._brinson = state
        self._pending = None
        self._lock = Lock()

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class _AttributionResult(ResearchResult):
    """Keep native audit rows private until the caller requests records."""
    def __init__(self, data, raw, amounts):
        self._records_lock = Lock()
        super().__init__("Portfolio attribution", _AttributionData(data))
        self._pending_record = raw, amounts, raw.pop("audit_trades")

    def __getstate__(self):
        # Transfer only materialized Python records, never native handles or locks.
        return self.title, self._data, self.records

    def __setstate__(self, state):
        title, data, records = state
        if isinstance(data, dict):
            data = _AttributionData(data)
        self._records_lock = Lock()
        super().__init__(title, data, records=records)

    def __copy__(self):
        title, data, records = self.__getstate__()
        copied = type(self).__new__(type(self))
        copied.__setstate__((title, copy(data), records))
        return copied

    def __deepcopy__(self, memo):
        copied = type(self).__new__(type(self))
        memo[id(self)] = copied
        copied.__setstate__(deepcopy(self.__getstate__(), memo))
        return copied

    @property
    def records(self):
        with self._records_lock:
            if self._pending_record is not None:
                raw, amounts, trades = self._pending_record
                n = (amounts.shape[1]-2)//2
                groups = [(row[:n], row[n:2*n], row[-2], row[-1]) for row in amounts.tolist()]
                self._records = [dict(raw, audit_groups=groups, trades=trades.unpack())]
                self._pending_record = None
            return self._records

    @records.setter
    def records(self, rows):
        with self._records_lock:
            self._records = rows
            self._pending_record = None


def _log_mean(p, b):
    # Reciprocal Cariño coefficient on positive gross returns. Keep the small
    # operand intact when the relative change would round to -1.
    delta = np.abs(p - b)
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        x = delta/np.minimum(p, b)
        logs = np.log1p(x)
        overflow = np.isinf(x)
        if overflow.any():
            logs = np.where(overflow, np.abs(np.log(p)-np.log(b)), logs)
        return np.where(delta == 0., b, delta/logs)


def _carino(gp, gb, total_p, total_b):
    return _log_mean(total_p, total_b)/_log_mean(gp, gb), "carino", float(total_p-total_b)


def _path(gross):
    levels = np.empty(len(gross)+1)
    levels[0] = 1.
    np.cumprod(gross, out=levels[1:])
    return levels


def _index_path(gross, rates):
    """Apply first-order product corrections to every benchmark prefix."""
    path = _path(gross)
    if max(path.max(), gross.max()) >= 2**53:
        return path, float(path[-1]-1.)

    # Dekker's split recovers the product rounding error from two shorter significands.
    def split(x):
        z = (2**27+1)*x
        high = z-(z-x)
        return high, x-high

    # Bound scratch space independently of the length of the history.
    correction = np.zeros_like(gross)
    for start in range(0, len(gross), 65536):
        k = slice(start, start+65536)
        p, q, g = path[:-1][k], path[1:][k], gross[k]
        a, b = split(p)
        c, d = split(g)
        error = ((a*c-q + b*c) + a*d) + b*d
        np.divide(error, q, out=correction[k], where=q >= np.finfo(float).tiny)
        # Include the low bits of 1+r. Below 1/2 the reconstructed gross
        # multiplier itself is more accurate than the signed return.
        correction[k] += np.divide(rates[k]-(g-1.), g, out=np.zeros_like(g), where=g >= .5)
    np.cumsum(correction, out=correction)
    correction *= path[1:]
    net = float(path[-1]-1.+correction[-1])
    path[1:] += correction
    return path, net


def _link(p, b, requested, paths=None):
    if paths is None:
        gp, gb = 1.+p, 1.+b
        pp, bp = _path(gp), _path(gb)
        active = float(pp[-1]-bp[-1])
    else:
        gp, gb = p, b
        pp, bp, active = paths
    tiny = np.finfo(float).tiny
    if requested == "carino" and pp.min() >= tiny and bp.min() >= tiny:
        coefficients, method, _ = _carino(gp, gb, pp[-1], bp[-1])
        return coefficients, method, active

    def suffix(path, gross):
        if path.min() >= tiny and np.isfinite(path[-1]):
            return path[-1]/path[1:]
        return _path(gross[::-1])[-2::-1]

    return (pp[:-1]*suffix(bp, gb)+bp[:-1]*suffix(pp, gp))/2., "frongello", active


def _effects(wp, xp, wb, rb, total, margin):
    """Daily Brinson effects, shared by the vector and high-precision paths."""
    rp = np.divide(xp, wp, out=rb.copy(), where=wp != 0)
    alloc = (wp-wb)*(rb-total)
    sel = wb*(rp-rb)
    interaction = (wp-wb)*(rp-rb)
    # Zero net cash can still earn a rebate or pay financing. Keep that
    # contribution with cash even though it has no holding return.
    unweighted = np.where(wp == 0, xp, 0)
    if margin:
        interaction[..., -1] += unweighted[..., -1]
        unweighted[..., -1] = 0
    # Cash-in-lieu with a zero-valued beginning position belongs to timing.
    return rp, alloc, sel, interaction, unweighted.sum(axis=-1)


def _benchmark_input(benchmark):
    if benchmark is None:
        return "equal_weight_universe", None
    from ._numeric import _float_input
    if isinstance(benchmark, Mapping) and "weights" in benchmark:
        weights = _float_input(benchmark["weights"], allow_missing=False)
        limit = 1. + 1e-12
        if weights.ndim == 2 and (weights >= 0).all() and (weights <= limit).all():
            # Sum nonnegative terms in bounded blocks. Each input encounters at most
            # one rounding per addition in its own block at each level.
            partial = weights
            steps = 0
            while partial.size and partial.shape[1] > 2048:
                partial = np.add.reduceat(partial, np.arange(0, partial.shape[1], 128), axis=1)
                steps += 128
            bound = (steps + partial.shape[1])*np.finfo(float).eps
            near = np.flatnonzero(partial.sum(axis=1) >= limit-bound)
            if all(fsum(weights[i]) <= limit for i in near):
                return "external_benchmark_weights", weights
        raise ValueError("benchmark weights must match the market and be finite long-only weights")
    source = benchmark["returns"] if isinstance(benchmark, Mapping) else benchmark
    returns = _float_input(source, allow_missing=False)
    if returns.ndim != 1 or not np.isfinite(returns).all() or (returns < -1).any():
        raise ValueError("benchmark returns must align with attribution sessions and be >= -1")
    return "external_benchmark_returns", returns


def _benchmark(m, groups, n_groups, start, periods, benchmark):
    from . import _engine
    name, values = benchmark
    shape = (periods, len(m.data.symbols))
    explicit = name == "external_benchmark_returns"
    if values is not None:
        full_shape = (len(m.data.dates)-1,) if explicit else m.data.close_atoms.shape
        if values.shape == full_shape:
            values = values[start:start+periods]
        if values.shape != ((periods,) if explicit else shape):
            raise ValueError("benchmark inputs must match the attribution window")
    if not periods:
        return None

    ids = groups if groups.ndim == 1 else groups[start:start+periods]
    weights = values.astype("<f8", copy=False).tobytes() if name == "external_benchmark_weights" else None
    args = m.handle, start, periods, ids.tobytes(), n_groups, weights
    shape = (periods, n_groups)
    if weights is None:
        grouped, changes = _engine.benchmark_inputs(*args, not explicit)
        positions = np.frombuffer(grouped, "<f8").reshape(shape)
        out = np.column_stack((positions, ~positions.any(axis=1)))
    else:
        grouped, changes = _engine.benchmark_inputs(*args, include_cash=True)
        out = np.frombuffer(grouped, "<f8").reshape(periods, n_groups+1).copy()
    # Keep an explicit benchmark in its original units. Splitting a -100%
    # return into weights and adding it back can even turn wealth negative.
    pnl = values.copy() if explicit else np.column_stack(
        (np.frombuffer(changes, "<f8").reshape(shape), np.zeros(periods)))
    return out, pnl, name


def _portfolio_path(nav, invested):
    """Calculate cash and cumulative wealth from the same integer NAV."""
    # Bound every partial sum before using a fixed-width accumulator.
    limit = (2**63-1)//max(1, invested.shape[1])
    if invested.size and invested.dtype == np.int64 and invested.min() >= -limit and invested.max() <= limit:
        holdings = invested.sum(axis=1, dtype=np.int64)
        # Both balances and their difference fit the binary64 significand.
        if nav[0] > 0 and max(nav) <= 2**52 and holdings.min() >= -2**52 and holdings.max() <= 2**52:
            values = np.asarray(nav, dtype=np.int64)
            base = values[:-1]
            cash = np.divide(base-holdings, base, out=np.ones(len(base)), where=base > 0)
            return cash, values/nav[0]
        holdings = holdings.tolist()
    else:
        holdings = invested.sum(axis=1, dtype=object)
    cash = np.fromiter(((a-b)/a if a > 0 else 1. for a,b in zip(nav,holdings)), float, len(holdings))
    path = np.fromiter((x/nav[0] if nav[0] else 1. for x in nav), float, len(nav))
    return cash, path


def _daily_residual(active, total, timing, cost, components):
    """Reconcile the rounded effects before errors on different days can cancel."""
    residual = active-total-timing-cost
    reverse = active-(total+timing+cost)
    np.copyto(residual, reverse, where=np.abs(reverse) > np.abs(residual))
    # Bound roundoff along the longest addition path. Check individual terms
    # when even the group sum could hide an error at the reporting tolerance.
    magnitude = np.abs(active)+np.abs(timing)+np.abs(cost)
    width = components[0].shape[1]
    budget = np.finfo(float).eps*(width+6)
    # The largest summand in each matrix bounds every row. Allow an
    # extra term for rounding, then check rows if the bound is inconclusive.
    bound = magnitude.max()+(width+1)*sum(np.abs(v).max() for v in components)
    if bound*budget+np.abs(residual).max() < 1e-10:
        return residual
    for values in components:
        magnitude += np.abs(values).sum(axis=1)
    for i in np.flatnonzero(magnitude*budget+np.abs(residual) >= 1e-10):
        try:
            exact = -fsum(chain(*(v[i] for v in components), (timing[i], cost[i], -active[i])))
        except (OverflowError, ValueError):
            exact = float("inf")
        if abs(exact) > abs(residual[i]):
            residual[i] = exact
    return residual


def _linked_error(active, contribution, components, linked_timing, linked_cost):
    """Check the rounded numbers exposed by both public views."""
    allocation, selection, interactions = components
    component_error = np.abs(allocation+selection+interactions-contribution).max()
    # Check both directions. Otherwise a large group total can swallow a
    # small active return on subtraction or a small cost on addition.
    grouped = contribution.sum()
    residual = float(active-grouped-linked_timing-linked_cost)
    reconstructed = float(active-(grouped+linked_timing+linked_cost))
    if not (isfinite(residual) and isfinite(reconstructed) and isfinite(component_error)):
        return residual, float("inf")
    error = max(abs(residual), abs(reconstructed), component_error)
    try:
        a, s, i, total = map(fsum, (allocation, selection, interactions, contribution))
        balance = (linked_timing,linked_cost,-active)
        error = max(error, abs(a+s+i-total), abs(total+linked_timing+linked_cost-active),
                    abs(a+s+i+linked_timing+linked_cost-active),
                    abs(fsum((a,s,i,*balance))), abs(fsum(chain(contribution,balance))),
                    abs(fsum(chain(allocation,selection,interactions,balance))),
                    max(abs(fsum((x,y,z,-g))) for x,y,z,g in zip(allocation,selection,interactions,contribution)))
    except OverflowError:
        return residual, float("inf")
    return residual, error


@np.errstate(all="ignore")  # _link classifies subnormal wealth before choosing a method.
def _brinson(m, names, codes, raw, amounts, ratios, cash_ratios, first_interest, benchmark, linking, split,
             interest=None):
    nav = raw["nav_atoms"]
    skip = raw["n_obs"] - raw["n_active"]
    if first_interest is not None:
        skip = min(skip, first_interest)
    periods = raw["n_obs"] - skip
    start = raw["start_day"] + skip
    benchmark_groups = _benchmark(m, codes, len(names), start, periods, benchmark)
    if benchmark_groups is None:
        return None, [], ["no_active_bars_for_brinson"]
    if not np.isfinite(ratios).all() or (cash_ratios is not None and not np.isfinite(cash_ratios).all()):
        # Exact postings survive even when a return or a leg exceeds binary64.
        return None, [], ["brinson_float_range_exceeded"]
    if split:
        names = _leg_names(names)
    daily = amounts[skip:skip+periods]
    invested, passive = daily[:, :len(names)], daily[:, len(names):-2]
    ratios = ratios[skip:skip+periods]
    wp, xp = ratios[:, :len(names)], ratios[:, len(names):2*len(names)]
    t, c = ratios[:, -3].copy(), ratios[:, -2].copy()
    rp_total = ratios[:, -1]
    # At this magnitude binary64 cannot reliably distinguish the gross
    # multiplier 1+r from r. Keep the integer journal without linking it.
    if np.any(rp_total >= 2**53):
        return None, [], ["brinson_float_range_exceeded"]
    try:
        cash, portfolio = _portfolio_path(nav[skip:skip+periods+1], invested)
        net = (nav[skip+periods]-nav[skip])/nav[skip] if nav[skip] else 0.
    except OverflowError:
        return None, [], ["brinson_float_range_exceeded"]
    wp = np.column_stack((wp, cash))
    cash_pnl = np.zeros(periods) if cash_ratios is None else cash_ratios[skip:skip+periods]
    xp = np.column_stack((xp, cash_pnl))
    wb, xb, name = benchmark_groups
    rb_total = xb if xb.ndim == 1 else xb.sum(axis=1)
    source = (m,codes,start,xb if xb.ndim == 1 else benchmark[1]) if m is not None else None
    gb = 1.+rb_total
    rb = np.broadcast_to(rb_total[:,None], wb.shape)
    if xb.ndim == 2:
        rb = np.divide(xb, wb, out=rb.copy(), where=wb != 0.)
        # A local comparison does not depend on whether a short leg exists.
        # Zero exposure leaves the benchmark weight and total unchanged.
        missing = wb[:, :-1] == 0.
        if (split or name == "external_benchmark_weights") and missing.any():
            industry = rb[:, :-1]
            industry[missing] = 0.
            if name == "external_benchmark_weights":
                base, pnl, _ = _benchmark(m, codes, industry.shape[1], start, periods, _benchmark_input(None))
                np.divide(pnl[:, :-1], base[:, :-1], out=industry,
                          where=missing & (base[:, :-1] > 0.))
    if split:
        # The benchmark owns the ordinary group only. A short is measured
        # against that same group's return, including on a reversal day.
        wb = np.column_stack((wb[:, :-1], np.zeros_like(wb[:, :-1]), wb[:, -1]))
        rb = np.column_stack((rb[:, :-1], rb[:, :-1], rb[:, -1]))
    margin = raw["config"]["initial_margin_bps"] is not None
    rp, alloc, sel, interaction, timing = _effects(wp,xp,wb,rb,rb_total[:,None],margin)
    t += timing
    daily_active = rp_total-rb_total
    if source is not None and xb.ndim == 2:
        recover = gb < .5
        if benchmark[1] is not None:
            # Even a normal group can contain only subnormal products.
            # Bound their combined rounding error before dividing by weight.
            floor = np.finfo(float).tiny * len(m.data.symbols)
            recover |= ((wb > 0.) & (wb < floor)).any(axis=1)
        if recover.any():
            from ._brinson_precision import _recover
            _recover(source, split, np.flatnonzero(recover),
                     (nav[skip:], daily, None if interest is None else interest[skip:], margin),
                     (wb, rb, gb, rb_total), (rp, alloc, sel, interaction, t, c, daily_active))
    values = alloc+sel
    values += interaction
    group_total = values.sum(axis=1)
    daily_components = alloc, sel, interaction
    daily_residual = _daily_residual(daily_active, group_total, t, c, daily_components)
    # Subtracting one can discard surviving wealth below 1/2. Recover
    # gross multipliers at their source before testing the Cariño domain.
    gp = 1.+rp_total
    drawdown = gp.min() < .5
    if drawdown:
        gp = np.fromiter((b/a if a else 1. for a,b in zip(nav[skip:],nav[skip+1:])), float, periods)
    wealth, benchmark_net = _index_path(gb, rb_total)
    # Near a complete drawdown both net returns may round to -1.
    difference = (float(portfolio[-1]-wealth[-1]) if max(portfolio[-1], wealth[-1]) < .5
                  else net-benchmark_net)
    linked, used, active = _link(gp, gb, linking, (portfolio, wealth, difference))
    if (not np.isfinite(active) or not np.isfinite(linked).all()
            or not all(np.isfinite(x).all() for x in (daily_residual, rp_total, rb_total, wp, xp, rp, rb))):
        return None, [], ["brinson_float_range_exceeded"]
    groups = [*names, CASH]
    daily_error = float(np.abs(daily_residual).max())
    # Close tracking of two large wealth paths can leave a small active
    # return. Its spacing gives no bound on the subtraction error.
    peak = max(1., np.abs(linked).max(), abs(wealth[-1]), gp.max(), gb.max(), portfolio[-1])
    # Allow for rounding both each daily ratio and each multiplication
    # on two paths. An underflowed multiple can still represent positive NAV.
    steps = max(4*periods, 64)
    # A nonzero signed return can disappear when forming 1+r, even
    # though the linked difference is a representable binary64 number.
    lost = ((gp == 1.) & (rp_total != 0.) | (gb == 1.) & (rb_total != 0.)).any()
    precise = lost or daily_error > 1e-10 or np.spacing(peak)*steps > 1e-10
    # Recover cancellation at the source. A discrepant linker output must
    # still reach the independent residual check below.
    if (drawdown and np.any((gp != gb) & (rp_total == rb_total))) or (difference and not daily_active.any()):
        precise = True
    low, tiny = wealth.min(), np.finfo(float).tiny
    if tiny/2 <= low <= 2*tiny and source is not None:
        # The product correction itself can underflow at the domain edge.
        if linking == "carino" and portfolio.min() >= tiny:
            from ._brinson_precision import _carino_domain
            used = _carino_domain(source, wb, split)
        precise = True
    elif low < tiny:
        first = np.argmax(wealth[1:] < tiny)
        precise |= gb[first] > 0.
    if not precise:
        # Reuse the private P&L buffer for pairwise summation along contiguous days.
        weighted = xp.reshape(values.T.shape)
        contribution = np.multiply(values.T, linked, out=weighted).sum(axis=1)
        linked_timing, linked_cost = float(linked @ t), float(linked @ c)
        components = linked @ alloc, linked @ sel, linked @ interaction
        benchmark_path = wealth*nav[skip]
        # Individually small groups can add up to large opposing totals.
        peak = max(peak, abs(linked_timing), abs(linked_cost),
                   *(np.abs(x).sum() for x in (*components, contribution)))
        residual, error = _linked_error(active, contribution, components, linked_timing, linked_cost)
        precise = isfinite(peak) and np.spacing(peak)*max(steps,len(groups)) > 1e-10
        if not precise and 1e-10 < error < float("inf") and np.spacing(abs(active))*64 <= 1e-10:
            # An inconsistent linker is an error. Otherwise retry the full
            # reconstruction and check its rounded results before publishing.
            if abs(portfolio[-1]-wealth[-1]-active) > 1e-10:
                raise ArithmeticError(f"Brinson reconciliation residual {error:g}")
            precise = True
    if precise:
        from ._brinson_precision import _precise_link
        rebuilt = _precise_link(nav[skip:],daily,None if interest is None else interest[skip:],
                                wb,xb,rb,margin,peak,used,source,split,lost)
        if rebuilt is None:
            return None, [], ["brinson_float_range_exceeded"]
        active, benchmark_path, contribution, components, linked_timing, linked_cost, daily_active = rebuilt
        # A small active return can vanish if we round both gross returns
        # before subtracting. Check the public effects against the exact difference.
        daily_residual = _daily_residual(daily_active, group_total, t, c, daily_components)
        daily_error = float(np.abs(daily_residual).max())
        if not isfinite(daily_error) or daily_error > 1e-10:
            return None, [], ["brinson_float_range_exceeded"]
        residual, error = _linked_error(active, contribution, components, linked_timing, linked_cost)
    if error > 1e-10 or not np.isfinite(benchmark_path).all():
        return None, [], ["brinson_float_range_exceeded"]
    allocation, selection, interactions = components
    details = dict(benchmark=name, linking_requested=linking, linking_used=used, groups=groups,
                   first_return_day=start+1, n_active=periods,
                   linked_by_group=dict(zip(groups, contribution.tolist())),
                   linked_allocation=dict(zip(groups, allocation.tolist())),
                   linked_selection=dict(zip(groups, selection.tolist())),
                   linked_interaction=dict(zip(groups, interactions.tolist())),
                   linked_trading_timing=linked_timing, linked_costs_drag=linked_cost,
                   active_return=active, brinson_residual=residual, max_daily_residual=daily_error,
                   portfolio_weights=wp, benchmark_weights=wb, portfolio_holding_returns=rp,
                   benchmark_group_returns=rb, cash_weight=cash, trading_timing=t, costs_drag=c,
                   daily_active_return=daily_active, daily_residual=daily_residual,
                   beginning_value_atoms=invested, passive_pnl_atoms=passive)
    notes = ["carino_fell_back_to_frongello"] if used != linking else []
    if name == "external_benchmark_returns":
        notes.append("aggregate_benchmark_return_applied_uniformly_across_benchmark_groups")
    benchmark_nav = [nav[skip]]*skip + benchmark_path.tolist()
    return details, benchmark_nav, notes


def _concentration(net, raw, count, warnings):
    from ._numeric import _centered_sharpe
    winners = sorted((j for j in range(len(net)) if net[j] > 0), key=lambda j: net[j], reverse=True)
    gross_win = sum(net[j] for j in winners)
    gross_loss = -sum(v for v in net if v < 0)
    positive = [max(v,0)/gross_win if gross_win else 0. for v in net]
    negative = [max(-v,0)/gross_loss if gross_loss else 0. for v in net]
    # Keep the sums in integer atoms until each final ratio is rounded.
    squares = sum(net[j]**2 for j in winners)
    daily = np.frombuffer(raw["audit_daily_bytes"], "<f8").reshape(-1,len(net))[:count]
    r = np.frombuffer(raw["returns_bytes"], "<f8")
    sensitivity = {}
    for n in (1, 3, 5):
        if not winners and len(r):
            sensitivity[str(n)] = dict(net_return=raw["net_return"], sharpe=raw["sharpe"])
            continue
        net_return = sharpe = None
        with np.errstate(over="raise", invalid="raise"):
            try:
                without = r-daily[:, winners[:n]].sum(axis=1)
            except (FloatingPointError, OverflowError):
                without = None
            if without is not None and len(without) and np.isfinite(without).all():
                try:
                    net_return = float(np.prod(1. + without) - 1.)
                    if not isfinite(net_return):
                        net_return = None
                except (FloatingPointError, OverflowError):
                    net_return = None
                try:
                    sharpe = _centered_sharpe(without)[0]
                    if not isfinite(sharpe):
                        sharpe = None
                except (FloatingPointError, OverflowError):
                    sharpe = None
        if len(r) and (net_return is None or sharpe is None):
            warnings.append("winner_sensitivity_float_range_exceeded")
        sensitivity[str(n)] = dict(net_return=net_return, sharpe=sharpe)
    loss_count = sum(v < 0 for v in net)
    closed = len(winners) + loss_count
    payoff = None
    if winners and loss_count:
        try:
            payoff = (gross_win/len(winners))/(gross_loss/loss_count)
        except OverflowError:
            pass
        if payoff is None or not isfinite(payoff):
            # A single Python int / int aligns the bit lengths before rounding.
            try:
                payoff = (gross_win*loss_count)/(gross_loss*len(winners))
            except OverflowError:
                payoff = None
            if payoff is None or not isfinite(payoff):
                payoff = None
                warnings.append("win_loss_payoff_float_range_exceeded")
    hhi_time = raw["audit_hhi_sum"]/max(1, raw["n_active"])
    if not isfinite(hhi_time):
        hhi_time = None
        warnings.append("holding_time_hhi_float_range_exceeded")
    return dict(gross_winner_atoms=gross_win, gross_loser_atoms=gross_loss, gross_winner_shares=positive,
                gross_loser_shares=negative, gross_winner_hhi=squares/gross_win**2 if winners else 0.,
                gross_winner_n_eff=gross_win**2/squares if winners else 0.,
                **{f"gross_winner_top_{n}": sum(net[j] for j in winners[:n])/gross_win if winners else 0. for n in (1,5,10)},
                net_return_without_top_winners=sensitivity,
                holding_time_weighted_hhi=hhi_time,
                win_rate=len(winners)/closed if closed else 0.,
                win_loss_payoff_ratio=payoff)


def _last_ticker(labels, mask, end, j, start=0):
    if labels.ndim == 1:
        labels = labels[j:j+1]
        if mask is not None:
            mask = mask[j:j+1]
    else:
        labels = labels[start:end,j]
        if mask is not None:
            mask = mask[start:end,j]
    for i in range(len(labels)-1,-1,-1):
        if mask is not None and not mask[i]:
            continue
        value = labels[i]
        if isinstance(value, np.inexact) and not np.isfinite(value):
            continue
        label = str(value).strip()
        if label:
            return label
    return None


def attribution(market, strategy, *, group_by="sector", benchmark=None, linking="carino",
                counterfactual_zero_cost=False, breakdown=False, option_risk=False, shocks=(), stress_grid=None, start_day=0, end_day=None, **rules):
    """Reconcile exact per-security postings and explain active return."""
    return _attribution(None, market, strategy, group_by=group_by, benchmark=benchmark, linking=linking,
                        counterfactual_zero_cost=counterfactual_zero_cost, breakdown=breakdown, option_risk=option_risk,
                        shocks=shocks, stress_grid=stress_grid, start_day=start_day, end_day=end_day, **rules)


def _attribution(session, market, strategy, recorded=None, /, *, group_by="sector", benchmark=None, linking="carino",
                 counterfactual_zero_cost=False, breakdown=False, option_risk=False, shocks=(), stress_grid=None,
                 start_day=0, end_day=None, **rules):
    from . import _engine, sdk
    if not isinstance(breakdown, bool):
        raise ValueError("breakdown must be a boolean")
    if type(counterfactual_zero_cost) is not bool:
        raise ValueError("counterfactual_zero_cost must be a boolean")
    if not isinstance(linking, str) or linking not in ("carino", "frongello"):
        raise ValueError("linking must be carino or frongello")
    benchmark_input = _benchmark_input(benchmark)
    m = sdk.prepare_market(market)
    if recorded is None:
        strategy = sdk.resolve_strategy(strategy, dict(rules, start_day=start_day, end_day=end_day))
        spec = sdk._spec(m, strategy, {})
    else:
        from .session import _validate_strategy
        from ._replay import verify_attribution
        spec, = _validate_strategy(recorded,m)
    if (type(option_risk) is not bool or not isinstance(shocks,(tuple,list)) or len(shocks)>16
            or (shocks or stress_grid is not None) and not option_risk or option_risk and spec.options is None):
        raise ValueError("option risk requires option legs and at most 16 shocks")
    start_day, end_day = spec.start, spec.end
    first, stop = (0,end_day) if recorded is None else (start_day,start_day+recorded["n_obs"]+1)
    if option_risk:
        from ._option_attribution import explain, grid_spec
        grid = grid_spec(stress_grid,start_day,stop)
    values = None
    if sdk._rebase(m, group_by, spec.reset):
        panel = _engine.scores(m.handle, [("feature",group_by)], spec.reset)
        values = np.frombuffer(panel,"<f8").reshape(m.data.close_atoms.shape)
    window = slice(first,stop) if recorded is not None and (first or stop<len(m.data.dates)) else None
    codes, names = _groups(m.data, group_by, values, window=window)
    if codes is not None and codes.shape not in ((len(m.data.symbols),), m.data.close_atoms.shape):
        raise ValueError("invalid attribution group dimensions")
    sdk._register_specs(m, (spec,))
    cooked = _engine.attribute(m.handle, spec, b"" if codes is None else codes.tobytes(), len(names),
                              breakdown=breakdown, zero_cost=bool(counterfactual_zero_cost))
    scenarios = cooked.pop("audit_scenarios", {})
    wide = "wide_overflow" in cooked
    raw = sdk._finish(m, cooked, (spec,))
    if recorded is not None:
        verify_attribution(raw,recorded)
    if session is not None:
        # Capture the executed recipe and exact returns before adding report-only fields.
        trial = {k:v for k,v in raw.items() if not k.startswith("audit_") or k == "audit_tier"}
        session._record([trial], "full", specs=[spec])
    warnings = ["wide_integer_attribution_fallback"] if wide else []
    final = []
    borrow = raw.pop("audit_borrow_fees", None)
    total = 0
    labels = m.data.features.get("display_ticker")
    if labels is not None:
        if labels.shape not in ((len(m.data.symbols),), m.data.close_atoms.shape):
            raise ValueError("invalid display_ticker dimensions")
        label_mask = m.data.feature_validity.get("display_ticker")
    end_codes = codes if codes is None or codes.ndim == 1 else codes[stop-1]
    for j, (symbol, counts, held, weights) in enumerate(zip(m.data.symbols, raw["audit_totals"],
           raw["audit_holding_days"], raw["audit_weight_sum"])):
        row = dict(zip(FIELDS, counts))
        row["borrow_fee_atoms"] = borrow[j] if borrow is not None else 0
        net = row["price_pnl_atoms"] + row["dividend_pnl_atoms"] - row["fees_atoms"] - row["borrow_fee_atoms"]
        total += net
        sector = names[int(end_codes[j])] if end_codes is not None else "Unclassified"
        row.update(symbol=symbol, sector=sector, net_pnl_atoms=net, holding_days=held,
                   average_weight=weights/max(1,raw["n_active"]) if isfinite(weights) else None)
        if labels is not None:
            row["display_ticker"] = _last_ticker(labels, label_mask, stop, j, first)
        final.append(row)
    net_interest = raw["cash_interest_atoms"] + raw["short_rebate_atoms"] - raw["margin_interest_atoms"]
    residual = (total + net_interest + raw["bankruptcy_writeoff_atoms"]
                - (raw["nav_atoms"][-1] - raw["nav_atoms"][0]))
    if residual:
        raise ArithmeticError(f"attribution residual {residual} atoms")
    split = raw.pop("audit_split_legs")
    count = len(names) * (2 if split else 1)
    amounts = _group_amounts(raw, count)
    ratios = np.frombuffer(raw.pop("audit_ratio_bytes"), "<f8").reshape(-1, 2*count+3)
    cash_ratio_bytes = raw.pop("audit_cash_interest_ratio_bytes", None)
    cash_ratios = first_interest = daily = None
    if cash_ratio_bytes is not None:
        daily = raw["daily_cash_interest_atoms"]
        if raw["config"]["initial_margin_bps"] is not None:
            daily = [d + r - f for d, r, f in zip(daily, raw["daily_short_rebate_atoms"],
                                                   raw["daily_margin_interest_atoms"], strict=True)]
        if (raw.pop("audit_cash_interest_atoms") != net_interest
                or raw.pop("audit_daily_cash_interest_atoms") != daily):
            raise ArithmeticError("cash interest attribution mismatch")
        first_interest = next(i-1 for i, amount in enumerate(daily) if amount)
        cash_ratios = np.frombuffer(cash_ratio_bytes, "<f8")
    if codes is None:
        brinson, benchmark_nav = None, []
        warnings.append(f"missing_group_feature:{group_by}")
    else:
        brinson, benchmark_nav, notes = _brinson(m, names, codes, raw, amounts, ratios, cash_ratios,
                                                 first_interest, benchmark_input, linking, split, daily)
        warnings.extend(notes)
    concentration = _concentration([s["net_pnl_atoms"] for s in final], raw, raw["n_obs"], warnings)
    counterfactual = None
    if counterfactual_zero_cost:
        gap = scenarios[0]-raw["nav_atoms"][-1]
        friction = sum(s["fees_atoms"]+s["dividend_tax_atoms"]+s["slippage_atoms"] for s in final)
        counterfactual = dict(zero_cost_final_nav_atoms=scenarios[0], actual_final_nav_atoms=raw["nav_atoms"][-1],
                              final_nav_gap_atoms=gap, direct_friction_atoms=friction,
                              compounding_and_resize_atoms=gap-friction)
    if breakdown:
        for e in raw.get("option_events", ()):
            if e["event"] == "fill":
                raw["audit_traded"][e["day"]-start_day-1] += e["notional_atoms"]
        from ._breakdown import breakdown as summarize
        raw["breakdown"] = summarize(m, raw, scenarios, warnings)
    if option_risk:
        raw["option_risk"], raw["option_exposures"] = explain(m.data,raw,shocks,grid)
        if (raw["option_risk"]["stress"] or {}).get("incomplete_cells"):
            warnings.append("incomplete_option_stress")
        if raw["option_risk"]["unpriced_marks"]:
            warnings.append("incomplete_option_risk")
    # Group membership describes this report, not the underlying stock selection.
    report = dict(audit_tier="EXTERNAL_MATRIX" if benchmark is not None else raw["audit_tier"],
                  causal_scope=raw["causal_scope"])
    if codes is not None:
        report.update(user_attested_features=[group_by],uses_external_features=True)
        warnings.append("upstream_feature_timing_unverified")
    if benchmark is not None:
        warnings.append("external_matrix_history_and_signal_timing_are_unverified")
    meta = provenance([raw,report],warnings=warnings)
    basic = {k: v for k, v in raw.items() if not k.startswith("audit_") or k == "audit_tier"}
    basic.pop("trades", None)
    return _AttributionResult({**basic, **meta, "symbols":final,
        "accounting_residual_atoms":residual, "brinson":brinson, "concentration":concentration,
        "benchmark_nav_atoms":benchmark_nav, "counterfactual":counterfactual,
        "group_by":group_by}, raw, amounts)
