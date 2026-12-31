"""Align local feature columns with an immutable market without widening its axes."""
from collections.abc import Sequence
from dataclasses import replace

import numpy as np

from .data import CORE, OPTIONAL, SPLIT_SCALE, DataError, MarketData, _Budget, _check_size, _filled, _label, canonical
from ._panels import _numeric_feature
from .sdk import Market
from ._workspace import Workspace


def _selected(features, sources):
    if features is None:
        keys = sources - {"date","symbol"}
    else:
        if (not isinstance(features, Sequence) or isinstance(features, (str,bytes,bytearray))
                or not all(isinstance(k,str) and canonical(k) for k in features)):
            raise DataError("INVALID_POLICY", "features must be a sequence of names")
        keys = set(map(canonical, features))
    if reserved := keys & (CORE | OPTIONAL):
        raise DataError("RESERVED_COLUMN", f"reserved market columns {sorted(reserved)}")
    if missing := keys - sources:
        raise DataError("MISSING_COLUMN", f"missing features {sorted(missing)}")
    return sorted(keys)


def _coordinates(m, batches, daily, dedup):
    # Resolve duplicates across all files, including rows outside the market.
    symbols = np.concatenate([cols["symbol"] for cols,_,_ in batches]).astype(object,copy=False)
    days = np.zeros(len(symbols),dtype="<i8")
    if daily:
        dates = np.concatenate([_filled(cols["date"], np.datetime64("NaT","D")).astype("datetime64[D]")
                                for cols,_,_ in batches])
        if np.isnat(dates).any():
            raise DataError("INVALID_FEATURE", "missing overlay date")
        days = dates.astype("<i8")
    order = np.lexsort((symbols,days))
    hidden = next((c.hidden_days for c,_,_ in batches if hasattr(c,"hidden_days")),None)
    if hidden is not None:
        # A legal prefix keeps the complete source calendar for lineage, never hidden diagnostics.
        if len(batches)>1 or np.isin(m.dates,hidden).any():
            raise ValueError("overlay source overlaps sealed holdout")
        order = order[~np.isin(days[order],hidden)]
        if not len(order):
            raise ValueError("overlay source overlaps sealed holdout")
    left, right = order[:-1], order[1:]
    duplicates = (symbols[left] == symbols[right]) & (days[left] == days[right])
    if duplicates.any() and dedup == "error":
        i = order[duplicates.argmax()]
        raise DataError("DUPLICATE_FEATURE", "duplicate overlay key",symbols[i], dates[i] if daily else None)
    order = order[~np.r_[duplicates,False]]
    stocks = {s:i for i,s in enumerate(m.symbols)}
    stock = np.fromiter((stocks.get(s,-1) for s in symbols[order]), dtype=np.intp, count=len(order))
    unknown = sorted(set(symbols[order[stock < 0]]))
    unmatched_dates = []
    if daily:
        calendar = {int(day):i for i,day in enumerate(m.dates)}
        time = np.fromiter((calendar.get(d,-1) for d in days[order]), dtype=np.intp, count=len(order))
        unmatched_dates = np.unique(dates[order[time < 0]])
        match = (stock >= 0) & (time >= 0)
        cells = time[match]*len(stocks) + stock[match]
        if hidden is not None and not len(cells):
            raise ValueError("overlay source overlaps sealed holdout")
    else:
        match = stock >= 0
        cells = stock[match]
    info = dict(matched_rows=len(cells),unmatched_rows=len(order)-len(cells),
                unmatched_symbols_count=len(unknown),unmatched_symbols_sample=unknown[:20],
                unmatched_dates_count=len(unmatched_dates),unmatched_dates_sample=list(map(str,unmatched_dates[:20])))
    return order[match],cells,info,order


def _empty_csv_feature(name, column, order):
    # Only a completely unmatched CSV has to infer a physical type without
    # observations. Check integer bounds before mixed values can round to float.
    sample = []
    for index in order:
        value = column[index]
        if value is None or not str(value).strip():
            continue
        try:
            integer = int(value)
        except ValueError:
            pass
        else:
            if not -2**63 <= integer < 2**63:
                return None
        sample.append(value)
    if not sample:
        return None
    try:
        parsed = _numeric_feature(name, np.asarray(sample, dtype=object), {"O"}, False, True)
    except DataError:
        return None
    if parsed is not None:
        return parsed[0][:0], parsed[1][:0], *parsed[2:]


