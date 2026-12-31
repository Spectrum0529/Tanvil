"""Canonical local daily market panels. Monetary fields use USD 0.0001 atoms."""
from copy import deepcopy
import hashlib
import json
from collections.abc import Mapping
from types import MappingProxyType
from dataclasses import InitVar, dataclass, field, replace

import numpy as np


class DataError(ValueError):
    def __init__(self, code, reason, symbol=None, date=None, fix="Correct the input and retry"):
        self.code = code
        self.diagnostics = dict(code=code, error=reason, symbol=symbol,
                                date=str(date) if date is not None else None, fix=fix)
        super().__init__(json.dumps(self.diagnostics))


PANEL_LIMIT = 200_000_000
IMPORT_BYTES = 1 << 30


@dataclass(frozen=True)
class DataLimits:
    """Per-import overrides. Unset fields follow the current module defaults."""
    panel_cells: int | None = None
    import_bytes: int | None = None
    input_bytes: int | None = None
    max_files: int | None = None
    max_cols: int | None = None
    duckdb_memory_mb: int | None = None
    duckdb_threads: int | None = None

    def __post_init__(self):
        bounds = {"max_cols": (1, 4096), "duckdb_memory_mb": (16, 65536), "duckdb_threads": (1, 64)}
        for key, value in vars(self).items():
            low, high = bounds.get(key, (1, None))
            if value is not None and (type(value) is not int or value < low or high is not None and value > high):
                raise DataError("INVALID_POLICY", f"invalid data limit: {key}")


def _limit(limits, name, default):
    if limits is None:
        return default
    if not isinstance(limits, DataLimits):
        raise DataError("INVALID_POLICY", "expected DataLimits")
    value = getattr(limits, name)
    return default if value is None else value


def _input_limits(max_panel_cells, max_import_mb, max_input_mb, max_files):
    if all(v is None for v in (max_panel_cells, max_import_mb, max_input_mb, max_files)):
        return None

    def size(mb):
        if mb is None:
            return None
        if type(mb) is not int:
            raise DataError("INVALID_POLICY", "expected an integer size in MiB")
        return mb << 20

    return DataLimits(panel_cells=max_panel_cells, import_bytes=size(max_import_mb),
                      input_bytes=size(max_input_mb), max_files=max_files)


def _inherit_spans(spans,proof,shift,size):
    """Project verified source prefixes onto a retained slice of an input."""
    for (p,n),count in proof[1:]:
        if count>shift:
            pair = p,n+shift
            spans[pair] = max(spans.get(pair,0),min(size,count-shift))


