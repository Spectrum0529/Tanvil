"""Read-only comparisons for one linked trial. PBO always describes the pool."""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256

from . import _decisions, _screens, stats
from ._memory import _id, _lookup, _snapshot_metrics
from ._memory_db import digest, read_db, timestamp
from ._workspace import Workspace, _workspace_lock
from .report import _IDENTITY, _plain, provenance, TIERS
from .session import _catalog, _consistent, _has_screens, _key, _pack, _trial_pool


def _hash(obj):
    return _decisions._id(_decisions._canonical(obj))


def _link(book, fid, wanted):
    _id(fid,"fnd")
    if wanted is not None:
        digest(wanted,"evidence_hash")
    with read_db(Workspace(book._workspace)) as db:
        if db is None:
            raise ValueError("missing research memory")
        finding = _lookup(db,fid)
    links = [e for e in finding["evidence"] if wanted is None or e["evidence_hash"]==wanted]
    if len(links)!=1:
        raise ValueError("select one linked evidence_hash")
    link = links[0]
    scope, key = link["scope"], link["trial_key"]
    if scope=="holdout":
        raise ValueError("holdout evidence is not a research trial")
    if link["dataset_sha256"]!=book._identity[0]:
        raise ValueError("finding evidence belongs to a different dataset")
    matches = [r for (s,_,_,k),r in book._rows.items() if s==scope and k==key]
    if len(matches)!=1:
        raise ValueError("missing or ambiguous linked trial, reopen the Session")
    row, = matches
    _,version,_,tier,fields,_ = _snapshot_metrics(row,book._identity[0],scope)
    if (link["evidence_hash"] not in (row["spec_hash"],key) or version!=link["engine_version"]
            or any(type(link[k]) is not list or any(type(v) is not str or v not in fields[k] for v in link[k])
                   for k in ("warnings","user_attested_features"))
            or TIERS[tier]>TIERS.get(link["audit_tier"],-1) or _hash(fields["metrics"])!=_hash(link["metrics"])
            or link["spec_hash"]!=row["spec_hash"]):
        raise ValueError("inconsistent finding evidence")
    return finding,link,row


def _pool(book, target, out, r):
    root = book._workspace
    dataset, _, mode = book._identity
    scope, start, end, key = _key(target,target["scope"])
    rows, ids, stamp = [], [], sha256()
    stored = bytearray()
    def visit(item,text,shift):
        stamp.update(_decisions._canonical([shift,text]).encode())
        if len(ids)<8:
            ids.append(item["screen_id"])
    with _catalog(root,bound=book.market,read_trial=book._read) as db:
        if db is None:
            raise ValueError("missing trial catalog")
        book._check_pool(db,scope,start,end)
        sql = ("SELECT * FROM research_trials NOT INDEXED WHERE dataset=? AND universe=? AND price_mode=? "
               "AND scope=? AND start_day=? AND end_day=? ORDER BY rowid")
        for rec in db.execute(sql,(*book._identity,scope,start,end)):
            row = book._read(rec)
            local = book._rows[_key(row,scope)]
            _consistent(row,local)
            stored.append("returns_bytes" not in row)
            if "returns_bytes" in row:
                if "returns_bytes" in local:
                    row["returns_bytes"] = local["returns_bytes"]
                else:
                    _pack(row)
                    out["session_packed"] += 1
            rows.append(row)
        if len(rows)!=sum(k[:3]==(scope,start,end) for k in book._rows):
            raise ValueError("trial pool changed, reopen the Session")
        resets = {t["reset_day"] for t in rows}
        book._guard([(min(resets),end)])
        if len(resets)>1:
            out["warnings"].append("different_trial_reset_days")
        if _has_screens(db):
            counts = _screens.summary(db,root,dataset,mode,end,book.market._parents,visit=visit)
            _screens.annotate(out,dict(counts,screen_ids=ids,screen_ids_omitted=counts["related_requests"]-len(ids)))
        if scope=="wf_oos":
            choices = _decisions.headers(db,"WHERE dataset=? AND price_mode=?",(dataset,mode)) if _decisions.exists(db) else ()
            selected = [c for c in choices if c["method"]=="walk_forward"
                        and c["experiment_hash"]==key and c["selection_hash"]==target["selection_hash"]]
            if len(selected)==1:
                r["selection_id"] = selected[0]["selection_id"]
                out.update(selection_status="linked",selection_skip_reason=selected[0]["skip_reason"])
            else:
                out["selection_status"] = "ambiguous" if selected else "missing"
                out["warnings"].append("missing_or_ambiguous_walk_forward_selection")
    out["stored_packed"] = stored.count(1)
    r.update(n_raw=len(rows),eval_count=sum(t["eval_count"] for t in rows),
             stored_packed=out["stored_packed"],session_packed=out["session_packed"],
             n_screens=(out["screening"] or {}).get("related_requests",0),
             pool_sha256=_trial_pool(rows)["sha256"],screen_sha256=stamp.hexdigest())
    return rows,stored