def _feature(batches, retained, name, order, cells, shape, budget, deduplicated):
    kinds = {cols[name].dtype.kind for cols,_,_ in retained if name in cols}
    labels = name == "display_ticker" or any(name in text for _,_,text in retained)
    physical = {cols[name].dtype.kind for cols,_,_ in batches if name in cols}
    parts = [np.asarray(_filled(cols[name],None), dtype=object if len(physical)>1 else None)
             if name in cols else np.full(len(invalid),None) for cols,invalid,_ in batches]
    # A discarded duplicate or an unknown symbol must not affect parsing.
    column = np.concatenate(parts)
    values = column[order]
    if not len(order) and kinds == {"O"} and not labels:
        parsed = _empty_csv_feature(name, column, deduplicated)
    else:
        parsed = _numeric_feature(name,values,kinds,labels,True)
    valid = np.zeros(shape,dtype=bool)
    if parsed is None:
        selected = [_label(x) for x in values]
        width = max(1,max(map(len,selected),default=1))
        budget.reserve(8*width*valid.size, "categorical panel and snapshot")
        panel = np.full(shape,"",dtype=f"U{width}")
        panel.flat[cells] = selected
        valid.flat[cells] = panel.flat[cells] != ""
    else:
        numbers, observed, fill, integer = parsed
        panel = np.full(shape,fill,dtype=numbers.dtype)
        panel.flat[cells] = numbers
        valid.flat[cells] = observed
        if integer and not valid.all():
            return panel, valid
    # Daily strings and floats carry their own empty sentinel. Static
    # columns retain the stock validity mask encoded by the Parquet reader.
    return panel, valid if len(shape)==1 and not valid.all() else None


def _observed(m, key):
    values = m.features[key]
    if key in m.feature_validity:
        return m.feature_validity[key]
    if values.dtype.kind in "fc":
        return ~np.isnan(values)
    if values.dtype.kind in "SU":
        return values != ""
    return np.ones(values.shape,dtype=bool)


def _coverage(m, names, hidden=()):
    quoted = m.close_atoms > 0
    for a,b in hidden:
        quoted[max(a,0):b] = False
    total = int(quoted.sum())
    by_symbol = quoted.sum(axis=0)
    result = {}
    for key in names:
        valid = _observed(m,key)
        static = valid.ndim == 1
        observed = int(valid.sum())
        count = int(by_symbol[valid].sum()) if static else int(np.count_nonzero(quoted & valid))
        result[key] = dict(kind="static" if static else "daily", observed_cells=observed,total_cells=valid.size,
                           coverage=observed/valid.size if valid.size else 0.,
                           quoted_observed_cells=count, quoted_total_cells=total,
                           quoted_coverage=count/total if total else 0.)
    return result


def _feature_edges(m, columns, budget, limits):
    """Resolve only contributing rows, retaining the coordinates of each source."""
    tagged = {cols.origin[0]:cols for cols in columns if hasattr(cols,"origin")}
    if not tagged or budget.workspace is None:
        budget.selected(m.dates,columns)
        return ()
    from ._memory_db import UNALIGNED
    from ._calendar import _aligned, ancestor
    index = budget.index or Workspace(budget.workspace)._inventory()[1]
    active = budget.transient.active if budget.transient else None
    for key,cols in tagged.items():
        index.link(key,getattr(cols,"parents",()))
    budget.index = index
    budget.selected(m.dates,columns)
    edges = []
    for key,cols in tagged.items():
        if key not in budget.inputs or not cols.parents:
            continue
        days = cols.axis
        shift = budget.inputs[key]
        for parent,n in cols.parents:
            if not n and (key,0) in index.resolve(parent)[0]:
                raise ValueError("cyclic snapshot lineage")
            axis = ancestor(index,parent,m.price_mode,days,n,budget,limits,active)
            # Each ancestor can prove its own tail. Keep the path through
            # the short source conservative if any tail is unproved.
            offset = min(UNALIGNED,n+shift)
            if offset<UNALIGNED:
                aligned = m.dates[-1]<=days[-1] if axis is None else _aligned(axis,m.dates,offset)
                if not aligned:
                    offset = budget.inputs[key] = UNALIGNED
            elif axis is not None and m.dates[0]<days[0]:
                # The short source starts inside the target. Only the actual
                # ancestor can prove the earlier sessions and the whole tail.
                start = int(axis.searchsorted(m.dates[0]))
                end = start+len(m.dates)
                if start<n<end<=len(axis) and np.array_equal(axis[start:end],m.dates):
                    offset = start
                    budget.matches[parent,start] = len(m.dates)
            edges.append(((key,parent,n),(parent,offset)))
    return tuple(edges)


