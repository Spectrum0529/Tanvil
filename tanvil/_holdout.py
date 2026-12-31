"""Local, auditable sample reservations. A seal covers warm-up as well as trading."""
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
import math
import os
from pathlib import Path
import re
from secrets import token_hex

from ._local_json import decode_json
from ._memory_db import UNALIGNED, _insert_lineage, _merge_shift, ancestors, checked_text, compact, digest, read_db, timestamp, write_db
from ._workspace import Workspace, _inspect

_METRICS = ("sharpe", "net_return", "annualized_return", "max_drawdown", "n_obs")
_RANGE = {"start_day", "end_day", "reset_day"}
_OVERLAP = "window overlaps sealed holdout lock {}; use evaluate_holdout"


def _event(db, row, event, reason, summaries=None):
    db.execute("INSERT INTO holdout_audit_log (holdout_id,event,peek_index,timestamp,reason,"
               "spec_hashes_json,summary_json) VALUES (?,?,?,?,?,?,?)",
               (row["holdout_id"], event, row["peeks_used"] if summaries else None, row["updated_at"],
                reason, compact(list(summaries)) if summaries else None,
                compact(list(summaries.values())) if summaries else None))


def _get(db, holdout_id):
    if db is not None and isinstance(holdout_id, str) and re.fullmatch(r"ho_[a-f0-9]{16}", holdout_id):
        row = db.execute("SELECT * FROM holdout_locks WHERE holdout_id=?", (holdout_id,)).fetchone()
        if row is not None:
            return dict(row)
    raise ValueError("unknown holdout_id")


def lock_holdout(workspace, dataset_sha256, *, start_day, end_day, price_mode="raw",
                 max_peeks=1, reason="", label=None):
    """Seal a half-open range of integer market days in a private workspace."""
    from .sdk import _bounded_integer

    ws = Workspace(workspace)
    digest(dataset_sha256)
    if not isinstance(price_mode, str) or price_mode not in ("raw", "adjusted"):
        raise ValueError("invalid price_mode")
    start_day = _bounded_integer("start_day", start_day, 0, 2**63-3)
    end_day = _bounded_integer("end_day", end_day, start_day+2, 2**63-1)
    max_peeks = _bounded_integer("max_peeks", max_peeks, 1, 5)
    checked_text(reason, "reason", 1000, required=False)
    if label is not None:
        checked_text(label, "label", 120, required=False)
    with write_db(ws, market=(dataset_sha256, price_mode)) as db:
        if db.execute("SELECT 1 FROM holdout_locks WHERE dataset_sha256=? AND price_mode=? "
                      "AND status IN ('active','consumed') AND start_day<? AND end_day>?",
                      (dataset_sha256, price_mode, end_day, start_day)).fetchone():
            raise ValueError("overlapping sealed holdout lock")
        now = timestamp()
        row = dict(holdout_id="ho_" + token_hex(8), dataset_sha256=dataset_sha256, price_mode=price_mode,
                   start_day=start_day, end_day=end_day, max_peeks=max_peeks, peeks_used=0, status="active",
                   label=label, reason=reason, created_at=now, updated_at=now)
        db.execute("INSERT INTO holdout_locks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
        _event(db, row, "created", reason)
    return row


def _audit(event):
    log = dict(event)
    for key in ("spec_hashes", "summary"):
        raw = log.pop(key+"_json")
        log[key] = decode_json(raw) if raw is not None else None
    return log


def _list(db, dataset_sha256=None, include_inactive=True, include_audit_log=False):
    if db is None:
        return []
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM holdout_locks WHERE (? IS NULL OR dataset_sha256=?) "
        "AND (? OR status='active') ORDER BY rowid", (dataset_sha256, dataset_sha256, include_inactive))]
    if include_audit_log:
        logs = {r["holdout_id"]: [] for r in rows}
        for r in rows:
            r["audit_log"] = logs[r["holdout_id"]]
        for event in db.execute("SELECT * FROM holdout_audit_log ORDER BY seq"):
            if event["holdout_id"] in logs:
                logs[event["holdout_id"]].append(_audit(event))
    return rows


def list_holdouts(workspace, *, dataset_sha256=None, include_inactive=True, include_audit_log=False):
    """Read registrations in creation order, optionally including their immutable history."""
    if dataset_sha256 is not None:
        digest(dataset_sha256)
    if type(include_inactive) is not bool or type(include_audit_log) is not bool:
        raise ValueError("holdout list flags must be boolean")
    with read_db(Workspace(workspace)) as db:
        return _list(db, dataset_sha256, include_inactive, include_audit_log)


def unlock_holdout(workspace, holdout_id, *, reason, confirm_unlock=False):
    """Release a seal without erasing its history. Deliberately absent from MCP."""
    ws = Workspace(workspace)
    ws.check()
    if confirm_unlock is not True:
        raise ValueError("confirm_unlock=True required")
    checked_text(reason, "reason", 1000)
    with write_db(ws, create=False) as db:
        row = _get(db, holdout_id)
        if row["status"] == "unlocked":
            raise ValueError("holdout already unlocked")
        row.update(status="unlocked", updated_at=timestamp())
        db.execute("UPDATE holdout_locks SET status='unlocked',updated_at=? WHERE holdout_id=?",
                   (row["updated_at"], holdout_id))
        _event(db, row, "unlocked", reason)
    return row