class _Budget:
    """Cumulative logical allocation estimate. DuckDB has its own buffer limit."""
    def __init__(self, limits=None, *, transient=None, observed=None):
        self.remaining = _limit(limits, "import_bytes", IMPORT_BYTES)
        self.files = self.raw_bytes = self.expanded_bytes = 0
        self.companion = None
        self.floor_volume = False
        self.synthetic = False
        self.synthetic_map = False
        self.declared_raw = False
        self.parents = ()
        self.inputs = {}
        self.matches = {}
        self.workspace = self.index = None
        self.transient = transient
        self.observed = observed

    def observe(self,key,parents,marked,raw):
        """Stage input identities before transforms. Only successful requests update the session."""
        if self.observed is not None and (parents or marked or raw):
            links,synthetic,declared = self.observed.get(key,((),False,False))
            self.observed[key] = tuple(dict.fromkeys((*links,*parents))),marked or synthetic,raw or declared

    def publishing(self,market):
        if self.observed:
            self.observed.pop(market.dataset_sha256,None)
            self.transient.check_pending(self.observed,saving=True)

    @property
    def source_bytes(self):
        return max(self.raw_bytes,self.expanded_bytes)

    def selected(self, days, sources, *, same_calendar=False):
        """Keep declarations and offsets of snapshots contributing retained rows."""
        self.inputs = {}
        self.matches = {}
        for cols in sources:
            self.synthetic |= getattr(cols,"synthetic",False)
            self.declared_raw |= getattr(cols,"declared_raw",False)
            origin = getattr(cols,"origin",None)
            if origin is None:
                continue
            key,same_mode = origin
            if self.workspace is not None:
                if self.index is None:
                    from ._workspace import Workspace
                    _,self.index = Workspace(self.workspace)._inventory()
                # A copied snapshot may name registered parents before the child itself is known.
                parents = self.companion[3] if self.companion and self.companion[2]==key else ()
                cols.parents,synthetic,raw = self.index.resolve(key,parents,transient=self.transient)
                self.synthetic |= synthetic
                if raw and not same_mode:
                    raise DataError("INVALID_POLICY","price_mode conflicts with the registered declaration")
                self.declared_raw |= raw
            # A digest identifies a published interpretation. Only the explicit
            # price_mode declaration binds a raw file to that interpretation.
            if not same_mode:
                continue
            self.observe(key,getattr(cols,"parents",()),self.synthetic if same_calendar else cols.synthetic,
                         getattr(cols,"declared_raw",False))
            axis,shift,size = days,0,len(days)
            if not same_calendar:
                from ._memory_db import UNALIGNED
                axis = cols.axis if hasattr(cols,"axis") else np.unique(cols["date"]).astype("datetime64[D]").astype("i8")
                shift = int(axis.searchsorted(days[0]))
                size = min(len(days),len(axis)-shift)
                if not size or not np.array_equal(axis[shift:shift+size],days[:size]):
                    shift,size = UNALIGNED,0
            if size and hasattr(cols,"verified_spans"):
                self.matches[key,shift] = size
                _inherit_spans(self.matches,cols.verified_spans,shift,size)
                if self.index is not None:
                    self.index._axes[key] = axis
            self.inputs[key] = shift

    def bind(self,market,limits,*,derived=False):
        """Apply all session-local identities before a market can be published."""
        market = self._bind(market,limits,derived)
        if self.workspace is not None and self.index is None:
            # Query just this identity and its ancestors, without decoding
            # unrelated trials or materializing a workspace inventory.
            from ._workspace import _Sources, Workspace
            from .session import _catalog
            self.index = _Sources(Workspace(self.workspace).root)
            with _catalog(self.index.root,sources=self.index) as db:
                return self.index.portable(market,self,limits,catalog=db,derived=derived)
        # A live path can restore an exact local shift after a slice, chain or
        # overlay has deliberately downgraded it. Recheck the final union.
        if self.index is not None:
            market = self.index.portable(market,self,limits,derived=derived)
        return market

    def _bind(self,market,limits,derived):
        known = self.transient
        if known is None or not (known.links or known.marked or known.raw or market.dataset_sha256 in known.active):
            return market
        from ._workspace import _Sources, Workspace
        # An ordinary CSV can have a saved child identity whose intermediate
        # parent is linked to a root only by an earlier, unsaved MCP slice.
        if known.links and self.index is None:
            _,self.index = Workspace(known.root)._inventory()
        index = self.index or _Sources(known.root,catalog_only=True)
        key = market.dataset_sha256
        if self.workspace is not None:
            # Compare actual inputs before resolving the output digest. The
            # latter can already include an unrelated, cached derivation.
            known.active_parents(key,market._parents)
        parents,marked,raw = index.resolve(key,market._parents,transient=known,derived=derived)
        parents = known.active_parents(key,parents)
        mark = marked and "synthetic_market" not in market.warnings
        links = ((k,p,n) for k,_ in parents for p,n in known.links.get(k,()))
        edges = tuple(dict.fromkeys((*market._edges,*links)))
        if parents==market._parents and edges==market._edges and not mark and (not raw or market._declared_raw):
            return market
        notes = market.warnings+(("synthetic_market",) if mark else ())
        return replace(market,limits=limits,_parents=parents,_edges=market._links(edges),
                       warnings=notes,_declared_raw=raw or market._declared_raw)

    def derived(self, market, limits, workspace):
        """Apply session declarations to an attached chain or surface before publishing it."""
        if workspace is not None:
            self.workspace = workspace
        result = self.bind(market,limits,derived=True)
        if workspace is not None:
            from ._overlay import persist
            self.publishing(result)
            persist(workspace,result,limits)
        return result

    def reserve(self, size, phase):
        if size > self.remaining:
            raise DataError("MEMORY_LIMIT", f"market import budget exceeded during {phase}",
                            fix="Reduce rows, labels, columns or the date/symbol grid")
        self.remaining -= size


