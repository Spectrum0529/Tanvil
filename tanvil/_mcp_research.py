"""Bounded projections for trial comparisons, local claims and holdout peeks."""
import numpy as np

from ._holdout import _METRICS, _peek, _summary, list_holdouts
from ._memory import ResearchMemory, _get_hypothesis, _id, _lookup, _search
from ._memory_db import digest, read_db
from .report import provenance
from ._ui_data import Dashboard, _catalog, _COHORT, _KEY, _public, _trial_id, _trial_key, _WHERE
from .session import _decode
from ._workspace import disclose


def _compact(row):
    item = {key: row.get(key) for key in (
        "trial_id", "spec_hash", "experiment_hash", "dataset_sha256", "universe_mask_hash",
        "scope", "price_mode", "start_day", "end_day", "audit_tier", "engine_version",
        *_METRICS, "turnover", "cash_interest_atoms", "borrow_fee_atoms", "n_margin_calls",
        "avg_gross_exposure", "avg_net_exposure", "eval_count", "has_exact_returns")}
    market = set(row.get("market_warnings", ()))
    item["market_warning_count"] = len(market)
    item["warnings"] = [w for w in row.get("warnings", ()) if w not in market or w=="synthetic_market"]
    if row.get("late_synthetic"):
        item["late_synthetic"] = True
    item["causal_scope"] = {k:v for k,v in row.get("causal_scope", {}).items() if k!="user_attested_features"}
    if "option_fills" in row:
        item.update(option_fills=row["option_fills"],option_pnl_atoms=row["option_pnl_atoms"],
                    includes_stock=row["includes_stock"],option_open_risk=row["option_open_risk"])
    return item


def _trial_page(rows, warnings=(), **fields):
    trials = [_compact(row) for row in rows]
    if trials:
        meta = provenance(trials, warnings=warnings)
        scope = meta["causal_scope"]
        scope.pop("user_attested_features")
        fields.update(audit_tier=meta["audit_tier"], warnings=meta["warnings"], causal_scope=scope)
    return dict(trials=trials, **fields)


def list_trials(ws, *, sort_by="sharpe", order="desc", limit=20, offset=0, **filters):
    if "dataset_sha256" in filters:
        filters["dataset"] = filters.pop("dataset_sha256")
    for key in ("start_day", "end_day"):
        if key in filters:
            filters[key] = str(filters[key])
    page = Dashboard(ws).trials(sort=sort_by, order=order, limit=str(limit), offset=str(offset),
                                _frame_limited=True, **filters)
    rows = page.pop("trials")
    return _trial_page(rows, offset=offset, **page)


def _by_id(db, trial_id):
    key = _trial_key(trial_id)
    row = db and db.execute(f"SELECT * FROM research_trials WHERE {_WHERE} AND trial_key=?", key).fetchone()
    if row is None:
        raise ValueError("unknown trial_id")
    return _decode(row)


def get_trial(ws, *, trial_id=None, spec_hash=None):
    if (trial_id is None) == (spec_hash is None):
        raise ValueError("specify exactly one trial_id or spec_hash")
    with _catalog(ws.root) as db:
        if trial_id is not None:
            row = _by_id(db, trial_id)
        else:
            digest(spec_hash, "spec_hash")
            ids = [] if db is None else db.execute(
                "SELECT rowid FROM research_trials WHERE spec_hash=? LIMIT 2", (spec_hash,)).fetchall()
            if not ids:
                raise ValueError("unknown spec_hash")
            if len(ids) != 1:
                raise ValueError("ambiguous spec_hash, specify trial_id")
            record = db.execute("SELECT * FROM research_trials WHERE rowid=?", tuple(ids[0])).fetchone()
            trial_id = _trial_id([record[k] for k in _KEY])
            row = _decode(record)
        disclose(ws.root,db,[row])
    row.setdefault("warnings", [])
    row.setdefault("factor_code", None)
    row.setdefault("schedule_specs", [])
    return _public(row, trial_id)


