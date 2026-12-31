"""Dated identifier resolution shared by bars and feature overlays."""
from bisect import bisect_right

import numpy as np

from .data import DataError, _filled
from .staging import read_sources

_FIRST = -(1 << 63)
_LAST = (1 << 63) - 1


def _dates(cols, key, size, default):
    if key not in cols:
        return np.full(size, default, dtype="<i8")
    dates = _filled(cols[key], np.datetime64("NaT","D")).astype("datetime64[D]")
    return np.where(np.isnat(dates), default, dates.astype("<i8"))


def _index(source, limits, budget):
    intervals = {}
    for cols, invalid, _ in read_sources(source, kind="mapping", limits=limits, budget=budget):
        n = len(invalid)
        begins = _dates(cols,"start_date",n,_FIRST)
        ends = _dates(cols,"end_date",n,_LAST)
        for ticker, symbol, start, end in zip(cols["ticker"],cols["symbol"],begins,ends):
            if start > end:
                raise DataError("INVALID_SYMBOL_MAP", "start_date exceeds end_date", ticker)
            intervals.setdefault(ticker,[]).append((int(start),int(end),symbol))
    if not intervals:
        raise DataError("EMPTY_DATASET", "empty symbol map")
    for ticker, rows in intervals.items():
        rows.sort()
        if any(prev[1] >= curr[0] for prev,curr in zip(rows, rows[1:])):
            raise DataError("OVERLAPPING_SYMBOL_MAP", "overlapping closed intervals", ticker)
        # Bisect start dates only. Distinct intervals can share the same persistent ID.
        intervals[ticker] = ([row[0] for row in rows],rows)
    return intervals


def resolve(batches, symbol_map, unmapped, limits, budget, *, add_display=True):
    if not isinstance(unmapped,str) or unmapped not in ("keep","error"):
        raise DataError("INVALID_POLICY", "unmapped_symbol must be keep or error")
    if symbol_map is None:
        yield from batches
        return
    index = _index(symbol_map,limits,budget)
    ambiguous = next((ticker for ticker, (_,rows) in index.items() if len(rows) > 1), None)
    for cols, invalid, text in batches:
        raw = _filled(cols["symbol"],None)
        if "date" not in cols and ambiguous is not None:
            raise DataError("AMBIGUOUS_SYMBOL_MAP", "static features require unique ticker mappings", ambiguous)
        dates = _dates(cols,"date",len(raw),_FIRST) if "date" in cols else None
        budget.reserve(len(raw)*32, "symbol resolution")
        mapped = np.empty(len(raw),object)
        for i,ticker in enumerate(raw):
            if not ticker or dates is not None and dates[i] == _FIRST:
                raise DataError("INVALID_BAR", "missing date or symbol")
            entry = index.get(ticker)
            if entry is None:
                if unmapped == "error":
                    raise DataError("UNMAPPED_SYMBOL", "ticker has no mapping", ticker)
                mapped[i] = ticker
                continue
            starts, rows = entry
            pos = 0 if dates is None else bisect_right(starts,int(dates[i])) - 1
            if pos < 0 or dates is not None and dates[i] > rows[pos][1]:
                raise DataError("UNMAPPED_SYMBOL_DATE", "no mapping for this date", ticker,
                                np.datetime64(int(dates[i]),"D"))
            mapped[i] = rows[pos][2]
        cols["symbol"] = mapped
        if add_display and "display_ticker" not in cols:
            cols["display_ticker"] = raw
            cols.auto_display = True
        yield cols, invalid, text | {"display_ticker"}
