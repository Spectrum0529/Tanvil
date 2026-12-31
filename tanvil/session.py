"""Explicit, deduplicated research history and batched SQLite persistence."""
from collections.abc import Sequence
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from functools import cache, lru_cache
from hashlib import sha256
from itertools import chain
import json
from math import isfinite
from pathlib import Path
from sys import float_info
from threading import Lock

import numpy as np

from . import sdk, _margin
from ._workspace import _CATALOG_FILES, _Sources, _has_store, _inspect, _snapshot, _workspace_lock, _SHA, check_memory
from .report import ResearchResult, TIERS, json_text, provenance

SCOPES = {"full", "wf_train", "wf_oos", "cv_train", "cv_test"}
_COLUMNS = """dataset TEXT, universe TEXT, price_mode TEXT, scope TEXT, start_day INTEGER, end_day INTEGER,
    trial_key TEXT, spec_hash TEXT, eval_count INTEGER, metadata TEXT, returns BLOB, blocks BLOB,
    engine_version TEXT NOT NULL, reset_day INTEGER NOT NULL, checksum BLOB NOT NULL"""
_PRIMARY = ",".join(column.split()[0] for column in _COLUMNS.split(",")[:7])
_TABLES = {
    "datasets": "(sha256 TEXT, market_hash TEXT, price_mode TEXT, synthetic INTEGER NOT NULL, "
                "checksum BLOB NOT NULL, PRIMARY KEY(sha256,price_mode))",
    "dataset_links": "(child TEXT NOT NULL, price_mode TEXT NOT NULL, parent TEXT NOT NULL, shift INTEGER NOT NULL, "
                     "engine_version TEXT NOT NULL, checksum BLOB NOT NULL, PRIMARY KEY(child,price_mode,parent))",
    "research_trials": f"({_COLUMNS}, PRIMARY KEY({_PRIMARY}))",
    "research_selections": "(selection_id TEXT PRIMARY KEY, dataset TEXT NOT NULL, price_mode TEXT NOT NULL, "
                           "engine_version TEXT NOT NULL, decision TEXT NOT NULL, warnings TEXT NOT NULL, "
                           "eval_count INTEGER NOT NULL, replay_count INTEGER NOT NULL, "
                           "handoffs TEXT NOT NULL, checksum BLOB NOT NULL)",
    "research_screens": "(screen_id TEXT PRIMARY KEY, dataset TEXT NOT NULL, price_mode TEXT NOT NULL, "
                        "engine_version TEXT NOT NULL, metadata TEXT NOT NULL, result BLOB NOT NULL, checksum BLOB NOT NULL)",
}
_DETAIL = frozenset(("trades", "nav_atoms", "cash_atoms", "receivable_atoms", "unsettled_atoms",
                     "option_marks", "option_events", "hedge_events", "option_mark_atoms", "option_positions", "collateral_atoms",
                     "daily_cash_interest_atoms", "daily_margin_interest_atoms",
                     "daily_short_rebate_atoms", "daily_borrow_fee_atoms"))
_DECODE_METADATA = json.JSONDecoder().decode
_ENCODE_METADATA = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode


def _check_scope(scope):
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError(f"unknown research scope: {scope}")


@cache
def _default_config():
    return sdk._engine.effective_rules({})


def _compact_config(config):
    defaults = _default_config()
    if not isinstance(config, dict):
        raise ValueError("invalid research config")
    compact = {}
    for key, value in config.items():
        if key in defaults:
            default = defaults[key]
            if value is default or type(value) is type(default) and value == default:
                continue
        elif key not in _margin.PERCENTAGES:
            raise ValueError("invalid research config")
        compact[key] = value
    return compact


def _metadata_json(row):
    # Summary metadata and expanded account rules normally contain native
    # JSON values. Keep the public conversion for NumPy and non-finite values.
    try:
        return _ENCODE_METADATA(row)
    except (ValueError, TypeError):
        return json_text(row)


