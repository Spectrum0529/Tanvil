"""Portable recipes for the running engine only. Every accepted result is recomputed."""
from collections import Counter, defaultdict
from dataclasses import replace
from itertools import groupby, islice
from operator import itemgetter

from . import sdk
from ._decisions import _canonical, _id, capture
from ._holdout import _check_existing
from ._local_json import read_json, write_json
from ._memory_db import UNALIGNED, _ancestors, _saved_edges
from ._workspace import Workspace, _SHA, _inspect, _path, _workspace_lock
from .report import provenance
from .session import Session, SCOPES, _catalog, _cv_bounds, _key, _origins, _returns_id, _signature, _validate_strategy

_LIMIT = 32 << 20
_STATS = ("net_return","sharpe","annualized_return","max_drawdown","n_obs","n_signal_days","n_active")
_stats = itemgetter(*_STATS)
_FIELDS = frozenset("""
    dataset_sha256 dataset_days universe_mask_hash price_mode calendar_sha256 engine_version
    scope reset_day start_day end_day signal_source factor_code options input_sha256 top_k cv_nav_atoms
    config schedule_specs selection_hash experiment_hash spec_hash audit_tier warnings
    causal_scope market_warnings user_attested_features uses_external_features ancestors ancestor_edges
""".split()).union(_STATS)


def _digest(rows):
    return _id(_canonical(rows))


def _skip(row):
    if any(p["signal_source"] in ("signal","target_weights") for p in row.get("schedule_specs",[row])):
        return "external_matrix_requires_caller_input"


def _market(ws,index,row,incoming,*,cache_bytes=None,calendars=None):
    """Reconstruct an ephemeral slice only from a verified local ancestor."""
    dataset, mode = row["dataset_sha256"],row["price_mode"]
    if dataset in index.files:
        return sdk.prepare_market(ws._registered(dataset,mode,index=index),cache_bytes=cache_bytes)
    from ._mcp_market import slice_market
    days = row["dataset_days"]
    if type(days) is not int or days < 2:
        raise ValueError("invalid dataset length")
    # A trial can end before the slice. Never infer its length from the trial window.
    parents = _check_existing(ws.root,dataset,mode,[(0,days)],parents=_origins([row]),
                              incoming=incoming,require_memory=False)
    for parent,shift in parents:
        if parent not in index.files:
            continue
        source = ws._registered(parent,mode,index=index)
        if calendars is not None:
            calendars[parent] = source.dates
        if shift+days > len(source.dates):
            continue
        child = slice_market(source,shift,shift+days,None)
        if child.dataset_sha256 == dataset:
            # Keep intermediate offsets when rebuilding directly from the root.
            origins = _origins([dict(ancestors=child._parents)],parents)
            return replace(sdk.prepare_market(child,cache_bytes=cache_bytes),_parents=origins)
    raise ValueError("unknown dataset_sha256 or slice mismatch; register the exact parent or derived market")


def _verify_offsets(ws,index,market,calendars):
    """A matching child hash does not establish its offset in other local ancestors."""
    import numpy as np
    data = market.data
    calendars[data.dataset_sha256] = data.dates
    for key,shift in market._parents:
        if key not in index.files or shift >= UNALIGNED:
            continue
        if key not in calendars:
            calendars[key] = ws._registered(key,data.price_mode,index=index).dates
        axis = calendars[key]
        # A sync may have appended days after the end of this ancestor.
        overlap = axis[shift:shift+len(data.dates)]
        if (not np.array_equal(overlap,data.dates[:len(overlap)])
                or not len(overlap) and data.dates[0] <= axis[-1]):
            raise ValueError("replay ancestor calendar offset mismatch")