def _align(m, batches, features, conflict, dedup, budget, limits):
    batches = [row for row in batches if len(row[1])]
    if not batches:
        raise DataError("EMPTY_DATASET", "empty overlay")
    daily = "date" in batches[0][0]
    if any(("date" in cols) != daily for cols,_,_ in batches):
        raise DataError("INVALID_FEATURE", "cannot mix daily and static sources")
    keys = _selected(features, set().union(*(cols for cols,_,_ in batches)))
    if budget.companion and (not keys or batches[0][0].static_features.intersection(keys)):
        raise DataError("INVALID_SOURCE","select only daily features from a lineage snapshot")
    if "display_ticker" not in keys and any(getattr(cols,"auto_display",False) for cols,_,_ in batches):
        keys = sorted([*keys,"display_ticker"])
    overlap = sorted(set(keys).intersection(m.features))
    if conflict == "error" and overlap:
        raise DataError("FEATURE_CONFLICT", f"existing features {overlap}")
    skipped = overlap if conflict == "keep_existing" else []
    write = [k for k in keys if k not in skipped]
    shape = m.close_atoms.shape if daily else (len(m.symbols),)
    retained = {k:v for k,v in m.features.items() if k not in write}
    validity = {k:v for k,v in m.feature_validity.items() if k not in write}
    static = sum(v.ndim==1 for v in retained.values()) + (0 if daily else len(write))
    dynamic = len(retained)+len(write)-static+int(m.vwap_atoms is not None)+int(m.delist_price_atoms is not None)
    _check_size(*m.close_atoms.shape,dynamic,static,limits=limits)
    budget.reserve(sum(len(row[1]) for row in batches)*len(write)*96, "feature assembly")
    budget.reserve(len(write)*24*int(np.prod(shape)), "dense panel")
    order,cells,info,deduplicated = _coordinates(m,batches,daily,dedup)
    boundaries = np.cumsum([len(invalid) for _,invalid,_ in batches])[:-1]
    included = np.unique(np.searchsorted(boundaries, order, side="right"))
    sources = [batches[i] for i in included] if len(order) else batches
    edges = ()
    if write and len(order):
        columns = [cols for cols,_,_ in sources if cols.keys() & write]
        edges = _feature_edges(m,columns,budget,limits)
    for name in write:
        retained[name], mask = _feature(batches,sources,name,order,cells,shape,budget,deduplicated)
        if mask is not None:
            validity[name] = mask
    warnings = list(m.warnings)
    if (budget.synthetic or budget.synthetic_map) and write and len(order) and "synthetic_market" not in warnings:
        warnings.append("synthetic_market")
    if not len(order):
        warnings.append("overlay_zero_matched_rows")
    info.update(added_features=sorted(set(keys)-set(m.features)),
                replaced_features=overlap if conflict=="replace" else [],
                skipped_features=skipped,warnings=warnings)
    return retained,validity,keys,info,edges