def _stats(rows,key,blocks):
    packed = any("return_blocks" in row for row in rows)
    if packed:
        rows = [_pack(row.copy(),comparison=True) if "returns_bytes" in row else row for row in rows]
    index = next(i for i,t in enumerate(rows) if _key(t,t["scope"])[-1]==key)
    def panel(is_pbo, fields):
        try:
            result = stats.pbo(rows,n_blocks=blocks) if is_pbo else stats.deflated_sharpe(rows,trial=key)
            data = {k:result.get(k) for k in fields.split()}
            if not data["n_degenerate_excluded"]:
                return dict(data,target_eligible=True)
        except ValueError as exc:
            expected = {"trial was unavailable":"trial_excluded", "compressed ledger":"exact_returns_unavailable",
                        "PBO requires at least two":"insufficient_eligible_trials",
                        "blocks are too short":"insufficient_block_length", "PBO split plan exceeds":"split_budget_exceeded"}
            reason = next((v for k,v in expected.items() if str(exc).startswith(k)),None)
            if reason is None:
                raise
            data = dict.fromkeys(fields.split())
            data.update(unavailable=reason,n_raw=len(rows),warnings=[])
        _,kept,left,right,dropped = stats._aligned(rows,"blocks" if packed else "exact",None,
                                                   bankruptcy=is_pbo,blocks=blocks if is_pbo else None)
        if "unavailable" in data:
            data.update(n_degenerate_excluded=len(rows)-len(kept),common_start_day=left,common_end_day=right)
            if is_pbo:
                data.update(n_strategies=len(kept),dropped_leading_bars=dropped,n_blocks=blocks,approximate=packed,
                            metric="sharpe",purge_bars=1,embargo_bars=0)
            else:
                warning = "selected_trial_excluded" if kept else "no_eligible_trials"
                data.update(degraded_by_compression=packed,n_obs=right-left if left is not None else None,
                            warnings=stats._stat_provenance(rows,[warning])["warnings"])
        return dict(data,target_eligible=index in kept)
    dsr = panel(False,"dsr dsr_null psr trial_spec_hash trial_experiment_hash n_raw n_eff n_obs n_degenerate_excluded "
                      "sharpe_annualized common_start_day common_end_day verified degraded_by_compression warnings")
    if dsr["dsr"] is None and "unavailable" not in dsr:
        dsr["unavailable"] = "compressed_moments_unavailable" if dsr["target_eligible"] else "trial_excluded"
    pbo = panel(True,"pbo prob_oos_loss n_strategies n_degenerate_excluded n_bankrupt_included common_start_day "
                     "common_end_day dropped_leading_bars n_blocks n_combinations total_combinations metric "
                     "purge_bars embargo_bars approximate sampled mc_standard_error warnings")
    return _plain(dict(dsr=dict(dsr,prior_trials=0,benchmark_sharpe=0.,risk_free_rate=0.),
                       pbo=dict(pbo,level="pool",n_raw=len(rows))))


