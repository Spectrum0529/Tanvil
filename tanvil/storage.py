import hashlib
import os
import json
from pathlib import Path
import tempfile

import duckdb
import numpy as np

from .data import MONEY_COLUMNS, DataError, DataLimits, _limit, canonical
from ._panels import _numeric_feature
from .staging import IMPORT_COUNT, MAX_TEXT, footer_size, quote, _literal


class OverlayRows(dict):
    """Rows derived from a possibly hand-constructed market, pending verification."""


def _check_overlay(m, present):
    """Check the shapes and bytes that the canonical reader can reconstruct.

    The writer visits each present cell once in day/symbol order. Check one
    column at a time, including defaults in holes, without building a second
    MarketData or charging the overlay's source limits to the output.
    """
    def require(ok):
        if not ok:
            raise DataError("UNPERSISTABLE_MARKET", "overlay would change the market fingerprint")

    shape = len(m.dates), len(m.symbols)
    require(m.price_mode in ("raw", "adjusted") and present.shape == shape)
    require(m.dates.dtype == "<i8" and m.dates.ndim == 1 and np.all(m.dates[1:] > m.dates[:-1]))
    require(all(isinstance(s, str) and s and s == s.strip(" ") and len(s) <= MAX_TEXT for s in m.symbols))
    require(tuple(sorted(set(m.symbols))) == m.symbols)
    require(present.any(axis=0).all() and present.any(axis=1).all())
    missing = ~present
    for field, fill in (("open_atoms", 0), ("high_atoms", 0), ("low_atoms", 0), ("close_atoms", 0),
                        ("volume", 0), ("split_num", 1), ("split_den", 1), ("dividend_atoms", 0),
                        ("pay_days", -1), ("in_universe", 0), ("vwap_atoms", 0), ("delist_price_atoms", -1)):
        a = getattr(m, field)
        if a is None and field in ("vwap_atoms", "delist_price_atoms"):
            continue
        require(a.shape == shape and a.dtype == ("u1" if field == "in_universe" else "<i8"))
        require(not np.any(missing & (a != fill)))
        # DECIMAL(18,4) holds 18 digits in atoms. High bounds OHLC and VWAP below.
        if field in ("high_atoms", "dividend_atoms", "delist_price_atoms"):
            require(a.max(initial=0) < 10**18)
    require(not np.any(m.in_universe > 1) and np.all(np.gcd(m.split_num, m.split_den) == 1))
    # The writer converts dates to datetime64[us] before DuckDB's DATE cast.
    max_day = np.iinfo(np.int64).max // 86_400_000_000
    for days in (m.dates, m.pay_days):
        require(not np.any((days < -max_day) | (days > max_day)))
    require(not np.any((m.pay_days != -1) & (m.pay_days < m.dates[:, None])))
    require(not np.any(m.volume < 0) and not np.any(m.dividend_atoms < 0))
    quoted = m.close_atoms > 0
    require(not np.any(quoted & ((m.low_atoms <= 0) | (m.low_atoms > np.minimum(m.open_atoms, m.close_atoms))
                                 | (m.high_atoms < np.maximum(m.open_atoms, m.close_atoms)))))
    for a in (m.open_atoms, m.high_atoms, m.low_atoms, m.close_atoms, m.volume):
        require(not np.any(~quoted & (a != 0)))
    if m.vwap_atoms is not None:
        require(not np.any((m.vwap_atoms > 0) & ((m.vwap_atoms < m.low_atoms) | (m.vwap_atoms > m.high_atoms))))

    for name, a in m.features.items():
        require(name and name == canonical(name) and len(name) <= MAX_TEXT)
        require(a.shape in ((shape[1],), shape))
        mask = m.feature_validity.get(name)
        if a.dtype == "<i8":
            # The integer reader keeps exactly the NULL bitmap. _rows has
            # already rejected observed daily values outside present cells.
            continue
        if a.dtype == "<f8":
            blank = np.isnan(a)
            require(not np.any(blank & (a.view("<u8") != np.float64(np.nan).view("<u8"))))
            # A physical NULL makes the reader use an object array. Reuse
            # its exact-integer check on the affected large values only.
            if (blank.any() if a.ndim == 1 else (blank & present).any()):
                large = a[np.abs(a) >= 2**53]
                if large.size:
                    try:
                        _numeric_feature(name, large.astype(object), {"f"}, False, False)
                    except DataError as exc:
                        raise DataError("UNPERSISTABLE_MARKET", "overlay would lose precision") from exc
        else:
            require(a.dtype.kind == "U" and a.dtype.isnative)
            width = max(1, int(np.char.str_len(a).max(initial=0)))
            require(width <= MAX_TEXT and a.itemsize == 4 * width)
            blank = a == ""
        # Only static floats and strings reconstruct a separate validity mask.
        if a.ndim == 1 and blank.any():
            require(mask is not None and np.array_equal(mask, ~blank))
        else:
            require(mask is None)


def save(workspace, market, columns, budget=None, *, limits=None):
    from ._workspace import _workspace_lock

    if isinstance(columns, OverlayRows) and len(columns) > 4096:
        raise DataError("UNPERSISTABLE_MARKET", "market exceeds the reader's maximum column count")
    root = Path(workspace).absolute()
    with _workspace_lock(root, create=True):
        _publish(root, market, columns, limits, budget)


def _artifact(root,path):
    from ._workspace import _inspect
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    target = root / (digest + path.suffix)
    try:
        publish = os.rename if os.name == "nt" else os.link
        publish(path,target)
    except FileExistsError:
        _inspect(target)
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise DataError("CORRUPT_WORKSPACE_ARTIFACT", f"SHA-256 mismatch for {target}",
                                fix="Restore the original artifact or use a new workspace")
    return digest


