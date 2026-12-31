"""Ordered validation evidence, saved in the same transaction as its trials."""
from functools import lru_cache
from hashlib import sha256
from operator import itemgetter
import json

from ._workspace import _SHA, disclose
from .report import TIERS, _plain
from .session import _DECODE_METADATA, _ENCODE_METADATA, _TABLES, _catalog, _has_screens, sdk

_BAD = "corrupt validation selection"
_HANDOFF_FIELDS = ("screen_id", "screen_dataset_sha256", "result_sha256", "screen_end_day", "slots")
_MAX_HANDOFFS = 256
_METRICS = ("net_return", "sharpe", "annualized_return", "max_drawdown")
_test_metrics = itemgetter("n_obs", *_METRICS)


def _digest(value):
    return sha256(_ENCODE_METADATA(value).encode()).hexdigest()


def _receipt(method, days, provenance, winners, **policy):
    tier = provenance["audit_tier"]
    reason = "external_matrix_requires_caller_input" if tier == "EXTERNAL_MATRIX" else None
    return dict(method=method, dataset_sha256=provenance["dataset_sha256"], dataset_days=days,
                audit_tier=tier, tie_break="first_eligible", winners=winners, skip_reason=reason, **policy)


def wf_receipt(days, actual, selection, winners, counts):
    kind, pool, tier, metric, train, test, step, purge, expanding, active = selection
    record = _receipt("walk_forward", days, actual, winners, metric=metric, train_days=train, test_days=test,
                      step_days=step, purge_days=purge, expanding=expanding, min_active_bars=active,
                      experiment_hash=actual["experiment_hash"], selection_hash=actual["selection_hash"])
    if kind == "candidates":
        record.update(candidates=[key for _, key, _ in pool[0]], n_active=counts,
                      scores=[[score for _, _, score in fold] for fold in pool])
    else:
        record.update(search=_plain(kind), pool=_plain(pool), n_active=counts, skip_reason="objective_search_not_replayable")
    return record


def cv_receipt(days, meta, metric, purge, embargo, folds):
    policy = dict(metric=metric, purge_days=purge, embargo_days=embargo)
    record = _receipt("purged_cv", days, meta, [f["winner"] for f in folds], n_splits=len(folds), **policy)
    tests, evidence = [], []
    for fold in folds:
        for c in fold["candidates"]:
            test = c["test"]
            tests.append(test["spec_hash"])
            evidence.append(([(s["spec_hash"], s["n_obs"], s["n_signal_days"]) for s in c["train_segments"]],
                             _test_metrics(test)))
    record.update(candidates=[c["test"]["spec_hash"] for c in folds[0]["candidates"]],
                  scores=[[c["train_score"] for c in fold["candidates"]] for fold in folds],
                  experiment_hash=_digest(["purged_cv", policy, len(folds), tests]))
    record["selection_hash"] = _digest([record["experiment_hash"], evidence, record["scores"], record["winners"]])
    return record


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",",":"), allow_nan=False)


def _id(raw):
    return sha256(raw.encode()).hexdigest()


def capture(book, receipt, warnings, *, replay=False):
    # Freeze before handing out a mutable ResearchResult. Identical evaluations
    # count as repeats without changing either the candidate order or the trials.
    raw = _canonical(receipt)
    key = _id(raw)
    if book._workspace is not None:
        with book._changing():
            if not book._pending:
                raise ValueError("Session saved before validation finished")
            _, notes, count, reruns = book._selections.get(key, (None, (), 0, 0))
            book._selections[key] = raw, tuple(dict.fromkeys((*notes, *warnings))), count+int(not replay), reruns+int(replay)
    return key


def _checksum(key, dataset, mode, version, warnings, count, reruns, handoffs, digests):
    # Bind the original candidate order once, without duplicating it in every link.
    values = [key,dataset,mode,version,warnings,count,reruns,handoffs]
    if digests:
        values.append(digests)
    return sha256(_ENCODE_METADATA(values).encode()).digest()