def _compare(rows,stored,old,r,current):
    # A checksum catches accidental edits. It cannot certify who captured a receipt.
    change = dict(finding_sha256="finding_changed",pool_sha256="trial_pool_changed",
                  screen_sha256="screening_changed",selection_id="selection_changed")
    try:
        if type(old) is not dict or old.keys()!=r.keys():
            raise ValueError
        old = old.copy()
        checksum = digest(old.pop("sha256"),"sha256")
        for k,v in old.items():
            if k!="selection_id" and type(v) is not type(r[k]):
                raise ValueError
            if k.endswith("_sha256") or k=="selection_id" and v is not None:
                digest(v)
            if k not in change and k not in ("captured_at","eval_count","n_raw","n_screens","statistics_sha256",
                                               "stored_packed","session_packed") and v!=r[k]:
                raise ValueError
        count = old["n_raw"]
        packed = old["stored_packed"]+old["session_packed"]
        date = datetime.fromisoformat(old["captured_at"])
        if (not 1<=count<=old["eval_count"] or date.isoformat(timespec="microseconds")!=old["captured_at"]
                or min(old["stored_packed"],old["session_packed"])<0 or packed>count
                or r["scope"]!="wf_oos" and old["selection_id"] is not None
                or old["n_screens"]<0 or (old["n_screens"]==0)!=(old["screen_sha256"]==sha256().hexdigest())
                or old["screen_sha256"]==r["screen_sha256"] and old["n_screens"]!=r["n_screens"]
                or old["pool_sha256"]==r["pool_sha256"] and count!=r["n_raw"]
                or not old["captured_at"].endswith("+00:00")
                or not r["finding_created_at"]<=old["captured_at"]<=r["captured_at"] or checksum!=_hash(old)):
            raise ValueError
    except (ValueError,TypeError,RecursionError) as exc:
        raise ValueError("invalid or mismatched finding audit receipt") from exc
    reasons = [reason for k,reason in change.items() if old[k]!=r[k]]
    prior = rows[:count]
    if count>len(rows) or _trial_pool(prior)["sha256"]!=old["pool_sha256"]:
        return dict(reasons=reasons,reproduced=False,unavailable="original_pool_unavailable",dsr=None,pbo=None)
    if (old["eval_count"]>sum(t["eval_count"] for t in prior)
            or packed!=sum("return_blocks" in t for t in prior)
            or not any(_key(t,t["scope"])[-1]==r["trial_key"] for t in prior)):
        raise ValueError("finding audit receipt contradicts original trial prefix")
    # A small reader budget can hide an upgrade on disk. Ignore later additions.
    if stored.count(1,0,count)!=old["stored_packed"]:
        reasons.append("stored_precision_changed")
    replay = deepcopy(current) if count==len(rows) else _stats(prior,r["trial_key"],r["n_blocks"])
    if _hash(replay)!=old["statistics_sha256"]:
        raise ValueError("finding audit receipt statistics mismatch")
    return dict(reasons=reasons,reproduced=True,unavailable=None,**replay)


def audit(book,fid,wanted,previous,blocks):
    if book._workspace is None:
        raise ValueError("audit_finding requires a workspace")
    if book._pending:
        raise ValueError("save pending trials before auditing a finding")
    if type(blocks) is not int or not 4<=blocks<=16 or blocks%2:
        raise ValueError("n_blocks must be an even integer from 4 to 16")
    with _workspace_lock(book._workspace,read=True):
        finding,link,target = _link(book,fid,wanted)
        receipt = {k:target[k] for k in (*_IDENTITY,"scope","start_day","end_day","reset_day","spec_hash")}
        receipt.update(finding_id=finding["finding_id"],finding_created_at=finding["created_at"],finding_sha256=_hash(finding),
                       evidence_hash=link["evidence_hash"],
                       trial_key=link["trial_key"],n_blocks=blocks,selection_id=None)
        out = dict(finding_status=finding["status"],kind=finding["kind"],relation=link["relation"],
                   upstream_pit_verified=False,screening=None,warnings=[],comparison=None,
                   selection_status="not_wf_oos",selection_skip_reason=None,session_packed=0)
        if any(link[k]!=target[k] for k in ("audit_tier","warnings","user_attested_features")):
            out["warnings"].append("trial_disclosures_changed_since_finding")
        rows,stored = _pool(book,target,out,receipt)
        receipt["captured_at"] = timestamp()
        current = _stats(rows,receipt["trial_key"],blocks)
        receipt["statistics_sha256"] = _hash(current)
        receipt["sha256"] = _hash(receipt)
        if previous is not None:
            out["comparison"] = _compare(rows,stored,previous,receipt,current)
        meta = provenance(rows,warnings=out["warnings"]+current["dsr"]["warnings"]+current["pbo"]["warnings"])
        out.update((k,meta[k]) for k in ("audit_tier","warnings","user_attested_features"))
        return dict(**out,receipt=receipt,**current)