def _check_size(days, stocks, extras, static_extras=0, *, limits=None):
    if ((10 + extras) * days + static_extras) * stocks > _limit(limits, "panel_cells", PANEL_LIMIT):
        raise DataError("PANEL_LIMIT", "dense market exceeds panel limit")


def _frozen_size(array):
    array = np.asarray(array)
    if array.dtype.hasobject:
        width = max((len(str(x)) for x in array.flat if x is not None), default=1)
        return (16 + max(1, width) * 4) * array.size
    return array.nbytes


@dataclass(frozen=True, slots=True)
class _Array:
    shape: tuple
    dtype: np.dtype
    buffer: bytes

    def view(self):
        return np.ndarray(self.shape, dtype=_header_dtype(self.dtype), buffer=self.buffer)


def _header_dtype(dtype):
    # Built-in scalar dtypes are immutable. Structured field names and
    # user-supplied dtype metadata must belong to the individual header.
    return deepcopy(dtype) if dtype.fields is not None or dtype.metadata is not None else dtype


@dataclass(frozen=True, slots=True)
class _Columns(Mapping):
    columns: Mapping

    def __getitem__(self, name):
        return self.columns[name].view()

    def __iter__(self):
        return iter(self.columns)

    def __len__(self):
        return len(self.columns)

    def copy(self):
        return dict(self.items())

    def __or__(self, other):
        if isinstance(other, Mapping):
            return {**self, **other}
        return NotImplemented

    def __ror__(self, other):
        if isinstance(other, Mapping):
            return {**other, **self}
        return NotImplemented


def _label(value):
    if value is None or isinstance(value, (float, complex, np.inexact)) and not np.isfinite(value):
        return ""
    return str(value)


def _labels(array):
    return np.array([_label(x) for x in array.flat], dtype=str).reshape(array.shape)


def _unmasked_array(value):
    return type(value) is np.ndarray or isinstance(value, np.ndarray) and not np.ma.isMaskedArray(value)


def _freeze(value, valid=None):
    array = np.asarray(value)
    original = array.base
    if valid is not None:
        array = array.copy()
        kind = array.dtype.kind
        array[~valid] = np.nan if kind in "fc" else "" if kind in "OSU" else 0
        if kind in "SU":
            width = max(1, int(np.char.str_len(array).max(initial=0)))
            array = array.astype(f"{kind}{width}", copy=False)
    if array.dtype.hasobject:
        array = _labels(array)
    if type(array.base) is bytes and array.flags.c_contiguous and len(array.base) == array.nbytes:
        buffer = array.base
    else:
        buffer = array.tobytes()
        if type(original) is bytes and original == buffer:
            buffer = original
    return _Array(array.shape, _header_dtype(array.dtype), buffer)


class _Links(tuple):
    """Intermediate links and the prefix measured against each physical source."""
    def __new__(cls, links, coverage=()):
        result = super().__new__(cls,links)
        result.coverage = coverage
        return result


