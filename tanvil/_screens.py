"""Durable, non-P&L research observations in the workspace catalog."""
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from secrets import token_hex
import zlib

from ._memory_db import UNALIGNED, compact, timestamp
from ._workspace import _SHA, _Sources, _summarize, _workspace_lock, check_memory, disclose, Workspace
from .session import (_DECODE_METADATA, _TABLES, _catalog, _checksum, _has_screens, _origins,
                      _save_research_links, _write_catalog, sdk)


_LIMIT = 2 << 20
_BAD = "corrupt research screen"


@dataclass(frozen=True)
class _Study(sdk.Market):
    programs: dict = field(default_factory=dict, compare=False)

    def _factor(self, expression):
        f = super()._factor(expression)
        self.programs[f.digest] = f.code
        return f


def run(root, market, kind, compute, previous=None):
    """Called only after binding and checking the market. Presentation happens later."""
    from ._screen_result import summarize
    bound = _Study(market.data,market.handle,market._formulas,market._parents)
    try:
        result = compute(bound)
    except (ValueError, TypeError, OverflowError) as exc:
        # Another process may append before the caller inspects history.
        exc.screen_id = _append(root,market,kind,None,previous)["screen_id"]
        raise
    body = summarize(kind, result, len(market.data.dates))
    if bound.programs:
        body.update(programs=bound.programs, batch="results" in result)
        if body["batch"]:
            body.update(correlation=result["correlation"], correlation_sessions=result["correlation_sessions"])
        elif "signal_days" in result:
            path = [result[k] for k in ("signal_days","daily_ic","daily_rank_ic")]
            body["path_sha256"] = sha256(compact(path).encode()).hexdigest()
    info = _append(root,market,kind,body,previous)
    result["screen_id"] = info["screen_id"]
    if previous is not None:
        if not info["replay_matched"]:
            exc = ValueError(f"screen replay mismatch, recorded as {info['screen_id']}")
            exc.screen_id = info["screen_id"]
            raise exc
        result.update(replay_of=info["replay_of"], replay_matched=True)
    return result


def replay(root, market, sid):
    from ._memory import ResearchMemory
    from ._screen_result import recompute
    row = ResearchMemory(root).get_screen(sid)
    data = market.data
    if row["status"]!="ok" or any(row[k]!=getattr(data,k) for k in
            ("dataset_sha256","calendar_sha256","universe_mask_hash","price_mode")):
        raise ValueError("expected a successful screen on this exact market")
    return run(root,market,row["kind"],lambda m:recompute(m,row),row)


def _append(root, market, kind, body, previous):
    data = market.data
    key, mode, days = data.dataset_sha256, data.price_mode, len(data.dates)
    sid = "scr_" + token_hex(8)
    info = dict(screen_id=sid, engine_version=sdk._engine.__version__, kind=kind,
                dataset_sha256=key, calendar_sha256=data.calendar_sha256, price_mode=mode,
                universe_mask_hash=data.universe_mask_hash, dataset_days=days, dataset_first_day=int(data.dates[0]),
                status="rejected" if body is None else "ok", start_day=0, end_day=days, warnings=[])
    payload = b""
    if previous is not None:
        info.update(replay_of=previous["screen_id"], replay_matched=False)
    if body is not None:
        from ._screen_result import profile, result_hash
        if kind == "option_study":
            request = body["request"]
            info.update(start_day=request["start_day"], end_day=request["end_day"])
        warnings = body.pop("warnings")
        if len(warnings) > 32 or any(len(w)>160 for w in warnings):
            # A panel can have a gap per cell. Keep engine disclosures even after a long user note.
            info.update(warnings_truncated=True, warnings_total=len(warnings),
                        warnings_sha256=sha256(compact(warnings).encode()).hexdigest())
            notes = [w for w in warnings if not w.endswith(": unmarked opening gap exceeds 40%")]
            keep = ["synthetic_market"] if "synthetic_market" in warnings else []
            warnings = [w if len(w)<=160 else w[:159]+"…" for w in
                        dict.fromkeys(keep + notes[-16:] + warnings[:16])]
        info.update(warnings=warnings, audit_tier=body["audit_tier"], result_sha256=result_hash(body),
                    _profile=profile(kind,body))
        if previous is not None:
            info["replay_matched"] = info["result_sha256"]==previous["result_sha256"]
        raw = compact(body).encode()
        if len(raw) > _LIMIT:
            raise ValueError("screen result exceeds 2 MiB")
        payload = zlib.compress(raw, 1)
    with _workspace_lock(root, create=True):
        _, sources = Workspace(root)._inventory()
        parents = sources.check(market)
        replace(market, _parents=parents)._guard(root)
        if parents:
            info["ancestors"] = parents
        info["created_at"] = timestamp()
        metadata = compact(info)
        if len(metadata.encode()) > _LIMIT:
            raise ValueError("screen metadata exceeds 2 MiB")
        with _write_catalog(root / "catalog.sqlite3") as db:
            _save_research_links(db,root,data,parents,data._edges)
            db.execute("CREATE TABLE IF NOT EXISTS research_screens " + _TABLES["research_screens"])
            db.execute("INSERT INTO research_screens VALUES (?,?,?,?,?,?,?)",
                       (sid, key, mode, info["engine_version"], metadata, payload, _checksum(metadata,payload)))
    return info