def _correlation(rows):
    if len({tuple(r[k] for k in _COHORT) for r in rows}) != 1:
        return None, ["different_trial_cohorts"]
    if not all("returns_bytes" in r for r in rows):
        return None, ["exact_returns_unavailable"]
    series = [np.frombuffer(r["returns_bytes"], dtype="<f8") for r in rows]
    if len({len(x) for x in series}) != 1:
        return None, ["return_lengths_differ_due_to_bankruptcy"]
    if len(series[0]) < 2:
        return None, ["insufficient_observations"]
    normalized = []
    for values in series:
        scale = float(np.max(np.abs(values)))
        if not scale or np.all(values == values[0]):
            normalized.append(None)
            continue
        # Binary scaling bounds the norm without rounding adjacent observations
        # together. Translate first so even sub-ULP means keep their residuals.
        centered = np.ldexp(values, -int(np.frexp(scale)[1]))
        centered -= centered[0]
        centered -= centered.mean()
        norm = float(np.linalg.norm(centered))
        normalized.append(centered / norm if norm else None)
    matrix = [[None if x is None or y is None else
               1.0 if i == j else float(np.clip(x @ y, -1., 1.))
               for j, y in enumerate(normalized)] for i, x in enumerate(normalized)]
    warnings = ["zero_variance_returns"] if any(x is None for x in normalized) else []
    return matrix, warnings


def _differences(configs):
    changed = {}
    for key in sorted(set().union(*configs)):
        values = [cfg.get(key) for cfg in configs]
        if any(type(v) is not type(values[0]) or v!=values[0] for v in values[1:]):
            changed[key] = values
    return changed


def _option_intervals(rows):
    # Compare active instructions on half-open signal intervals, including gaps.
    events = {}
    for i,row in enumerate(rows):
        for part in row.get("schedule_specs") or [row]:
            a,b = ((row["start_day"],row["end_day"]-1) if part is row else (part["signal_start"],part["signal_end"]))
            events.setdefault(a,{})[i] = part.get("options",{})
            events.setdefault(b,{})[i] = {}
    active = [{}]*len(rows)
    times = sorted(events)
    for a,b in zip(times,times[1:]):
        for i,options in events[a].items():
            active[i] = options
        if changes := _differences(active):
            yield dict(signal_start=a,signal_end=b,**changes)


def compare_trials(ws, trial_ids):
    if not 2 <= len(trial_ids) <= 10 or len(set(trial_ids)) != len(trial_ids):
        raise ValueError("expected 2..10 distinct trial_ids")
    with _catalog(ws.root) as db:
        rows = [_by_id(db, token) for token in trial_ids]
        disclose(ws.root,db,rows)
    matrix, warnings = _correlation(rows)
    result = _trial_page((_public(row,key) for row,key in zip(rows,trial_ids)), warnings,
                         config_diff=_differences([r.get("config",{}) for r in rows]), return_correlation=matrix)
    if any("option_fills" in row for row in rows):
        if any(r.get("schedule_specs") for r in rows):
            intervals = []
            total = 0
            for total,diff in enumerate(_option_intervals(rows),1):
                if total<=128:
                    intervals.append(diff)
            result["option_diff"] = dict(intervals=intervals)
            if total>len(intervals):
                result["truncated_fields"] = {"option_diff.intervals":total}
        else:
            result["option_diff"] = _differences([r.get("options",{}) for r in rows])
    return result


def _fields(args, required=(), optional=()):
    if set(required) - args.keys() or args.keys() - set(required) - set(optional):
        raise ValueError("missing or incompatible arguments for the selected operation")


def record_hypothesis(ws, action, *, _check_response=None, **args):
    mem = ResearchMemory(ws.root)
    mem._check_response = _check_response
    common = ("rationale", "tags", "status")
    if action == "create":
        _fields(args, ("title", "statement"), (*common, "dataset_sha256"))
        return mem.add_hypothesis(**args)
    _fields(args, ("hypothesis_id",), (*common, "title", "statement", "stale_reason"))
    return mem.update_hypothesis(**args)


def record_finding(ws, action, **args):
    mem = ResearchMemory(ws.root)
    if action == "create":
        _fields(args, ("summary", "evidence_hashes"), ("kind", "confidence", "hypothesis_id", "relation"))
        return mem.add_finding(**args)
    _fields(args, ("finding_id", "reason"))
    return mem.mark_stale(_id(args["finding_id"], "fnd"), args["reason"])


def _columns(data):
    for key in ("screens","selections","folds","hypotheses","findings","reviews","changes","basis","evidence"):
        if key in data:
            yield data, key
            return
    if "selection_id" in data:
        for key in ("candidates","scores","n_active","states","executions"):
            if key in data:
                yield data, key
        return
    if "factor_code" in data:
        yield data, "factor_code"
        return
    body = data["result"] or {}
    for source, key in ((body,"slots"), (body,"correlation"), (body,"correlation_sessions"),
                        (body.get("request",{}),"exclude"), (body,"effective_exclude"),
                        (data,"ancestors"), (body,"user_attested_features")):
        if key in source and (key not in ("ancestors","user_attested_features") or key in data["page_fields"]
                              or len(source[key])>50):
            yield source, key