def export_trials(workspace,path):
    ws = Workspace(workspace)
    target = _path(path).absolute()
    _inspect(target)
    if target.suffix.lower()!=".json" or target.resolve().name.lower()=="formulas.json":
        raise ValueError("expected a .json file outside workspace storage")
    groups = defaultdict(list)
    def collect(row):
        item = {k:v for k,v in row.items() if k in _FIELDS}
        groups[row["dataset_sha256"]].append(dict(item,skip_reason=_skip(row),returns_sha256=_returns_id(row)))
    with _workspace_lock(ws.root):
        selections = []
        datasets, index = ws._inventory(collect,selections=selections)
        # A later overlay can reveal the parent of an already recorded market.
        # Read the bounded footers once, even before the first memory write.
        saved = defaultdict(dict)
        for (key,mode),edge in _saved_edges(ws,datasets).items():
            # Keep one edge and its intermediate offsets. The shared resolver follows the rest.
            saved[mode][key] = _ancestors(key,lambda k: edge if k==key else None).items()
        trials = []
        for dataset,rows in groups.items():
            mode = rows[0]["price_mode"]
            parents = _check_existing(ws.root,dataset,mode,_windows(rows),parents=_origins(rows),
                                      incoming=saved[mode],require_memory=False)
            if parents:
                targets = dict(parents)
                edges = [[src,dst,n] for src in targets for dst,n in index.links.get(src,())
                         if dst in targets and src!=dst]
                for row in rows:
                    row["ancestors"] = [list(p) for p in parents]
                    if edges:
                        row["ancestor_edges"] = edges
            if index.resolve(dataset,parents)[1]:
                for row in rows:
                    if "synthetic_market" not in row["warnings"]:
                        row.update(provenance([row],market_warnings=("synthetic_market",)))
            if any("options" in p for r in rows for p in r.get("schedule_specs",[r])):
                market = _market(ws,index,rows[0],saved[mode],cache_bytes=0)
                for row in rows:
                    _validate_strategy(row,market)
            trials.extend(rows)
        doc = dict(engine_version=sdk._engine.__version__,trials=trials,selections=selections,
                   sha256=_digest([trials,selections]))
        write_json(target,doc,limit=_LIMIT)
    return doc


def _windows(rows):
    return ((r["reset_day"],r["end_day"]) for r in rows)


def _link_inputs(index,incoming):
    # A zero-offset cycle can span a replay, a published snapshot and an
    # earlier trial. Only stored self entries denote the origin itself.
    from graphlib import TopologicalSorter
    graph = {}
    pending = list(incoming)
    for key in pending:
        if key in graph:
            continue
        parents = {p for p,_ in index.links.get(key,()) if p!=key}
        parents.update(p for p,_ in index._read(key)[0] if p!=key)
        parents.update(p for p,_ in incoming.get(key,()))
        graph[key] = parents
        pending.extend(parents-graph.keys())
    TopologicalSorter(graph).prepare()
    for key,parents in incoming.items():
        index.link(key,parents)