def _publish(root, market, columns, limits, budget):
    from ._calendar import check_children
    from .session import _catalog, _write_catalog, _save_links, _dataset_checksum

    from ._workspace import _Sources
    index = _Sources(root)
    with _catalog(root,bound=market,sources=index,budget=budget,limits=limits) as db:
        check_children(index,market,budget,limits,catalog=db)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        parquet = Path(tmp) / "bars.parquet"
        threads = _limit(limits, "duckdb_threads", 1 if limits is None else 2)
        memory = _limit(limits, "duckdb_memory_mb", 512)
        with duckdb.connect(":memory:", config={"threads": threads, "memory_limit": f"{memory}MB"}) as conn:
            # Use generated names for scanned columns; quote user feature names as identifiers.
            buffers = {}
            expressions = []
            for i, (name, values) in enumerate(columns.items()):
                field = expr = f"c{i}"
                if np.ma.isMaskedArray(values):
                    buffers[f"missing{i}"] = np.ma.getmaskarray(values)
                    expr = f"CASE WHEN missing{i} THEN NULL ELSE {expr} END"
                    values = values.data
                elif name in ("date", "pay_date"):
                    values = values.astype("datetime64[us]")
                if values.dtype.kind == "U":
                    values = values.astype(object)
                    expr = f"CAST({expr} AS VARCHAR)"
                buffers[field] = values
                if name == "delist_price":
                    expr = f"NULLIF({expr}, -1)"
                if name in MONEY_COLUMNS or name in ("cash_dividend", "vwap", "delist_price"):
                    expr = f"CAST({expr} * 0.0001 AS DECIMAL(18,4))"
                elif name == "split_ratio":
                    expr = f"CAST({expr} * 0.000000001 AS DECIMAL(18,9))"
                elif name in ("date", "pay_date"):
                    expr = f"CAST({expr} AS DATE)"
                elif name == "in_universe":
                    expr = f"CAST({expr} AS BOOLEAN)"
                expressions.append(f"{expr} AS {quote(name)}")
            conn.register("bars", buffers)
            query = "SELECT " + ", ".join(expressions) + " FROM bars"
            static = sorted(k for k, a in market.features.items() if a.ndim == 1)
            metadata = [f"'tanvil.dataset': '{market.price_mode}/{market.dataset_sha256}'"]
            notes = [n for n in market.warnings if IMPORT_COUNT.fullmatch(n)]
            if notes:
                metadata.append(f"'tanvil.import': {_literal(','.join(notes))}")
            if "synthetic_market" in market.warnings:
                metadata.append("'tanvil.synthetic': '1'")
            if market.price_mode == "adjusted" or market._declared_raw:
                metadata.append(f"'tanvil.price_mode': '{market.price_mode}'")
            if static:
                meta = json.dumps(static, ensure_ascii=False, separators=(",", ":"))
                if len(meta.encode()) > 64 << 10:
                    raise DataError("INVALID_COLUMN", "oversized static feature metadata")
                metadata.append(f"'tanvil.static_features': {_literal(meta)}")
            if isinstance(columns, OverlayRows):
                edge = json.dumps(columns.lineage, separators=(",", ":"))
                metadata.append(f"'tanvil.lineage': {_literal(edge)}")
                if market._coverage:
                    from .data import _coverage_hash
                    # A sync may have an unaligned portable tail but still
                    # know the measured prefix at its original local offset.
                    covered = {p:(n,size) for (p,n),size in market._coverage[1:]}
                    parents = market._portable_parents()
                    spans = [covered.get(p) for p,_ in parents]
                    checksum = _coverage_hash(market.calendar_sha256,parents,spans)
                    info = json.dumps((checksum,spans),separators=(",",":"))
                    metadata.append(f"'tanvil.coverage': {_literal(info)}")
            if market.options is not None:
                if market.options.surface:
                    metadata.append(f"'tanvil.surface': {_literal(json.dumps(market.options.surface))}")
                companion = Path(tmp)/"options.chain"
                header = market.options.header()
                with companion.open("xb") as f:
                    f.write(len(header).to_bytes(8,"little"))
                    f.write(header)
                    f.write(market.options.quotes)
                metadata.append(f"'tanvil.options': '{_artifact(root,companion)}'")
            conn.execute(f"COPY ({query}) TO {_literal(parquet)} (FORMAT PARQUET, "
                         f"KV_METADATA {{ {', '.join(metadata)} }})")
        if isinstance(columns, OverlayRows):
            # Apply only the reader's hard bounds to the output footer.
            declared = set()
            footer_size(parquet, limits=DataLimits(max_cols=4096), static_features=declared)
            if declared != set(static):
                raise DataError("UNPERSISTABLE_MARKET", "static feature metadata mismatch")
        digest = _artifact(root,parquet)
        with _write_catalog(root / "catalog.sqlite3","datasets") as db:
            parents = tuple((market.dataset_sha256,p,n) for p,n in market._parents)
            _save_links(db,market.price_mode,market._edges+parents)
            old = db.execute("SELECT market_hash FROM datasets WHERE sha256=? AND price_mode=?",
                             (digest, market.price_mode)).fetchone()
            if old is None:
                fields = digest, market.dataset_sha256, market.price_mode, int("synthetic_market" in market.warnings)
                db.execute("INSERT INTO datasets VALUES (?,?,?,?,?)", (*fields,_dataset_checksum(*fields)))
            elif old[0] != market.dataset_sha256:
                raise DataError("MARKET_HASH_CONFLICT",
                                f"{digest} catalog hash {old[0]} differs from {market.dataset_sha256}",
                                fix="Keep the historical catalog and import into a new workspace")
