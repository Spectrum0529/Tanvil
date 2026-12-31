"""Build immutable dense panels from locally staged source batches."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal

import numpy as np

from .data import (CORE, MONEY_COLUMNS, OPTIONAL, SPLIT_SCALE, DataError, MarketData,
                   _Links, _check_size, _coverage, _filled, _label)


def _invalid(mask, code, reason, symbols, dates):
    if mask.any():
        i = int(mask.argmax())
        day = None if np.isnat(dates[i]) else dates[i]
        raise DataError(code, reason, symbols[i], day)


def _numeric_feature(name, values, kinds, text_column, need_valid):
    """Use the same exact integer and fractional conversion for all import paths."""
    if not text_column and kinds <= set("biuOUS"):
        if values.dtype.kind == "u" and values.size and int(values.max()) > np.iinfo(np.int64).max:
            raise DataError("INVALID_FEATURE", f"{name} exceeds int64 range")
        try:
            missing = values == None if values.dtype.hasobject else np.zeros(len(values), dtype=bool)
            filled = np.where(missing, 0, values) if missing.any() else values
            integers = filled.astype(np.int64, copy=False)
        except OverflowError as exc:
            raise DataError("INVALID_FEATURE", f"{name} exceeds int64 range") from exc
        except (TypeError, ValueError):
            pass
        else:
            return integers, ~missing, 0, True
    if not text_column:
        try:
            numeric = values.astype(np.float64, copy=False)
        except (TypeError, ValueError):
            pass
        else:
            if values.dtype.hasobject:
                # A fractional row must not silently round an integer in another row.
                large = np.abs(numeric) >= 2**53
                for original, number in zip(values[large], numeric[large]):
                    exact = Decimal(str(original))
                    if exact.is_finite() and exact == exact.to_integral_value() and (
                            not np.isfinite(number) or int(number) != exact):
                        raise DataError("INVALID_FEATURE", f"{name} loses integer precision")
            return numeric, ~np.isnan(numeric) if need_valid else None, np.nan, False
    return None


def _static_numeric(values, valid, stocks, n, missing):
    # Pick a representative only after deduplication, then verify every observation.
    ids = stocks[valid]
    chosen = np.full(n, -1, dtype=np.intp)
    chosen[ids] = np.flatnonzero(valid)
    if not np.array_equal(values[chosen[ids]], values[valid]):
        return None
    observed = chosen >= 0
    result = np.full(n, missing, dtype=values.dtype)
    result[observed] = values[chosen[observed]]
    return result, observed


def _static_labels(values, stocks, n, mapped):
    labels = [None] * n
    for value, j in zip(values, stocks):
        label = _label(value)
        if label or mapped:
            if labels[j] is not None and labels[j] != label:
                return None
            labels[j] = label
    return [label or "" for label in labels]


def _assemble(batches, price_mode, dedup, persist, budget, *, limits=None, compact_static_features=False, mapped=False):
    # Return from the staging frame before creating immutable bytes. This drops
    # projected rows, validity scratch, sort indices and warning temporaries at once.
    args, optional, saved = _panels(batches, price_mode, dedup, persist, budget, None,
                                    limits, compact_static_features, mapped)
    snapshot = budget.companion
    if snapshot:
        source,aux,child,parents = snapshot
        budget.companion = None
        optional["_parents"] = parents
        if b"tanvil.coverage" in aux:
            optional["_edges"] = _Links((),_coverage(aux[b"tanvil.coverage"],args[0],parents))
        if b"tanvil.options" in aux:
            from ._option_io import restore
            optional["options"] = restore(source,aux,budget,limits)
    if budget.parents:
        optional["_parents"] = budget.parents
    market = MarketData(*args, **optional, limits=limits)
    proof = (market.calendar_sha256,*budget.matches.items()) if budget.matches else ()
    if not snapshot and not budget.parents and budget.inputs:
        budget.inputs.pop(market.dataset_sha256,None)
        if budget.inputs:
            origins = tuple(sorted(budget.inputs.items(),key=lambda p:p[1]))
            # Keep transitive links even when a root is registered later.
            if budget.index is not None:
                origins,_,_ = budget.index.resolve(market.dataset_sha256,origins,transient=budget.transient)
            market = replace(market,_parents=origins,_edges=_Links((),proof),limits=limits)
    if budget.index is not None and market._parents:
        from ._calendar import ancestor
        # A short source may end before its ancestors. Check the combined
        # calendar, including any direct input whose shift was refined.
        for key,n in market._parents:
            if not snapshot and budget.inputs.get(key)==n:
                continue
            ancestor(budget.index,key,market.price_mode,market.dates,n,budget,limits,
                     budget.transient.active if budget.transient else None)
    if snapshot and child!=market.dataset_sha256:
        if market.options is not None or not (mapped or compact_static_features):
            raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot identity mismatch")
        budget.observe(child,market._parents,budget.synthetic,market._declared_raw)
        links = market._links(((child,p,n) for p,n in market._parents),proof)
        market = replace(market,_parents=((child,0),*market._parents),_edges=links,limits=limits)
    return market,saved


def _panels(batches, price_mode, dedup, persist, budget, select, limits, compact_static_features, mapped=False):
    batches = [batch for batch in batches if len(batch[1])]
    if not batches:
        raise DataError("EMPTY_DATASET", "empty dataset")
    schema = set().union(*(cols for cols, _, _ in batches))
    has_vwap = "vwap" in schema
    has_delist = "delist_price" in schema
    extras = sorted(schema - CORE - OPTIONAL)
    extra_count = len(extras) + int(has_vwap) + int(has_delist)
    rows = sum(len(invalid) for _, invalid, _ in batches)
    # Union schemas may allocate null columns absent from most input files.
    budget.reserve(rows * extra_count * 96, "feature assembly")

    def column(name, default, dtype=None):
        arrays = []
        for cols, invalid, _ in batches:
            values = cols.get(name)
            if values is None:
                values = np.full(len(invalid), default, dtype=dtype)
            arrays.append(np.asarray(_filled(values, default), dtype=dtype))
        return arrays[0] if len(arrays) == 1 else np.concatenate(arrays)

    dates = column("date", np.datetime64("NaT", "D"), "datetime64[D]")
    symbols = column("symbol", None, object)
    _invalid(np.isnat(dates) | (symbols == None), "INVALID_BAR", "missing date or symbol", symbols, dates)
    _invalid(np.concatenate([invalid for _, invalid, _ in batches]), "INVALID_OHLC", "invalid bar field", symbols, dates)
    prices = [column(k, 0, np.int64) for k in MONEY_COLUMNS]
    o, h, low, close = prices
    vwap = column("vwap", 0, np.int64) if has_vwap else None
    delist = column("delist_price", -1, np.int64) if has_delist else None
    if has_vwap:
        _invalid((vwap < 0) | ((vwap > 0) & ((close == 0) | (vwap < low) | (vwap > h))),
                 "INVALID_OHLC", "vwap outside quoted range", symbols, dates)
    volume = column("volume", -1, np.int64)
    dividend = column("cash_dividend", 0, np.int64)
    split = column("split_ratio", 0, np.int64)
    mask = column("in_universe", 1, np.uint8)
    pay = column("pay_date", np.datetime64("NaT", "D"), "datetime64[D]")
    missing_quotes = np.zeros(rows, dtype=np.uint8)
    offset = 0
    for cols, invalid, _ in batches:
        end = offset + len(invalid)
        for name in MONEY_COLUMNS:
            missing = np.ma.getmask(cols[name])
            if missing is not np.ma.nomask:
                missing_quotes[offset:end] += missing
        offset = end
    uniform_quotes = (missing_quotes == 0) | (missing_quotes == len(MONEY_COLUMNS))
    action = (dividend > 0) | ((split > 0) & (split != SPLIT_SCALE))
    if has_delist:
        action |= delist >= 0
    halted_action = ((o == 0) & (h == 0) & (low == 0) & (close == 0) & (volume == 0)
                     & uniform_quotes & action)
    body_low = np.minimum(o, close)
    invalid_quote = (body_low <= 0) | (low <= 0) | (low > body_low) | (h < np.maximum(o, close))
    _invalid((invalid_quote & ~halted_action) | (volume < 0) | (dividend < 0) | (split < 0),
             "INVALID_OHLC", "invalid OHLC, volume or action", symbols, dates)
    _invalid(pay < dates, "INVALID_ACTION", "pay_date precedes ex_date", symbols, dates)
    split[split == 0] = SPLIT_SCALE
    gcd = np.gcd(split, SPLIT_SCALE)
    day_axis, ti = np.unique(dates, return_inverse=True)
    symbol_axis, si = np.unique(symbols, return_inverse=True)
    shape = len(day_axis), len(symbol_axis)
    declared = set().union(*(getattr(cols, "static_features", ()) for cols, _, _ in batches))
    deferred = set(extras) if compact_static_features else declared.intersection(extras)
    dynamic = extra_count - len(deferred)
    _check_size(*shape, dynamic, len(deferred), limits=limits)
    count = shape[0] * shape[1]
    # Charge optional 1D columns at their actual shape before allocating them.
    budget.reserve(count * (192 + dynamic * 24), "dense panel")
    static = 0

    def charge(name, compact):
        nonlocal static, dynamic
        if name in deferred:
            static += int(compact)
            dynamic += int(not compact)
            _check_size(*shape, dynamic, static, limits=limits)
            budget.reserve(24 * (shape[1] if compact else count), "dense panel")

    location = ti * shape[1] + si
    order = np.argsort(location, kind="stable")
    duplicate = np.r_[location[order[1:]] == location[order[:-1]], False]
    if select is not None:
        order = select(order, duplicate, symbols, dates)
    elif dedup == "error" and duplicate.any():
        row = order[duplicate.argmax()]
        raise DataError("DUPLICATE_BAR", "duplicate bar", symbols[row], dates[row], "Remove duplicate or specify dedup='keep_last'")
    else:
        order = order[~duplicate]
    cells = location[order]

    def dense(selected, default):
        result = np.full(shape, default, dtype=selected.dtype)
        result.flat[cells] = selected
        return result

    # Only retained rows and their source declarations determine feature types.
    kept = np.zeros(rows, dtype=bool)
    kept[order] = True
    boundaries = np.cumsum([len(invalid) for _, invalid, _ in batches])[:-1]
    retained = [(cols, text) for (cols, _, text), keep in zip(batches, np.split(kept, boundaries)) if keep.any()]
    budget.selected(day_axis.astype("i8",copy=False),(cols for cols,_ in retained),same_calendar=len(batches)==1)
    if declared:
        # Only retained declarations can set the shape. During sync, a
        # later source cannot retroactively make an existing daily column static.
        declared = set()
        seen = set()
        for cols, _ in retained:
            stated = getattr(cols, "static_features", ())
            declared.update(k for k in stated if k not in seen)
            seen.update(cols)
    if select is not None:
        used = set().union(*(cols for cols, _ in retained))
        extras = sorted(used - CORE - OPTIONAL)
        has_vwap = "vwap" in used
        has_delist = "delist_price" in used
    features, validity = {}, {}
    stocks = si[order] if deferred else None

    def store_numeric(name, values, valid, fill, integer):
        if name in declared:
            collapsed = _static_numeric(values, valid, stocks, shape[1], fill)
            # A static value on a later ticker cannot fill a gap on an earlier alias.
            if collapsed is not None and (not mapped or np.array_equal(collapsed[1][stocks],valid)):
                charge(name, True)
                features[name], stock_valid = collapsed
                if not stock_valid.all():
                    validity[name] = stock_valid
                return
        charge(name, False)
        features[name] = dense(values, fill)
        if integer and (not valid.all() or len(cells) < count):
            validity[name] = dense(valid, False)

    for name in extras:
        kinds = {cols[name].dtype.kind for cols, _ in retained if name in cols}
        # Concatenate mixed physical dtypes as objects to preserve integer precision.
        physical = {cols[name].dtype.kind for cols, _, _ in batches if name in cols}
        values = column(name, None, object if len(physical) > 1 else None)[order]
        text_column = any(name in text for _, text in retained)
        parsed = _numeric_feature(name, values, kinds, text_column, name in declared)
        if parsed is not None:
            store_numeric(name, *parsed)
            continue
        if compact_static_features or name in declared:
            labels = _static_labels(values, stocks, shape[1], mapped)
            if labels is not None:
                charge(name, True)
                width = max(1, max(map(len, labels)))
                budget.reserve(8 * width * shape[1], "categorical panel and snapshot")
                features[name] = np.asarray(labels, dtype=f"U{width}")
                if "" in labels:
                    validity[name] = features[name] != ""
                continue
        charge(name, False)
        width = max(1, max(len(_label(v)) for v in values))
        budget.reserve(8 * width * count, "categorical panel and snapshot")
        labels = np.fromiter((_label(v) for v in values), dtype=f"U{width}", count=len(values))
        features[name] = dense(labels, "")

    warnings = spans = ()
    if price_mode == "raw":
        grouped = order[np.argsort(si[order], kind="stable")]
        grouped_close = close[grouped]
        quoted = grouped_close > 0
        quote_positions = None if quoted.all() else np.flatnonzero(quoted)
        quotes = grouped if quote_positions is None else grouped[quote_positions]
        prev, current = quotes[:-1], quotes[1:]
        # Compute floor(2*p/5) in integers before comparing the opening gap.
        p = grouped_close[:-1] if quote_positions is None else grouped_close[quote_positions[:-1]]
        gaps = np.abs(o[current] - p) > (p // 5 * 2 + p % 5 * 2 // 5)
        candidates = np.flatnonzero((si[prev] == si[current]) & (split[current] == SPLIT_SCALE) & gaps)
        if quote_positions is not None and len(candidates):
            # A marked split between successive quotes can explain the raw gap.
            split_positions = np.flatnonzero(split[grouped] != SPLIT_SCALE)
            left = np.searchsorted(split_positions, quote_positions[candidates], side="right")
            right = np.searchsorted(split_positions, quote_positions[candidates + 1], side="right")
            candidates = candidates[left == right]
        candidates = candidates[np.argsort(location[current[candidates]])]
        warnings = tuple(f"{dates[i]} {symbols[i]}: unmarked opening gap exceeds 40%" for i in current[candidates])
        spans = tuple(zip(ti[prev[candidates]].tolist(),ti[current[candidates]].tolist()))
    counts = Counter()
    for cols,_ in retained:
        counts.update(getattr(cols,"import_counts",{}))
    counts["volume_floor_rows"] += sum(getattr(cols,"floored",0) for cols,_,_ in batches)
    if select is None:
        counts["dedup_removed_rows"] += rows-len(order)
    warnings += tuple(f"{k}={v}" for k,v in counts.items() if v)
    if budget.synthetic or budget.synthetic_map:
        warnings += ("synthetic_market",)
    pay_days = np.where(np.isnat(pay), -1, pay.astype(np.int64))
    panels = [dense(p[order], 0) for p in prices]
    panels.extend((dense(volume[order], 0), dense((split // gcd)[order], 1), dense((SPLIT_SCALE // gcd)[order], 1),
                   dense(dividend[order], 0), dense(pay_days[order], -1), dense(mask[order], 0)))
    vwap_panel = dense(vwap[order], 0) if has_vwap else None
    delist_panel = dense(delist[order], -1) if has_delist else None
    args = (day_axis.astype(np.int64), tuple(symbol_axis), *panels, features, price_mode, warnings, validity)
    saved = None
    if persist:
        columns = dict(date=dates, symbol=symbols, **dict(zip(MONEY_COLUMNS, prices)),
                       volume=volume, split_ratio=split, cash_dividend=dividend,
                       pay_date=pay, in_universe=mask)
        if has_vwap:
            columns["vwap"] = vwap
        if has_delist:
            columns["delist_price"] = delist
        saved = {name: values[order] for name, values in columns.items()}
        for name, panel in features.items():
            if panel.ndim == 1 and panel.dtype.kind == "U":
                # Repeated wide labels and their conversion to Python strings.
                budget.reserve(2 * len(order) * panel.itemsize, "static workspace labels")
            indices = stocks if panel.ndim == 1 else cells
            values = panel.ravel()[indices]
            if name in validity:
                values = np.ma.array(values, mask=~validity[name].ravel()[indices])
            saved[name] = values
    return args, dict(vwap_atoms=vwap_panel, delist_price_atoms=delist_panel, _gaps=spans,
                      _declared_raw=budget.declared_raw), saved


def _load(source, budget, *, price_mode="raw", dedup="error", workspace=None, limits=None, synthetic=False, has_header=True,
          columns=None, compact_static_features=False, symbol_map=None, unmapped_symbol="keep",transient=None,
          volume_rounding="error"):
    from .staging import read_sources
    from ._symbols import resolve
    from .storage import save
    if price_mode not in ("raw", "adjusted") or dedup not in ("error", "keep_last"):
        raise DataError("INVALID_POLICY", "unknown price_mode or dedup policy")
    if type(compact_static_features) is not bool:
        raise DataError("INVALID_POLICY", "compact_static_features requires a boolean")
    if type(synthetic) is not bool:
        raise DataError("INVALID_POLICY", "synthetic requires a boolean")
    if type(volume_rounding) is not str or volume_rounding not in ("error","floor"):
        raise DataError("INVALID_POLICY", "volume_rounding must be 'error' or 'floor'")
    budget.floor_volume = volume_rounding == "floor"
    budget.synthetic = synthetic
    budget.transient = transient
    phase = "load"
    try:
        batches = read_sources(source, adjusted=price_mode == "adjusted", budget=budget, limits=limits,
                               has_header=has_header, columns=columns, mapped=symbol_map is not None)
        batches = resolve(batches, symbol_map, unmapped_symbol, limits, budget)
        market, saved = _assemble(batches, price_mode, dedup, workspace is not None, budget,
                                  limits=limits, compact_static_features=compact_static_features,
                                  mapped=symbol_map is not None)
        market = budget.bind(market,limits)
        if workspace is not None:
            phase = "save"
            budget.publishing(market)
            if market._parents:
                from ._overlay import persist
                persist(workspace,market,limits,budget)
            elif limits is None:
                save(workspace, market, saved, budget)
            else:
                save(workspace, market, saved, budget, limits=limits)
    except DataError:
        raise
    except Exception as exc:
        if phase == "save":
            raise DataError("WORKSPACE_SAVE", f"could not save workspace: {exc}") from exc
        code = "INVALID_PATH" if isinstance(exc, OSError) else "INVALID_SOURCE"
        raise DataError(code, str(exc)) from exc
    return market
