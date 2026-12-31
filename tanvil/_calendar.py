"""Calendar checks for registered, derived and newly connected datasets."""
from dataclasses import replace
import hashlib

from ._memory_db import UNALIGNED


def _aligned(axis, days, shift):
    """A later sync can extend the child past the last parent session."""
    import numpy as np
    overlap = axis[shift:shift+len(days)]
    return np.array_equal(overlap,days[:len(overlap)]) if len(overlap) else days[0]>axis[-1]


def _portable_offsets(parents,pending):
    pairs = ((k,UNALIGNED if k in pending else n) for k,n in parents)
    return tuple(sorted(pairs,key=lambda item:item[1]))


def ancestor(index,key,mode,days,n,budget,limits,active=None):
    item = active[key][0].data if active and key in active else None
    if any(other!=mode for _,other in index.files.get(key,())) or item is not None and item.price_mode!=mode:
        raise ValueError("snapshot ancestor price_mode mismatch")
    if n>=UNALIGNED:
        return None
    axis = index._axes.get(key,item.dates if item is not None else None)
    if axis is None and key in index.files:
        axis = index._axes[key] = index.calendar(key,mode,budget,limits)
    if axis is None:
        return None
    if not _aligned(axis,days,n):
        raise ValueError("snapshot ancestor calendar offset mismatch")
    return axis


def check_children(index,market,budget=None,limits=None,*,catalog=None,proposals=None):
    """Follow the reverse graph before publishing a newly available parent."""
    from .data import _Budget
    from ._holdout import _resolve
    from .session import _calendar_records, _origins
    key,mode = market.dataset_sha256,market.price_mode
    index._axes[key] = market.dates
    # The last missing fact can be an intermediate edge, long after
    # both endpoint calendars were registered. Check the proposed graph.
    changed = {}
    if proposals is None:
        changed[key] = False
        proposals = (*market._edges,*((key,p,n) for p,n in market._parents))
    for child,p,n in proposals:
        if child!=p and (p,n) not in index.links.get(child,()):
            index.link(child,((p,n),))
            if n<UNALIGNED:
                changed[child] = True
    if not changed:
        return
    reverse = {}
    for child,parents in index.links.items():
        for parent,n in parents:
            if child!=parent:
                reverse.setdefault(parent,[]).append((child,n))
    def descendants(parent):
        yield from reverse.get(parent,())
        if catalog is not None:
            where = "WHERE price_mode=? AND dataset!=? AND (instr(metadata,?) OR instr(metadata,?))"
            for row in _calendar_records(catalog,where,(mode,parent,parent,r'\u')):
                n = dict(_origins([row])).get(parent)
                if n is not None:
                    yield row["dataset_sha256"],n
    def axis(k):
        if k not in index._axes:
            index._axes[k] = index.calendar(k,mode,budget,limits)
        return index._axes[k]
    budget = budget or _Budget(limits)
    for start,linked in changed.items():
        offsets = _resolve(start,(),descendants)
        offsets.pop(key,None)  # checked in the forward direction on binding
        if not offsets:
            continue
        sources = index.resolve(start,catalog=catalog,mode=mode)[0] if linked else ()
        for child,n in offsets.items():
            if any(other!=mode for _,other in index.files.get(child,())):
                raise ValueError("snapshot ancestor price_mode mismatch")
            if n>=UNALIGNED:
                continue
            # A record for the very same calendar may predate the first
            # link. Find it by dataset, independently of the edge query.
            headers = set()
            if catalog is not None and child not in index.files:
                headers = {(r["dataset_first_day"],r["dataset_days"],r["calendar_sha256"])
                           for r in _calendar_records(catalog,"WHERE dataset=? AND price_mode=?",(child,mode))}
            if child not in index.files and not headers:
                continue
            for parent,shift in ((start,0),*sources):
                offset = shift+n
                if child==parent or offset>=UNALIGNED or parent!=key and parent not in index.files:
                    continue
                days = axis(parent)
                if child in index.files and not _aligned(days,axis(child),offset):
                    raise ValueError("registered ancestor calendar offset mismatch")
                for first,count,digest in headers:
                    overlap = days[offset:offset+count]
                    if ((overlap[0]!=first if len(overlap) else first<=days[-1]) or len(overlap)==count
                            and hashlib.sha256(overlap.astype("<i8",copy=False)).hexdigest()!=digest):
                        raise ValueError("registered ancestor calendar offset mismatch")


