"""Offline row reconciliation after validation by the ordinary import pipeline."""
import os
from dataclasses import replace

import numpy as np

from . import staging
from .data import DataError, MarketData, _Budget, _limit, _Links
from ._panels import _assemble, _panels
from ._workspace import Workspace, _path


def sync(workspace, source, *, dataset_sha256, on_overlap="error", dedup="error", limits=None):
    """Append or replace local bars, returning an immutable, content-addressed dataset."""
    ws = Workspace(workspace)
    if isinstance(source, (str, os.PathLike)):
        source = _path(source)
    return reconcile(ws, source, dataset_sha256, on_overlap, dedup, limits=limits)


def reconcile(ws, source, dataset_sha256, on_overlap, dedup, *, limits=None):
    if on_overlap not in ("error", "keep_existing", "keep_new") or dedup not in ("error", "keep_last"):
        raise DataError("INVALID_POLICY", "unknown on_overlap or dedup policy")
    from ._holdout import check_holdout, registered_inputs
    from ._memory_db import UNALIGNED, _merge_shift
    budget = _Budget(limits)
    _,index = ws._inventory()
    path, mode, wanted = ws._dataset(dataset_sha256,index=index,budget=budget)
    check_holdout(ws.root, wanted, mode, None, message="cannot sync a dataset with a sealed holdout lock")
    counts = {}

    def select(order, duplicate, symbols, dates):
        # Stable order puts the unique baseline key before any incoming copies.
        # Reject source duplicates independently, even for keep_existing.
        incoming = order >= baseline
        repeated = duplicate & incoming
        if dedup == "error" and repeated.any():
            i = order[repeated.argmax()]
            raise DataError("DUPLICATE_BAR", "duplicate source bar", symbols[i], dates[i])
        shared = duplicate & ~incoming
        overlaps = int(shared.sum())
        if overlaps and on_overlap == "error":
            i = order[shared.argmax()]
            raise DataError("OVERLAPPING_BAR", "source overlaps baseline", symbols[i], dates[i])
        replaced = overlaps if on_overlap == "keep_new" else 0
        counts.update(added_rows=len(order)-baseline-int(duplicate.sum()),
                      replaced_rows=replaced, unchanged_rows=baseline-replaced)
        if on_overlap == "keep_existing" and overlaps:
            # After source dedup the next member of each pair is the new row.
            compact = order[~repeated]
            old = shared[~repeated]
            discard = old.copy()
            discard[1:] = old[:-1]
            discard[0] = False
            return compact[~discard]
        return order[~duplicate]

    phase = "read"
    try:
        old = list(staging.read_sources(path, adjusted=mode=="adjusted", budget=budget, limits=limits))
        base, _ = _assemble(old, mode, "error", False, budget, limits=limits)
        if base.dataset_sha256 != wanted:
            raise ValueError("workspace dataset_sha256 mismatch")
        baseline = sum(len(invalid) for _,invalid,_ in old)
        budget.workspace = ws.root
        budget.index = index
        index._axes[wanted] = base.dates
        new = list(staging.read_sources(source, adjusted=mode=="adjusted", budget=budget, limits=limits, combining=True))
        if budget.companion and b"tanvil.options" in budget.companion[1]:
            raise ValueError("sync expects underlying bars, not a second option snapshot")
        inputs = {}
        if isinstance(source,os.PathLike):
            for item in registered_inputs(ws,source.absolute()):
                if item["price_mode"]!=mode:
                    raise ValueError("snapshot price_mode mismatch")
                inputs[item["dataset_sha256"]] = 0
        if budget.companion:
            _,_,child,parents = budget.companion
            inputs[child] = 0
            inputs.update(parents)
        for key in inputs:
            check_holdout(ws.root,key,mode,None)
        if not any(len(invalid) for _,invalid,_ in new):
            raise DataError("EMPTY_DATASET", "empty dataset")
        if len(set().union(*(cols for cols,_,_ in old+new))) > _limit(limits, "max_cols", staging.MAX_COLS):
            raise DataError("INVALID_COLUMN", "too many distinct input columns")
        # Bind inputs before freezing the panel. Replacing a complete MarketData
        # just to attach lineage would hash every price and feature a second time.
        args, optional, saved = _panels(old+new,mode,dedup,base.options is None,budget,select,limits,False)
        days,symbols = args[:2]
        def shift(axis):
            return 0 if np.array_equal(days[:len(axis)],axis) else UNALIGNED
        offset = shift(base.dates)
        optional["_edges"] = _Links((),base._matches(days,offset,budget.matches))
        parents = {key:min(UNALIGNED,n+offset) for key,n in ((wanted,0),*base._parents)}
        if budget.companion and (counts["added_rows"] or counts["replaced_rows"]):
            offset = shift(new[0][0].axis)
            for key,n in inputs.items():
                parents[key] = _merge_shift(parents.get(key,UNALIGNED),min(UNALIGNED,n+offset))
        for key,n in budget.inputs.items():
            parents[key] = _merge_shift(parents.get(key,UNALIGNED),n)
        if base.options is not None:
            from ._option_io import extend
            optional["options"] = extend(base,days,symbols)
        ordered = tuple(sorted(parents.items(),key=lambda p:p[1]))
        market = MarketData(*args,**optional,_parents=ordered,limits=limits)
        del args,optional
        if market.options is not None and (surface:=market.options.surface):
            last = np.datetime64(int(base.dates[-1]),"D")
            if (counts["added_rows"] or counts["replaced_rows"]) and any(
                    (cols["date"]<=last).any() or cols.keys() & surface.names for cols,_,_ in new):
                market = surface.refresh(market,limits)
        changed = market.dataset_sha256 != wanted
        # Identical replacement bars can still introduce a new sealed source.
        # Compare declarations only after removing the output's own identity.
        if market.dataset_sha256 in parents:
            origins = tuple(p for p in ordered if p[0]!=market.dataset_sha256)
            same = (origins,market.warnings,market._declared_raw)==(base._parents,base.warnings,base._declared_raw)
            if not changed and (not counts["replaced_rows"] or same and not base._extends_coverage(budget.matches)):
                market = base
            else:
                market = replace(market,_parents=origins,limits=limits)
        if market is not base:
            from ._overlay import persist
            market = index.portable(market,budget,limits,local=True)
            phase = "save"
            persist(ws.root,market,limits,budget,columns=saved)
        elif market._parents:
            market = index.portable(market,budget,limits,local=True)
        return dict(base_dataset_sha256=wanted, dataset_sha256=market.dataset_sha256, price_mode=mode,
                    changed=changed, **counts, days=len(market.dates), stocks=len(market.symbols),
                    warnings=list(market.warnings), market=market)
    except (DataError, ValueError):
        raise
    except Exception as exc:
        code = "WORKSPACE_SAVE" if phase == "save" else "INVALID_PATH" if isinstance(exc,OSError) else "INVALID_SOURCE"
        raise DataError(code, str(exc)) from exc