def _rows(m, budget):
    from . import storage
    # Reduce before multiplying so exactness does not depend on int64 overflow.
    num,den = m.split_num,m.split_den
    if (den <= 0).any() or (num <= 0).any():
        raise DataError("UNPERSISTABLE_SPLIT_RATIO","expected positive split operands")
    divisor = np.gcd(num,den)
    reduced_den = den // divisor
    scale = SPLIT_SCALE // reduced_den
    if (SPLIT_SCALE % reduced_den).any() or (num // divisor > (10**18-1)//np.maximum(scale,1)).any():
        raise DataError("UNPERSISTABLE_SPLIT_RATIO","split is not exactly representable as DECIMAL(18,9)")
    present = (m.close_atoms>0) | (num!=den) | (m.dividend_atoms>0)
    if m.delist_price_atoms is not None:
        present |= m.delist_price_atoms >= 0
    # Validate retained values too. Skipped input columns never enter m.
    for name,panel in m.features.items():
        if panel.ndim == 2 and np.any(_observed(m,name) & ~present):
            raise DataError("UNPERSISTABLE_OVERLAY_CELL", f"{name} has a value outside bars or actions")
    budget.reserve(int(present.sum())*(160+24*len(m.features)), "workspace columns")
    storage._check_overlay(m, present)
    t,j = np.nonzero(present)
    pay = m.pay_days[t,j]
    cols = storage.OverlayRows(date=m.dates[t].astype("datetime64[D]"),symbol=np.asarray(m.symbols,object)[j],
                open=m.open_atoms[t,j],high=m.high_atoms[t,j],low=m.low_atoms[t,j],close=m.close_atoms[t,j],
                volume=m.volume[t,j],split_ratio=(num[t,j]//divisor[t,j])*scale[t,j],
                cash_dividend=m.dividend_atoms[t,j],in_universe=m.in_universe[t,j],
                pay_date=np.where(pay==-1,np.datetime64("NaT","D"),pay.astype("datetime64[D]")))
    if m.vwap_atoms is not None:
        cols["vwap"] = m.vwap_atoms[t,j]
    if m.delist_price_atoms is not None:
        cols["delist_price"] = m.delist_price_atoms[t,j]
    for name,panel in m.features.items():
        if canonical(name) in CORE | OPTIONAL:
            raise DataError("RESERVED_COLUMN", f"cannot persist feature {name}")
        if panel.dtype.kind == "U":
            budget.reserve(2 * len(j) * panel.itemsize, "workspace labels")
        idx = j if panel.ndim==1 else (t,j)
        values = panel[idx]
        if name in m.feature_validity:
            values = np.ma.array(values,mask=~m.feature_validity[name][idx])
        cols[name] = values
    return cols


def overlay_features(market, source, *, features=None, on_conflict="error", dedup="error",
                     symbol_map=None, unmapped_symbol="keep", workspace=None, limits=None,
                     has_header=True, columns=None):
    """Join auxiliary data to existing coordinates, preserving immutable bar buffers."""
    return _apply_overlay(market,source,features=features,on_conflict=on_conflict,dedup=dedup,symbol_map=symbol_map,
                          unmapped_symbol=unmapped_symbol,workspace=workspace,limits=limits,has_header=has_header,columns=columns)


def _check_origin(known,roots,parent,data):
    """Check a derivation against the live origin before binding or publishing it."""
    from ._memory_db import UNALIGNED
    key = data.dataset_sha256
    # The output may omit its own digest when the original file supplied
    # a replacement column. Check the unmodified input graph for a cycle.
    if key != parent and any(p == key for p,_ in known.active[parent][0]._parents):
        raise ValueError("cyclic snapshot lineage")
    if key not in roots:
        return
    old,mode,start,_ = roots[key]
    prior = dict(known.active[key][0]._parents)
    if mode == data.price_mode and start == (0 if old == key else prior.get(old)):
        if old in (key,roots[parent][0]):
            return
        # A reopened composite lists the farthest ancestor last. It may
        # belong to a feature input. Keep both identities and require a
        # matching intermediate path for an already precise clock.
        current = dict(data._parents)
        if parent in prior and old in current:
            if start == UNALIGNED or any(p == old and prior.get(k) == start-n for k,p,n in data._edges):
                return
            # A short source can prove the prefix. If it starts later, the
            # root itself must cover the entire target at this exact offset.
            if current[old]==start:
                matched = dict(data._coverage[1:])
                full = matched.get((old,start))==len(data.dates)
                if any(p==old and prior.get(k)==UNALIGNED
                       and ((k,start-n) in matched or full and start<n<start+len(data.dates))
                       for k,p,n in data._edges):
                    return
    raise ValueError("conflicting origins for the same market")


def _apply_overlay(market,source,*,features=None,on_conflict="error",dedup="error",symbol_map=None,
                   unmapped_symbol="keep",workspace=None,limits=None,has_header=True,columns=None,agent_root=None,transient=None):
    from . import staging
    from ._symbols import resolve
    m = market.data if isinstance(market,Market) else market
    if not isinstance(m,MarketData):
        raise TypeError("market must be MarketData or a prepared Market")
    if on_conflict not in ("error","keep_existing","replace") or dedup not in ("error","keep_last"):
        raise DataError("INVALID_POLICY", "unknown conflict or dedup policy")
    known, roots, observed = transient or (None,None,None)
    budget = _Budget(limits,transient=known,observed=observed)
    try:
        batches = staging.read_sources(source,kind="features",adjusted=m.price_mode=="adjusted",budget=budget,limits=limits,
                                       has_header=has_header,columns=columns,mapped=symbol_map is not None)
        mapped = resolve(batches,symbol_map,unmapped_symbol,limits,budget,
                         add_display="display_ticker" not in m.features)
        budget.workspace = agent_root or workspace
        merged,validity,keys,info,edges = _align(m,mapped,features,on_conflict,dedup,budget,limits)
        chain = m.options
        if chain is not None and chain.surface and info["replaced_features"]:
            names = tuple(k for k in chain.surface.names if k not in info["replaced_features"])
            chain = replace(chain,surface=chain.surface._replace(names=names) if names else None)
        origins = m._derived(market._parents,matches=budget.matches)
        if budget.inputs:
            from .session import _origins
            if edges:
                links = origins["_edges"]
                added,parents = zip(*edges)
                origins["_edges"] = m._links(dict.fromkeys((*links,*added)),links.coverage)
                origins["_parents"] += parents
            origins["_parents"] = _origins([dict(ancestors=origins["_parents"])],budget.inputs.items())
        result = replace(m,options=chain,features=merged,feature_validity=validity,warnings=info["warnings"],limits=limits,
                         _declared_raw=m._declared_raw or budget.declared_raw,**origins)
        del merged,validity
    except DataError:
        raise
    except Exception as exc:
        raise DataError("INVALID_PATH" if isinstance(exc,OSError) else "INVALID_SOURCE",str(exc)) from exc
    changed = result.dataset_sha256 != m.dataset_sha256
    extended = not changed and m._extends_coverage(budget.matches)
    if (changed and any(p==result.dataset_sha256 for p,_ in market._parents)
            or edges and any(p==result.dataset_sha256 for _,p,_ in result._edges)):
        raise DataError("INVALID_SOURCE","cyclic snapshot lineage")
    if not changed or result.dataset_sha256 in budget.inputs:
        parents = tuple(p for p in result._parents if p[0]!=result.dataset_sha256)
        if not changed and not extended and (m._parents,m.warnings,m._declared_raw)==(parents,result.warnings,result._declared_raw):
            result = m
        else:
            result = replace(result,limits=limits,_parents=parents)
    if known is not None:
        _check_origin(known,roots,m.dataset_sha256,result)
    result = budget.bind(result,limits,derived=changed)
    info["warnings"] = list(result.warnings)
    if workspace is not None and (changed or extended or result._parents!=market._parents or result._declared_raw!=m._declared_raw
                                  or "synthetic_market" in result.warnings and "synthetic_market" not in m.warnings):
        # Owners can prepare stock-only features on a sealed dataset. The child inherits its locks.
        budget.publishing(result)
        persist(workspace,result,limits,budget,guarded=agent_root is not None or result.options is not None)
    return dict(base_dataset_sha256=m.dataset_sha256,dataset_sha256=result.dataset_sha256,
                market=result,changed=changed,coverage_by_feature=_coverage(result,keys),**info)


def persist(workspace,data,limits,budget=None,*,guarded=True,columns=None):
    """Keep even unsaved ancestors and recheck the entire window under the publication lock."""
    from . import storage
    from ._memory_db import overlay_lineage
    ws = Workspace(workspace)
    ws._before_save()
    if data.options is not None:
        from .sdk import prepare_market
        prepare_market(data,cache_bytes=0)
    if not data._parents:
        # A disclosure-only upgrade keeps its identity and cannot become its own parent.
        from ._workspace import _workspace_lock
        from ._holdout import check_holdout
        with _workspace_lock(ws.root,create=True):
            check_holdout(ws.root,data.dataset_sha256,data.price_mode,None)
            rows = columns if columns is not None else dict(_rows(data,budget or _Budget(limits)))
            storage.save(ws.root,data,rows,budget,limits=limits)
        return
    parents = data._portable_parents()
    parent,shift = parents[-1]
    edge = (data.dataset_sha256,data.price_mode,parent,shift)
    if len(parents)>1:
        edge += (parents[:-1],)
    rows = _rows(data,budget or _Budget(limits)) if columns is None else storage.OverlayRows(columns)
    rows.lineage = edge
    try:
        with overlay_lineage(ws,edge,market=data if guarded else None):
            if limits is None:
                storage.save(ws.root,data,rows,budget)
            else:
                storage.save(ws.root,data,rows,budget,limits=limits)
    except DataError:
        raise
    except Exception as exc:
        raise DataError("WORKSPACE_SAVE",str(exc)) from exc
