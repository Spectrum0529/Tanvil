"""Auditable local claims, linked only to persisted experiments or consumed peeks."""
from collections.abc import Mapping, Sequence
from contextlib import closing
from hashlib import sha256
from html import escape
import math
import re
from secrets import token_hex

from . import _review
from ._holdout import _audit, _METRICS
from ._local_json import _atomic_write, decode_json
from ._memory_db import checked_text, compact, digest, read_db, timestamp, write_db
from ._workspace import _inspect, _UNSET, _workspace_lock, Workspace

_HYPOTHESIS = ("proposed", "testing", "supported", "refuted", "inconclusive", "stale", "archived")
_FINDING = ("active", "stale", "superseded")
_KINDS = ("supporting", "refuting", "observation", "pitfall", "decision")
_CONFIDENCE = ("low", "medium", "high")
_RELATIONS = ("supports", "refutes", "context")
_SECTIONS = ("hypotheses", "findings", "holdouts", "holdout_audit_log")
_MAX_DIGEST = 256 << 10


def _choice(value, allowed, name):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"invalid {name}, choose one of {', '.join(allowed)}")
    return value


def _id(value, prefix):
    if not isinstance(value, str) or not re.fullmatch(prefix + "_[0-9a-f]{16}", value):
        raise ValueError(f"invalid {prefix} identifier")
    return value


def _tags(values):
    if isinstance(values, (str, bytes, bytearray, Mapping)) or not isinstance(values, (Sequence, set, frozenset)):
        raise ValueError("expected a collection of short tags")
    tags = set()
    for value in values:
        tags.add(checked_text(value, "tag", 40).strip())
        if len(tags) > 16:
            raise ValueError("at most 16 different tags")
    return compact(sorted(tags))


def _hashes(values):
    from .session import SCOPES
    if (isinstance(values, (str, bytes, bytearray, Mapping)) or not isinstance(values, Sequence)
            or not 1 <= len(values) <= 128):
        raise ValueError("expected 1..128 evidence hashes")
    keys = {}
    for value in values:
        scope = None
        if isinstance(value, Mapping):
            if value.keys() != {"hash","scope"}:
                raise ValueError("expected evidence hash and scope")
            scope = _choice(value["scope"], sorted(SCOPES | {"holdout"}), "evidence scope")
            value = value["hash"]
        key = digest(value, "evidence_hash")
        if keys.setdefault(key,scope)!=scope:
            raise ValueError("conflicting scopes for one evidence hash")
    if not 1 <= len(keys) <= 32:
        raise ValueError("expected 1..32 distinct evidence hashes")
    return keys


def _snapshot_metrics(row, dataset, scope):
    if not set(_METRICS).union({"engine_version", "audit_tier"}) <= row.keys():
        raise ValueError("incomplete evidence snapshot")
    metrics = {}
    for name in _METRICS:
        value = row[name]
        if value is not None and type(value) not in (int, float):
            raise ValueError("invalid evidence metric")
        metrics[name] = None if isinstance(value, float) and not math.isfinite(value) else value
    spec = row["spec_hash"]
    snapshot = dict(metrics=metrics, spec_hash=spec,
                    trial_key=row["experiment_hash"] if scope=="wf_oos" else spec,
                    warnings=row.get("warnings",[]),
                    user_attested_features=row.get("user_attested_features",
                                                   row.get("causal_scope",{}).get("user_attested_features",[])))
    return (digest(dataset), row["engine_version"], scope, row["audit_tier"], snapshot, row.get("ancestors",()))


def _peeks(db):
    if db is None:
        return
    for event in db.execute("SELECT a.*, h.dataset_sha256 FROM holdout_audit_log a JOIN holdout_locks h "
                            "USING(holdout_id) WHERE a.event='peek' ORDER BY a.seq"):
        log = _audit(event)
        if (not isinstance(log["summary"], list) or not isinstance(log["spec_hashes"], list)
                or not 1 <= len(log["summary"]) <= 16
                or any(not isinstance(s, dict) for s in log["summary"])
                or [s.get("spec_hash") for s in log["summary"]] != log["spec_hashes"]):
            raise ValueError("corrupt holdout evidence")
        for row in log["summary"]:
            yield row["spec_hash"],row.get("dataset_sha256",log["dataset_sha256"]),row