def _page(data, limit, offset):
    if not 0 <= offset < 2**63:
        raise ValueError("invalid page offset")
    data["page_fields"] = {}
    for source,key in _columns(data):
        data["page_fields"][key] = len(source[key])
        source[key] = source[key][offset:offset+limit]
    total = max(data["page_fields"].values(), default=0)
    stop = offset+limit
    return dict(data, offset=offset, total=total, next_offset=stop if stop<total else None)


def shrink_page(data):
    """Trim all paged columns together, preserving the exact cursor and total."""
    columns = list(_columns(data))
    size = max((len(obj[k]) for obj,k in columns), default=0)//2
    if not size:
        if data.get("hypotheses") and "rationale" in data["hypotheses"][0]:
            item = data["hypotheses"][0]
            del item["rationale"]
            item.update(rationale_omitted=True, message="Read the full rationale with ResearchMemory.get_review.")
            return
        if "finding_id" in data and "summary" in data:
            del data["summary"]
            data.update(summary_omitted=True, message="Read the summary with kind=findings.")
            return
        if data.get("evidence") and "finding_id" in data and "details_omitted" not in data:
            # A single trial can carry enough original warnings to exceed one frame by itself.
            link = data["evidence"][0]
            data["evidence"] = [{k:link[k] for k in ("evidence_hash","trial_key","spec_hash","dataset_sha256",
                                                     "engine_version","audit_tier","scope","relation")}]
            data.update(details_omitted=True, message="Read full evidence via ResearchMemory.list_findings in Python.")
            return
        if ("changes" in data or "basis" in data) and "statement" in data:
            # Two 4,000-character statements can exceed the frame after JSON-RPC escaping.
            del data["statement"]
            data["previous"].pop("statement",None)
            data["statement_omitted"] = True
            data["message"] = "Read both statements with the local memory reviews --hypothesis-id command."
            return
        if data.get("findings") and "evidence" in data["findings"][0]:
            item = data["findings"][0]
            item["evidence_total"] = len(item.pop("evidence"))
            item["message"] = "Read evidence using kind=finding and this finding_id."
            return
        raise ValueError("record exceeds 64 KiB")
    for obj,k in columns:
        obj[k] = obj[k][:size]
    data["next_offset"] = data["offset"] + size


def audit_selection(research,market,args):
    _fields(args,("selection_id",),("limit","offset"))
    result = research._session(market).audit_selection(args["selection_id"])
    return _page(result,args.get("limit",50),args.get("offset",0))


def from_screen(research, market, name, args, limits):
    """Resolve one explicit ordered set before the ordinary strategy-window guard."""
    from ._research_workflow import ScreenCandidates
    if not {"screen_id","slots"} <= args.keys() or args.keys() & {"selection_id","strategies"}:
        raise ValueError("use screen_id and slots together, without strategies or selection_id")
    if name == "validate":
        if args.get("method","walk_forward") != "walk_forward":
            raise ValueError("a screened prefix overlaps the first purged_cv test fold; use walk_forward")
        if not {"train_days","test_days"} <= args.keys():
            raise ValueError("walk_forward requires train_days and test_days")
    root = research.workspace.root
    row = ResearchMemory(root).get_screen(args.pop("screen_id"))
    handoff = ScreenCandidates(root, market, row, args.pop("slots"), name, args, limits)
    args.update(strategies=handoff.strategies, _handoff=handoff)


def _selection_page(record,fold=0,limit=50,offset=0):
    r = record.pop("selection")
    winners = r.pop("winners")
    if not 0 <= fold < len(winners):
        raise ValueError("unknown validation fold")
    if r["method"]=="walk_forward":
        from .validation import _wf_window
        w = _wf_window(fold, len(winners), r["train_days"], r["test_days"], r["step_days"],
                       r["purge_days"], r["expanding"])
        record.update(train_windows=[[w.train_start, w.train_end]], planned_test_end=w.planned_test_end,
                      test_start=w.test_start, test_end=w.test_end)
    else:
        from .validation import _cv_window
        start,end,spans = _cv_window(r["dataset_days"],len(winners),r["purge_days"],r["embargo_days"],fold)
        record.update(train_windows=[[a,b] for a,b,_ in spans],test_start=start,test_end=end)
    if "search" in r:
        r["states"],r["executions"] = r.pop("pool")[2*fold:2*fold+2]
    for key in ("scores","n_active"):
        if key in r:
            r[key] = r[key][fold]
    record.update(r,fold=fold,winner=winners[fold],next_fold=fold+1 if fold+1<len(winners) else None)
    return _page(record,limit,offset)