def _screen_lookup(db, *, checked=False):
    # A page can reference the same screens many times. Keep only a bounded
    # transaction-local index of their identities, never the compressed payload.
    field = "metadata" if checked else "*"
    present = _has_screens(db)

    @lru_cache(maxsize=_MAX_HANDOFFS)
    def lookup(sid, mode):
        from ._screens import _header
        if not present:
            raise ValueError(_BAD)
        record = db.execute(f"SELECT {field} FROM research_screens WHERE screen_id=? AND price_mode=?",
                            (sid,mode)).fetchone()
        if record is None:
            raise ValueError(_BAD)
        row = _DECODE_METADATA(record[0]) if checked else _header(record,keep_profile=True)[0]
        if (row["screen_id"] != sid or row["status"] != "ok"
                or row["kind"] not in ("factor_analysis","factor_diagnostics")
                or row.get("replay_matched",True) is not True):
            raise ValueError(_BAD)
        programs = row["_profile"][0]
        if type(programs) is not list or not 1 <= len(programs) <= 32 or not all(map(_SHA.fullmatch,programs)):
            raise ValueError(_BAD)
        return row["dataset_sha256"], row["result_sha256"], row["end_day"], programs
    return lookup


def _check_handoffs(items, decision, mode, count, lookup):
    """Check local references without replaying research or trusting a portable manifest."""
    if type(items) is not list or len(items) > _MAX_HANDOFFS:
        raise ValueError(_BAD)
    if not items:
        return
    from ._memory import _id as memory_id
    if decision["method"] != "walk_forward" or "search" in decision:
        raise ValueError(_BAD)
    seen, candidates = set(), None
    for link in items:
        sid = memory_id(link["screen_id"], "scr")
        dataset, result, end, programs = lookup(sid,mode)
        slots, runs = link["slots"], link["eval_count"]
        if (link.keys() != {*_HANDOFF_FIELDS, "eval_count"}
                or not _SHA.fullmatch(result) or link["result_sha256"] != result
                or not _SHA.fullmatch(dataset) or link["screen_dataset_sha256"] != dataset
                or type(link["screen_end_day"]) is not int or link["screen_end_day"] != end
                or not 2 <= end <= decision["train_days"]
                or type(slots) is not list or not 1 <= len(slots) == len(decision["candidates"]) <= 32
                or any(type(i) is not int or not 0 <= i < len(programs) for i in slots)
                or (sid, tuple(slots)) in seen or type(runs) is not int or not 1 <= runs <= count):
            raise ValueError(_BAD)
        ordered = [programs[i] for i in slots]
        if candidates is not None and candidates != ordered:
            raise ValueError(_BAD)
        candidates = ordered
        seen.add((sid, tuple(slots)))
        count -= runs
    return candidates


def _attach(handoffs, source, raw, mode, lookup, previous_digests):
    link = {k:source[k] for k in _HANDOFF_FIELDS}
    link["eval_count"] = 1
    digests = _check_handoffs([link], json.loads(raw), mode, 1, lookup)
    if digests != source["factor_digests"] or previous_digests is not None and previous_digests != digests:
        raise ValueError("screen candidate identities changed")
    for i, previous in enumerate(handoffs):
        if previous["screen_id"] == link["screen_id"] and previous["slots"] == link["slots"]:
            link["eval_count"] += handoffs.pop(i)["eval_count"]
            break
    if len(handoffs) >= _MAX_HANDOFFS:
        raise ValueError(f"selection already has {_MAX_HANDOFFS} distinct screen handoffs; "
                         "nothing saved, use a fresh workspace")
    handoffs.insert(0,link)
    return digests