@dataclass(frozen=True)
class MarketData:
    dates: np.ndarray
    symbols: tuple
    open_atoms: np.ndarray
    high_atoms: np.ndarray
    low_atoms: np.ndarray
    close_atoms: np.ndarray
    volume: np.ndarray
    split_num: np.ndarray
    split_den: np.ndarray
    dividend_atoms: np.ndarray
    pay_days: np.ndarray
    in_universe: np.ndarray
    features: Mapping = field(default_factory=dict)
    price_mode: str = "raw"
    warnings: tuple = ()
    feature_validity: Mapping = field(default_factory=dict)
    vwap_atoms: np.ndarray | None = None
    delist_price_atoms: np.ndarray | None = None
    limits: InitVar[DataLimits | None] = None
    options: object = field(default=None, repr=False)
    _parents: tuple = field(default=(), repr=False)
    _gaps: tuple = field(default=(), repr=False)
    _declared_raw: bool = field(default=False, repr=False)
    _edges: tuple = field(default=(), repr=False, kw_only=True)
    # Proofs belong to this immutable calendar only. A replacement or slice
    # always starts empty, even when the other data buffers can be shared.
    _checked_axes: dict = field(init=False, repr=False, compare=False, default_factory=dict)
    dataset_sha256: str = field(init=False)
    universe_mask_hash: str = field(init=False)
    calendar_sha256: str = field(init=False)

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        return value.view() if isinstance(value, _Array) else value

    def _portable_parents(self, parents=None):
        """Apply unresolved edges even to explicit parents of a prepared market."""
        parents = self._parents if parents is None else parents
        if not self._edges:
            return parents
        from ._memory_db import UNALIGNED
        unknown = {p for child,p,n in self._edges if child == self.dataset_sha256 and n == UNALIGNED}
        if not unknown:
            return parents
        pairs = ((p,UNALIGNED if p in unknown else n) for p,n in parents)
        return tuple(sorted(pairs,key=lambda item:item[1]))

    @property
    def _coverage(self):
        proof = getattr(self._edges,"coverage",())
        return proof if proof and proof[0]==self.calendar_sha256 else ()

    def _links(self, links, extra=()):
        proof = self._coverage
        if extra and extra[0]==self.calendar_sha256:
            spans = dict(proof[1:])
            for pair,size in extra[1:]:
                spans[pair] = max(spans.get(pair,0),size)
            proof = (self.calendar_sha256,*spans.items())
        return _Links(links,proof)

    def _extends_coverage(self,matches):
        """An identical replacement may prove more days of an existing source."""
        prior = dict(self._coverage[1:])
        return any(pair[0]!=self.dataset_sha256 and size>prior.get(pair,0) for pair,size in matches.items())

    def _matches(self, days, shift=0, extra=()):
        """Carry only the prefix actually matched to each source, in child coordinates."""
        spans = dict(extra)
        if shift<len(self.dates):
            spans[self.dataset_sha256,shift] = min(len(days),len(self.dates)-shift)
            _inherit_spans(spans,self._coverage,shift,len(days))
        return (hashlib.sha256(days.astype("<i8",copy=False)).hexdigest(),*spans.items()) if spans else ()

    def _derived(self, parents=None, shift=0, end=None, *, matches=()):
        """Keep known intermediate edges. A sorted list of sources need not be a chain."""
        parents = self._portable_parents(parents)
        key = self.dataset_sha256
        inherited = {parent for _,parent,_ in self._edges}
        edges = tuple((key,p,n) for p,n in parents if p not in inherited)
        from ._memory_db import UNALIGNED
        return dict(_parents=((key,shift), *((p,min(UNALIGNED,n+shift)) for p,n in parents)),
                    _edges=_Links(self._edges+edges,self._matches(self.dates[shift:end],shift,matches)))

    def _notices(self, start=0, end=None, hidden=()):
        # Each generated gap depends on both quotes and intervening actions.
        if not self._gaps or not start and (end is None or end==len(self.dates)) and not hidden:
            return self.warnings, self._gaps
        notes, spans = [], []
        for note,(first,last) in zip(self.warnings,self._gaps):
            if first>=start and (end is None or last<end) and not any(a<=last and b>first for a,b in hidden):
                notes.append(note)
                spans.append((first-start,last-start))
        return (*notes,*self.warnings[len(self._gaps):]),tuple(spans)

    def __post_init__(self, limits):
        has_vwap = self.vwap_atoms is not None
        has_delist = self.delist_price_atoms is not None
        static = sum(np.shape(a) == (len(self.symbols),) for a in self.features.values())
        _check_size(len(self.dates), len(self.symbols), len(self.features) + int(has_vwap) + int(has_delist) - static,
                    static, limits=limits)
        object.__setattr__(self, "symbols", tuple(self.symbols))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        names = ("dates", "open_atoms", "high_atoms", "low_atoms", "close_atoms", "volume",
                 "split_num", "split_den", "dividend_atoms", "pay_days", "in_universe")
        if has_vwap:
            vwap = self.vwap_atoms
            if (not _unmasked_array(vwap) or vwap.dtype != "<i8"
                    or vwap.shape != (len(self.dates), len(self.symbols)) or (vwap < 0).any()):
                raise DataError("INVALID_OHLC", "vwap_atoms requires an unmasked nonnegative int64 panel")
            names += ("vwap_atoms",)
        if has_delist:
            events = self.delist_price_atoms
            if (not _unmasked_array(events) or events.dtype != "<i8"
                    or events.shape != (len(self.dates), len(self.symbols)) or (events < -1).any()):
                raise DataError("INVALID_ACTION", "delist_price_atoms requires an unmasked int64 panel >= -1")
            present = events >= 0
            if (np.count_nonzero(present, axis=0) > 1).any():
                raise DataError("DUPLICATE_DELIST", "only one delisting per security is allowed")
            for day, j in zip(*np.nonzero(present)):
                if (self.close_atoms[day+1:, j] > 0).any():
                    raise DataError("POST_DELIST_BAR", "quoted bar after delisting", self.symbols[j])
            del present
            names += ("delist_price_atoms",)
        arrays = [getattr(self, k) for k in names]
        budget = _Budget(limits)
        budget.reserve(2 * sum(map(_frozen_size, [*arrays, *self.features.values(),
                                                     *self.feature_validity.values()])), "snapshot")
        if any(type(a) is not np.ndarray and np.ma.is_masked(a) for a in (*arrays, *self.feature_validity.values())):
            raise DataError("INVALID_MASK", "core market arrays and validity masks require observed values")
        if set(self.feature_validity).difference(self.features):
            raise DataError("INVALID_FEATURE", "validity mask has no matching feature")
        features, validity = {}, {}
        for k, value in self.features.items():
            valid = self.feature_validity.get(k)
            if k in self.feature_validity and (np.shape(valid) != np.shape(value) or np.asarray(valid).dtype != np.bool_):
                raise DataError("INVALID_FEATURE", f"invalid validity mask for {k}")
            if type(value) is not np.ndarray and np.ma.is_masked(value):
                observed = ~np.ma.getmaskarray(value)
                valid = observed if valid is None else observed & valid
            valid = np.asarray(valid) if valid is not None and not np.all(valid) else None
            if valid is not None:
                validity[k] = _freeze(valid)
            features[k] = _freeze(value, valid)
        object.__setattr__(self, "features", _Columns(MappingProxyType(features)))
        object.__setattr__(self, "feature_validity", _Columns(MappingProxyType(validity)))
        digest = hashlib.sha256(json.dumps([self.symbols, self.price_mode]).encode())
        frozen = {key: _freeze(value) for key, value in zip(names, arrays)}
        for key, value in frozen.items():
            object.__setattr__(self, key, value)
        if self.price_mode == "adjusted":
            actions = (self.split_num != self.split_den) | (self.dividend_atoms > 0)
            if actions.any():
                t, j = divmod(int(actions.argmax()), len(self.symbols))
                raise _adjusted_error(self.symbols[j], np.datetime64(int(self.dates[t]), "D"))
        frozen.update({"feature:" + k: v for k, v in features.items()})
        frozen.update({"valid:" + k: v for k, v in validity.items()})
        for key, value in sorted(frozen.items()):
            digest.update(json.dumps([key, value.shape, str(value.dtype)]).encode())
            digest.update(value.buffer)
        if self.options is not None:
            self.options.bind(self, budget, digest, limits)
        object.__setattr__(self, "dataset_sha256", digest.hexdigest())
        object.__setattr__(self, "universe_mask_hash", hashlib.sha256(self.in_universe).hexdigest())
        days = np.asarray(self.dates, dtype="<i8")
        object.__setattr__(self, "calendar_sha256", hashlib.sha256(days).hexdigest())