@contextmanager
def _catalog(root, *, overview=False, memory_checked=False, bound=None, read_trial=None, link=None, sources=None,
             budget=None, limits=None):
    import sqlite3
    try:
        with _snapshot(root) as uri:
            if bound is not None and sources is None:
                sources = _Sources(root)
            if not memory_checked:
                check_memory(root,sources)
            if uri is None:
                # A seal and an in-memory slice can both precede the first
                # persisted dataset or trial.
                if bound is not None and sources.sealed:
                    sources.check(bound,budget=budget,limits=limits)
                yield None
                return
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 << 20)
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                db.row_factory = sqlite3.Row
                if sources is not None:
                    trials = _current_table(db,dataset=sources.add,link=sources.link)
                    if bound is not None:
                        sources.check(bound,db if trials else None,read_trial,budget=budget,limits=limits)
                    yield db if overview or trials else None
                else:
                    yield db if overview or _current_table(db,link=link) else None
    except (OSError, sqlite3.Error, LookupError, AttributeError, TypeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("unreadable or corrupt workspace catalog") from exc


def _current_table(db, *, initialize=False, dataset=None, link=None):
    # The same DDL defines and identifies the allowed tables, including
    # primary keys and constraints. No third-party tables, views or triggers.
    db.execute("PRAGMA trusted_schema=OFF")
    schema = db.execute("PRAGMA user_version").fetchone()[0]
    tables = set()
    for kind,name,sql in db.execute("SELECT type,name,sql FROM sqlite_master"):
        if kind=="index" and sql is None:
            continue
        if kind!="table" or name not in _TABLES or sql!=f"CREATE TABLE {name} {_TABLES[name]}":
            raise ValueError("incompatible or corrupt workspace catalog; create a new workspace")
        tables.add(name)
    if (not tables and not initialize or schema!=(2 if tables else 0)
            or db.execute("PRAGMA application_id").fetchone()[0]):
        raise ValueError("incompatible or corrupt workspace catalog; create a new workspace")
    if not tables and initialize:
        db.execute("PRAGMA user_version=2")
    if "datasets" in tables:
        for digest,market,mode,synthetic,checksum in db.execute("SELECT * FROM datasets ORDER BY rowid"):
            if (not all(isinstance(v,str) and _SHA.fullmatch(v) for v in (digest,market))
                    or mode not in ("raw","adjusted") or synthetic not in (0,1)
                    or checksum!=_dataset_checksum(digest,market,mode,synthetic)):
                from .data import DataError
                raise DataError("MARKET_HASH_CONFLICT","corrupt dataset identity, create a new workspace")
            if dataset is not None:
                dataset(digest,market,mode,synthetic)
    if tables & {"research_screens","research_selections"} and "research_trials" not in tables:
        raise ValueError("incomplete or corrupt research catalog")
    version = sdk._engine.__version__
    if "dataset_links" in tables:
        for child,mode,parent,shift,engine,checksum in db.execute("SELECT * FROM dataset_links NOT INDEXED"):
            if engine!=version or checksum!=_edge_checksum(child,mode,parent,shift):
                raise ValueError("incompatible or corrupt dataset link")
            if link is not None:
                link(child, ((parent,shift),))
    for table in tables - {"datasets","dataset_links"}:
        mismatch = db.execute(f"SELECT engine_version FROM {table} WHERE engine_version IS NOT ? LIMIT 1",
                              (version,)).fetchone()
        if mismatch:
            raise ValueError(f"incompatible or corrupt research catalog (engine {mismatch[0]!r}, current {version}); "
                             "create a new workspace")
    return "research_trials" in tables


def _dataset_checksum(digest, market, mode, synthetic):
    return sha256(f"{digest}/{market}/{mode}/{synthetic}/{sdk._engine.__version__}".encode()).digest()


def _edge_checksum(child, mode, parent, shift):
    from ._memory_db import UNALIGNED
    if (not _SHA.fullmatch(child) or not _SHA.fullmatch(parent) or child==parent
            or mode not in ("raw","adjusted") or type(shift) is not int or not 0 <= shift <= UNALIGNED):
        raise ValueError("corrupt dataset link")
    return sha256(f"{child}/{mode}/{parent}/{shift}/{sdk._engine.__version__}".encode()).digest()


def _save_research_links(db,root,data,parents,edges):
    """A trial or screen can supply the last link between two saved calendars."""
    if not parents and not edges:
        return
    sources = _Sources(root)
    _current_table(db,dataset=sources.add,link=sources.link)
    check_memory(root,sources)
    proposals = chain(edges,((data.dataset_sha256,p,n) for p,n in parents))
    from ._calendar import check_children
    check_children(sources,data,catalog=db,proposals=proposals)
    _save_links(db,data.price_mode,edges)


def _save_links(db, mode, edges):
    """Publish relationships of intermediate markets in the same commit as the child."""
    if not edges:
        return
    db.execute("CREATE TABLE IF NOT EXISTS dataset_links " + _TABLES["dataset_links"])
    for child,parent,shift in edges:
        checksum = _edge_checksum(child,mode,parent,shift)
        key = child,mode,parent
        previous = db.execute("SELECT shift FROM dataset_links WHERE child=? AND price_mode=? AND parent=?",key).fetchone()
        if previous is None:
            db.execute("INSERT INTO dataset_links VALUES (?,?,?,?,?,?)",(*key,shift,sdk._engine.__version__,checksum))
        elif previous[0]!=shift:
            from ._memory_db import _merge_shift
            if _merge_shift(previous[0],shift)!=previous[0]:
                db.execute("UPDATE dataset_links SET shift=?,checksum=? WHERE child=? AND price_mode=? AND parent=?",
                           (shift,checksum,*key))


@contextmanager
def _write_catalog(path, table="research_trials"):
    """Called under the workspace lock, after read-only checks and seal validation."""
    import sqlite3
    fresh = not path.exists()
    with closing(sqlite3.connect(path,timeout=5.,isolation_level=None)) as db:
        if fresh:
            # The workspace lock covers creation through close. There is
            # no existing reader to share the first WAL index with.
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        db.row_factory = sqlite3.Row
        _current_table(db, initialize=True)
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} " + _TABLES[table])
        if fresh:
            # A rolled-back first write must leave a recognizable empty catalog.
            db.commit()
            db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()


def _cv_bounds(row, scope):
    if scope != "cv_train":
        if "cv_nav_atoms" in row:
            raise ValueError("unexpected training NAV bounds")
        return ()
    nav = row.get("cv_nav_atoms")
    if type(nav) is not list or len(nav) != 3 or any(type(n) is not int or n < 0 for n in nav):
        raise ValueError("invalid training NAV bounds")
    last, low, high = nav
    initial = row["config"]["initial_cash_atoms"]
    if not (low <= last <= high and low <= initial <= high):
        raise ValueError("inconsistent training NAV bounds")
    return tuple(nav)


def _check_span(row):
    if "scope" in row:
        _cv_bounds(row, row["scope"])
    start, end, observations = row["start_day"], row["end_day"], row.get("n_obs")
    day = row.get("bankruptcy_day")
    if row.get("bankrupt"):
        if (type(day) is not int or not start <= day < end
                or day == start and row.get("config", {}).get("initial_cash_atoms") != 0):
            raise ValueError("corrupt research bankruptcy day or baseline")
        expected = day - start
    elif day is not None:
        raise ValueError("corrupt research bankruptcy flag")
    else:
        expected = end - start - 1
    if type(observations) is not int or observations != expected:
        raise ValueError("corrupt research observation count for interval")


def _check_exact(row, payload):
    if (not isinstance(payload, bytes) or len(payload) != row["n_obs"] * 8
            or not np.isfinite(np.frombuffer(payload, "<f8")).all()):
        raise ValueError("corrupt research returns")


def _checksum(metadata, payload):
    h = sha256(metadata.encode())
    h.update(payload)
    return h.digest()


def _returns_id(row):
    if "returns_bytes" in row:
        return sha256(row["returns_bytes"]).hexdigest()
    return row.get("returns_sha256")


def _same_returns(x, y):
    if isinstance(x,bytes) and isinstance(y,bytes):
        return x==y
    def values(obj):
        return np.frombuffer(obj,"<f8") if isinstance(obj,bytes) else obj
    return np.array_equal(values(x),values(y))


