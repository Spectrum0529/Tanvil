"""Bound local inputs and preflight logical output before materialization.

Input, workspace and temporary directory parents must remain controlled by
the caller throughout the operation. Path checks cannot pin an ancestor.
Frames must remain unchanged throughout the scan.
"""
from collections.abc import Sequence
from datetime import date, timedelta
import json
import re
import sys
from decimal import Decimal, InvalidOperation
from itertools import islice
import os
from pathlib import Path
import stat
import struct
import tempfile
import uuid

import duckdb
import numpy as np
from .data import CORE, MONEY_COLUMNS, OPTIONAL, DataError, _Budget, _adjusted_error, _limit, _lineage, canonical

LIMIT = 512 << 20
MAX_COLS = 256
MAX_TEXT = 4096
IMPORT_COUNT = re.compile(r"(volume_floor_rows|dedup_removed_rows|closes_clipped)=([1-9][0-9]{0,18})")
MAX_FILES = 16384


def _static_features(meta, max_cols):
    found = None
    entries = meta.get(5)
    if entries is not None and not isinstance(entries, list):
        raise DataError("INVALID_PARQUET", "invalid key/value metadata")
    for item in entries or ():
        if not isinstance(item, dict) or not isinstance(item.get(1), memoryview):
            raise DataError("INVALID_PARQUET", "invalid key/value metadata")
        if bytes(item[1]) != b"tanvil.static_features":
            continue
        raw = item.get(2)
        if found is not None or not isinstance(raw, memoryview) or len(raw) > 64 << 10:
            raise DataError("INVALID_PARQUET", "duplicate or oversized static feature metadata")
        try:
            names = json.loads(bytes(raw).decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise DataError("INVALID_PARQUET", "malformed static feature metadata") from exc
        if (not isinstance(names, list) or len(names) > max_cols or
                any(not isinstance(x, str) or not x or canonical(x) != x or x in CORE or x in OPTIONAL
                    for x in names) or len(set(names)) != len(names)):
            raise DataError("INVALID_PARQUET", "invalid static feature names")
        found = frozenset(names)
    return found or frozenset()


def _footer(path):
    # Only read compact Thrift metadata. No data page is decompressed here.
    with path.open("rb") as f:
        f.seek(-8,2)
        size,magic = struct.unpack("<I4s",f.read(8))
        if magic != b"PAR1" or not 0<size<=min(8<<20,f.tell()-12):
            raise DataError("INVALID_PARQUET", "invalid Parquet footer length")
        f.seek(-8-size,2)
        buf = memoryview(f.read(size))
    pos = 0
    def take(n):
        nonlocal pos
        if not 0<=n<=len(buf)-pos:
            raise DataError("INVALID_PARQUET", "truncated footer")
        pos += n
        return buf[pos-n:pos]
    def byte():
        return take(1)[0]
    def var():
        x = 0
        for shift in range(0,70,7):
            b = byte()
            x |= (b&127)<<shift
            if b<128:
                return x
        raise DataError("INVALID_PARQUET", "invalid footer integer")
    nodes = 0
    def val(t,depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > 500_000:
            raise DataError("PARQUET_LIMIT", "oversized footer structure")
        if depth>32:
            raise DataError("PARQUET_LIMIT", "nested footer limit")
        if t in (1,2): return t==1
        if t==3: return byte()
        if t in (4,5,6):
            n=var()
            return (n>>1)^-(n&1)
        if t==7: return take(8)
        if t==8: return take(var())
        if t in (9,10):
            b=byte()
            n=b>>4
            if n==15: n=var()
            if n>100000: raise DataError("PARQUET_LIMIT", "oversized footer list")
            return [val(b&15,depth+1) for _ in range(n)]
        if t==12:
            obj={}
            field=0
            while (b:=byte()):
                field=field+(b>>4) if b>>4 else val(4)
                obj[field]=val(b&15,depth+1)
            return obj
        raise DataError("INVALID_PARQUET", "unsupported footer encoding")
    return val(12)


def footer_size(path, *, limits=None, static_features=None, auxiliary=None):
    meta = _footer(path)
    total=0
    max_cols = _limit(limits, "max_cols", MAX_COLS)
    if len(meta[2])>max_cols+1: raise DataError("PARQUET_LIMIT", "too many Parquet columns")
    if any(1 not in field or field.get(3) == 2 for field in meta[2][1:]):
        raise DataError("INVALID_COLUMN", "expected flat scalar Parquet fields")
    for group in meta[4]:
        for col in group[1]:
            length=col[3][6]
            if length<0 or 1 in col: raise DataError("INVALID_PARQUET", "invalid/external column chunk")
            total+=length
    names = _static_features(meta, max_cols)
    if auxiliary is not None:
        for entry in meta.get(5,()):
            key = bytes(entry[1])
            if key in (b"tanvil.options",b"tanvil.lineage",b"tanvil.surface",b"tanvil.price_mode",
                       b"tanvil.synthetic",b"tanvil.dataset",b"tanvil.coverage",b"tanvil.import"):
                value = entry.get(2)
                if key in auxiliary or not isinstance(value,memoryview) or len(value)>65536:
                    raise DataError("INVALID_PARQUET","invalid snapshot metadata")
                auxiliary[key] = bytes(value)
    if static_features is not None:
        static_features.update(names)
    return total


def quote(s):
    return '"'+s.replace('"','""')+'"'


def _field_name(field, kind):
    # Unlike bars and auxiliary features, a map contains both ticker and symbol.
    if kind == "mapping":
        return str(field).strip().lstrip("\ufeff").strip().lower()
    return canonical(field)


def _column_names(columns, *, limits=None, kind="bars"):
    if len(columns) > _limit(limits, "max_cols", MAX_COLS):
        raise DataError("INVALID_COLUMN", "duplicate or excessive columns")
    names = [_field_name(field, kind) for field in columns]
    if not all(names) or len(set(names)) != len(names):
        raise DataError("INVALID_COLUMN", "duplicate or excessive columns")
    return names


def _checked_text_size(size):
    if size > MAX_TEXT:
        raise DataError("MEMORY_LIMIT", "oversized input label or field")
    return size


def _text_sizes(fields):
    lengths = (f"LENGTH(CAST({quote(field)} AS VARCHAR))" for field in fields)
    return ", ".join(f"MAX({x}), SUM({x})" for x in lengths)


def _preflight(con, relation, schema, fallback, budget, *, csv=False):
    # COUNT covers dictionary/RLE expansion even when physical pages are tiny.
    # The fixed allowance includes row indices, warnings, typed/null buffers,
    # query results, Python object headers, sorting and workspace copies.
    # CSV has a checked header and all_varchar=true. Count and size it in one scan.
    # For typed inputs keep the row budget check ahead of text expansion.
    counts = "COUNT(*)"
    if csv:
        counts += ", " + _text_sizes(field for field, *_ in schema)
    rows, *sizes = con.execute("SELECT " + counts + " FROM " + relation).fetchone()
    budget.reserve(1024 * len(schema) + rows * (768 + 96 * len(schema)), "query rows")
    text_fields = []
    for field, dtype, *_ in schema:
        budget.reserve(24 * _checked_text_size(len(field)), "column names")
        kind = dtype.id
        if kind in ("list", "struct", "array", "map", "union", "blob", "bit", "variant"):
            raise DataError("INVALID_COLUMN", "expected scalar market columns")
        if kind in ("varchar", "enum"):
            text_fields.append(field)
    if text_fields:
        # Aggregate only scalar counts. Never fetch the expanded text to size it.
        if not csv:
            sizes = con.execute("SELECT " + _text_sizes(text_fields) + " FROM " + relation).fetchone()
        _checked_text_size(max(x or 0 for x in sizes[::2]))
        budget.reserve(24 * sum(x or 0 for x in sizes[1::2]), "query text")
    if fallback:
        budget.reserve(24 * rows * len(fallback), "symbol text")


def _csv_relation(con, literal, *, limits=None, has_header=True, columns=None, kind="bars"):
    # Parse the header as a data row so DuckDB's identifier deduplication
    # cannot conceal the vendor's names. Reuse that dialect for every bar.
    # Without an explicit skip the dialect sniffer can treat a malformed
    # first record as a preamble. Every headerless record is input data.
    strict = "" if has_header else ", skip=0, comment='', strict_mode=true"
    scan = f"read_csv({literal}, header=false, compression='none', all_varchar=true{strict})"
    cursor = con.execute("SELECT * FROM " + scan + " LIMIT 1")
    if len(cursor.description) > _limit(limits, "max_cols", MAX_COLS):
        raise DataError("INVALID_COLUMN", "excessive CSV columns")
    header = cursor.fetchone()
    if header is None:
        raise DataError("EMPTY_DATASET", "empty CSV")
    if not has_header and len(header) != len(columns):
        raise DataError("INVALID_COLUMN", "CSV column count does not match columns")
    names = [_field_name(x, kind) if x is not None else "" for x in header] if has_header else columns
    if not all(names) or len(set(names)) != len(names):
        raise DataError("INVALID_COLUMN", "duplicate or empty CSV column")
    for name in names:
        _checked_text_size(len(name))
    aliases = ", ".join(map(quote, names))
    offset = " OFFSET 1" if has_header else ""
    schema = [(name, column[1]) for name, column in zip(names, cursor.description)]
    return f"(SELECT * FROM {scan} AS source({aliases}){offset})", schema


class _Projected(dict):
    """Static shape hints travel with columns, preserving the three-item batch."""
    static_features = frozenset()


def _session_date(value, dtype):
    # The reader renders typed instants in New York. A direct VARCHAR -> DATE
    # cast discards a supplied offset, so parse ISO clocks as instants first.
    civil = f"TRY_CAST({value} AS DATE)"
    if dtype.id not in ("varchar", "enum"):
        return civil
    clock = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]{1,9})?)?"
             r"(Z|[-+]((0[0-9]|1[0-3])(:?[0-5][0-9])?|14(:?00)?))?")
    return f"""CASE WHEN length({value})<=10 THEN {civil}
                WHEN regexp_full_match({value},'{clock}') THEN TRY_CAST({value} AS TIMESTAMPTZ)::DATE END"""