def _prepare(ws,path,books,skipped,limits):
    _, index = ws._inventory()
    doc = read_json(path,_LIMIT)
    if (not isinstance(doc,dict) or doc.keys()!={"engine_version","trials","selections","sha256"}
            or doc["engine_version"]!=sdk._engine.__version__ or not isinstance(doc["trials"],list)
            or not isinstance(doc["selections"],list) or _digest([doc["trials"],doc["selections"]])!=doc["sha256"]):
        raise ValueError("invalid trial file or engine version")
    jobs,seen = defaultdict(list),defaultdict(dict)
    lineage = defaultdict(list)
    for row in doc["trials"]:
        scope = row["scope"]
        dataset = row["dataset_sha256"]
        key = _key(row,scope)
        features = row["user_attested_features"]
        if (scope not in SCOPES or key in seen[dataset] or not _SHA.fullmatch(key[-1])
                or row.keys()-_FIELDS-{"skip_reason","returns_sha256"}
                or any(type(notes) is not list or any(type(w) is not str for w in notes)
                       for notes in (row["warnings"],row.get("market_warnings",[])))
                or not isinstance(features,list) or row["uses_external_features"] is not bool(features)
                or row["causal_scope"]["user_attested_features"] != features
                or row["causal_scope"]["upstream_pit_verified"] is not False
                or row["engine_version"]!=doc["engine_version"] or not _SHA.fullmatch(row["returns_sha256"])
                or row["skip_reason"]!=_skip(row)):
            raise ValueError("invalid or duplicate trial")
        _cv_bounds(row, scope)
        seen[dataset][key] = row
        if row.get("ancestors"):
            lineage[dataset].append(row)
        if "ancestor_edges" in row:
            edges = row["ancestor_edges"]
            if not isinstance(edges,list) or not edges or len(set(map(tuple,edges)))!=len(edges):
                raise ValueError("invalid or duplicate replay ancestor edge")
            origins = dict(_origins([row]))
            for child,parent,n in edges:
                if (child==parent or type(n) is not int or not 0<=n<=UNALIGNED
                        or origins[child]+n!=origins[parent] and max(origins[child]+n,origins[parent])<UNALIGNED):
                    raise ValueError("invalid replay ancestor offset")
                lineage[child].append(dict(ancestors=[(parent,n)]))
        if row["skip_reason"]:
            _validate_strategy(row)
            skipped[row["skip_reason"]] += 1
            continue
        jobs[dataset].append(row)
    # Skipped rows can link a destination ancestor to a seal. Resolve the combined
    # graph again at commit, since another Session can add edges during evaluation.
    incoming = {key:_origins(rows) for key,rows in lineage.items()}
    if incoming:
        _link_inputs(index,incoming)
    calendars = {}
    for dataset,group in jobs.items():
        market = _market(ws,index,group[0],incoming,calendars=calendars)
        book = books[dataset] = Session(market,workspace=ws.root)
        book._incoming = incoming
        book._guard(_windows(group))
        _verify_offsets(ws,index,book.market,calendars)
        for i,row in enumerate(group):
            book._check_current(row)
            if book._identity!=(dataset,row["universe_mask_hash"],row["price_mode"]):
                raise ValueError("different registered dataset or universe")
            group[i] = row,_validate_strategy(row,book.market)
    order, audits = _audits(doc["selections"],seen,limits)
    # Diagnose the original trial before provenance can fold market warnings
    # into its disclosures. Only the reconstructed execution is verified.
    errors = []
    for i,row in enumerate(doc["trials"]):
        if row["scope"]=="wf_oos":
            audit = audits[row["dataset_sha256"]][0]
            required = audit.oos.get(_key(row,"wf_oos"),())
            for note in required:
                if note not in row["warnings"]:
                    errors.append(dict(trial=i,message=f"missing walk-forward warning in input: {note}"))
                    row["warnings"].extend([note,"missing_oos_warning_restored"])
            if required and row.get("market_warnings"):
                row["market_warnings"] = [w for w in row["market_warnings"] if w not in required]
    return doc["trials"], jobs, calendars, order, audits, incoming, errors


def _audits(receipts,trials,limits):
    from ._selection import SelectionAudit
    from .validation import _integer
    for name,value in limits.items():
        _integer(value,0 if name=="max_pending_bytes" else 1,name)
    # A destination with no receipts still needs an explicit empty audit.
    order, groups = {}, {dataset:[] for dataset in trials}
    for r in receipts:
        key = _digest(r)
        dataset = r["dataset_sha256"]
        if key in order or dataset not in trials:
            raise ValueError("duplicate or unbound validation decision")
        order[key] = None
        groups[dataset].append((key,r))
    audits, executions = {}, 0
    for dataset,items in groups.items():
        audit = SelectionAudit((r for _,r in items),trials[dataset],**limits)
        executions += audit.executions
        if executions > limits["max_executions"]:
            raise ValueError(f"objective transcripts require max_executions >= {executions}")
        audits[dataset] = audit,items
    return order,audits


def _finish(books,order,audits):
    for dataset,(audit,items) in audits.items():
        for (key,r),plan,result in zip(items,audit.plans,audit.finish(),strict=True):
            if result["skip_reason"] == "exact_training_returns_unavailable":
                raise ValueError("increase max_pending_bytes to verify CV training pairs")
            # All referenced strategies may have run even though a Python
            # objective itself cannot be replayed. Retain that distinction.
            persisted = plan.keys <= audit.results
            if persisted:
                book = books[dataset]
                notes = provenance((book._rows[k] for k in sorted(plan.keys)),warnings=plan.warnings)["warnings"]
                capture(book,r,notes,replay=True)
            order[key] = dict(selection_id=key,method=r["method"],persisted=persisted,
                              verification_scope=result["verification_scope"],
                              **{k:result[k] for k in ("experiment_hash","audit_tier","verified","skip_reason")})