def portable(index,data,parents,budget,limits,catalog,local):
    pending,proof = check_calendar(index,data,parents,budget,limits,catalog=catalog,exporting=True)
    key = data.dataset_sha256
    offsets = dict(parents)
    # A first trial also records intermediate paths. It must not upgrade
    # an unproved shift just by saving one of those paths in a new study.
    # Refresh this market's own edges after an axis is actually matched.
    edges = [(child,p,UNALIGNED if p in pending else offsets.get(p,n) if child==key else n)
             for child,p,n in data._edges]
    if pending and local:
        # Sync exposes offsets in its own catalog. Retain a conservative
        # edge for a detached file or a session in another workspace.
        edges.extend((key,k,UNALIGNED) for k,_ in parents if k in pending)
    elif pending:
        parents = _portable_offsets(parents,pending)
    links = data._links(dict.fromkeys(edges),proof)
    if data._parents==parents and data._edges==links and data._coverage==links.coverage:
        return data
    result = replace(data,_parents=parents,_edges=links,limits=limits)
    result._checked_axes.update(data._checked_axes)
    return result


def _measured_spans(index,key,axis,existing=()):
    # Aliases share immutable dates, but a newly registered file may carry
    # additional coverage. Check the dates and ordered offsets of each one.
    from .data import _coverage
    spans = dict(existing)
    for encoded,declared in index._spans.get(key,()):
        for pair,size in _coverage(encoded,axis,declared)[1:]:
            spans[pair] = max(spans.get(pair,0),size)
    return spans


def check_calendar(index,data,parents,budget=None,limits=None,*,catalog=None,exporting=False):
    """Verify offsets added after assembly, before disclosing even a warning."""
    from .data import _Budget
    key = data.dataset_sha256
    known = budget.transient if budget is not None else None
    active = known.active if known else {}
    # Already checked direct inputs need no second read. A recorded
    # offset does not establish the extent of an absent ancestor.
    published = set(index._read(key)[0])
    matched = _measured_spans(index,key,data.dates,data._coverage[1:])
    if budget is not None:
        # Reuse precisely the offsets and immutable axes checked during
        # this import. A detached market's own declarations are not proof.
        published.update(budget.inputs.items())
        if budget.index is not None:
            index._axes.update(budget.index._axes)
    # Compare a newly available in-memory axis even when its digest was
    # already in the footer. Never cache an absent axis or a whole graph.
    missing,unproved = {},set()
    for p,n in parents:
        proof = (index.root,p,n,tuple(index.files.get(p,())))
        if proof not in data._checked_axes and ((p,n) not in published or p in index._axes
                                               or p not in index.files and p in active):
            budget = budget or _Budget(limits)
            axis = ancestor(index,p,data.price_mode,data.dates,n,budget,limits,active)
            if axis is not None:
                data._checked_axes[proof] = max(0,min(len(data.dates),len(axis)-n))
        if proof in data._checked_axes:
            if size:=data._checked_axes[proof]:
                matched[p,n] = max(matched.get((p,n),0),size)
            continue
        if n<UNALIGNED and p not in index.files and p not in index._axes and (
                (p,data.price_mode) in index.sealed or exporting):
            missing[p] = n
    # A seal may be registered by digest before its full calendar exists.
    # A short intermediate proves its own overlap, never the appended tail.
    if missing:
        shortest, direct = {}, {}
        for p,n in parents:
            if n>=UNALIGNED:
                continue
            upstream = index.resolve(p,catalog=catalog,mode=data.price_mode,transient=known)[0]
            coverage = None
            for k,shift in upstream:
                if missing.get(k)!=n+shift:
                    continue
                if coverage is None:
                    budget = budget or _Budget(limits)
                    axis = ancestor(index,p,data.price_mode,data.dates,n,budget,limits,active)
                    coverage = max(0,len(axis)-n) if axis is not None else matched.get((p,n),0)
                    measured = _measured_spans(index,p,axis) if axis is not None else {}
                size = coverage
                if (k,shift) in measured:
                    # The proof is relative to p. Intersect it with the
                    # child's dates before propagating this exact offset.
                    size = max(0,min(len(data.dates),measured[k,shift]-n))
                    if size:
                        pair = k,n+shift
                        matched[pair] = max(matched.get(pair,0),size)
                shortest[k] = min(shortest.get(k,size),size)
                # A measured sibling can prove more of this exact root and
                # offset. A longer descendant reached through another short
                # snapshot cannot vouch for the missing intermediate dates.
                if axis is not None and len(upstream)==1:
                    direct[k] = max(direct.get(k,0),size)
        for k,size in shortest.items():
            span = max(size,direct.get(k,0),matched.get((k,missing[k]),0))
            if span>=len(data.dates):
                continue
            if index.sealed.get((k,data.price_mode),0)>missing[k]+span:
                raise ValueError("sealed ancestor calendar unavailable beyond short snapshot")
            unproved.add(k)
    return unproved, (data.calendar_sha256,*matched.items()) if matched else ()