def _adjusted_error(symbol, day):
    return DataError("ADJUSTED_WITH_ACTIONS", "adjusted prices include corporate actions", symbol, day,
                     "Use raw prices with actions or remove actions from adjusted data")


ALIASES = {"timestamp":"date","datetime":"date","ticker":"symbol","security_id":"symbol",
           "divcash":"cash_dividend","splitfactor":"split_ratio","dividend":"cash_dividend"}
CORE = set("date symbol open high low close volume".split())
OPTIONAL = set("cash_dividend split_ratio pay_date in_universe vwap delist_price".split())


def canonical(s):
    s = str(s).strip().lstrip("\ufeff").strip().lower()
    return ALIASES.get(s,s)


MONEY_COLUMNS = ("open", "high", "low", "close")
SPLIT_SCALE = 1_000_000_000


def _filled(array, value):
    if np.ma.isMaskedArray(array) and value is None:
        data = array.data.astype(object)
        data[np.ma.getmaskarray(array)] = None
        return data
    return np.ma.filled(array, value)


def _lineage(aux, price_mode):
    from ._local_json import decode_json
    from ._memory_db import _edge, _ancestors
    edge = decode_json(aux.get(b"tanvil.lineage",b"null"))
    if not isinstance(edge,list) or len(edge) not in (4,5):
        raise ValueError("missing snapshot lineage")
    if edge[1]!=price_mode:
        raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot price_mode mismatch")
    parent = _edge(*edge)
    return _ancestors(edge[0],lambda k: parent if k==edge[0] else None)