def _verify(result,row,schedule):
    # A continuous WF result discloses inputs of losing training
    # candidates too. The ordered decision checks that complete union.
    expected, declared = result["user_attested_features"], row["user_attested_features"]
    if (result["spec_hash"]!=row["spec_hash"] or _canonical(_stats(result))!=_canonical(_stats(row))
            or _cv_bounds(result, row["scope"]) != _cv_bounds(row, row["scope"])
            or (not set(expected)<=set(declared) if schedule else expected!=declared)
            or _returns_id(result)!=_returns_id(row) or not set(result.get("warnings",()))<=set(row["warnings"])):
        raise ValueError("recomputed trial identity, disclosures or returns mismatch")
    result.update(provenance([row,result]))


def _run(book,scope,batch,audit=None):
    schedule = scope=="wf_oos"
    if schedule:
        row,specs = batch[0]
        result = sdk._evaluate_prepared_schedule(book.market,specs,row["audit_tier"],detail=False)
        result.update(selection_hash=row["selection_hash"],experiment_hash=row["experiment_hash"],
                      source_experiment_hash=row["experiment_hash"])
        results = [result]
    else:
        specs = [spec for _,(spec,) in batch]
        results = sdk._evaluate_specs(book.market,specs,include_returns=True,
                                      bounds_count=len(specs) if scope == "cv_train" else 0)
    for result,(row,_) in zip(results,batch,strict=True):
        data = book.market.data
        if data._gaps:
            hidden = set(data.warnings[:len(data._gaps)]).difference(result.get("market_warnings",()))
            if hidden.intersection(row["warnings"]) or hidden.intersection(row.get("market_warnings",())):
                raise ValueError("trial notice outside the observable window")
        _verify(result,row,schedule)
    if audit is not None:
        audit.feed(scope,results)
        if schedule and _key(row,scope) not in audit.required:
            # A missing decision or a skipped search proves execution only.
            result["audit_tier"] = "EXTERNAL_MATRIX"
            sdk._disclose(result)
            result["warnings"].append("unlinked_validation_selection")
            result.update(provenance([result]))
    book._record(results,scope,specs=None if schedule else specs,schedule_specs=specs if schedule else None)


def _recorded(book,scope,trial_key):
    if book._workspace is None:
        raise ValueError("attribution replay requires a workspace")
    if not isinstance(scope,str) or scope not in SCOPES:
        raise ValueError("invalid research scope")
    if scope=="wf_oos":
        raise ValueError("continuous walk-forward attribution is not available")
    if not isinstance(trial_key,str) or not _SHA.fullmatch(trial_key):
        raise ValueError("invalid trial_key")
    # A session may contain unsaved work, or have compressed a different
    # representation locally. Only the persisted, verified source is eligible.
    with _catalog(book._workspace,bound=book.market,read_trial=book._read) as db:
        rows = [] if db is None else db.execute(
            "SELECT * FROM research_trials WHERE dataset=? AND universe=? AND price_mode=? "
            "AND scope=? AND trial_key=? LIMIT 2",(*book._identity,scope,trial_key)).fetchall()
        if len(rows)!=1:
            raise ValueError("expected one saved trial on this market and scope")
        row = book._read(rows[0])
    if reason := _skip(row):
        raise ValueError(reason)
    book._inherit([row])
    book._guard()  # Grouping and feature registration can examine the whole market.
    return row