def _auxiliary(con, relation, schema, names, fallback, text_columns, mapping, options=False):
    """Project identity keys with explicit dates. Leave payload types intact."""
    labels = {"ticker","symbol"} if mapping else {"contract" if options else "symbol"}
    dates = {"start_date","end_date"} if mapping else {"date"}
    fields, checks, params = [], [], []
    for i, (name, (field, dtype, *_)) in enumerate(zip(names, schema)):
        value = quote(field)
        if name in labels or name in dates:
            if mapping and name in labels and dtype.id not in ("varchar", "enum"):
                raise DataError("INVALID_SYMBOL_MAP", "mapping identifiers must be strings")
            value = f"NULLIF(TRIM(CAST({value} AS VARCHAR)), '')"
            if name in dates:
                parsed = f"TRY_CAST({value} AS DATE)" if options else _session_date(value,dtype)
                if options:
                    checks.append(f"({value} IS NULL OR {value} <> CAST({parsed} AS VARCHAR))")
                checks.append(f"({value} IS NOT NULL AND NOT COALESCE(isfinite({parsed}), FALSE))")
                value = parsed
            else:
                checks.append(f"({value} IS NULL)")
        elif options:
            text = f"TRIM(CAST({value} AS VARCHAR))"
            value = f"CASE WHEN regexp_full_match({text}, '[0-9]+') THEN TRY_CAST({text} AS BIGINT) END"
            checks.append(f"({value} IS NULL)")
        elif dtype.id in ("enum", "decimal", "hugeint", "uhugeint"):
            value = f"CAST({value} AS VARCHAR)"
        fields.append(f"{value} AS c{i}")
    if not mapping and not options and "symbol" not in names and fallback and fallback.strip():
        fields.append(f"? AS c{len(names)}")
        names.append("symbol")
        params.append(fallback.strip())
    if missing := labels.difference(names):
        raise DataError("MISSING_COLUMN", f"missing columns {sorted(missing)}")
    checks.append("FALSE")
    query = f"SELECT {','.join(fields)}, {' OR '.join(checks)} AS invalid FROM {relation}"
    result = con.execute(query, params).fetchnumpy()
    if result["invalid"].any():
        raise DataError("INVALID_SYMBOL_MAP" if mapping else "INVALID_FEATURE", "invalid date or empty identifier")
    if text_columns is None:
        text_columns = {n for n, (_, dtype, *_) in zip(names, schema) if dtype.id in ("varchar","enum")}
    columns = _Projected((name, result[f"c{i}"]) for i, name in enumerate(names))
    return columns, result["invalid"], text_columns - labels - dates