def _resolve(dataset, parents, expand):
    """Expand each ancestor again only if an unknown shift becomes precise."""
    offsets = {}
    pending = [(dataset,0), *parents]
    for key,shift in pending:
        shift = _merge_shift(offsets.get(key,shift),shift)
        if offsets.get(key)==shift:
            continue
        offsets[key] = shift
        pending.extend((parent,min(UNALIGNED,shift+step)) for parent,step in expand(key) if parent!=key or step)
    # A second path may discover an intermediate slice after its root.
    # Overlay footers require nearest-first offsets, preserving ties.
    return dict(sorted(offsets.items(),key=lambda p:p[1])) if len(offsets)>2 else offsets


def _offsets(ws, db, dataset, mode, parents=(), read_trial=None, incoming=None):
    with _offset_snapshot(ws,db,dataset,mode,parents,read_trial,incoming) as (offsets,_,_):
        return offsets


@contextmanager
def _offset_snapshot(ws,db,dataset,mode,parents,read_trial,incoming):
    from .session import _catalog, _trial_parents
    from ._workspace import _Sources
    index = _Sources(ws.root)
    with _catalog(ws.root, memory_checked=db is not None, sources=index) as catalog:
        def expand(key):
            yield from index.links.get(key,())
            if incoming:
                yield from incoming.get(key,())
            if db is not None:
                yield from ancestors(db,key,mode).items()
            if catalog is not None:
                # A replay or another open Session may add a parent under any trial key.
                if (key,mode) not in index.trials:
                    index.trials[key,mode] = _trial_parents(catalog,key,mode,read_trial if key==dataset else None)
                yield from index.trials[key,mode]
        yield _resolve(dataset, parents, expand),index,catalog


def _sealed(db, offsets, mode):
    for row in db.execute("SELECT holdout_id,dataset_sha256,start_day,end_day FROM holdout_locks "
                          "WHERE price_mode=? AND status IN ('active','consumed') ORDER BY rowid", (mode,)):
        key, dataset, start, end = row
        if dataset in offsets:
            offset = offsets[dataset]
            if offset >= UNALIGNED:
                yield key, 0, 2**63-1
            else:
                yield key, start-offset, end-offset


def _present(root):
    # One stat on the common path. Do not follow a dangling memory link.
    try:
        (Path(root) / "memory.sqlite3").lstat()
    except FileNotFoundError:
        return False
    return True


def check_holdout(workspace, dataset, mode, windows, *, parents=(), message=_OVERLAP, incoming=None):
    if _present(workspace):
        _check_existing(workspace, dataset, mode, windows, parents=parents, message=message, incoming=incoming)


def _check_existing(workspace, dataset, mode, windows, *, parents=(), message=_OVERLAP,
                    read_trial=None, incoming=None, require_memory=True, refresh=None):
    ws = Workspace(workspace)
    with read_db(ws) as db:
        if db is None and require_memory:
            raise ValueError("missing research memory database")
        with _offset_snapshot(ws,db,dataset,mode,parents,read_trial,incoming) as (offsets,index,catalog):
            locks = list(_sealed(db, offsets, mode)) if db is not None else []
            if windows is None:
                if locks:
                    raise ValueError(message.format(locks[0][0]))
                return
            for reset, end in windows:
                for key, left, right in locks:
                    if end > left and reset < right:
                        raise ValueError(message.format(key))
            resolved = tuple((key,n) for key,n in offsets.items() if key!=dataset)
            if refresh is not None:
                if db is not None:
                    index.memory(db)
                refresh(index,catalog,resolved)
            return resolved


def registered_inputs(ws, source):
    root_info = ws.root.lstat()

    def same_directory(candidate):
        if candidate == ws.root:
            return True
        try:
            return os.path.samestat(candidate.lstat(), root_info)
        except FileNotFoundError:
            return False

    directory = same_directory(source)
    if not directory and not (same_directory(source.parent) and re.fullmatch(r"[a-f0-9]{64}\.parquet", source.name.lower())):
        return
    for item in ws._datasets():
        if directory:
            if not _inspect(ws.root / (item["sha256"] + ".parquet")):
                continue
        elif item["sha256"] != source.stem.lower():
            continue
        yield item


def check_path(ws, path):
    if not _present(ws.root):
        return
    source = ws._input(path)
    with read_db(ws) as db:
        if db is None:
            raise ValueError("missing research memory database")
        for item in registered_inputs(ws, source):
            mode = item["price_mode"]
            offsets = _offsets(ws,db,item["dataset_sha256"],mode)
            for key, _, _ in _sealed(db, offsets, mode):
                raise ValueError(f"sealed holdout lock {key}; use load_market(dataset_sha256=...)")