def _coverage_hash(calendar,parents,spans):
    # Bind each measured span to the exact dates, parent and offset. A mere
    # trial length or an offset inferred later cannot establish coverage.
    return hashlib.sha256(json.dumps((calendar,parents,spans),separators=(",",":")).encode()).hexdigest()


def _coverage(encoded,days,parents):
    from ._local_json import decode_json
    from ._memory_db import UNALIGNED
    calendar = hashlib.sha256(days.astype("<i8",copy=False)).hexdigest()
    value = decode_json(encoded)
    def valid(span,parent):
        return span is None or (isinstance(span,list) and len(span)==2 and type(span[0]) is type(span[1]) is int
                                and 0<=span[0]<UNALIGNED and parent[1] in (span[0],UNALIGNED)
                                and 0<span[1]<=len(days))
    if not (isinstance(value,list) and len(value)==2 and isinstance(value[1],list)
            and len(value[1])==len(parents) and all(map(valid,value[1],parents))
            and value[0]==_coverage_hash(calendar,parents,value[1])):
        raise DataError("CORRUPT_WORKSPACE_ARTIFACT","snapshot calendar coverage mismatch")
    return (calendar,*(((p,s[0]),s[1]) for (p,_),s in zip(parents,value[1]) if s))


def load(source, *, price_mode="raw", dedup="error", workspace=None, limits=None, synthetic=False,
         has_header=True, columns=None, compact_static_features=False,
         symbol_map=None, unmapped_symbol="keep", option_manifest=None, option_quotes=None,
         volume_rounding="error", clip_closes=False):
    if (option_manifest is None)!=(option_quotes is None):
        raise ValueError("provide option_manifest and option_quotes together")
    if option_manifest is None and clip_closes is not False:
        raise ValueError("clip_closes requires option inputs")
    from ._panels import _load
    budget = _Budget(limits)
    budget.workspace = workspace
    market = _load(source,budget,price_mode=price_mode,dedup=dedup,limits=limits,synthetic=synthetic,
                   workspace=workspace if option_manifest is None else None,
                   has_header=has_header,columns=columns,compact_static_features=compact_static_features,
                   symbol_map=symbol_map,unmapped_symbol=unmapped_symbol,volume_rounding=volume_rounding)
    if option_manifest is None:
        return market
    from ._option_io import remaining
    from .options import with_options
    return with_options(market,option_manifest,option_quotes,limits=remaining(limits,budget),
                        workspace=workspace,clip_closes=clip_closes)


def demo_market(stocks=300, years=8, seed=42, *, limits=None):
    from .demo import generate
    return generate(stocks, years, seed, limits=limits)