def _exact_volume(key):
    # DECIMAL(38,18) rounds excess places, including just below the next integer.
    # For scientific notation count significant places after applying the exponent.
    mantissa = f"split_part(lower({key}),'e',1)"
    return (f"CASE WHEN regexp_matches({key},'[eE]') THEN "
            f"regexp_full_match({mantissa},'[-+]?0*[.]?0*') OR "
            f"length(rtrim(replace({mantissa},'.',''),'0'))-length(split_part({mantissa},'.',1))"
            f"<=18+TRY_CAST(split_part(lower({key}),'e',2) AS INTEGER)::BIGINT "
            f"ELSE length({key})<=18 OR regexp_full_match({key},'[-+]?[0-9]*([.][0-9]{{0,18}}0*)?') END")


def project(con, relation, fallback, adjusted, budget, text_columns=None, *, limits=None, kind="bars",
            csv_schema=None):
    schema = csv_schema if csv_schema is not None else con.execute("SELECT * FROM "+relation+" LIMIT 0").description
    names = _column_names([field for field, *_ in schema], limits=limits, kind=kind)
    _preflight(con, relation, schema, fallback, budget, csv=csv_schema is not None)
    if kind != "bars":
        return _auxiliary(con, relation, schema, names, fallback, text_columns, kind == "mapping", kind=="options")
    normalized = []
    decimals = []
    rounded = []
    converted = []
    values = []
    invalid = []
    for i, ((original, dtype, *_), name) in enumerate(zip(schema, names)):
        key = f"c{i}"
        q = key
        expr = quote(original)
        if name in CORE or name in OPTIONAL:
            expr = f"NULLIF(TRIM(CAST({expr} AS VARCHAR)), '')"
        elif dtype.id in ("enum", "decimal", "hugeint", "uhugeint"):
            expr = f"CAST({expr} AS VARCHAR)"
        normalized.append(f"{expr} AS {key}")
        if name in MONEY_COLUMNS or name in ("cash_dividend", "vwap", "delist_price"):
            # Use decimal arithmetic through the half-atom test. ROUND alone
            # sends every positive tie up, including ties above an even atom.
            atoms = f"a{i}"
            decimals.append(f"TRY_CAST({key} AS DECIMAL(32,18)) * 10000 AS {atoms}")
            nearest = f"n{i}"
            rounded.append(f"TRY_CAST(ROUND({atoms}) AS BIGINT) AS {nearest}")
            valid = f"{atoms} >= 0"
            if name in MONEY_COLUMNS or name in ("vwap", "delist_price"):
                # A nonzero quote rounded to zero cannot mark a halted action.
                zero = r"[+-]?(0+(\.0*)?|\.0+)([eE][+-]?[0-9]+)?"
                valid = (f"{atoms} > 0.5 OR ({atoms} = 0 AND "
                         f"regexp_full_match({key}, '{zero}'))")
            q = (f"CASE WHEN {valid} THEN {nearest} - "
                 f"CASE WHEN {nearest} % 2 = 1 AND {atoms} = {nearest} - 0.5 "
                 "THEN 1 ELSE 0 END END")
        elif name in ("date","pay_date"):
            q = _session_date(key,dtype)
        elif name == "volume":
            decimal = f"a{i}"
            decimals.append(f"TRY_CAST({key} AS DECIMAL(38,18)) AS {decimal}")
            whole = f"TRUNC({decimal})"
            valid = f"{decimal}>=0" if budget.floor_volume else f"{decimal}={whole}"
            if budget.floor_volume:
                values.append(f"{decimal}<>{whole} AS floored")
            q = f"CASE WHEN {valid} AND {_exact_volume(key)} THEN TRY_CAST({whole} AS BIGINT) END"
        elif name == "split_ratio":
            precise = f"TRY_CAST({key} AS DECIMAL(38,18))"
            scaled = f"TRY_CAST(CAST(TRY_CAST({key} AS DECIMAL(18,9)) AS DECIMAL(38,9))*1000000000 AS BIGINT)"
            q = f"CASE WHEN {precise}>=0 AND ({precise}=0 OR {scaled}>0) THEN {scaled} END"
        elif name == "in_universe":
            q = f"CASE LOWER({key}) WHEN 'true' THEN 1 WHEN 'false' THEN 0 WHEN '1' THEN 1 WHEN '0' THEN 0 END"
        if adjusted and name in ("split_ratio", "cash_dividend"):
            values.append(f"COALESCE({key}, '0') AS {name}")
        if q != key:
            converted.append(f"{q} AS v{i}")
            q = f"v{i}"
            invalid.append(f"({key} IS NOT NULL AND {q} IS NULL)")
        values.append(f"{q} AS {key}")
    params = []
    if fallback and "symbol" not in names:
        values.append(f"? AS c{len(names)}")
        names.append("symbol")
        params.append(fallback.strip() or None)
    if missing:=CORE-set(names):
        raise DataError("MISSING_COLUMN", f"missing columns {sorted(missing)}")
    # Use the same parsed prices for half-even rounding and validation.
    src = f"(SELECT {','.join(normalized)} FROM {relation})"
    for fields in (decimals, rounded, converted):
        src = f"(SELECT *, {','.join(fields)} FROM {src})"
    sql = f"SELECT {','.join(values)}, {' OR '.join(invalid)} AS invalid FROM {src}"
    result = con.execute(sql, params).fetchnumpy()
    columns = _Projected((name, result[f"c{i}"]) for i, name in enumerate(names))
    if budget.floor_volume:
        columns.floored = int(np.count_nonzero(np.ma.filled(result["floored"],False)))
    # Check the original decimals before price/split quantization or deduplication.
    for action in (key for key in result if key in ("split_ratio", "cash_dividend")):
        distinct, rows = np.unique(result[action], return_index=True)
        for raw, row in zip(distinct, rows):
            try:
                value = Decimal(raw)
            except InvalidOperation:
                continue  # Ordinary field validation handles malformed input.
            if value.is_finite() and (value not in (0, 1) if action == "split_ratio" else value > 0):
                day = columns["date"][row]
                raise _adjusted_error(str(columns["symbol"][row]),
                                      None if np.ma.is_masked(day) else np.datetime64(day, "D"))
    if text_columns is None:
        text_columns = {name for name, (_, dtype, *_) in zip(names, schema)
                        if dtype.id in ("varchar", "enum")} - CORE - OPTIONAL
    return columns, result["invalid"], text_columns