def _window(ws, db, data, holdout_id, parents):
    row = _get(db, holdout_id)
    mode = data.price_mode
    offsets = _offsets(ws, db, data.dataset_sha256, mode, parents)
    if (row["price_mode"] != mode or offsets.get(row["dataset_sha256"]) != 0
            or row["end_day"] > len(data.dates)):
        raise ValueError("holdout does not match the dataset, offset, price mode or calendar")
    if row["status"] != "active" or row["peeks_used"] >= row["max_peeks"]:
        raise ValueError("holdout is not active or has no remaining peeks")
    others = [(key, left, right) for key, left, right in _sealed(db, offsets, mode) if key != holdout_id]
    reset = max([0] + [end for _, _, end in others if end <= row["start_day"]])
    for key, left, right in others:
        if right > reset and left < row["end_day"]:
            raise ValueError(_OVERLAP.format(key))
    del offsets[data.dataset_sha256]
    return row, reset, tuple(offsets.items())


def _remember_inputs(ws, db, data):
    # A confirmed evaluation may be the only record of several temporary overlays.
    inputs = {}
    for child,parent,n in data._edges:
        inputs.setdefault(child,[]).append((parent,n))
    def expand(key):
        yield from inputs.get(key,())
        yield from ancestors(db,key,data.price_mode).items()
    for child in inputs:
        offsets = _resolve(child,(),expand)
        del offsets[child]
        path = tuple(offsets.items())
        _insert_lineage(db,child,data.price_mode,*path[-1],path[:-1] or None,ws=ws)


def _summary(result):
    row = {key: None if isinstance(result[key], float) and not math.isfinite(result[key]) else result[key]
           for key in ("spec_hash", "audit_tier", "engine_version", "causal_scope", *_METRICS)}
    return dict(row, warnings=result.get("warnings", []))


def evaluate_holdout(workspace, market, strategies, *, holdout_id, reason,
                     confirm_consume=False, detail=False, threads=None, **rules):
    """Evaluate once per batch and return results only after committing the peek."""
    return _peek(Workspace(workspace), market, strategies, (), holdout_id, reason, confirm_consume,
                 detail, threads, rules)


def _peek(ws, market, strategies, parents, holdout_id, reason, confirm, detail, threads, rules):
    from . import sdk
    from .data import MarketData

    ws.check()
    if confirm is not True:
        raise ValueError("confirm_consume=True required")
    checked_text(reason, "reason", 1000)
    if not isinstance(market, (sdk.Market, MarketData)):
        raise ValueError("expected Market or MarketData")
    ws.check(market)
    if type(detail) is not bool or (threads is not None and (type(threads) is not int or threads <= 0)):
        raise ValueError("invalid detail or threads")
    if (not isinstance(strategies, Sequence) or isinstance(strategies, (str, bytes, bytearray, Mapping))
            or not 1 <= len(strategies) <= 16):
        raise ValueError("expected 1..16 strategies")
    batch = sdk._candidates(strategies, {})
    if _RANGE.intersection(rules) or any(_RANGE.intersection(s) for s in batch):
        raise ValueError("holdout controls its own window")
    prepared = sdk.prepare_market(market)._bind(ws.root)
    data = prepared.data
    parents = prepared._parents or parents
    with read_db(ws) as db:
        row, reset, origins = _window(ws, db, data, holdout_id, parents)
    if prepared._parents != origins:
        prepared = replace(prepared, _parents=origins)
        ws.check(prepared)
    # The SDK compiles the entire batch and snapshots matrices before engine dispatch.
    results = sdk.evaluate_batch(prepared, batch, start_day=row["start_day"], end_day=row["end_day"],
                                 reset_day=reset, threads=threads, detail=detail, **rules)
    summaries = {r["spec_hash"]: _summary(r) for r in results}
    # A seal belongs to the root. Its zero-offset derivatives have distinct evidence.
    if origins:
        for summary in summaries.values():
            summary.update(dataset_sha256=data.dataset_sha256, ancestors=origins)
    with write_db(ws, create=False) as db:
        ws.check(prepared)
        current, now_reset, current_origins = _window(ws, db, data, holdout_id, parents)
        if current_origins != origins or now_reset != reset or any(current[k] != row[k] for k in
                                     ("start_day", "end_day", "dataset_sha256", "created_at", "max_peeks")):
            raise ValueError("holdout window changed during evaluation")
        # The confirmed relationship applies to every alias of this market,
        # including a prior CSV import with no lineage in its footer.
        if origins:
            _remember_inputs(ws,db,data)
            _insert_lineage(db, data.dataset_sha256, data.price_mode, *origins[-1], origins[:-1] or None, ws=ws)
        changed = db.execute(
            "UPDATE holdout_locks SET peeks_used=peeks_used+1, updated_at=?, "
            "status=CASE WHEN peeks_used+1=max_peeks THEN 'consumed' ELSE 'active' END "
            "WHERE holdout_id=? AND status='active' AND peeks_used<max_peeks", (timestamp(), holdout_id))
        if changed.rowcount != 1:
            raise ValueError("holdout no longer active")
        updated = _get(db, holdout_id)
        _event(db, updated, "peek", reason, summaries)
    return dict(updated, results=results)
