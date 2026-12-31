"""The last explicit adjudication, independent of catalog availability and page limits."""
from contextlib import closing
from hashlib import sha256
from itertools import groupby
import json

from ._holdout import _METRICS
from ._local_json import decode_json
from ._memory_db import compact, digest

VERDICTS = ("supported", "refuted", "inconclusive")
_ROLES = {"supports": "support", "refutes": "refutation", "decisions": "decision"}
# Preserve missing links so an incomplete objection cannot disappear from the review.
LINKS = ("FROM findings f JOIN hypotheses h USING(hypothesis_id) LEFT JOIN trial_links t USING(finding_id) "
         "WHERE (t.finding_id IS NULL OR (t.relation!='context' AND "
         "(h.dataset_sha256 IS NULL OR h.dataset_sha256=t.dataset_sha256))) ")


def snapshot(raw):
    item = decode_json(raw)
    if (not isinstance(item, dict) or item.keys() != {"metrics","spec_hash","trial_key","warnings","user_attested_features"}
            or not isinstance(item["metrics"], dict) or item["metrics"].keys() != set(_METRICS)
            or not isinstance(item["warnings"], list) or not isinstance(item["user_attested_features"], list)):
        raise ValueError("invalid evidence snapshot")
    digest(item["trial_key"], "evidence trial_key")
    digest(item["spec_hash"], "evidence spec_hash")
    return item


def _basis(db, item, records=None):
    sql = ("SELECT f.finding_id,f.kind,f.status,f.stale_reason,f.summary,f.confidence,t.relation,"
           "t.evidence_hash,t.scope,t.dataset_sha256,t.engine_version,t.audit_tier,t.snapshot_json " + LINKS +
           "AND f.hypothesis_id=? ORDER BY f.rowid DESC,t.rowid")
    with closing(db.execute(sql, (item["hypothesis_id"],))) as rows:
        return dict(title=item["title"], statement=item["statement"], dataset_sha256=item["dataset_sha256"],
                    findings=_findings(rows, records))


def _findings(rows, records):
    # Finding IDs identify claims. A single finding can cite multiple trials.
    findings = {}
    for fid, group in groupby(rows, lambda r: r[0]):
        evidence, content = [], []
        for _, kind, status, reason, summary, confidence, relation, key, scope, dataset, engine, tier, raw in group:
            if key is None:
                raise ValueError("missing evidence link")
            trial = snapshot(raw)
            content.append((key, scope, dataset, relation, engine, tier, trial))
            link = dict(hash=key, scope=scope, dataset_sha256=dataset)
            if scope == "wf_oos":
                link["trial_key"] = trial["trial_key"]
            evidence.append(link)
        # Bind the actual record, without duplicating text and metrics in the saved basis.
        canonical = json.dumps((summary, confidence, content), sort_keys=True, ensure_ascii=False)
        findings[fid] = dict(kind=kind, relation=relation, status=status, stale_reason=reason, evidence=evidence,
                             content_sha256=sha256(canonical.encode()).hexdigest())
        if records is not None:
            records[fid] = dict(summary=summary, confidence=confidence, evidence=[
                dict(trial, evidence_hash=key, scope=scope, dataset_sha256=market, relation=role,
                     engine_version=engine, audit_tier=tier)
                for key,scope,market,role,engine,tier,trial in content])
    return findings


def _checksum(fields):
    return sha256(compact(fields).encode()).digest()


def saved(db, item):
    row = db.execute("SELECT * FROM hypothesis_reviews WHERE hypothesis_id=?", (item["hypothesis_id"],)).fetchone()
    if item["status"] in VERDICTS and (row is None or item["status"] != row["status"]):
        raise ValueError("missing or inconsistent hypothesis review")
    if row is not None and _checksum(row[:-1]) != row["checksum"]:
        raise ValueError("invalid hypothesis review")
    return row


def _token(item, row, basis):
    previous = row["checksum"].hex() if row else None
    return _checksum((item["hypothesis_id"], item["status"], item["stale_reason"], previous, basis)).hex()


def check(db, item, token):
    row = saved(db, item)
    if token is None:
        return row, None
    now = _basis(db, item)
    if _token(item, row, now) != token:
        raise ValueError("review basis changed, read get_review again")
    return row, now


def record(db, item, checked):
    # Strict confirmation only changes status and clears the old stale reason.
    row, now = checked or (None, None)
    if now is None:
        now = _basis(db, item)
    # A fresh revision also consumes tokens for unchanged or simultaneous reaffirmations.
    fields = (item["hypothesis_id"], row["revision"] + 1 if row else 1,
              item["status"], item["updated_at"], compact(now))
    db.execute("INSERT OR REPLACE INTO hypothesis_reviews VALUES (?,?,?,?,?,?)", (*fields, _checksum(fields)))
    _summarize(item, now, now, item["status"], item["updated_at"])
    return item