def _evidence(ws, values):
    """Match stored keys, including the WF experiment key, on one read-only snapshot."""
    found = {}
    scopes = _hashes(values)
    # A spec may have been explored before a seal was created. In that case
    # preserve the recorded peek, which remains valid without a catalog trial.
    with read_db(ws) as db:
        for key,dataset,summary in _peeks(db):
            if key in scopes and key not in found and scopes[key] in (None,"holdout"):
                found[key] = _snapshot_metrics(summary, dataset, "holdout")
    pending = {key for key,scope in scopes.items() if key not in found and scope!="holdout"}
    # Match all selections during the required catalog validation pass.
    def collect(row):
        for key in pending.intersection((row["spec_hash"],row.get("experiment_hash"))):
            if scopes[key] not in (None,row["scope"]):
                continue
            if key in found:
                raise ValueError("ambiguous evidence hash: specify {hash, scope} or the WF experiment_hash")
            found[key] = _snapshot_metrics(row, row["dataset_sha256"], row["scope"])

    _,index = ws._inventory(collect)
    evidence = {}
    for key in scopes:
        if key not in found:
            raise ValueError(f"evidence hash not found in workspace: {key}")
        dataset,engine,scope,tier,snapshot,parents = found[key]
        if "synthetic_market" not in snapshot["warnings"] and index.resolve(dataset,parents)[1]:
            snapshot["warnings"] = ["synthetic_market",*snapshot["warnings"]]
        evidence[key] = dataset,engine,scope,tier,compact(snapshot)
    return evidence


def _hypothesis(row):
    item = dict(row)
    item["tags"] = decode_json(item.pop("tags_json"))
    return item


def _finding(db, row):
    item = dict(row, evidence=[])
    for link in db.execute("SELECT * FROM trial_links WHERE finding_id=? ORDER BY rowid", (row["finding_id"],)):
        evidence = dict(link)
        del evidence["finding_id"]
        evidence.update(_review.snapshot(evidence.pop("snapshot_json")))
        item["evidence"].append(evidence)
    if not item["evidence"]:
        raise ValueError("missing evidence link")
    return item


def _get_hypothesis(db, hid):
    row = db and db.execute("SELECT * FROM hypotheses WHERE hypothesis_id=?", (hid,)).fetchone()
    if row is None:
        raise ValueError("unknown research memory identifier")
    return _hypothesis(row)


def _lookup(db, item_id):
    if isinstance(item_id, str) and item_id.startswith("hyp_"):
        return _review.project(db, _get_hypothesis(db, _id(item_id, "hyp")))
    row = db.execute("SELECT * FROM findings WHERE finding_id=?", (_id(item_id, "fnd"),)).fetchone()
    if row is not None:
        return _finding(db, row)
    raise ValueError("unknown research memory identifier")


def _search(ws, table, *, status=None, hypothesis_id=None, tag=None, query=None,
            kind=None, dataset_sha256=None, limit=50, offset=0, page=False, view_id=None):
    _choice(table, ("hypotheses", "findings"), "memory collection")
    hypotheses = table == "hypotheses"
    if type(limit) is not int or not 1 <= limit < 2**63:
        raise ValueError("limit must be a positive integer")
    if type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("invalid page offset")
    filters, args = [], []
    if status is not None:
        filters.append("r.status=?")
        args.append(_choice(status, _HYPOTHESIS if hypotheses else _FINDING, "status"))
    if hypothesis_id is not None:
        filters.append("r.hypothesis_id=?")
        args.append(_id(hypothesis_id, "hyp"))
    if kind is not None:
        filters.append("r.kind=?")
        args.append(_choice(kind, _KINDS, "kind"))
    if tag is not None:
        filters.append("EXISTS(SELECT 1 FROM hypotheses h, json_each(h.tags_json) tag "
                       "WHERE h.hypothesis_id=r.hypothesis_id AND tag.value=?)")
        args.append(checked_text(tag, "tag", 40).strip())
    if query is not None:
        value = checked_text(query, "query", 4000, required=False)
        pattern = "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        fields = ("title", "statement", "rationale") if hypotheses else ("summary",)
        filters.append("(" + " OR ".join(f"r.{k} LIKE ? ESCAPE '\\'" for k in fields) + ")")
        args.extend([pattern] * len(fields))
    if dataset_sha256 is not None:
        filters.append("r.dataset_sha256=?" if hypotheses else
                       "EXISTS(SELECT 1 FROM trial_links t WHERE t.finding_id=r.finding_id AND t.dataset_sha256=?)")
        args.append(digest(dataset_sha256))
    where = " AND ".join(filters) if filters else "1"
    items,total = [],0
    if page:
        key = sha256(compact([table,where,args]).encode())
    with read_db(ws) as db:
        if db is not None:
            sql = f"SELECT r.* FROM {table} r WHERE {where} ORDER BY r.updated_at DESC,r.rowid DESC"
            if not page:
                sql += " LIMIT ? OFFSET ?"
                args.extend((limit,offset))
            with closing(db.execute(sql,args)) as rows:
                for r in rows:
                    item = _review.project(db,_hypothesis(r)) if hypotheses else _finding(db,r)
                    if page:
                        key.update(_review._checksum(item))
                    if not page or offset <= total < offset+limit:
                        items.append(item)
                    total += 1
    if page:
        identity = key.hexdigest()
        _review.check_view(view_id,identity)
        stop = offset+len(items)
        return {table:items,"total":total,"offset":offset,"next_offset":stop if stop<total else None,"view_id":identity}
    return items