def _header(record, previous=None, *, keep_profile=False):
    try:
        # _current_table checks the exact column order before SELECT *.
        sid, dataset, mode, version, text, payload, checksum = record
        if (not isinstance(text,str) or not isinstance(payload,bytes) or len(text.encode())>_LIMIT
                or len(payload)>_LIMIT+4096 or _checksum(text,payload) != checksum):
            raise ValueError(_BAD)
        row = _DECODE_METADATA(text)
        hashes = dataset, row["calendar_sha256"], row["universe_mask_hash"]
        if (row["screen_id"] != sid or row["dataset_sha256"] != dataset
                or row["price_mode"] != mode or row["engine_version"] != version
                or row["price_mode"] not in ("adjusted","raw")
                or (hashes != previous and not all(map(_SHA.fullmatch, hashes)))
                or row["kind"] not in ("factor_analysis","factor_diagnostics","option_study")
                or row["status"] != ("ok" if payload else "rejected")
                or any(type(row[k]) is not int for k in ("start_day","end_day","dataset_days"))
                or not 0 <= row["start_day"] < row["end_day"] <= row["dataset_days"]):
            raise ValueError(_BAD)
        if row.get("ancestors"):
            _origins([row])
        if payload and not keep_profile:
            row.pop("_profile")
        return row, hashes
    except (TypeError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(_BAD) from exc


def _body(record):
    if not record["result"]:
        return None
    try:
        stream = zlib.decompressobj()
        raw = stream.decompress(record["result"], _LIMIT+1)
        if len(raw)>_LIMIT or not stream.eof or stream.unused_data:
            raise ValueError(_BAD)
        return json.loads(raw)
    except (zlib.error, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(_BAD) from exc


def headers(db, where="", params=()):
    rows = db.execute("SELECT * FROM research_screens " + where, params)
    rows.row_factory = None
    # Only the previous three validated hashes live across rows of this cursor.
    previous = None
    def read(record):
        nonlocal previous
        row, previous = _header(record, previous)
        return row
    return map(read, rows)


def get(root, screen_id):
    with _catalog(root) as db:
        if _has_screens(db):
            record = db.execute("SELECT * FROM research_screens WHERE screen_id=?", (screen_id,)).fetchone()
            if record is not None:
                item, _ = _header(record)
                item["result"] = _body(record)
                item["programs"] = (item["result"] or {}).pop("programs",{})
                disclose(root,db,[item])
                return item
    raise ValueError("unknown screen_id")


def summary(db, root, key, mode, end, parents=(), *, visit=None):
    """Count the whole family, without treating screening cells as strategy trials."""
    index = _Sources(root,catalog_only=True)
    check_memory(root,index)
    _summarize(db,limit=0,sources=index)
    base = {key:0, **dict(index.resolve(key,parents)[0])}
    counts = dict(workspace_requests=0, exact_dataset_requests=0, related_requests=0, successful=0, rejected=0,
                  factor_requests=0, option_requests=0, factor_slots=0, ic_cells=0, autocorrelation_cells=0,
                  after_trial_window=0, unaligned=0, trial_end_day=end, replays=0, replay_mismatches=0)
    # _summarize already verified every metadata/payload pair in this read transaction.
    shifts, unique = {}, {}
    for (text,) in db.execute("SELECT metadata FROM research_screens NOT INDEXED ORDER BY rowid"):
        counts["workspace_requests"] += 1
        item = _DECODE_METADATA(text)
        current = item["dataset_sha256"]
        if item["price_mode"] != mode:
            continue
        if current == key:
            counts["exact_dataset_requests"] += 1
        if current not in shifts:
            axis = {current:0, **dict(index.resolve(current)[0])}
            shared = base.keys() & axis.keys()
            if not shared:
                continue
            deltas = {axis[k]-base[k] for k in shared if max(axis[k],base[k])<UNALIGNED}
            shifts[current] = deltas.pop() if len(deltas)==1 else None
        counts["related_requests"] += 1
        if visit is not None:
            visit(item, text, shifts[current])
        if "replay_of" in item:
            counts["replays"] += 1
            counts["replay_mismatches"] += not item["replay_matched"]
        if item["status"] == "rejected":
            counts["rejected"] += 1
            continue
        counts["successful"] += 1
        if shifts[current] is None:
            counts["unaligned"] += 1
        elif end is not None and item["end_day"] + shifts[current] > end:
            counts["after_trial_window"] += 1
        codes, terms, lags = item["_profile"]
        for term in terms:
            unique.setdefault((current,term),set()).update(codes)
        if item["kind"] == "option_study":
            counts["option_requests"] += 1
        else:
            counts["factor_requests"] += 1
            counts["factor_slots"] += len(codes)
            counts["ic_cells"] += len(codes) * len(terms)
            counts["autocorrelation_cells"] += len(codes) * lags
    return dict(counts, distinct_conditions=sum(map(len,unique.values())))


def annotate(audit, counts):
    audit["screening"] = counts
    if counts["related_requests"]:
        audit["warnings"].append("screening_not_in_trial_count")
    if counts["after_trial_window"]:
        audit["warnings"].append("screening_after_trial_window")
    if counts["unaligned"]:
        audit["warnings"].append("screening_unaligned_calendar")
    if counts["replay_mismatches"]:
        audit["warnings"].append("screen_replay_mismatch")


def check_summary(root, market, previous):
    """A second process can screen more candidates between an audit and an export."""
    with _catalog(root,bound=market) as db:
        current = None
        if _has_screens(db):
            data = market.data
            current = summary(db,root,data.dataset_sha256,data.price_mode,
                              (previous or {}).get("trial_end_day"),market._parents)
        if previous!=current:
            raise ValueError("screening history changed, repeat overfit_audit before exporting")