def _literal(path):
    return "'" + str(path).replace("'", "''") + "'"


def reader(c, stage=None, *, limits=None, is_dir=False):
    memory = _limit(limits, "duckdb_memory_mb", 512)
    threads = _limit(limits, "duckdb_threads", 2)
    for setting in (f"memory_limit='{memory}MB'", f"threads={threads}", "enable_progress_bar=false", "TimeZone='America/New_York'"):
        c.execute("SET " + setting)
    literal = None
    if stage is not None:
        literal = _literal(stage)
        # DuckDB automatically allows its spill directory. Keep it inside the
        # same private directory instead of implicitly exposing cwd/.tmp.
        if is_dir:
            c.execute("SET temp_directory=" + literal)
        allow = "allowed_directories" if is_dir else "allowed_paths"
        c.execute(f"SET {allow}=[{literal}]")
    c.execute("SET enable_external_access=false")
    c.execute("SET lock_configuration=true")
    return literal


def _frame_size(source, module, budget):
    # Charge before register()/to_numpy(). Dictionary-backed columns may be
    # much larger when expanded. Inspect scalar lengths without expanding them.
    budget.reserve(len(source) * len(source.columns) * 128, "frame conversion")
    if module == "pandas":
        import pandas as pd
        budget.reserve(sum(map(int, source.memory_usage(index=False, deep=False))), "frame buffers")
        columns = [col for _, col in source.items()]
        for col in columns:
            if isinstance(col.dtype, pd.CategoricalDtype):
                budget.reserve(128 * len(col.cat.categories), "frame dictionary")
                for value in col.cat.categories:
                    if isinstance(value, str):
                        budget.reserve(12 * _checked_text_size(len(value)), "frame dictionary")
    else:
        budget.reserve(source.estimated_size(), "frame buffers")
        columns = source.iter_columns()
        if any(dtype.is_nested() for dtype in source.dtypes):
            raise DataError("INVALID_COLUMN", "expected scalar frame columns")
    for col in columns:
        _checked_text_size(len(str(col.name)))
        if module == "polars":
            import polars as pl
            if col.dtype == pl.String:
                lengths = col.str.len_chars()
                _checked_text_size(lengths.max() or 0)
                budget.reserve(12 * int(lengths.cast(pl.UInt64).sum() or 0), "frame text")
                continue
            if col.dtype.is_integer() or col.dtype.is_float():
                continue
        elif col.dtype.kind in "biufM":
            continue
        # Some column iterators build a list of expanded strings. Access
        # scalars by index while the dictionary width is still unknown.
        series = col.array if module == "pandas" else col
        has_float = wide = False
        for i in range(len(series)):
            value = series[i]
            if isinstance(value, str):
                budget.reserve(12 * _checked_text_size(len(value)), "frame text")
            elif isinstance(value, (timedelta, np.timedelta64)):
                # NumPy durations subclass integer, even when int(value) returns ticks.
                raise DataError("INVALID_COLUMN", f"{col.name} contains a duration")
            elif isinstance(value, (int, np.integer)):
                if int(value).bit_length() > 128:
                    raise DataError("INVALID_COLUMN", "oversized frame integer")
                wide |= abs(int(value)) > 2**53
            elif isinstance(value, Decimal):
                if value.__sizeof__() > MAX_TEXT or abs(value.adjusted()) > MAX_TEXT:
                    raise DataError("INVALID_COLUMN", "oversized frame decimal")
                budget.reserve(12 * _checked_text_size(len(str(value))), "frame decimals")
            elif isinstance(value, (float, np.floating)) and np.isfinite(value):
                has_float = True
            elif value is not None and not isinstance(value, (date, float, int, Decimal, np.number, np.bool_, np.datetime64)):
                if module != "pandas" or value is not pd.NA:
                    raise DataError("INVALID_COLUMN", "expected scalar frame values")
        if wide and has_float:
            raise DataError("INVALID_FEATURE", f"{col.name} mixes floating values with wide integers")