def _source(row):
    from ._ui_data import _trial_id
    # Repeating the same trial can increase the count without changing its
    # disclosures or fidelity. Any other source change needs a fresh review.
    stamp = _signature({k:v for k,v in row.items() if k!="eval_count"}).hex()
    token = _trial_id([row["dataset_sha256"],row["universe_mask_hash"],row["price_mode"],*_key(row,row["scope"])])
    return dict(scope=row["scope"],trial_id=token,trial_key=row["spec_hash"],has_exact_returns="returns_bytes" in row,
                returns_sha256=_returns_id(row),verification_scope="recorded_execution",verified=True,
                source_sha256=stamp,upstream_pit_verified=False,source_lineage_verified=False)


def verify_attribution(result,row):
    from .session import _DETAIL, _consistent, _pack
    if row["scope"] == "cv_train":
        nav = result["nav_atoms"]
        result["cv_nav_atoms"] = [nav[-1], min(nav), max(nav)]
    _consistent(row,_pack(result.copy()) if "return_blocks" in row else result)
    _verify(result,row,False)
    # A rejected order or a margin call need not change the return path.
    # Require the complete execution summary before adding report fields.
    keys = result.keys() - _DETAIL - {"returns_bytes","warnings","market_warnings","causal_scope","wide_overflow"}
    if any(k not in row or result[k]!=row[k] for k in keys if not k.startswith("audit_") or k=="audit_tier"):
        raise ValueError("recomputed execution metrics mismatch")
    result.update(_source(row))


def check_attribution(book,result):
    """Recheck the registered source before publishing, including cached reports."""
    saved = _recorded(book,result["scope"],result["trial_key"])
    if any(result[k]!=v for k,v in _source(saved).items()):
        raise ValueError("recorded trial changed, repeat attribution")


def replay_attribution(book,scope,trial_key,options):
    from .attribution import _attribution
    if options.keys()-{"group_by","linking","option_risk","shocks","stress_grid"}:
        raise ValueError("recorded attribution does not accept execution overrides or cost scenarios")
    row = _recorded(book,scope,trial_key)
    return _attribution(None,book.market,None,row,**options)


def rerun_trials(workspace,path,**limits):
    ws = Workspace(workspace)
    books,skipped = {},Counter()
    try:
        with _workspace_lock(ws.root):
            trials, jobs, calendars, order, audits, incoming, errors = _prepare(ws,path,books,skipped,limits)
        for dataset,group in jobs.items():
            for scope,records in groupby(group,key=lambda job:job[0]["scope"]):
                # Bound exact-return buffers and keep each continuous ledger intact.
                while batch := list(islice(records,1 if scope=="wf_oos" else 64)):
                    try:
                        _run(books[dataset],scope,batch,audits[dataset][0])
                    except RuntimeError as exc:
                        i = getattr(exc,"trial_index",0 if len(batch)==1 else None)
                        trial = trials.index(batch[i][0]) if i is not None else None
                        return dict(executed=0,skipped=sum(skipped.values()),skipped_reasons=dict(skipped),
                                    errors=[dict(trial=trial,message=str(exc))])
        _finish(books,order,audits)
    except (KeyError,IndexError,TypeError,AttributeError,ArithmeticError,RecursionError) as exc:
        raise ValueError("invalid trial file") from exc
    # A previously unavailable ancestor can be registered while native work
    # runs without the directory lock. Recheck before publishing any result.
    with _workspace_lock(ws.root):
        if incoming or any(key not in calendars and shift<UNALIGNED
                           for book in books.values() for key,shift in book.market._parents):
            _, index = ws._inventory()
            if incoming:
                _link_inputs(index,incoming)
            for book in books.values():
                _verify_offsets(ws,index,book.market,calendars)
        Session._publish(list(books.values()))
    unlinked = Counter(r["scope"] for r in trials if r["scope"]!="full" and
                       _key(r,r["scope"]) not in audits[r["dataset_sha256"]][0].source)
    report = dict(executed=sum(map(len,jobs.values())),skipped=sum(skipped.values()),skipped_reasons=dict(skipped),
                  errors=errors,unlinked_validation_trials=dict(unlinked),upstream_pit_verified=False,source_lineage_verified=False)
    if order:
        report["selections"] = list(order.values())
    return report
