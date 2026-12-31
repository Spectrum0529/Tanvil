"""Private research memory. Never attach the trial catalog to a writable connection."""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
import json
import sqlite3
import time

from . import _engine
from ._workspace import _memory_stamp, _inspect, _SHA, _snapshot, _workspace_lock

_NAME = "memory.sqlite3"
_MAX_LINEAGE = 64 << 10
_BAD = "incompatible or corrupt research memory database"
_META = {"schema_version": "1", "engine_version": _engine.__version__}
_TABLES = {
    "meta": "key TEXT PRIMARY KEY, value TEXT NOT NULL",
    "holdout_locks": """
        holdout_id TEXT PRIMARY KEY, dataset_sha256 TEXT NOT NULL, price_mode TEXT NOT NULL,
        start_day INTEGER NOT NULL, end_day INTEGER NOT NULL, max_peeks INTEGER NOT NULL,
        peeks_used INTEGER NOT NULL, status TEXT NOT NULL, label TEXT, reason TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        CHECK(price_mode IN ('raw','adjusted') AND start_day>=0 AND end_day-start_day>=2),
        CHECK(max_peeks BETWEEN 1 AND 5 AND peeks_used BETWEEN 0 AND max_peeks),
        CHECK(status='unlocked' OR (status='active' AND peeks_used<max_peeks)
              OR (status='consumed' AND peeks_used=max_peeks))""",
    "holdout_audit_log": """
        seq INTEGER PRIMARY KEY, holdout_id TEXT NOT NULL REFERENCES holdout_locks(holdout_id),
        event TEXT NOT NULL CHECK(event IN ('created','peek','unlocked')), peek_index INTEGER,
        timestamp TEXT NOT NULL, reason TEXT NOT NULL, spec_hashes_json TEXT, summary_json TEXT""",
    "dataset_lineage": """
        child_sha TEXT NOT NULL, price_mode TEXT NOT NULL, parent_sha TEXT NOT NULL,
        offset_start INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(child_sha, price_mode)""",
    "hypotheses": """
        hypothesis_id TEXT PRIMARY KEY, title TEXT NOT NULL, statement TEXT NOT NULL,
        rationale TEXT NOT NULL, status TEXT NOT NULL, tags_json TEXT NOT NULL,
        dataset_sha256 TEXT, stale_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL""",
    "hypothesis_reviews": """
        hypothesis_id TEXT PRIMARY KEY NOT NULL REFERENCES hypotheses(hypothesis_id),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
        status TEXT NOT NULL CHECK(status IN ('supported','refuted','inconclusive')),
        reviewed_at TEXT NOT NULL, basis_json TEXT NOT NULL CHECK(typeof(basis_json)='text'),
        checksum BLOB NOT NULL CHECK(typeof(checksum)='blob' AND length(checksum)=32)""",
    "findings": """
        finding_id TEXT PRIMARY KEY, hypothesis_id TEXT REFERENCES hypotheses(hypothesis_id),
        kind TEXT NOT NULL, summary TEXT NOT NULL, confidence TEXT NOT NULL, status TEXT NOT NULL,
        stale_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL""",
    "trial_links": """
        finding_id TEXT NOT NULL REFERENCES findings(finding_id), evidence_hash TEXT NOT NULL,
        dataset_sha256 TEXT NOT NULL, engine_version TEXT NOT NULL, scope TEXT NOT NULL, audit_tier TEXT,
        relation TEXT NOT NULL, snapshot_json TEXT NOT NULL, PRIMARY KEY(finding_id, evidence_hash)""",
}
_DDL = {name: f"CREATE TABLE {name} ({fields})" for name, fields in _TABLES.items()}
_DDL["findings_by_hypothesis"] = "CREATE INDEX findings_by_hypothesis ON findings(hypothesis_id)"


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def compact(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def checked_text(value, name, limit, *, required=True):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()) or "\0" in value:
        raise ValueError(f"invalid {name} (maximum {limit} characters)")
    value.encode("utf-8")
    return value


def digest(value, name="dataset_sha256"):
    if type(value) is not str or not _SHA.fullmatch(value):
        raise ValueError(f"invalid {name}, expected 64 lowercase hexadecimal characters")
    return value


def _configure(db):
    db.execute("PRAGMA trusted_schema=OFF")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 << 20)
    db.execute("PRAGMA foreign_keys=ON")
    db.row_factory = sqlite3.Row