def _projection(ws, *, dashboard=False, counts_only=False):
    """One coherent snapshot for JSON, CLI status and the catalog-independent UI."""
    with read_db(ws) as db:
        result = {k: [] for k in _SECTIONS}
        totals = dict.fromkeys(_SECTIONS, 0)
        tables = ("hypotheses", "findings", "holdout_locks", "holdout_audit_log")
        for key, table in zip(_SECTIONS, tables):
            if db is None:
                continue
            if dashboard or counts_only:
                totals[key] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if counts_only:
                continue
            order = "ORDER BY rowid"
            if dashboard:
                by = "seq" if key == "holdout_audit_log" else "updated_at"
                order = f"ORDER BY {by} DESC, rowid DESC LIMIT 128"
            for row in db.execute(f"SELECT * FROM {table} {order}"):
                if key == "hypotheses":
                    item = _review.project(db, _hypothesis(row))
                elif key == "findings":
                    item = _finding(db, row)
                elif key == "holdouts":
                    item = dict(row)
                else:
                    item = _audit(row)
                result[key].append(item)
        if counts_only:
            return dict(present=db is not None, totals=totals)
        if dashboard:
            return dict(present=db is not None, totals=totals, **result)
        return dict(schema_version=1, **result)


def _refresh(db, ws, current_dataset_sha256, require_registered_dataset):
    from . import _engine

    active = {}
    for row in db.execute("SELECT l.*,h.dataset_sha256 AS bound FROM findings f LEFT JOIN hypotheses h USING(hypothesis_id) "
                          "LEFT JOIN trial_links l USING(finding_id) "
                          "WHERE f.status='active' OR l.finding_id IS NULL ORDER BY l.rowid"):
        if row["finding_id"] is None:
            raise ValueError("missing evidence link")
        link = dict(row)
        trial = _review.snapshot(link.pop("snapshot_json"))
        link.update(trial_key=trial["trial_key"], synthetic="synthetic_market" in trial["warnings"])
        active.setdefault(row["finding_id"], []).append(link)
    def identity(link):
        return link["dataset_sha256"],link["scope"],link["trial_key"]

    wanted = {identity(r) for links in active.values() for r in links}
    present = {}
    if any(scope=="holdout" for _,scope,_ in wanted):
        for key,dataset,summary in _peeks(db):
            trial = (dataset,"holdout",key)
            if trial in wanted:
                present.setdefault(trial,summary.get("ancestors",()))

    def collect(row):
        # _summarize validates the SQL trial_key against this experiment or spec hash.
        key = (row["dataset_sha256"],row["scope"],
               row["experiment_hash"] if row["scope"]=="wf_oos" else row["spec_hash"])
        if key in wanted:
            present[key] = row.get("ancestors",())

    _,index = ws._inventory(collect)
    now = timestamp()
    ids = []
    for fid, links in active.items():
        reasons = []
        if any(r["engine_version"] != _engine.__version__ for r in links):
            reasons.append("engine_version_changed")
        # A matching link on a bound claim already covers this market. Other links still need integrity checks.
        markets = {r["dataset_sha256"] for r in links}
        if (current_dataset_sha256 is not None and markets != {current_dataset_sha256}
                and not (links[0]["bound"] == current_dataset_sha256 and current_dataset_sha256 in markets)):
            reasons.append("dataset_changed")
        if any(identity(r) not in present for r in links):
            reasons.append("trial_missing")
        if any(not r["synthetic"] and
               index.resolve(r["dataset_sha256"],present.get(identity(r),()))[1] for r in links):
            reasons.append("market_disclosure_changed")
        if require_registered_dataset and any(r["dataset_sha256"] not in index.files for r in links):
            reasons.append("dataset_missing")
        if reasons:
            db.execute("UPDATE findings SET status='stale', stale_reason=?, updated_at=? WHERE finding_id=?",
                       (", ".join(reasons), now, fid))
            ids.append(fid)
    findings = len(ids)
    stale = db.execute(
        "SELECT h.hypothesis_id " + _review.LINKS +
        "AND h.status IN ('supported','refuted') AND f.kind!='decision' "
        "GROUP BY h.hypothesis_id HAVING max(f.status!='stale')=0 ORDER BY h.hypothesis_id").fetchall()
    for (hid,) in stale:
        _review.saved(db, _get_hypothesis(db, hid))
        db.execute("UPDATE hypotheses SET status='stale', stale_reason='all_evidence_stale', updated_at=? "
                   "WHERE hypothesis_id=?", (now, hid))
        ids.append(hid)
    return dict(stale_findings=findings, stale_hypotheses=len(stale), updated_ids=ids)


