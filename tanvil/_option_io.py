"""Checked option inputs and content-addressed companions to workspace bars."""
from dataclasses import replace
import hashlib
import os
import re

import numpy as np

from . import staging
from ._local_json import decode_json, read_json
from ._workspace import _inspect, _path
from .data import DataError, DataLimits, PANEL_LIMIT, _Budget, _limit
from .options import _Chain, _Contract, _Terms, _Surface, _FIELDS


def inputs(contracts,quotes,options,limits):
    budget = _Budget(limits)
    if isinstance(contracts,(str,os.PathLike)):
        path = _path(contracts).absolute()
        cap = min(_limit(limits,"input_bytes",staging.LIMIT),budget.remaining)
        manifest = read_json(path,cap)
        if not isinstance(manifest,dict) or set(manifest)-{"contracts",*options}:
            raise ValueError("invalid option manifest")
        contracts = manifest.pop("contracts",None)
        for key,value in manifest.items():
            if options[key]:
                raise ValueError("duplicate option manifest field")
            options[key] = value
        size = path.stat().st_size
        budget.reserve(size, "option manifest")
        if isinstance(quotes,(str,os.PathLike)):
            count = _limit(limits,"max_files",staging.MAX_FILES)
            if count<2 or size>=cap:
                raise ValueError("option source limit exceeded")
            limits = replace(limits or DataLimits(),max_files=count-1,input_bytes=cap-size)
    if not isinstance(contracts,(list,tuple)):
        raise ValueError("expected a list of option contracts")
    if not isinstance(quotes,(str,os.PathLike)):
        return contracts,quotes,False
    ids = {c["id"]:i for i,c in enumerate(contracts)}
    blocks = []
    cells = _limit(limits,"panel_cells",PANEL_LIMIT)
    for cols,_,_ in staging.read_sources(quotes,kind="options",budget=budget,limits=limits):
        if not {"date","contract","at",*_FIELDS[3:7]}<=cols.keys() or cols.keys()-{"date",*_FIELDS}:
            raise ValueError("invalid quote columns")
        n = len(cols["date"])
        cells -= n
        if cells<0 or any(np.ma.is_masked(v) for v in cols.values()) or np.isnat(cols["date"]).any():
            raise ValueError("option quote limit exceeded or null input")
        budget.reserve(72*n,"option quotes")
        block = np.empty((n,9),dtype="<i8")
        block[:,0] = cols["date"].astype("datetime64[D]").astype("i8")
        block[:,1] = np.fromiter((ids[x] for x in cols["contract"]),dtype="<i8",count=n)
        for i,key in enumerate(_FIELDS[1:],2):
            block[:,i] = cols.get(key,cols["at"] if key=="available_at" else 0)
        blocks.append(block)
    if not blocks:
        raise ValueError("empty option input")
    if len(blocks)>1:
        budget.reserve(sum(x.nbytes for x in blocks),"combined option quotes")
    return contracts,blocks[0] if len(blocks)==1 else np.concatenate(blocks),budget.synthetic


def remaining(limits,budget):
    files = _limit(limits,"max_files",staging.MAX_FILES)-budget.files
    size = _limit(limits,"input_bytes",staging.LIMIT)-budget.source_bytes
    if min(files,size,budget.remaining)<1:
        raise ValueError("combined import limit exceeded")
    return replace(limits or DataLimits(),max_files=files,input_bytes=size,import_bytes=budget.remaining)


def restore(source,aux,budget,limits):
    key = aux[b"tanvil.options"].decode("ascii")
    if not re.fullmatch("[a-f0-9]{64}",key):
        raise ValueError("invalid option companion digest")
    path = source.with_name(key+".chain")
    info = _inspect(path)
    if not info or info.st_size>remaining(limits,budget).input_bytes:
        raise ValueError("missing option companion or input limit exceeded")
    budget.reserve(info.st_size,"option companion")
    budget.files += 1
    budget.raw_bytes += info.st_size
    budget.expanded_bytes += info.st_size
    with path.open("rb") as stream:
        st = os.fstat(stream.fileno())
        if st.st_nlink!=1 or not os.path.samestat(info,st):
            raise ValueError("option companion changed")
        prefix = stream.read(8)
        length = int.from_bytes(prefix,"little")
        if len(prefix)!=8 or length>info.st_size-8 or (info.st_size-length-8)//64>_limit(limits,"panel_cells",PANEL_LIMIT):
            raise ValueError("corrupt or oversized option companion")
        budget.reserve(5*length,"option metadata")
        header,body = stream.read(length),stream.read(info.st_size-length-7)
        digest = hashlib.sha256(prefix)
        digest.update(header)
        digest.update(body)
        if len(header)+len(body)+8!=info.st_size or digest.hexdigest()!=key:
            raise ValueError("option companion SHA-256 mismatch")
    def freeze(x):
        return tuple(map(freeze,x)) if type(x) is list else x
    try:
        contracts,offsets,ends,curves,dividends,spot = freeze(decode_json(header))
        cs = tuple(_Contract(*x)._replace(terms=tuple(_Terms(*t) for t in x[-2])) for x in contracts)
        surface = _Surface(*freeze(decode_json(aux[b"tanvil.surface"]))) if b"tanvil.surface" in aux else None
        return _Chain(cs,offsets,body,ends,curves,dividends,spot,surface)
    except (KeyError,TypeError,ValueError,IndexError,RecursionError) as exc:
        raise DataError("CORRUPT_WORKSPACE_ARTIFACT","invalid option companion") from exc


def extend(old,dates,symbols):
    if not np.array_equal(dates[:len(old.dates)],old.dates):
        raise ValueError("rebuild the option snapshot for a changed historical calendar")
    chain = old.options
    n = len(dates)-len(old.dates)
    by_name = {name:i for i,name in enumerate(symbols)}
    def align(panel):
        positions = dict(zip(old.symbols,panel))
        return tuple(positions.get(name,()) for name in symbols)
    cs = tuple(c._replace(underlying=by_name[old.symbols[c.underlying]]) for c in chain.contracts)
    if recipe := chain.surface:
        f = dict(recipe.filters)
        if (j:=f["underlying"]) is not None:
            f["underlying"] = by_name[old.symbols[j]]
            chain = replace(chain,surface=recipe._replace(filters=tuple(f.items())))
    return replace(chain,contracts=cs,offsets=chain.offsets+(chain.offsets[-1],)*n,
        closes=chain.closes+(57600,)*n,curves=align(chain.curves),dividends=align(chain.dividends),
        stock_quotes=align(chain.stock_quotes))