def _role(finding):
    return "decisions" if finding["kind"] == "decision" else finding["relation"]


def _summarize(item, before, now, status, reviewed_at):
    active = dict.fromkeys(_ROLES, 0)
    reasons = {field+"_changed" for field in ("title", "statement") if before[field] != now[field]}
    if before["dataset_sha256"] != now["dataset_sha256"]:
        reasons.add("dataset_changed")
    changed = []
    previous = before["findings"]
    for fid, finding in now["findings"].items():
        role = _role(finding)
        live = finding["status"] == "active"
        active[role] += live
        old = previous.get(fid)
        if old != finding:
            changed.append(fid)
            if old is None:
                reasons.add(_ROLES[role]+"_added")
            if not live and (old is None or old["status"] == "active"):
                reasons.add(_ROLES[role]+"_withdrawn")
            elif old is not None:
                reasons.add("evidence_changed")
    for fid, old in previous.items():
        if fid not in now["findings"]:
            changed.append(fid)
            reasons.add(_ROLES[_role(old)]+"_withdrawn")
    if status == "supported" and not active["supports"]:
        reasons.add("missing_support")
    if status == "refuted" and not active["refutes"]:
        reasons.add("missing_refutation")
    current = item["status"] == status
    item["review"] = dict(status=status, reviewed_at=reviewed_at, current=current, active=active,
                          needs_review=current and bool(reasons), reasons=sorted(reasons),
                          changed_ids=changed[:8], changed_total=len(changed))
    return changed


def project(db, item, *, detail=False, records=None):
    row = saved(db, item)
    item["review"] = None
    if row is None and not detail:
        return item
    now = _basis(db, item, records)
    before, changed = None, []
    if row:
        before = decode_json(row["basis_json"])
        changed = _summarize(item, before, now, row["status"], row["reviewed_at"])
    if detail:
        return dict(hypothesis=item, basis=before, current=now, token=_token(item, row, now), changed_ids=changed)
    return item


def pending(db, dataset=None):
    """Scan adjudicated claims, including ones older than the dashboard's recent rows."""
    if db is None:
        return
    sql = "SELECT * FROM hypotheses WHERE status IN (?,?,?)"
    args = VERDICTS
    if dataset is not None:
        sql += " AND dataset_sha256=?"
        args += (dataset,)
    with closing(db.execute(sql+" ORDER BY updated_at DESC,rowid DESC",args)) as rows:
        for row in rows:
            item = project(db,dict(row))
            if item["review"]["needs_review"]:
                yield {k:item[k] for k in ("hypothesis_id","status","title","dataset_sha256","review")}


def page_stop(limit, offset):
    if type(limit) is not int or not 1 <= limit <= 50 or type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("expected limit 1..50 and a nonnegative offset")
    return offset+limit


def check_view(view_id, identity):
    if view_id is not None and view_id != identity:
        raise ValueError("review changed, reload from the first page")
    return identity


def page(db, item, limit, offset, view_id, dataset=None, *, section="changes"):
    """Keep one read transaction for the adjudication, linked findings and visible summaries."""
    stop = page_stop(limit, offset)
    if item is None:
        key = sha256(compact(["reviews",dataset]).encode())
        entries,total = [],0
        for entry in pending(db,dataset):
            key.update(_checksum(entry))
            if offset <= total < stop:
                entries.append(entry)
            total += 1
        result = dict(reviews=entries)
        identity = key.hexdigest()
    else:
        state = project(db,item,detail=True)
        identity = _checksum((section,state["token"])).hex()
        prior = state["basis"] or {}
        before = prior.get("findings",{})
        now = state["current"]["findings"]
        ids = list(before) if section=="basis" else state["changed_ids"]
        total = len(ids)
        result = {k:item[k] for k in ("hypothesis_id","status","title","statement","dataset_sha256","review")}
        result["previous"] = {k:prior[k] for k in ("title","statement","dataset_sha256")
                              if k in prior and prior[k]!=item[k]}
        result[section] = []
        for fid in ids[offset:stop]:
            row = db.execute("SELECT summary FROM findings WHERE finding_id=? AND hypothesis_id=?",
                             (fid,item["hypothesis_id"])).fetchone()
            result[section].append(dict(finding_id=fid,summary=row and row[0],changed=before.get(fid)!=now.get(fid),
                                        before=before.get(fid),current=now.get(fid)))
    check_view(view_id, identity)
    return dict(result,view_id=identity,total=total,offset=offset,next_offset=stop if stop<total else None)