def query_memory(ws, kind, **args):
    from . import _review
    mem = ResearchMemory(ws.root)
    compare = args.get("section") == "compare"
    if compare and kind != "screen":
        raise ValueError("section=compare requires kind=screen")
    if args.get("section") == "screens":
        from ._decisions import get
        if kind != "selection":
            raise ValueError("section=screens requires kind=selection")
        _fields(args, ("selection_id","section"), ("limit","offset","view_id"))
        key = args["selection_id"]
        screens = get(ws.root,key,links=True)["handoffs"]
        view = _review.check_view(args.get("view_id"),_review._checksum([key,screens]).hex())
        return _page(dict(selection_id=key,screens=screens,view_id=view),
                     args.get("limit",20),args.get("offset",0))
    if kind == "reviews":
        _fields(args,optional=("dataset_sha256","view_id","limit","offset"))
        return mem.pending_reviews(**args)
    if kind == "review":
        _fields(args,("hypothesis_id",),("view_id","limit","offset","section"))
        hid = _id(args["hypothesis_id"],"hyp")
        with read_db(ws) as db:
            return _review.page(db,_get_hypothesis(db,hid),args.get("limit",20),args.get("offset",0),
                                args.get("view_id"),section=args.get("section","changes"))
    if kind == "finding":
        _fields(args,("finding_id",),("limit","offset","view_id"))
        fid = _id(args["finding_id"],"fnd")
        with read_db(ws) as db:
            if db is None:
                raise ValueError("unknown research memory identifier")
            item = _lookup(db,fid)
            item["view_id"] = _review.check_view(args.get("view_id"),_review._checksum(item).hex())
            return _page(item,args.get("limit",20),args.get("offset",0))
    if kind == "selections":
        _fields(args, optional=("dataset_sha256","limit","offset"))
        return mem.list_selections(**args)
    if kind == "selection":
        _fields(args,("selection_id",),("fold","limit","offset"))
        return _selection_page(mem.get_selection(args.pop("selection_id")),**args)
    if kind == "screens":
        _fields(args, optional=("dataset_sha256","limit","offset"))
        page = mem.list_screens(**args)
        for row in page["screens"]:
            if len(row.get("ancestors",())) > 50:
                row["ancestors_total"] = len(row["ancestors"])
                row["ancestors"] = row["ancestors"][:50]
        return page
    if kind == "screen":
        fields = ("section","horizon") if compare else ("factor_digest",)
        _fields(args, ("screen_id",), ("limit","offset",*fields))
        record = mem.get_screen(args["screen_id"])
        programs = record.pop("programs")
        if compare:
            from ._mcp_market import compare_screen
            compare_screen(record,args.get("horizon"))
        elif "factor_digest" in args:
            key = digest(args["factor_digest"], "factor_digest")
            if key not in programs:
                raise ValueError("factor digest absent from this screen")
            record = dict(screen_id=record["screen_id"], factor_digest=key, factor_code=programs[key])
        return _page(record, args.get("limit",50), args.get("offset",0))
    if kind == "digest":
        _fields(args, optional=("write",))
        raw = mem.render_digest(write=args.get("write", False)).encode("utf-8")
        return dict(digest=raw[:48 << 10].decode("utf-8", "ignore"), truncated=len(raw) > 48 << 10,
                    total_bytes=len(raw))
    if kind == "refresh_staleness":
        _fields(args, optional=("current_dataset_sha256", "require_registered_dataset"))
        return mem.refresh_staleness(**args)
    _fields(args, optional=("status","tag","query","dataset_sha256","hypothesis_id","limit","offset","view_id"))
    args.setdefault("limit", 20)
    return _search(ws,kind,page=True,**args)


def peek(ws, market, parents, *, holdout_id, strategies, reason, confirm_consume=False, rules=None):
    result = _peek(ws, market, strategies, parents, holdout_id, reason, confirm_consume, False, None, rules or {})
    rows = result.pop("results")
    return dict(holdout_id=holdout_id, status=result["status"], peeks_used=result["peeks_used"],
                max_peeks=result["max_peeks"], dataset_sha256=market.data.dataset_sha256,
                reset_day=rows[0]["reset_day"], start_day=result["start_day"], end_day=result["end_day"],
                results=[dict(candidate=i, **_summary(r)) for i, r in enumerate(rows)])


WORKSPACE_TOOLS = {
    "list_trials": list_trials, "get_trial": get_trial, "compare_trials": compare_trials,
    "record_hypothesis": record_hypothesis, "record_finding": record_finding, "query_memory": query_memory,
    "list_holdouts": lambda ws, **args: dict(holdouts=list_holdouts(ws.root, **args)),
}