def _schema(db, *, initialize=False):
    found = {}
    for kind, name, sql in db.execute("SELECT type,name,sql FROM sqlite_master"):
        if kind == "index" and sql is None:
            continue
        expected = "table" if name in _TABLES else "index"
        if kind != expected or name not in _DDL or sql != _DDL[name]:
            raise ValueError(_BAD)
        found[name] = sql
    if not found and initialize:
        for sql in _DDL.values():
            db.execute(sql)
        db.executemany("INSERT INTO meta VALUES (?,?)", _META.items())
        return True
    # Only an existing normalized edge may own a supplemental path.
    if (found.keys() != _DDL.keys()
            or dict(db.execute("SELECT key,value FROM meta WHERE key NOT IN "
                               "(SELECT 'via:'||price_mode||':'||child_sha FROM dataset_lineage)")) != _META
            or db.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise ValueError(_BAD)
    return False


def _acquire(ws, resources):
    for attempt in range(8):
        before = _memory_stamp(ws.root)
        with ExitStack() as stack:
            db = None
            try:
                uri = stack.enter_context(_snapshot(ws.root, _NAME))
                if uri is not None:
                    db = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
                    _configure(db)
                    db.execute("BEGIN")
                    _schema(db)
            except (ValueError, OSError, sqlite3.Error) as exc:
                if before != _memory_stamp(ws.root):
                    continue
                # A different process may have claimed the new file but not
                # committed its first schema yet. Never retry a populated schema.
                if attempt < 5 and isinstance(exc, ValueError) and before[0] is not None and (
                        before[0][3] == 0 or db is not None and
                        db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None):
                    if db is None:
                        _inspect(ws.root / _NAME)  # A forbidden link cannot be a pending first commit.
                    stack.close()
                    time.sleep(0.05)
                    continue
                if isinstance(exc, ValueError):
                    raise
                raise ValueError(_BAD) from exc
            if before == _memory_stamp(ws.root):
                resources.enter_context(stack.pop_all())
                return db
    raise ValueError("research memory changed repeatedly during snapshot")


@contextmanager
def read_db(ws):
    """Acquire a stable snapshot, then release the guard before querying the copy."""
    with ExitStack() as resources:
        with _workspace_lock(ws.root,read=True) as present:
            db = _acquire(ws, resources) if present else None
        try:
            yield db
        except sqlite3.Error as exc:
            raise ValueError(_BAD) from exc


@contextmanager
def write_db(ws, *, create=True, market=None):
    # Check both private snapshots under one lock before SQLite may recover a live WAL.
    with _workspace_lock(ws.root, create=create) as present:
        if not present:
            raise ValueError("research memory not found")
        with read_db(ws) as snapshot:
            missing = snapshot is None
        datasets = ws._datasets(limit=None if missing or market else 0)
        if market is not None:
            digest, mode = market
            if any(r["dataset_sha256"] == digest and r["price_mode"] != mode for r in datasets):
                raise ValueError("price_mode conflicts with the catalog dataset")
        if missing and not create:
            raise ValueError("research memory not found")
        with _writer(ws, missing, datasets) as db:
            yield db


@contextmanager
def _writer(ws, missing, datasets):
    path = ws.root / _NAME
    for suffix in ("", "-wal", "-shm", "-journal"):
        _inspect(ws.root / (_NAME + suffix))
    # Only the writer that exclusively created the path may remove a failed
    # initialization. A concurrent creator must finish before we use its file.
    if missing:
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            with read_db(ws) as snapshot:
                if snapshot is None:
                    raise ValueError(_BAD)
            missing = False
    committed = False
    try:
        with closing(sqlite3.connect(path, isolation_level=None, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            _configure(db)
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError(_BAD)
            db.execute("BEGIN IMMEDIATE")
            # Closing an uncommitted connection rolls back the entire mutation.
            if _schema(db, initialize=missing):
                _recover_lineage(db, ws, datasets)
            yield db
            db.commit()
            committed = True
    except sqlite3.Error as exc:
        raise ValueError(_BAD) from exc
    finally:
        # Windows retains the database and journal handles until close().
        if missing and not committed:
            for suffix in ("-wal", "-shm", "-journal", ""):
                (ws.root / (_NAME + suffix)).unlink(missing_ok=True)


_LINKS = ("SELECT child_sha,price_mode,parent_sha,offset_start,value FROM dataset_lineage "
          "LEFT JOIN meta ON key='via:'||price_mode||':'||child_sha ")


def _parent(db, child, mode):
    row = db.execute(_LINKS + "WHERE child_sha=? AND price_mode=?", (child, mode)).fetchone()
    if row is not None:
        return row[2:]


def lineage_links(db):
    # Decode each edge once. The disclosure resolver follows the graph.
    for row in db.execute(_LINKS):
        child = row[0]
        yield child, _ancestors(child, lambda k: row[2:] if k==child else None).items()


# An inserted session breaks constant day offsets. Reserve a range above
# representable calendars so subsequent slice offsets keep the conservative seal.
UNALIGNED = 1 << 40


def _merge_shift(a,b):
    if a!=b and max(a,b)<UNALIGNED:
        raise ValueError("conflicting dataset offsets")
    return min(a,b,UNALIGNED)


def ancestors(db, child, mode):
    """Map each dataset to the start of this market in its day coordinates."""
    return _ancestors(child, lambda key: _parent(db, key, mode))


def _ancestors(child, parent):
    offsets, chain = {}, set()
    offset = 0
    while True:
        if not isinstance(child, str) or not _SHA.fullmatch(child) or child in chain:
            raise ValueError("invalid or cyclic dataset lineage")
        chain.add(child)
        # Two branches may reach the same root. Only the parent chain
        # itself, or one malformed via list, can repeat a node cyclically.
        offsets[child] = offset = _merge_shift(offsets.get(child,offset),offset)
        row = parent(child)
        if row is None:
            return offsets
        child, step, via = row
        if type(step) is not int or not 0 <= step <= UNALIGNED:
            raise ValueError("invalid dataset lineage offset")
        # MCP stores the absolute root edge. Keep the intervening markets
        # in nearest-first order, with offsets relative to the same child.
        if via is not None:
            if not isinstance(via, str) or len(via) > _MAX_LINEAGE:
                raise ValueError("invalid overlay lineage")
            try:
                path = json.loads(via)
            except (ValueError, RecursionError) as exc:
                raise ValueError("invalid overlay lineage") from exc
            if not isinstance(path, list) or not path:
                raise ValueError("invalid overlay lineage")
            previous, local = 0, {digest(child)}
            for pair in path:
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError("invalid overlay lineage")
                key, shift = pair
                if digest(key) in chain or key in local or type(shift) is not int or not previous <= shift <= step:
                    raise ValueError("invalid or cyclic dataset lineage")
                local.add(key)
                n = min(UNALIGNED,offset+shift)
                offsets[key] = _merge_shift(offsets.get(key,n),n)
                previous = shift
        offset = min(UNALIGNED,offset+step)


def _edge(child, mode, parent, offset, via=None):
    if mode not in ("raw", "adjusted") or type(offset) is not int or not 0 <= offset <= UNALIGNED:
        raise ValueError("invalid overlay lineage")
    digest(child)
    digest(parent)
    return parent, offset, compact(via) if via is not None else None


def _equivalent_edge(child, choices, parent, ws=None):
    # Python records its immediate parent. MCP can store the same path
    # as a root edge with intermediate offsets in via. Compare the entire
    # closure before preferring the more explicit representation.
    selected = choices[0]
    offsets = _ancestors(child, lambda key: selected if key == child else parent(key))
    for edge in choices[1:]:
        if edge != selected:
            other = _ancestors(child, lambda key: edge if key == child else parent(key))
            if offsets != other:
                # A via entry may have gained parents after this footer was
                # written. Never use the child's own stored edge to prove itself.
                from ._holdout import _resolve
                from ._workspace import _Sources
                index = _Sources(ws.root) if ws else None
                if index is not None:
                    ws._catalog(limit=0,sources=index)
                def expand(key):
                    if key!=child:
                        yield from _ancestors(key,parent).items()
                        if index is not None:
                            yield from index.links.get(key,())
                try:
                    offsets = _resolve(child,offsets.items(),expand)
                    other = _resolve(child,other.items(),expand)
                    if offsets.keys()!=other.keys():
                        raise ValueError
                    for key,n in other.items():
                        offsets[key] = _merge_shift(offsets[key],n)
                except ValueError as exc:
                    raise ValueError("conflicting overlay lineage") from exc
            # Choose the longest explicit path independently of catalog order.
            # Both via arrays have already passed _ancestors validation.
            def path_key(row):
                path = json.loads(row[2]) if row[2] else []
                known = (row[1]<UNALIGNED)+sum(n<UNALIGNED for _,n in path)
                return len(path), known, row[0], row[1], row[2] or ""

            selected = max((selected, edge), key=path_key)
    return selected


def _store_edge(db, child, mode, edge):
    parent, offset, via = edge
    db.execute("INSERT INTO dataset_lineage VALUES (?,?,?,?) "
               "ON CONFLICT(child_sha,price_mode) DO UPDATE SET "
               "parent_sha=excluded.parent_sha,offset_start=excluded.offset_start",
               (child, mode, parent, offset))
    if via is not None:
        db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (f"via:{mode}:{child}", via))


def _insert_lineage(db, child, mode, parent, offset, via=None, *, ws=None):
    proposed = _edge(child, mode, parent, offset, via)
    row = _parent(db, child, mode)
    choices = [proposed] if row is None else [row, proposed]
    selected = _equivalent_edge(child, choices, lambda key: _parent(db, key, mode), ws)
    if selected != row:
        _store_edge(db, child, mode, selected)


def _saved_edge(ws, item):
    """Read one bounded footer. Do not open data pages or follow external paths."""
    from .staging import _footer
    path = ws.root / (item["sha256"] + ".parquet")
    if not _inspect(path):
        return None
    try:
        entries = _footer(path).get(5, [])
    except (OSError, TypeError, AttributeError) as exc:
        raise ValueError("invalid overlay lineage") from exc
    if not isinstance(entries, list):
        raise ValueError("invalid overlay lineage")
    raw = None
    for field in entries:
        if not isinstance(field, dict) or not isinstance(field.get(1), memoryview):
            raise ValueError("invalid overlay lineage")
        if field[1] == b"tanvil.lineage":
            if raw is not None:
                raise ValueError("invalid overlay lineage")
            raw = field.get(2)
            if not isinstance(raw, memoryview) or len(raw) > _MAX_LINEAGE:
                raise ValueError("invalid overlay lineage")
    if raw is None:
        return None
    try:
        edge = json.loads(bytes(raw))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid overlay lineage") from exc
    if not isinstance(edge, list) or len(edge) not in (4, 5) or edge[:2] != [
            item["dataset_sha256"], item["price_mode"]]:
        raise ValueError("mismatched overlay lineage")
    return edge


def _saved_edges(ws, datasets, mode=None, child=None, proposed=None):
    # A child's footer can precede its parent's in the catalog. Collect all
    # candidates first, then resolve against a complete graph for each mode.
    choices = {}
    for item in datasets:
        if mode is None or item["price_mode"] == mode:
            if edge := _saved_edge(ws, item):
                choices.setdefault((edge[0], edge[1]), []).append(_edge(*edge))
    if proposed is not None:
        choices.setdefault((child, mode), []).append(proposed)
    edges = {key: rows[0] for key, rows in choices.items()}
    for (key, price_mode), rows in choices.items():
        edges[key, price_mode] = _equivalent_edge(key, rows, lambda sha: edges.get((sha, price_mode)), ws)
    return edges


def _recover_lineage(db, ws, datasets):
    for (child, mode), edge in _saved_edges(ws, datasets).items():
        _store_edge(db, child, mode, edge)


def saved_ancestors(ws, child, mode, *, proposed=None):
    """Resolve persisted edges before the first memory write, without creating a database."""
    edges = _saved_edges(ws, ws._datasets(), mode, child, proposed)
    return _ancestors(child, lambda key: edges.get((key, mode)))


@contextmanager
def overlay_lineage(ws, edge, *, market=None):
    if len(compact(edge)) > _MAX_LINEAGE:
        raise ValueError("oversized overlay lineage")
    with _workspace_lock(ws.root, create=True):
        if market is not None:
            from ._holdout import check_holdout
            check_holdout(ws.root,market.dataset_sha256,market.price_mode,[(0,len(market.dates))],parents=market._parents)
        with read_db(ws) as db:
            exists = db is not None
        if exists:
            with write_db(ws, create=False) as db:
                _insert_lineage(db, *edge, ws=ws)
                yield
        else:
            # A conflicting footer would otherwise prevent the first seal or
            # finding from initializing memory long after publication.
            saved_ancestors(ws, edge[0], edge[1], proposed=_edge(*edge))
            yield
            from ._holdout import _present
            if _present(ws.root):
                with write_db(ws, create=False) as db:
                    _insert_lineage(db, *edge, ws=ws)