def _verify_snapshot(batch, budget, adjusted, limits, mapped, guarded):
    """Validate before symbol mapping. Only retained inputs propagate declarations."""
    from copy import copy
    from ._panels import _assemble
    if guarded and budget.companion and budget.workspace is not None:
        from ._workspace import Workspace
        _,budget.index = Workspace(budget.workspace)._inventory()
    check = copy(budget)
    check.workspace = check.observed = None
    check.parents = ()  # A sync baseline's declarations do not belong to the incoming snapshot.
    market,_ = _assemble([batch],"adjusted" if adjusted else "raw","error",False,check,limits=limits)
    if batch[0].origin != (market.dataset_sha256,True):
        raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot identity mismatch")
    if mapped and budget.workspace is not None:
        # Mapping and deduplication errors can disclose observations from a sealed source.
        from ._holdout import check_holdout
        check_holdout(budget.workspace,market.dataset_sha256,market.price_mode,[(0,len(market.dates))],
                      parents=market._parents,incoming=budget.transient.links if budget.transient else None)
    elif guarded and not mapped:
        from ._mcp_market import _visibility
        from ._workspace import Workspace
        _,hidden = _visibility(Workspace(budget.workspace),market,market._parents,incoming=budget.transient.links)
        if hidden:
            hidden_days = np.zeros(len(market.dates),bool)
            for first,last in hidden:
                hidden_days[max(first,0):last] = True
            batch[0].hidden_days = market.dates[hidden_days]
    batch[0].parents = market._parents
    batch[0].axis = market.dates
    batch[0].verified_spans = market._coverage
    budget.remaining = check.remaining
    budget.files,budget.raw_bytes,budget.expanded_bytes = check.files,check.raw_bytes,check.expanded_bytes