def _same_rule(a, b):
    """Compare nested execution controls without equating True, 1 and 1.0."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_rule(v, b[k]) for k, v in a.items())
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(map(_same_rule, a, b))
    return a == b


def _check_repeats(rows):
    # Public rows can omit the stored strategy. Compare each description
    # with its first occurrence, even when the first row lacks that field.
    seen = {}
    for i, row in enumerate(rows):
        if i:
            _consistent(rows[0], row, merge_disclosures=True)
        for key in ("signal_source", "top_k", "factor_code", "input_sha256", "schedule_specs"):
            if key in row and not _same_rule(seen.setdefault(key, row[key]), row[key]):
                raise ValueError("conflicting research execution rules for the same trial")


def _consistent(a, b, *, merge_disclosures=False):
    fields = ("spec_hash", "reset_day", "net_return", "fees_atoms", "n_obs", "bankruptcy_day",
              "option_fills", "option_pnl_atoms", "sharpe", "skewness", "kurtosis", "first_trade_day",
              "n_active", "bankrupt", "constant_returns", "autocorrelation", "cv_nav_atoms")
    if merge_disclosures:
        # Public and stored reports may differ in detail and provenance.
        # The common execution settings and summary must agree in either order.
        left, right = (_compact_config(r.get("config", {})) for r in (a, b))
        public = ("start_date", "end_date", "selection_hash", "schedule", "options")
        if "options" in a:
            public += ("input_sha256",)  # Mixed option strategies also expose their matrix identity.
        missing = object()
        if not _same_rule(left, right) or any(
                not _same_rule(a.get(k, missing), b.get(k, missing)) for k in public):
            raise ValueError("conflicting research execution rules for the same trial")
        fields += ("annualized_return", "max_drawdown", "turnover", "n_signal_days", "dividend_delay_days",
                   "cash_interest_atoms", "margin_interest_atoms", "short_rebate_atoms", "borrow_fee_atoms",
                   "bankruptcy_writeoff_atoms", "n_margin_calls", "avg_gross_exposure", "avg_net_exposure",
                   "n_delistings", "delist_cash_atoms", "option_rejections", "option_funding_shortfalls",
                   "option_sizing_rejections", "option_limit_rejections", "option_limit_missing",
                   "option_broken_combos", "option_candidates", "option_path_gaps", "hedge_fills",
                   "hedge_rejections", "option_stale_marks", "option_open_risk", "option_margin_calls",
                   "option_liquidation_failures", "open_contracts")
    elif a.get("scope")=="wf_oos" or b.get("scope")=="wf_oos":
        # Neither the tier nor the training feature union can change under
        # an existing decision without invalidating its saved receipt.
        fields += ("audit_tier","user_attested_features")
    if "return_blocks" in a and "return_blocks" in b:
        fields += ("block_start_day", "last_change_day")
    if (any(a.get(k) != b.get(k) for k in fields)
            or "returns_bytes" in a and "returns_bytes" in b and not _same_returns(a["returns_bytes"],b["returns_bytes"])
            or "return_blocks" in a and "return_blocks" in b and not np.array_equal(a["return_blocks"], b["return_blocks"])
            or ("returns_sha256" in a or "returns_sha256" in b) and _returns_id(a)!=_returns_id(b)):
        raise ValueError("conflicting research execution or returns for the same trial")


def _metadata_fields(row):
    fields = row.copy()
    fields.pop("returns_bytes", None)
    fields.pop("return_blocks", None)
    return fields


def _signature(row):
    fields = _metadata_fields(row)
    return _checksum(_metadata_json(fields),row["returns_bytes"] if "returns_bytes" in row else row["return_blocks"])


def _check_payload_kind(row, exact, packed):
    # Both payloads can occupy 384 bytes. Bind the kind to the checked metadata.
    if (exact == packed or packed != ("returns_sha256" in row)
            or packed != ("block_start_day" in row) or packed != ("last_change_day" in row)):
        raise ValueError("corrupt research payload")


def _snapshot_trial(row):
    metadata = _metadata_fields(row)
    # The on-disk projection omits eval_count and exact defaults. Also bind
    # the count, its position and all original rule names in insertion order.
    config = metadata.get("config")
    order = tuple(metadata).index("eval_count")
    count = metadata.pop("eval_count")
    if type(count) is not int:
        raise ValueError("corrupt research evaluation count")
    metadata["config"] = _compact_config(config)
    text = _metadata_json(metadata)
    _check_payload_kind(row, "returns_bytes" in row, "return_blocks" in row)
    returns = row.get("returns_bytes")
    blocks = None
    if "return_blocks" in row:
        raw = row["return_blocks"]
        if type(raw) is not np.ndarray or raw.shape != (16, 3) or raw.dtype != "<f8":
            raise ValueError("corrupt research blocks")
        blocks = raw.tobytes()
    elif type(returns) is not bytes:
        raise ValueError("corrupt research returns")
    stamp = _checksum(text, returns if returns is not None else blocks)
    names = tuple(config)
    signature = stamp, count, order, None if names == tuple(_default_config()) else names
    return signature, (row["spec_hash"], text, returns, blocks, row["engine_version"], row["reset_day"], stamp)


@lru_cache(512)
def _factor(code):
    from .expr import Factor, _canonical
    f = Factor(*_canonical(code))
    if f.code != code:
        raise ValueError("noncanonical stored factor")
    return f


def _origins(rows, parents=()):
    current = {}
    for parent,shift in chain(parents,chain.from_iterable(row.get("ancestors",()) for row in rows)):
        from ._memory_db import UNALIGNED, _merge_shift
        if not _SHA.fullmatch(parent) or type(shift) is not int or not 0<=shift<=UNALIGNED:
            raise ValueError("corrupt research ancestry")
        current[parent] = _merge_shift(current.get(parent,shift),shift)
    return tuple(sorted(current.items(), key=lambda p:p[1]))


def _has_screens(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='research_screens'").fetchone()


def _calendar_records(db,where,params,read=None):
    yield from map(read or _decode, db.execute("SELECT * FROM research_trials " + where,params))
    if _has_screens(db):
        from ._screens import headers
        yield from headers(db,where,params)


def _trial_parents(catalog, key, mode, read=None):
    where = "WHERE dataset=? AND price_mode=? AND (instr(metadata,?) OR instr(metadata,?))"
    return _origins(_calendar_records(catalog,where,(key,mode,'"ancestors"',r'\u'),read))


def _stored_spec(part, rules, market, tier, reset, start, end):
    """Reconstruct one native job without registering any features."""
    source = part["signal_source"]
    target = source == "target_weights"
    matrix = target or source == "signal"
    k = sdk._bounded_integer("top_k", part.get("top_k", 1 if target else None), 0, _margin.USIZE_MAX)
    if (source not in ("target_weights","signal","factor","options")
            or not matrix and (source == "options") != ("options" in part) or target and k != 1
            or matrix != ("input_sha256" in part) or matrix and tier != "EXTERNAL_MATRIX"):
        raise ValueError
    factor = _factor(tuple(map(tuple, part["factor_code"]))) if "factor_code" in part else None
    ranked = source == "factor" or source == "options" and "underlying" not in part["options"]
    if bool(factor) != ranked:
        raise ValueError
    numeric = rules.copy()
    text = sdk._account(numeric, k, target)
    option = None
    if matrix:
        if not _SHA.fullmatch(part["input_sha256"]):
            raise ValueError
        digest = "matrix:" + part["input_sha256"]
    elif source == "factor":
        digest = factor.digest
    if "options" in part:
        from .options import _strategy, _units, describe
        opt = part["options"]
        digest = (digest + ":" if matrix else "") + sdk._option_digest(opt,factor)
        _units(opt["units"])
        if not 1 <= len(opt["legs"]) <= 8 or not matrix and factor is None and k != 1:
            raise ValueError
        if market is not None:
            selector = {source:True} if matrix else {"factor":factor}
            option = _strategy(market, dict(rules,**opt,**selector))
            if describe(market.data, option) != opt:
                raise ValueError
    spec = sdk._Spec(code=factor.code if factor else [], reset=reset, matrix=None, target=target, k=k,
                     rules=numeric, tier=tier, start=start, end=end, text=text, options=option).identified(digest)
    validated = sdk._check_config(market, spec)
    canonical = _compact_config(validated) if validated is not None else {}
    if rules != canonical or any(type(v) != type(canonical[key]) for key,v in rules.items()):
        raise ValueError
    return spec


def _validate_strategy(row, market=None, *, saved=None):
    """Verify the stored strategy, including continuous-ledger selection and execution identities."""
    try:
        schedule = row["scope"] == "wf_oos"
        tier, config = row["audit_tier"], row["config"]
        start, end, reset = row["start_day"], row["end_day"], row["reset_day"]
        if (tier not in TIERS or schedule != (row["signal_source"] == "schedule")
                or schedule != ("schedule_specs" in row) or schedule != ("experiment_hash" in row)
                or any(type(n) is not int for n in (start,end,reset,row.get("dataset_days")))
                or not 0 <= reset <= start < end <= row["dataset_days"]
                or saved is None and not _default_config().keys() <= config.keys()
                or row["price_mode"] != "raw" and tier == "VERIFIED_CAUSAL"
                or row.get("causal_scope",{}).get("signal_source") == "external_matrix" and tier != "EXTERNAL_MATRIX"):
            raise ValueError
        if not schedule:
            rules = _compact_config(config) if saved is None else saved
            specs, segments = [_stored_spec(row, rules, market, tier, reset, start, end)], None
        else:
            selection, identity = row["selection_hash"], row["experiment_hash"]
            if (reset or not _SHA.fullmatch(selection) or sdk._experiment(row["spec_hash"],selection) != identity
                    or row.get("source_experiment_hash",identity) != identity):
                raise ValueError
            specs, segments, last = [], [], start
            shared = {k:v for k,v in config.items() if k not in _margin.PERCENTAGES}
            for part in row["schedule_specs"]:
                begin, stop = part["signal_start"], part["signal_end"]
                if (type(begin) is not int or type(stop) is not int or not last <= begin < stop < end
                        or not specs and begin != start):
                    raise ValueError
                controls = part["controls"]
                rules = _compact_config({**shared, **controls})
                spec = _stored_spec(part, rules, market, tier, reset, begin, stop)
                if sdk._segment_rules(spec.rules, spec.text) != controls:
                    raise ValueError
                specs.append(spec)
                segments.append(controls)
                last = stop
            if not specs or last != end-1:
                raise ValueError
            for key in set().union(*segments):
                value = segments[0].get(key)
                if any(s.get(key) != value for s in segments[1:]):
                    value = None
                if config[key] != value or type(config[key]) != type(value):
                    raise ValueError
        values, serial = sdk._identity(specs, segments)
        identify = sdk._fingerprinter(row["dataset_sha256"],row["universe_mask_hash"],row["price_mode"],row["calendar_sha256"])
        if identify(values, config, serial) != row["spec_hash"]:
            raise ValueError
        return specs
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError, IndexError) as exc:
        raise ValueError("corrupt research config or strategy") from exc


def _decode(record, market=None, *, checked=None):
    # _current_table checks the exact column order before every SELECT *.
    # Decode the expanded account metadata once, avoiding repeated Row lookups.
    (dataset, universe, mode, scope, start, end, key, spec, count, metadata,
     returns, blocks, version, reset, checksum) = record
    if not isinstance(metadata, str):
        raise ValueError("corrupt research metadata")
    row = _DECODE_METADATA(metadata)
    if (not isinstance(row, dict) or "returns_bytes" in row or "return_blocks" in row or "_audit_exact" in row
            or scope != row.get("scope") or start != row.get("start_day") or end != row.get("end_day")
            or spec != row.get("spec_hash") or mode != row.get("price_mode")
            or version != row.get("engine_version") or reset != row.get("reset_day")
            or dataset != row.get("dataset_sha256") or universe != row.get("universe_mask_hash")
            or scope not in SCOPES or not spec or _key(row, scope)[3] != key
            or type(start) is not int or type(end) is not int or not 0 <= start < end
            or type(count) is not int or count < 1):
        raise ValueError("corrupt research record or key")
    saved = row.get("config")
    defaults = _default_config()
    optional = _margin.PERCENTAGES
    if not isinstance(saved, dict) or saved.keys() - defaults.keys() - set(optional):
        raise ValueError("corrupt research config")
    for field in optional:
        if field in saved and not (saved[field] is None and scope == "wf_oos"):
            sdk._percentage(field, saved[field])
    row["config"] = {**defaults, **saved}
    _check_span(row)
    row["eval_count"] = count
    _check_payload_kind(row, returns is not None, blocks is not None)
    if returns is not None:
        _check_exact(row, returns)
        row["returns_bytes"] = returns
    else:
        if (not isinstance(blocks, bytes) or len(blocks) != 384 or not isinstance(row.get("returns_sha256"),str)
                or not _SHA.fullmatch(row["returns_sha256"])):
            raise ValueError("corrupt research blocks length")
        raw = np.frombuffer(blocks, "<f8").reshape(16, 3)
        empty = row.get("bankrupt") and row["bankruptcy_day"] == start
        n = 0 if empty else end-start-1
        if (not np.isfinite(raw).all() or (raw[:, 2] < 0).any()
                or np.any(raw[:, 0] != n//16 + (np.arange(16) < n%16))
                or np.any(raw[raw[:, 0] == 0]) or row.get("block_start_day") != start+1
                or type(row.get("last_change_day")) is not int
                or not start+1 <= row["last_change_day"] <= start+max(1, n)):
            raise ValueError("corrupt research blocks")
        row["return_blocks"] = raw
    if checksum != _checksum(metadata, returns if returns is not None else blocks):
        raise ValueError("corrupt research metadata or returns")
    # Reuse only the strategy check, scoped to this market and the exact bytes
    # just verified. Every guard still reads fresh ancestry, keys and seals.
    if checked is None or checksum not in checked:
        _validate_strategy(row, market, saved=saved)
        if checked is not None and row.get("ancestors"):
            checked.add(checksum)
    return row


def _key(row, scope):
    field = "experiment_hash" if scope == "wf_oos" else "spec_hash"
    if not row.get(field):
        raise ValueError(f"corrupt research record: missing {field}")
    return scope, row.get("start_day"), row.get("end_day"), row[field]


def _trial_pool(rows, scope="full", start_day=None, end_day=None):
    """Ordered trials, exact return digests, fidelity and disclosures, including exclusions."""
    stamp = sha256()
    if rows:
        first = rows[0]
        scope, start_day, end_day, _ = _key(first,first["scope"])
        stamp.update(_ENCODE_METADATA((first["engine_version"],scope,start_day,end_day)).encode())
        for row in rows:
            fields = (_key(row,scope)[-1], row["spec_hash"], _returns_id(row),
                      "returns_bytes" in row or "_audit_exact" in row,
                      row["audit_tier"], row["warnings"], row.get("user_attested_features",()))
            stamp.update(_ENCODE_METADATA(fields).encode())
    return dict(scope=scope, start_day=start_day, end_day=end_day, sha256=stamp.hexdigest())


def _block_fields(row):
    """Prepare all 16 blocks without changing a pending or registered trial."""
    from .stats import _pbo_returns

    _check_span(row)
    _check_exact(row, row["returns_bytes"])
    x = _pbo_returns(row)
    # Preserve the whole interval; later trials can change the common active clock.
    changes = np.flatnonzero(x[1:] != x[:-1])
    first = row["start_day"] + 1
    last = first + int(changes[-1]) + 1 if changes.size else first
    blocks = np.zeros((16, 3), dtype="<f8")
    # array_split puts one additional observation in each of the first extra blocks.
    width, extra = divmod(len(x), len(blocks))
    start = 0
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        for i in range(min(len(x), len(blocks))):
            count = width + (i < extra)
            b = x[start:start+count]
            shifted = b - b[0]
            delta = shifted.sum() / count
            spread = np.square(shifted - delta).sum()
            if not isfinite(spread) or spread < float_info.min and shifted.any():
                from ._stats_precision import block_moments
                blocks[i] = count, *block_moments(b)
            else:
                blocks[i] = count, b[0] + delta, spread
            start += count
    return dict(last_change_day=last, block_start_day=first, return_blocks=blocks, returns_sha256=_returns_id(row))


def _pack(row, *, comparison=False, prepared=None):
    row.update(_block_fields(row) if prepared is None else prepared)
    del row["returns_bytes"]
    if comparison:
        row["_audit_exact"] = True  # Mixed pools temporarily align exact samples to blocks.
    return row


class TrialBatch(ResearchResult, Sequence):
    def __init__(self, trials, warnings):
        super().__init__("Trial batch", dict(**provenance(trials, warnings), trials=trials), records=trials)

    def __getitem__(self, index):
        if isinstance(index, (int, slice)):
            return self.records[index]
        return super().__getitem__(index)

    def __len__(self):
        return len(self.records)


class Session:
    """Bind experiments to one prepared dataset and keep every evaluation count."""
    def __init__(self, market, *, workspace=None, max_return_bytes=64 << 20):
        if type(max_return_bytes) is not int or max_return_bytes < 0:
            raise ValueError("max_return_bytes must be a nonnegative integer")
        self._market = sdk.prepare_market(market)
        d = self._market.data
        self._identity = d.dataset_sha256, d.universe_mask_hash, d.price_mode
        resolved = None
        if workspace is not None:
            original = Path(workspace).absolute()
            resolved = original.resolve()
            if original != resolved:
                # A junction must not silently authorize another workspace.
                _inspect(original, directory=True)
        self._workspace = resolved
        self._catalog = None if resolved is None else resolved / "catalog.sqlite3"
        self.max_return_bytes = max_return_bytes
        self._rows = {}
        self._mutation = Lock()
        self._validations = set()
        self._pending = {}
        self._selections = {}
        self._selection_handoff = None
        self._checked = set()
        self._incoming = None
        self._bytes = 0
        self._budget_exceeded = False
        self._load()

    @property
    def market(self):
        return self._market

    @property
    def formulas(self):
        from .formulas import FormulaRegistry
        if self._workspace is None:
            raise ValueError("formula registration requires a workspace")
        return FormulaRegistry(self._workspace)

    def _check(self, market, scope="full"):
        _check_scope(scope)
        if scope == "wf_oos":
            raise ValueError("wf_oos requires a walk_forward schedule")
        if market is None or market is self.market:
            return
        supplied = sdk.prepare_market(market)
        d, bound = supplied.data, self.market.data
        if (d.dataset_sha256, d.universe_mask_hash, d.price_mode) != self._identity:
            raise ValueError("market differs from Session dataset, universe or price mode")
        extra = set(supplied._parents).difference(self.market._parents)
        if extra:
            # The input may predate this Session's full calendar check.
            # Accept only a refinement of the same source, never a new edge.
            from ._memory_db import UNALIGNED
            observed = dict(bound._coverage[1:])
            extra.difference_update((p,UNALIGNED) for p,n in self.market._parents
                                    if observed.get((p,n))==len(bound.dates))
        if d.warnings!=bound.warnings or d._gaps!=bound._gaps or d._declared_raw!=bound._declared_raw or extra:
            raise ValueError("market disclosures or ancestry differ from Session")

    def _refresh(self,index,db,parents=None):
        # Session.market can be reused outside this workspace. Keep newly
        # discovered ancestors, but only export verified calendar offsets.
        market = self.market
        if parents is not None and parents!=market._parents:
            market = replace(market,_parents=parents)
        data = index.portable(market,None,None,catalog=db,read_trial=self._read)
        if data is not market.data or data._parents!=market._parents:
            market = replace(market,data=data,_parents=data._parents)
        self._market = market

    def _sources(self):
        # A lock may appear while the Session is open, before the first catalog.
        if self._workspace is None or not _has_store(self._workspace):
            return
        index = _Sources(self._workspace)
        with _catalog(self._workspace,sources=index) as db:
            self._refresh(index,db)

    def _guard(self, windows=None):
        parents = self.market._guard(self._workspace,windows,read_trial=self._read,
                                     incoming=self._incoming,refresh=self._refresh)
        if parents is None:
            self._sources()

    def _study(self, kind, study, /, *args, **options):
        self._guard()
        market = self.market._bind(self._workspace)
        if kind and self._workspace is not None:
            from ._screens import run
            return run(self._workspace, market, kind, lambda m:study(m, *args, **options))
        result = study(market, *args, **options)
        self._guard()
        return result

    def factor_analysis(self, *args, **options):
        return self._study("factor_analysis", sdk.factor_analysis, *args, **options)

    def factor_diagnostics(self, *args, **options):
        from .diagnostics import factor_diagnostics
        return self._study("factor_diagnostics", factor_diagnostics, *args, **options)

    def option_study(self, **options):
        from .options import option_study
        return self._study("option_study", option_study, **options)

    def replay_screen(self, screen_id):
        """Recompute a recorded study from frozen primitives and compare its exact scores."""
        if self._workspace is None:
            raise ValueError("screen replay requires a workspace")
        from ._screens import replay
        self._guard()
        return replay(self._workspace,self.market,screen_id)

    def attribution(self, strategy, **options):
        from .attribution import attribution
        return self._study(None, attribution, strategy, **options)

    def replay_attribution(self, trial_key, *, scope, **options):
        """Explain one persisted execution without adding a trial or changing its return storage."""
        from ._replay import check_attribution, replay_attribution
        result = replay_attribution(self,scope,trial_key,options)
        with _workspace_lock(self._workspace,read=True):
            check_attribution(self,result)
        return result

    @contextmanager
    def _changing(self):
        # Refuse overlapping mutations. Never wait for a Session under a workspace lock.
        if not self._mutation.acquire(False):
            raise ValueError("Session is already being modified")
        try:
            yield
        finally:
            self._mutation.release()

    def _record(self, results, scope, *, single_meta=None, specs=None, schedule_specs=None):
        with self._changing():
            self._record_batch(results, scope, single_meta, specs, schedule_specs)

    def _record_batch(self, results, scope, single_meta, specs, schedule_specs):
        _check_scope(scope)
        if specs is not None and len(specs) != len(results):
            raise ValueError("expected one specification per evaluation")
        if schedule_specs is not None and (specs is not None or len(results) != 1 or scope != "wf_oos"):
            raise ValueError("expected one continuous walk-forward result")
        # A concurrent owner can seal a window while native evaluation releases the GIL.
        self._guard((r["reset_day"], r["end_day"]) for r in results)
        # Reject the entire batch before touching counts or the compression budget.
        seen = {}
        projected = self._bytes
        keys = [_key(r, scope) for r in results]
        for key, result in zip(keys, results):
            existing = self._rows.get(key) or seen.get(key)
            if existing is not None:
                self._check_pending(key)
                _consistent(existing, result)
            if key not in seen and (existing is None or "return_blocks" in existing):
                projected += len(result.get("returns_bytes", b""))
            seen[key] = result
        prepared = {}
        if self._budget_exceeded or projected > self.max_return_bytes:
            # A finite wide ledger can have an unrepresentable second moment.
            # Finish both conversions before registering even the first row.
            prepared = {k: _block_fields(r) for k, r in seen.items()
                        if k not in self._rows and "returns_bytes" in r}
            if not self._budget_exceeded:
                self._compress_rows()
        days = len(self.market.data.dates)
        first = int(self.market.data.dates[0])
        for i, (key, result) in enumerate(zip(keys, results)):
            result["scope"] = scope
            row = self._rows.get(key)
            if row is None:
                # Batch provenance owns fresh lists and scope. A single
                # evaluation also exposes its metadata to the caller.
                meta = deepcopy(single_meta) if single_meta else provenance([result])
                row = {k: v for k, v in result.items() if k not in _DETAIL}
                for field, value in row.items():
                    if field == "config":
                        row[field] = value.copy()  # Effective rules contain only scalar values.
                    elif isinstance(value, (list, dict)) and field not in meta:
                        row[field] = deepcopy(value)
                row.update(eval_count=0, dataset_days=days, dataset_first_day=first, **meta)
                if specs is not None:
                    row.update(sdk._description(specs[i]))
                elif schedule_specs is not None:
                    row.update(sdk._schedule_description(schedule_specs,self.market.data))
                self._add(key, row, prepared.get(key))
            else:
                if "return_blocks" in row and not self._budget_exceeded and "returns_bytes" in result:
                    # _consistent has checked the new daily path against the original digest.
                    for field in ("return_blocks","returns_sha256","block_start_day","last_change_day"):
                        del row[field]
                    row["returns_bytes"] = result["returns_bytes"]
                    self._add(key,row)
                row.update(provenance([row, result]))
            if self.market._parents:
                row["ancestors"] = [list(p) for p in self.market._parents]
            if "source_experiment_hash" in result:
                row["source_experiment_hash"] = result["source_experiment_hash"]
            row["eval_count"] += 1
            if self._catalog is not None:
                count = self._pending[key][0] if key in self._pending else 0
                self._pending[key] = count + 1, _snapshot_trial(row)[0]

    def _add(self, key, row, prepared=None):
        if "returns_bytes" in row and self._budget_exceeded:
            _pack(row, prepared=prepared)
        self._rows[key] = row
        self._bytes += len(row.get("returns_bytes", b""))
        if self._bytes > self.max_return_bytes:
            self._compress_rows()

    def _check_pending(self, key):
        if key in self._pending:
            try:
                signature, record = _snapshot_trial(self._rows[key])
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise ValueError("corrupt research config, strategy or returns") from exc
            if self._pending[key][1] != signature:
                raise ValueError("corrupt research config, strategy or returns changed after evaluation")
            return record

    def _compress(self):
        with self._changing():
            self._compress_rows()

    def _compress_rows(self):
        prepared = {}
        for key, row in self._rows.items():
            if "returns_bytes" in row:
                self._check_pending(key)
                prepared[key] = _block_fields(row)
        for key, fields in prepared.items():
            row = _pack(self._rows[key], prepared=fields)
            if key in self._pending:
                self._pending[key] = self._pending[key][0], _snapshot_trial(row)[0]
        self._budget_exceeded = True
        self._bytes = 0

    def _stat_records(self, *, scope="full", start_day=None, end_day=None):
        self._sources()
        _check_scope(scope)
        rows = [row for key, row in self._rows.items()
                if key[0] == scope and (start_day is None or key[1] == start_day)
                and (end_day is None or key[2] == end_day)]
        if len({(row["start_day"], row["end_day"]) for row in rows}) > 1:
            raise ValueError("select one start_day and end_day before comparing trials")
        if any("return_blocks" in row for row in rows):
            return [_pack(row.copy(),comparison=True) if "returns_bytes" in row else row for row in rows]
        return rows

    @property
    def unique_trials(self):
        return len(self._rows)

    def plan_orders(self, strategy, *, name=None, next_date=None, **rules):
        """Estimate next-session orders. A name writes paper-only JSON to the workspace."""
        from .orders import plan_orders
        return plan_orders(self, strategy, name=name, next_date=next_date, **rules)

    def evaluate(self, factor=sdk._DEFAULT_FACTOR, *, market=None, scope="full", **rules):
        self._check(market, scope)
        rules.pop("include_returns", None)
        detail = rules.pop("detail", True)
        strategy = {} if factor is sdk._DEFAULT_FACTOR else dict(factor=factor)
        (result,), specs = sdk._planned_batch(self.market._bind(self._workspace), [strategy], {}, self._guard, scope, detail=detail,
                                               include_returns=True, **rules)
        meta = provenance([result])
        self._record([result], scope, single_meta=meta, specs=specs)
        return ResearchResult("Backtest", {**result, **meta}, records=[result])

    def evaluate_batch(self, strategies, *, market=None, scope="full", **rules):
        self._check(market, scope)
        rules.pop("include_returns", None)
        results, specs = sdk._planned_batch(self.market._bind(self._workspace), strategies, {}, self._guard, scope,
                                              include_returns=True, **rules)
        self._record(results, scope, specs=specs)
        return TrialBatch(results, ())

    def optimize(self, objective, n_trials=20, seed=42, *, batch_size=None, metric="sharpe", **rules):
        from .validation import _integer, _optuna_trials, _scorer

        scope = rules.pop("scope", "full")
        self._check(rules.pop("market", None), scope)
        rules.pop("include_returns", None)
        threads = rules.pop("threads", None)
        detail = rules.pop("detail", False)
        snapshots = {}
        market = self.market._bind(self._workspace)

        def submit(strategy):
            sdk._freeze_submission(self.market, strategy, rules, snapshots)

        def batch(strategies, *, bound=False):
            # Bound evaluator calls execute immediately. Deferred returns share first-use
            # snapshots through this batch only, including lists held by their owner.
            results, specs = sdk._planned_batch(market, strategies, {} if bound else snapshots,
                                               self._guard, scope, threads=threads, detail=detail, include_returns=True, **rules)
            if not bound:
                snapshots.clear()
            self._record(results, scope, specs=specs)
            return results

        n_trials = _integer(n_trials, 1, "n_trials")
        width = min(16, n_trials) if batch_size is None else _integer(batch_size, 1, "batch_size")
        study, trials = _optuna_trials(objective, batch, n_trials, width, seed, _scorer(metric), submit=submit)
        records = [row for score, row, _ in trials if score is not None]
        execution_hashes = {}
        for _, row, number in trials:
            execution_hashes.setdefault(number, []).append(row["spec_hash"])
        frozen = study.get_trials(deepcopy=False)
        best = study.best_trial if records else None
        score_sources = {"scalar": "objective", "strategy": metric, "pruned": None}
        data = dict(**provenance(row for _, row, _ in trials),
                    best_value=best.value if best else None, best_params=best.params if best else None,
                    best_spec_hash=execution_hashes[best.number][0] if best else None,
                    n_trials=n_trials, batch_size=width, n_pruned=n_trials-len(records),
                    trials=[dict(number=t.number, state=t.state.name, value=t.value, params=t.params.copy(),
                                 spec_hash=next(iter(execution_hashes.get(t.number, ())), None),
                                 executed_spec_hashes=execution_hashes.get(t.number, []),
                                 score_source=score_sources[t.user_attrs["objective_type"]])
                            for t in frozen])
        result = ResearchResult("Optuna optimization", data, records=records)
        # A pruned objective may have inspected several backtests before stopping.
        result._pruned_records = [{k: v for k, v in row.items() if k not in _DETAIL} if detail else row
                                  for score, row, _ in trials if score is None]
        result.study = study
        return result

    def walk_forward(self, candidates_or_objective, **kwargs):
        from .validation import walk_forward
        return walk_forward(self.market, candidates_or_objective, session=self, **kwargs)

    def purged_cv(self, strategies, **kwargs):
        from .validation import purged_cv
        return purged_cv(self.market, strategies, session=self, **kwargs)

    def audit_selection(self, selection_id, *, max_pairs=4096, max_executions=65536):
        """Reconcile a saved selection with this Session's trials, without rerunning strategies."""
        from ._decisions import get
        from ._selection import replay
        if self._workspace is None:
            raise ValueError("audit_selection requires a workspace")
        row = get(self._workspace,selection_id)
        if row["dataset_sha256"] != self._identity[0] or row["price_mode"] != self._identity[2]:
            raise ValueError("selection belongs to a different dataset")
        result = replay(row.pop("selection"),self._rows,max_pairs=max_pairs,max_executions=max_executions,guard=self._guard)
        return {**row, **result}

    def audit_finding(self, finding_id, *, evidence_hash=None, previous=None, n_blocks=10):
        """Audit one saved citation against its committed, same-window trials.

        Specify evidence_hash for multiple links. DSR selects that trial, PBO the entire pool.
        Keep the receipt for previous. It dates this call and cannot prove the original search history.
        """
        from ._finding_audit import audit
        return audit(self, finding_id, evidence_hash, previous, n_blocks)

    def _statistic(self, compute, scope, start_day, end_day, options):
        length = len(self.market.data.dates)
        if start_day is not None:
            start_day = sdk._bounded_integer("start_day", start_day, 0, length-1)
        if end_day is not None:
            end_day = sdk._bounded_integer("end_day", end_day, (start_day or 0)+1, length)
        rows = self._stat_records(scope=scope, start_day=start_day, end_day=end_day)
        return self._audit(compute(rows, **options), rows, scope, start_day, end_day)

    def dsr(self, *, scope="full", start_day=None, end_day=None, **kwargs):
        from .stats import deflated_sharpe
        return self._statistic(deflated_sharpe, scope, start_day, end_day, kwargs)

    def pbo(self, *, scope="full", start_day=None, end_day=None, **kwargs):
        from .stats import pbo
        return self._statistic(pbo, scope, start_day, end_day, kwargs)

    def _check_pool(self, db, scope, start, end):
        # Compare the selected keys, not just the count. A duplicate execution
        # can upgrade the stored precision or disclose additional data sources.
        sql = ("SELECT rowid,start_day,end_day,trial_key,eval_count FROM research_trials "
               "WHERE dataset=? AND universe=? AND price_mode=? AND scope=?")
        for rid,a,b,k,count in db.execute(sql,(*self._identity,scope)):
            if start is not None and a!=start or end is not None and b!=end:
                continue
            key = scope,a,b,k
            row = self._rows.get(key)
            if row is None:
                break
            if count <= row["eval_count"]-self._pending.get(key,(0,))[0]:
                continue
            prior = self._read(db.execute("SELECT * FROM research_trials WHERE rowid=?", (rid,)).fetchone())
            _consistent(row,prior)
            if (not self._budget_exceeded and "returns_bytes" in prior and "return_blocks" in row
                    or not set(prior["warnings"]) <= set(row["warnings"])
                    or not set(prior["user_attested_features"]) <= set(row["user_attested_features"])
                    or prior["audit_tier"]!=row["audit_tier"]):
                break
        else:
            return
        raise ValueError("trial pool changed, save pending trials and reopen the Session")

    def _audit(self, result, rows, scope="full", start_day=None, end_day=None):
        if self._workspace is None:
            return result
        result._data["trial_pool"] = _trial_pool(rows,scope,start_day,end_day)
        if _has_store(self._workspace,_CATALOG_FILES):
            with _catalog(self._workspace, bound=self.market, read_trial=self._read) as db:
                if db is not None:
                    self._check_pool(db,scope,start_day,end_day)
                if _has_screens(db):
                    from ._screens import annotate, summary
                    key, _, mode = self._identity
                    end = rows[0]["end_day"] if rows else None
                    annotate(result._data, summary(db,self._workspace,key,mode,end,self.market._parents))
        return result

    def _check_current(self, row):
        if (row.get("engine_version") != sdk._engine.__version__
                or row.get("calendar_sha256") != self.market.data.calendar_sha256
                or type(row.get("reset_day")) is not int or row.get("dataset_days") != len(self.market.data.dates)
                or not 0 <= row["reset_day"] <= row["start_day"] < row["end_day"] <= row["dataset_days"]):
            raise ValueError("incompatible or corrupt research engine version, calendar or reset day")

    def _inherit(self, rows):
        parents = _origins(rows,self.market._parents)
        if parents!=self.market._parents:
            self._market = replace(self.market,_parents=parents)

    def _read(self, record):
        row = _decode(record, self.market, checked=self._checked)
        self._check_current(row)
        if "synthetic_market" in self.market.data.warnings and "synthetic_market" not in row["warnings"]:
            row.update(provenance([row],market_warnings=("synthetic_market",)))
        return row

    def _load(self):
        if self._workspace is None:
            return
        index = _Sources(self._workspace)
        with _catalog(self._workspace,sources=index) as db:
            if db is not None:
                # A Session scans the entire checked read-only snapshot.
                # Map at most 16 MiB on builds that support mapped I/O.
                db.execute("PRAGMA mmap_size=16777216")
                linked = []
                for record in db.execute("SELECT * FROM research_trials NOT INDEXED WHERE dataset=? "
                                         "AND universe=? AND price_mode=? ORDER BY rowid", self._identity):
                    row = self._read(record)
                    if "ancestors" in row:
                        linked.append(row)
                    self._add(_key(row, row["scope"]), row)
                # The ordinary trial read is exhaustive only in a single
                # universe without screens. Keep the full lookup otherwise.
                if not _has_screens(db) and not db.execute(
                        "SELECT 1 FROM research_trials WHERE dataset=? AND universe IS NOT ? AND price_mode=? LIMIT 1",
                        self._identity).fetchone():
                    key,_,mode = self._identity
                    index.trials[key,mode] = _origins(linked)
            self._refresh(index,db)

    @staticmethod
    def export_trials(workspace, path):
        """Export current research recipes and expected returns digests, without market data."""
        from ._replay import export_trials
        return export_trials(workspace,path)

    @staticmethod
    def rerun_trials(workspace, path, *, max_pairs=4096, max_pending_bytes=32 << 20, max_executions=65536):
        """Recompute current recipes against registered data and commit only matching results."""
        from ._replay import rerun_trials
        return rerun_trials(workspace,path,max_pairs=max_pairs,max_pending_bytes=max_pending_bytes,
                            max_executions=max_executions)

    def save(self):
        if self._catalog is not None and self._pending:
            self._publish([self])
        return self

    def _precommit(self, budget):
        records = {}
        for key in self._pending:
            record = self._check_pending(key)
            # JSON needs at most four bytes per character. Exact returns
            # share immutable bytes. Packed arrays require a private copy.
            budget -= 4 * len(record[1]) + len(record[3] or b"")
            if budget >= 0:
                records[key] = record
        self._guard((self._rows[k]["reset_day"],self._rows[k]["end_day"]) for k in self._pending)
        for key in self._pending:
            row = self._rows[key]
            self._check_current(row)
            _check_span(row)
            _validate_strategy(row, self.market)
            if "returns_bytes" in row:
                _check_exact(row, row["returns_bytes"])
        return records

    @staticmethod
    def _publish(books):
        # All datasets in a replay share one transaction and one final seal check.
        if not books:
            return
        first = books[0]
        with _workspace_lock(first._workspace,create=True), ExitStack() as stack:
            for book in books:
                stack.enter_context(book._changing())
                if book._validations:
                    raise ValueError("cannot save a Session during validation")
            # Bound temporary payloads across the entire publication.
            snapshots = [book._precommit((32 << 20) // len(books)) for book in books]
            with _write_catalog(first._catalog) as db:
                for book, records in zip(books, snapshots, strict=True):
                    book._write(db, records)
            for book in books:
                book._pending.clear()
                book._selections.clear()
                book._selection_handoff = None

    def _write(self, db, records):
        edges = self.market.data._edges
        if self._incoming:
            edges += tuple((key,parent,n) for key,_ in self.market._parents for parent,n in self._incoming.get(key,()))
        _save_research_links(db,self._workspace,self.market.data,self.market._parents,edges)
        # Pending keys are unique and BEGIN IMMEDIATE keeps this view stable.
        # Check again for each book in a multi-book publication.
        prior = len(self._pending)==1 or db.execute(
            "SELECT 1 FROM research_trials WHERE dataset=? AND universe=? AND price_mode=? LIMIT 1",
            self._identity).fetchone()
        for key, (increment, _) in self._pending.items():
            row = self._rows[key]
            existing = prior and db.execute(
                "SELECT * FROM research_trials WHERE dataset=? AND universe=? AND price_mode=? "
                "AND scope=? AND start_day=? AND end_day=? AND trial_key=?", (*self._identity, *key)
            ).fetchone()
            if existing:
                persisted = self._read(existing)
                _consistent(persisted, row)
                # Prefer exact over blocks. With equal fidelity retain the first stored
                # representation and its metadata. Audit disclosures combine in both cases.
                selected = row if "returns_bytes" in row and "returns_bytes" not in persisted else persisted
                source = row.get("source_experiment_hash") or persisted.get("source_experiment_hash")
                parents = _origins((persisted,row),self.market._parents)
                row = {**selected, **provenance([persisted, row])}
                if source:
                    row["source_experiment_hash"] = source
                if parents:
                    row["ancestors"] = [list(p) for p in parents]
            spec, *values = _snapshot_trial(row)[1] if existing else records.get(key) or self._check_pending(key)
            db.execute("""INSERT INTO research_trials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(dataset,universe,price_mode,scope,start_day,end_day,trial_key)
                DO UPDATE SET eval_count=eval_count+excluded.eval_count, metadata=excluded.metadata,
                              returns=excluded.returns, blocks=excluded.blocks, checksum=excluded.checksum""",
                (*self._identity, *key, spec, increment, *values))
        if self._selections:
            from ._decisions import write
            write(db,self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.save()

    def _result(self, *, include_trials=False):
        self._sources()
        rows = self._rows.values()
        compressed = any("return_blocks" in row for row in rows)
        warnings = ["exact_returns_replaced_with_16_chan_blocks"] if compressed else []
        meta = provenance(rows, warnings=warnings)
        dataset, universe, mode = self._identity
        meta.update(dataset_sha256=dataset, universe_mask_hash=universe, price_mode=mode)
        if include_trials:
            meta["trials"] = [{k: v for k, v in row.items() if k != "return_blocks"} for row in rows]
        return ResearchResult("Research session", dict(**meta, unique_trials=self.unique_trials,
            eval_count=sum(row["eval_count"] for row in rows), return_bytes=self._bytes,
            max_return_bytes=self.max_return_bytes, compressed=compressed))

    def to_dict(self):
        return self._result(include_trials=True).to_dict()

    def to_json(self):
        return self._result(include_trials=True).to_json()

    def __repr__(self):
        return repr(self._result())

    def _repr_html_(self):
        return self._result()._repr_html_()

    def to_html(self):
        return self._result().to_html()

    def save_html(self, path):
        return self._result().save_html(path)