def _plain(text):
    # Keep user claims on a single line even in a Markdown preview.
    line = " ".join((text or "").split())
    return re.sub(r"([\\*_{}\[\]()~|\x60])", r"\\\1", escape(line, quote=False))


def _lines(db):
    for i,item in enumerate(_review.pending(db)):
        if not i:
            yield "## 待复核的裁定"
        review = item["review"]
        yield (f"- {item['hypothesis_id']} · {item['status']} · {', '.join(review['reasons'])} · "
               f"变更 {review['changed_total']} 条 · {' '.join(review['changed_ids'])} · {_plain(item['title'])}")
    yield "## 样本外锁"
    for row in db.execute("SELECT * FROM holdout_locks ORDER BY status,updated_at DESC,holdout_id"):
        yield (f"- {row['holdout_id']} · {row['status']} · {row['dataset_sha256'][:12]} · "
               f"[{row['start_day']}, {row['end_day']}) · {row['peeks_used']}/{row['max_peeks']} "
               f"{_plain(row['label'])} {_plain(row['reason'])}").rstrip()
    yield "## 结论与证据"
    for row in db.execute("SELECT * FROM findings ORDER BY status,updated_at DESC,finding_id"):
        item = _finding(db, row)
        evidence = " · ".join(f"{e['evidence_hash'][:12]} ({e['scope']}, {e['audit_tier'] or 'unknown'})"
                              for e in item["evidence"])
        notes = list(dict.fromkeys(w for e in item["evidence"] for w in e["warnings"]))
        if notes:
            evidence += " · " + _plain(", ".join(notes[:12]))
            if len(notes)>12:
                evidence += f"（共 {len(notes)} 项警告，详见证据）"
        cause = f" · {_plain(row['stale_reason'])}" if row["stale_reason"] else ""
        parent = f" · {row['hypothesis_id']}" if row["hypothesis_id"] else ""
        yield (f"- {row['finding_id']}{parent} · {row['status']}{cause} · {row['kind']} · {row['confidence']} "
               f"· {_plain(row['summary'])} · {evidence}")
    yield "## 研究假设"
    for row in db.execute("SELECT * FROM hypotheses ORDER BY status,updated_at DESC,hypothesis_id"):
        tags = " ".join("#" + _plain(t) for t in _hypothesis(row)["tags"])
        cause = f" · {_plain(row['stale_reason'])}" if row["stale_reason"] else ""
        yield (f"- {row['hypothesis_id']} · {row['status']}{cause} · **{_plain(row['title'])}** "
               f"{_plain(row['statement'])} {_plain(row['rationale'])} {tags}").rstrip()


def _render(ws):
    with read_db(ws) as db:
        if db is None:
            return ""
        text = bytearray(("# 研究记忆\n\n请核对证据指纹与 audit_tier。外部输入的时点可得性需单独验证，"
                          "标记为 stale 的结论需重新审验。\n").encode())
        omitted = 0
        for line in _lines(db):
            entry = (("\n" if line.startswith("##") else "") + line + "\n").encode()
            if omitted or len(text) + len(entry) > _MAX_DIGEST - 128:
                omitted += int(line.startswith("- "))
                continue
            text.extend(entry)
        if omitted:
            text.extend(f"\n已达到摘要长度上限，省略 {omitted} 条记录。\n".encode())
        return text.decode()