def _read(record, lookup, *, detail=False, links=False):
    key, dataset, mode, version, raw, notes, count, reruns, sources, checksum = record
    try:
        if (type(sources) is not str or len(sources) > 128 << 10 or key != _id(raw)
                or mode not in ("raw","adjusted") or type(count) is not int or type(reruns) is not int
                or min(count,reruns) < 0 or count+reruns == 0):
            raise ValueError(_BAD)
        r, warnings, handoffs = json.loads(raw), json.loads(notes), json.loads(sources)
        digests = _check_handoffs(handoffs, r, mode, count, lookup)
        if (checksum != _checksum(key,dataset,mode,version,notes,count,reruns,sources,digests)
                or r["dataset_sha256"] != dataset or r["audit_tier"] not in TIERS
                or r["method"] not in ("purged_cv","walk_forward") or not isinstance(r["winners"],list)
                or type(warnings) is not list or any(type(w) is not str for w in warnings)):
            raise ValueError(_BAD)
        row = {k:r[k] for k in ("method","metric","experiment_hash","selection_hash","audit_tier","skip_reason")}
        row.update(selection_id=key, dataset_sha256=dataset, price_mode=mode, engine_version=version,
                   warnings=warnings, n_folds=len(r["winners"]), eval_count=count, replay_count=reruns,
                   handoff_count=len(handoffs))
        if handoffs:
            row["latest_handoff"] = handoffs[0]
        if links:
            row["handoffs"] = handoffs
            row["handoff_digests"] = digests
        if detail:
            row["selection"] = r
        return row
    except (KeyError, IndexError, AttributeError, ValueError, TypeError) as exc:
        raise ValueError(_BAD) from exc


def _lookup(db,key):
    return db.execute("SELECT * FROM research_selections WHERE selection_id=?", (key,)).fetchone()


def exists(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='research_selections'").fetchone()


def write(db,book):
    if not exists(db):
        db.execute("CREATE TABLE research_selections " + _TABLES["research_selections"])
    dataset, _, mode = book._identity
    version = sdk._engine.__version__
    source = book._selection_handoff
    # The local MCP session publishes a single decision. Portable replay carries no local screen IDs.
    if source is not None and len(book._selections) != 1:
        raise ValueError("ambiguous screen handoff")
    lookup = _screen_lookup(db)
    for key,(raw,warnings,count,reruns) in book._selections.items():
        handoffs, digests = [], None
        old = _lookup(db,key)
        if old is not None:
            previous = _read(old,lookup,links=True)
            if previous["dataset_sha256"] != dataset or previous["price_mode"] != mode:
                raise ValueError(_BAD)
            count += previous["eval_count"]
            reruns += previous["replay_count"]
            warnings = (*previous["warnings"], *warnings)
            handoffs, digests = previous["handoffs"], previous["handoff_digests"]
        if source is not None:
            digests = _attach(handoffs,source,raw,mode,lookup,digests)
        sources = _ENCODE_METADATA(handoffs)
        # Timed notices were selected by _notices for the guarded trial
        # windows. Only timeless declarations can be added at publication.
        data = book.market.data
        notes = _ENCODE_METADATA(list(dict.fromkeys((*warnings,*data.warnings[len(data._gaps):]))))
        db.execute("""INSERT INTO research_selections VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(selection_id) DO UPDATE SET warnings=excluded.warnings,
                eval_count=excluded.eval_count, replay_count=excluded.replay_count,
                handoffs=excluded.handoffs, checksum=excluded.checksum""",
            (key,dataset,mode,version,raw,notes,count,reruns,sources,
             _checksum(key,dataset,mode,version,notes,count,reruns,sources,digests)))


def headers(db, where, params):
    lookup = _screen_lookup(db)
    return (_read(row,lookup) for row in db.execute("SELECT * FROM research_selections " + where, params))


def inventory(db, receipts):
    count = 0
    # _summarize already checked every header and payload in this transaction.
    lookup = _screen_lookup(db,checked=True)
    for record in db.execute("SELECT * FROM research_selections ORDER BY rowid"):
        row = _read(record,lookup,detail=receipts is not None)
        if receipts is not None:
            receipts.append(row["selection"])
        count += 1
    return count


def get(root,key, *, links=False):
    from ._memory_db import digest
    digest(key,"selection_id")
    with _catalog(root) as db:
        record = _lookup(db,key) if exists(db) else None
        if record is None:
            raise ValueError("unknown selection_id")
        item = _read(record,_screen_lookup(db),detail=True,links=links)
        disclose(root,db,[item])
        return item