def read_sources(source, *, adjusted=False, budget=None, limits=None, has_header=True, columns=None,
                 kind="bars", mapped=False, combining=False):
    budget = budget or _Budget(limits)
    if type(has_header) is not bool or has_header and columns is not None:
        raise DataError("INVALID_POLICY", "columns are only valid for CSV without a header")
    if not has_header:
        if (isinstance(columns, (str, bytes, bytearray)) or not isinstance(columns, Sequence)
                or not columns or not all(isinstance(x, str) and _field_name(x, kind) for x in columns)):
            raise DataError("INVALID_POLICY", "headerless CSV requires explicit column names")
        columns = _column_names(columns, limits=limits, kind=kind)
    if not isinstance(source,(str,os.PathLike)):
        if not has_header:
            raise DataError("INVALID_POLICY", "headerless input requires a CSV file")
        module=type(source).__module__.split(".")[0]
        if module not in ("pandas","polars"): raise DataError("UNSUPPORTED_SOURCE", "unsupported frame")
        if len(source) == 0:
            raise DataError("EMPTY_DATASET", "empty data frame")
        _column_names(source.columns, limits=limits, kind=kind)
        _frame_size(source, module, budget)
        text_columns = None
        if module == "polars":
            # DuckDB accepts NumPy columns directly; Polars' Arrow scan requires pyarrow.
            import polars as pl
            text_columns = {_field_name(col.name, kind) for col in source.iter_columns()
                            if col.dtype.base_type() in (pl.String, pl.Categorical, pl.Enum)} - CORE - OPTIONAL
            # NumPy strips timezone information and exposes UTC wall times.
            dates = {"start_date","end_date"} if kind=="mapping" else {"date","pay_date"}
            source = {
                col.name: (col.dt.convert_time_zone("America/New_York").dt.date().cast(pl.Datetime("us"))
                           if getattr(col.dtype,"time_zone",None) and _field_name(col.name,kind) in dates else
                           col.cast(pl.Datetime("us")) if col.dtype == pl.Date else
                           col.cast(pl.String) if col.dtype.is_integer() and col.null_count() else col).to_numpy()
                for col in source.iter_columns()
            }
        with duckdb.connect(":memory:") as c:
            reader(c, limits=limits)
            c.register("input_frame", source)
            yield project(c, "input_frame", None, adjusted, budget, text_columns, limits=limits, kind=kind)
        return
    root=Path(source).absolute()
    if root.drive.startswith("\\\\") or any(":" in part or part.endswith((" ", ".")) for part in root.parts[1:]):
        raise DataError("INVALID_PATH", "non-local or ambiguous input path")
    for parent in (*root.parents,root):
        st=parent.lstat()
        if stat.S_ISLNK(st.st_mode) or (getattr(st,"st_file_attributes",0) or 0)&1024:
            raise DataError("INVALID_PATH", "linked path forbidden")
    folder=root.is_dir()
    max_files = _limit(limits, "max_files", MAX_FILES) - budget.files
    limit = _limit(limits, "input_bytes", LIMIT)
    max_cols = _limit(limits, "max_cols", MAX_COLS)
    paths = [root]
    if folder:
        with os.scandir(root) as entries:
            matching = (Path(e.path) for e in entries if e.name.lower().endswith((".parquet", ".csv")))
            paths = sorted(islice(matching, min(sys.maxsize, max_files + 1)))
    if len(paths) > max_files:
        raise DataError("SOURCE_LIMIT", "too many input files")
    sources = [(path, path.lstat()) for path in paths]
    if budget.raw_bytes + sum(st.st_size for _, st in sources) > limit:
        raise DataError("SOURCE_LIMIT", "total input size limit exceeded")
    total,expanded = budget.raw_bytes,budget.expanded_bytes
    fields = set()
    with tempfile.TemporaryDirectory() as tmp:
        con = None
        try:
            for path, before in sources:
                ext = path.suffix.lower()
                if ext not in (".csv", ".parquet"):
                    raise DataError("UNSUPPORTED_SOURCE", "expected CSV or Parquet")
                if not has_header and ext != ".csv":
                    raise DataError("INVALID_POLICY", "headerless input requires a CSV file")
                if before.st_nlink != 1:
                    raise DataError("HARDLINK_FORBIDDEN", "invalid local input (hardlink)")
                if (not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & 1024
                        or path.is_reserved() or ":" in path.name):
                    raise DataError("INVALID_PATH", "invalid local input")
                stage = Path(tmp) / ("stage_" + uuid.uuid4().hex + ext)
                try:
                    with path.open("rb") as src,stage.open("xb") as dst:
                        opened = os.fstat(src.fileno())
                        if opened.st_nlink != 1:
                            raise DataError("HARDLINK_FORBIDDEN", "invalid local input (hardlink)")
                        if not os.path.samestat(before, opened):
                            raise DataError("INVALID_PATH", "source changed")
                        while chunk:=src.read(1<<20):
                            total+=len(chunk)
                            if total>limit: raise DataError("SOURCE_LIMIT", "total input size limit exceeded")
                            dst.write(chunk)
                    parquet = ext == ".parquet"
                    static = set()
                    aux = {}
                    size = footer_size(stage, limits=limits, static_features=static, auxiliary=aux) if parquet else stage.stat().st_size
                    if b"tanvil.price_mode" in aux:
                        if aux[b"tanvil.price_mode"] != (b"adjusted" if adjusted else b"raw"):
                            raise DataError("INVALID_POLICY","price_mode conflicts with the Parquet declaration")
                        if kind=="bars" and not adjusted:
                            budget.declared_raw = True
                    if b"tanvil.synthetic" in aux:
                        if aux[b"tanvil.synthetic"] != b"1":
                            raise DataError("INVALID_PARQUET","invalid synthetic declaration")
                        if kind=="mapping":
                            budget.synthetic_map = True
                        elif kind not in ("bars","features"):
                            budget.synthetic = True
                    if kind=="mapping" and (b"tanvil.dataset" in aux or b"tanvil.surface" in aux):
                        raise DataError("INVALID_SOURCE","a market snapshot cannot supply a symbol map")
                    if (kind=="features" or mapped) and (b"tanvil.options" in aux or b"tanvil.surface" in aux):
                        raise DataError("INVALID_SOURCE","option snapshots cannot supply overlay features or be remapped")
                    composite = kind=="features" and b"tanvil.lineage" in aux
                    # MCP returns dates and symbols even when no overlay rows are retained.
                    guarded = mapped or kind=="features" and budget.transient is not None
                    verify = composite or guarded and b"tanvil.dataset" in aux
                    if guarded and b"tanvil.lineage" in aux and b"tanvil.dataset" not in aux:
                        raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot identity mismatch")
                    if b"tanvil.options" in aux or b"tanvil.lineage" in aux:
                        if composite and budget.workspace is None:
                            raise DataError("INVALID_SOURCE","a lineage snapshot as features requires a workspace")
                        if (kind!="bars" and not composite) or len(paths)!=1 or budget.companion is not None:
                            label = "option" if b"tanvil.options" in aux else "lineage"
                            raise DataError("INVALID_SOURCE",f"load one {label} snapshot at a time")
                        mode = "adjusted" if adjusted else "raw"
                        offsets = _lineage(aux,mode)
                        child = next(iter(offsets))
                        if aux.get(b"tanvil.dataset")!=(mode+"/"+child).encode("ascii"):
                            raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot identity mismatch")
                        offsets.pop(child)
                        budget.companion = path,aux,child,tuple(offsets.items())
                    expanded += size
                    if expanded > limit:
                        raise DataError("PARQUET_LIMIT", "total uncompressed limit exceeded")
                    budget.reserve(size, "uncompressed input")
                    if con is None:
                        con = duckdb.connect(":memory:")
                        reader(con, tmp, limits=limits, is_dir=True)
                    literal = _literal(stage)
                    if parquet:
                        relation, csv_schema = f"read_parquet({literal})", None
                    else:
                        relation, csv_schema = _csv_relation(
                            con, literal, limits=limits, has_header=has_header, columns=columns, kind=kind)
                    origin = None
                    if kind in ("bars","features") and b"tanvil.dataset" in aux:
                        from ._memory_db import digest
                        mode, key = aux[b"tanvil.dataset"].decode("ascii").split("/")
                        if mode not in ("raw","adjusted"):
                            raise DataError("INVALID_POLICY","invalid snapshot price_mode")
                        origin = digest(key), mode==("adjusted" if adjusted else "raw")
                        # Reconstruct a snapshot before mixing it with other
                        # bars. Its identity cannot be checked on the union.
                        combined = kind=="bars" and (combining or len(paths)>1) and b"tanvil.options" not in aux
                        verify |= origin[1] and (combined or kind=="features" and budget.workspace is not None)
                        if guarded and not origin[1]:
                            raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot identity mismatch")
                    batch = project(con, relation, path.stem if folder else None, adjusted, budget,
                                    text_columns=None if parquet else set(), limits=limits, kind="bars" if verify else kind,
                                    csv_schema=csv_schema)
                    if not static <= batch[0].keys():
                        raise DataError("INVALID_PARQUET", "unknown static feature name")
                    batch[0].static_features = frozenset(static)
                    if b"tanvil.import" in aux:
                        notes = aux[b"tanvil.import"].decode("ascii","replace").split(",")
                        counts = {m[1]:int(m[2]) for n in notes if (m:=IMPORT_COUNT.fullmatch(n))}
                        if len(counts)!=len(notes):
                            raise DataError("INVALID_PARQUET","invalid import counts")
                        batch[0].import_counts = counts
                    batch[0].synthetic = b"tanvil.synthetic" in aux
                    batch[0].declared_raw = aux.get(b"tanvil.price_mode")==b"raw"
                    if origin:
                        batch[0].origin = origin
                    fields.update(batch[0])
                    if len(fields) > max_cols:
                        raise DataError("INVALID_COLUMN", "too many distinct input columns")
                except duckdb.InvalidInputException as exc:
                    if not has_header:
                        raise DataError("INVALID_COLUMN", "malformed headerless CSV or mismatched width") from exc
                    raise
                finally:
                    stage.unlink(missing_ok=True)
                budget.files += 1
                budget.raw_bytes,budget.expanded_bytes = total,expanded
                if verify:
                    _verify_snapshot(batch,budget,adjusted,limits,mapped,guarded)
                yield batch
        finally:
            if con is not None:
                con.close()