class ResearchMemory:
    """Workspace-local hypotheses, evidence snapshots, and a deterministic digest."""
    def __init__(self, workspace):
        self._ws = Workspace(workspace)
        self._check_response = None

    def _page(self, kind, dataset, limit, offset, *, newest_first=False):
        from .session import _catalog, _has_screens
        from ._workspace import disclose
        if dataset is not None:
            digest(dataset)
        _review.page_stop(limit, offset)
        if kind == "screens":
            from ._screens import headers
            table, exists = "research_screens", _has_screens
        else:
            from ._decisions import exists, headers
            table = "research_selections"
        items, total = [], 0
        with _catalog(self._ws.root) as db:
            if exists(db):
                where, params = ("WHERE dataset=?", (dataset,)) if dataset else ("", ())
                total = db.execute(f"SELECT COUNT(*) FROM {table} " + where, params).fetchone()[0]
                order = " DESC" if newest_first else ""
                items = list(headers(db, where+f" ORDER BY rowid{order} LIMIT ? OFFSET ?", (*params,limit,offset)))
                disclose(self._ws.root,db,items)
        stop = offset + len(items)
        return {kind:items, "total":total, "offset":offset, "next_offset":stop if stop<total else None}

    def list_screens(self, *, dataset_sha256=None, limit=20, offset=0):
        """List committed studies in insertion order, optionally for one exact dataset."""
        return self._page("screens",dataset_sha256,limit,offset)

    def list_selections(self, *, dataset_sha256=None, limit=20, offset=0):
        """List committed validation decisions, including repeated evaluation counts."""
        return self._page("selections",dataset_sha256,limit,offset)

    def get_selection(self, selection_id):
        """Read an ordered validation decision without loading its trials."""
        from ._decisions import get
        return get(self._ws.root,selection_id)

    def get_screen(self, screen_id):
        """Retrieve one full-precision screening record without its daily series."""
        from ._screens import get
        return get(self._ws.root, _id(screen_id,"scr"))

    def _written_hypothesis(self, db, hid, status, checked=None):
        item = _get_hypothesis(db, hid)
        row = _review.record(db, item, checked) if status in _review.VERDICTS else _review.project(db, item)
        if self._check_response is not None:
            self._check_response(row.copy())
        return row

    def add_hypothesis(self, title, statement, *, rationale="", tags=(), dataset_sha256=None, status="proposed"):
        self._ws.check()
        checked_text(title, "title", 200)
        checked_text(statement, "statement", 4000)
        checked_text(rationale, "rationale", 4000, required=False)
        _choice(status, _HYPOTHESIS, "status")
        if dataset_sha256 is not None:
            digest(dataset_sha256)
        tags_json = _tags(tags)
        hid = "hyp_" + token_hex(8)
        with write_db(self._ws) as db:
            now = timestamp()
            db.execute("INSERT INTO hypotheses VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (hid, title, statement, rationale, status, tags_json, dataset_sha256, None, now, now))
            return self._written_hypothesis(db, hid, status)

    def update_hypothesis(self, hypothesis_id, *, title=_UNSET, statement=_UNSET, rationale=_UNSET,
                          status=_UNSET, tags=_UNSET, stale_reason=_UNSET):
        self._ws.check()
        _id(hypothesis_id, "hyp")
        changes = {}
        for key, value, limit in (("title", title, 200), ("statement", statement, 4000),
                                  ("rationale", rationale, 4000), ("stale_reason", stale_reason, 500)):
            if value is not _UNSET:
                if key != "stale_reason" or value is not None:
                    checked_text(value, key, limit, required=key != "rationale")
                changes[key] = value
        if status is not _UNSET:
            changes["status"] = _choice(status, _HYPOTHESIS, "status")
            if status in _review.VERDICTS:
                changes.setdefault("stale_reason", None)
        if tags is not _UNSET:
            changes["tags_json"] = _tags(tags)
        if not changes:
            raise ValueError("specify at least one field to update")
        return self._update(hypothesis_id, changes)

    def get_review(self, hypothesis_id):
        """Read the last adjudication and current evidence together, including all changed IDs."""
        _id(hypothesis_id, "hyp")
        with read_db(self._ws) as db:
            records = {}
            state = _review.project(db, _get_hypothesis(db, hypothesis_id), detail=True, records=records)
            return dict(state, records=records)

    def pending_reviews(self, *, dataset_sha256=None, limit=20, offset=0, view_id=None):
        """List current verdicts requiring another look. Pass view_id to detect a changed queue."""
        if dataset_sha256 is not None:
            digest(dataset_sha256)
        with read_db(self._ws) as db:
            return _review.page(db,None,limit,offset,view_id,dataset_sha256)

    def review_hypothesis(self, hypothesis_id, *, status, token):
        """Commit only if get_review's question, findings and last verdict still match."""
        self._ws.check()
        _id(hypothesis_id, "hyp")
        _choice(status, _review.VERDICTS, "review status")
        return self._update(hypothesis_id, dict(status=status, stale_reason=None), digest(token, "review token"))

    def _update(self, hypothesis_id, changes, token=None):
        with write_db(self._ws, create=False) as db:
            checked = _review.check(db, _get_hypothesis(db, hypothesis_id), token)
            changes["updated_at"] = timestamp()
            fields = ",".join(f"{k}=?" for k in changes)
            db.execute(f"UPDATE hypotheses SET {fields} WHERE hypothesis_id=?", (*changes.values(), hypothesis_id))
            return self._written_hypothesis(db, hypothesis_id, changes.get("status"), checked)

    def list_hypotheses(self, *, status=None, tag=None, query=None, dataset_sha256=None, limit=50, offset=0):
        return _search(self._ws, "hypotheses", status=status, tag=tag, query=query,
                       dataset_sha256=dataset_sha256, limit=limit, offset=offset)

    def add_finding(self, summary, *, evidence_hashes, kind="observation", confidence="medium",
                    hypothesis_id=None, relation=_UNSET):
        checked_text(summary, "summary", 4000)
        _choice(kind, _KINDS, "kind")
        _choice(confidence, _CONFIDENCE, "confidence")
        if relation is _UNSET:
            relation = "refutes" if kind == "refuting" else "supports"
        _choice(relation, _RELATIONS, "relation")
        if (kind, relation) in (("refuting", "supports"), ("supporting", "refutes")):
            raise ValueError("evidence relation contradicts finding kind")
        if hypothesis_id is not None:
            _id(hypothesis_id, "hyp")
        fid = "fnd_" + token_hex(8)
        with _workspace_lock(self._ws.root):
            evidence = _evidence(self._ws, evidence_hashes)
            with write_db(self._ws, create=hypothesis_id is None) as db:
                if hypothesis_id is not None:
                    _get_hypothesis(db, hypothesis_id)
                now = timestamp()
                db.execute("INSERT INTO findings VALUES (?,?,?,?,?,'active',NULL,?,?)",
                           (fid, hypothesis_id, kind, summary, confidence, now, now))
                for key,(dataset, engine, scope, tier, snapshot) in evidence.items():
                    db.execute("INSERT INTO trial_links VALUES (?,?,?,?,?,?,?,?)",
                               (fid, key, dataset, engine, scope, tier, relation, snapshot))
                return _lookup(db, fid)

    def list_findings(self, *, hypothesis_id=None, kind=None, status=None, query=None,
                      dataset_sha256=None, limit=50, offset=0):
        return _search(self._ws, "findings", hypothesis_id=hypothesis_id, kind=kind, status=status,
                       query=query, dataset_sha256=dataset_sha256, limit=limit, offset=offset)

    def mark_stale(self, item_id, reason):
        self._ws.check()
        checked_text(reason, "reason", 500)
        with write_db(self._ws, create=False) as db:
            item = _lookup(db, item_id)
            table, key = ("findings", "finding_id") if "finding_id" in item else ("hypotheses", "hypothesis_id")
            db.execute(f"UPDATE {table} SET status='stale', stale_reason=?, updated_at=? WHERE {key}=?",
                       (reason, timestamp(), item_id))
            return _lookup(db, item_id)

    def refresh_staleness(self, *, current_dataset_sha256=None, require_registered_dataset=False):
        self._ws.check()
        if current_dataset_sha256 is not None:
            digest(current_dataset_sha256)
        if type(require_registered_dataset) is not bool:
            raise ValueError("require_registered_dataset must be boolean")
        with read_db(self._ws) as db:
            if db is None:
                return dict(stale_findings=0, stale_hypotheses=0, updated_ids=[])
        with write_db(self._ws, create=False) as db:
            return _refresh(db, self._ws, current_dataset_sha256, require_registered_dataset)

    def render_digest(self, *, write=True):
        if type(write) is not bool:
            raise ValueError("write must be boolean")
        target = self._ws.root / "MEMORY_DIGEST.md"
        if not write:
            return _render(self._ws)
        with _workspace_lock(self._ws.root, create=True):
            self._ws.check()
            _inspect(target)
            text = _render(self._ws)
            _atomic_write(target, text.encode("utf-8"))
            return text

    def export_json(self):
        return _projection(self._ws)
