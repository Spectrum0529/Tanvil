"""Prepare immutable US-equity panels and evaluate close-to-next-open strategies."""
from __future__ import annotations

from dataclasses import dataclass, field
from collections import namedtuple
from collections.abc import Mapping
from functools import cache, lru_cache
import hashlib
import json
import os
import weakref

import numpy as np

from . import _engine, _margin
from ._numeric import _finite, _integer
from .report import _causal_scope
from .expr import compile_factor, _compile



@dataclass(frozen=True)
class Market:
    data: object
    handle: object
    _formulas: tuple = field(default=(), repr=False)
    _parents: tuple = field(default=(), repr=False)

    def _guard(self, root, windows=None, **options):
        if root is None:
            return
        # Check even after opening a Session. A dangling link must reach the
        # regular workspace checks and an ephemeral slice retains its offsets.
        try:
            (root / "memory.sqlite3").lstat()
        except FileNotFoundError:
            if not options.get("incoming"):
                return
            # Replays must retain combined lineage even before the first seal.
            options["require_memory"] = False
        from ._holdout import _check_existing
        if windows is None:
            windows = [(0, len(self.data.dates))]
        return _check_existing(root, self.data.dataset_sha256, self.data.price_mode, windows,
                               parents=self._parents, **options)

    def _factor(self, expression):
        return _compile(expression, self._formulas) if self._formulas else compile_factor(expression)

    def _bind(self, root):
        if root is None:
            return self
        from ._workspace import _formula_snapshot
        definitions = _formula_snapshot(root)
        return self if definitions == self._formulas else Market(self.data, self.handle, definitions, self._parents)


def _physical_memory():
    if os.name == "nt":
        import ctypes

        class Memory(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("physical", ctypes.c_uint64), ("remaining", ctypes.c_uint64 * 6)]

        status = Memory()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.physical or None
    else:
        try:
            size, pages = os.sysconf("SC_PAGE_SIZE"), os.sysconf("SC_PHYS_PAGES")
            if size > 0 and pages > 0:
                return size * pages
        except (ValueError, OSError):
            pass
    return None


def _memory_budget(fraction=.15):
    physical = _physical_memory()
    return min(512 << 20, int(physical * fraction)) if physical else 64 << 20


def prepare_market(data, *, cache_bytes=None, allow_large_cache=False, lazy_features=False):
    if type(allow_large_cache) is not bool or type(lazy_features) is not bool:
        raise ValueError("allow_large_cache and lazy_features must be booleans")
    if cache_bytes is not None and (type(cache_bytes) is not int or cache_bytes < 0):
        raise ValueError("cache_bytes must be a nonnegative integer")
    if isinstance(data, Market):
        return data
    if allow_large_cache and cache_bytes is not None:
        physical = _physical_memory()
        limit = min(cache_bytes, physical // 2 if physical else 512 << 20)
    else:
        limit = _memory_budget()
        if cache_bytes is not None:
            limit = min(limit, cache_bytes)
    identity = [data.dataset_sha256, data.universe_mask_hash, data.price_mode,
                hashlib.sha256(b"causal-hfq-v2/raw-filters-v2").hexdigest()]
    return Market(data, _engine.prepare_market(data, limit, json.dumps(identity), lazy_features),
                  _parents=data._portable_parents())


def resolve_strategy(strategy, rules):
    """Apply candidate overrides to shared execution and signal rules."""
    if not isinstance(strategy, (dict, Mapping)):  # Check the common dict before the abstract base class.
        return {**rules, "factor": strategy}
    result = {**rules, **strategy}
    if rules and ("top_pct" in result or "bottom_pct" in result):
        for count, pct in zip(("top_k", "bottom_k"), _margin.PERCENTAGES):
            if count in strategy and pct not in strategy:
                result.pop(pct, None)
            elif strategy.get(pct) is not None and count not in strategy:
                result.pop(count, None)
    return result


def _snapshot_options(strategy, resolved):
    # Only these nested controls can change before deferred execution.
    if "legs" in resolved:
        from .options import _legs
        strategy["legs"] = tuple(_legs(resolved["legs"]))
    if isinstance(resolved.get("units"), dict):
        strategy["units"] = dict(resolved["units"])


def _candidates(strategies, rules):
    batch = []
    for item in strategies:
        row = resolve_strategy(item, rules)
        _snapshot_options(row, row)
        batch.append(row)
    return batch


class _Spec(namedtuple("_Job", "code reset matrix target k rules tier start end text options")):
    """Native job arguments, with the Python-only identity kept out of the ABI."""

    @property
    def input_sha256(self):
        return self.digest.split(":", 2)[1]

    def identified(self, digest, lookback=0):
        self.digest, self.lookback = digest, lookback
        return self

    def window(self, start, end, reset, *, trim=False):
        matrix = self.matrix.window(start, end) if trim and self.matrix is not None else self.matrix
        job = self._replace(reset=reset, matrix=matrix, start=start, end=end)
        return job.identified(self.digest, self.lookback)


@dataclass
class _Snapshot:
    source: object
    handle: object
    digest: str
    checked: int = 0


class _TrialSnapshots(dict):
    """Keep the first native copy only while its source can be reused."""

    def __init__(self, batch_size):
        super().__init__()
        self.strong_slots = batch_size

    def track(self, source):
        key, owner = id(source), weakref.ref(self)

        def release(ref):
            cache = owner()
            if cache is not None:
                cache.pop(key, None)

        try:
            return weakref.ref(source, release)
        except TypeError:
            if self.strong_slots <= 0:
                raise ValueError("use NumPy arrays for dynamic matrices beyond batch_size distinct lists/tuples") from None
            self.strong_slots -= 1
            return source


def _snapshot(data, source, target, snapshots, margin=False):
    key = id(source)
    if key not in snapshots:
        identity = snapshots.track(source) if isinstance(snapshots, _TrialSnapshots) else source
        from ._numeric import _float_input
        matrix = np.array(_float_input(source, allow_missing=not target), dtype="<f8", order="C", copy=True)
        if matrix.shape != (len(data.dates), len(data.symbols)):
            raise ValueError("external matrix must match market (dates, symbols)")
        snapshots[key] = _Snapshot(identity, _engine.prepare_matrix(matrix),
                                   "matrix:" + hashlib.sha256(matrix).hexdigest())
    snap = snapshots[key]
    bit = 2 if margin else 1
    if target and not snap.checked & bit:
        if not snap.handle.valid_weights(margin):
            if margin:
                raise ValueError("margin weights must be finite with absolute sum at most ten")
            raise ValueError("long-only weights must be finite, nonnegative and sum to at most one")
        snap.checked |= bit
    return snap.handle, snap.digest


def _freeze_submission(m, strategy, rules, snapshots):
    resolved = resolve_strategy(strategy, rules)
    _snapshot_options(strategy, resolved)
    target = resolved.get("target_weights")
    signal = resolved.get("signal")
    if target is not None or signal is not None:
        if target is not None and signal is not None:
            raise ValueError("provide either target_weights or signal")
        _snapshot(m.data, target if target is not None else signal, target is not None, snapshots,
                  resolved.get("initial_margin_bps") is not None)


def _bounded_integer(key, value, low, high):
    return _integer(value, low, key, high)


def _percentage(key, value):
    if isinstance(value, np.generic) and value.dtype.kind in "iuf":
        value = value.item()
    if (type(value) not in (int, float) or not 0 < value <= 100 or round(float(value)*100)/100 != float(value)):
        raise ValueError(f"{key} must be 0.01..100 percentage points with at most two decimals")
    return round(float(value)*100)


def _execution_rules(rules, k, target):
    mode = rules.pop("delist_mode", "explicit")
    if not isinstance(mode, str) or mode not in ("explicit", "haircut", "off"):
        raise ValueError("delist_mode must be explicit, haircut or off")
    for key in rules.keys() & _margin.OPTIONAL:
        if rules[key] is None:
            del rules[key]
    if mode == "haircut":
        if "delist_haircut_bps" not in rules:
            raise ValueError("delist_mode=haircut requires delist_haircut_bps")
        rules.setdefault("delist_stale_days", 20)
        rules["delist_mode"] = 1
    elif "delist_haircut_bps" in rules or "delist_stale_days" in rules:
        raise ValueError("haircut controls require delist_mode=haircut")
    elif mode == "off":
        rules["delist_mode"] = 2
    if "execution_price" in rules:
        mode = rules.pop("execution_price")
        if not isinstance(mode, str) or mode not in ("open", "close", "vwap"):
            raise ValueError("execution_price must be open, close or vwap")
        if mode != "open":
            rules["execution_price"] = 1 if mode == "close" else 2
    if "weighting" in rules or "vol_window" in rules:
        mode = rules.pop("weighting", "equal")
        if not isinstance(mode, str) or mode not in _margin.WEIGHTING:
            raise ValueError("weighting must be equal, inv_vol, rank or zscore")
        if target and (mode != "equal" or "vol_window" in rules):
            raise ValueError("inv_vol, rank, zscore and vol_window cannot be used with target_weights")
        if mode != "equal":
            rules["weighting"] = _margin.WEIGHTING.index(mode)
        if mode == "inv_vol":
            rules.setdefault("vol_window", 20)
        elif "vol_window" in rules:
            raise ValueError("vol_window requires inv_vol weighting")
    for key in _margin.PERCENTAGES:
        v = rules.pop(key, None)
        if v is not None:
            if target:
                raise ValueError("percentage selection cannot be used with target_weights")
            rules[key] = _percentage(key, v)
    for key, value in rules.items():
        bounds = _margin.CONTROLS.get(key)
        if bounds:
            rules[key] = _bounded_integer(key, value, *bounds)
        elif key in _margin.SWITCHES:
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        elif key not in _margin.PERCENTAGES and key not in ("delist_mode", "execution_price", "weighting"):
            # Only the enumerations and percentages encoded above can remain.
            raise ValueError(f"unknown market rule {key!r}")
    if "impact_vol_window" in rules:
        if rules.get("impact_bps", 0) <= 0:
            raise ValueError("impact_vol_window requires positive impact_bps")
        rules.setdefault("impact_vol_fallback_bps", 200)
    elif "impact_vol_fallback_bps" in rules:
        raise ValueError("impact_vol_fallback_bps requires impact_vol_window")
    if rules.get("target_vol_bps") is not None:
        rules.setdefault("target_vol_window", 20)
        rules.setdefault("target_vol_max_scale_bps", 10_000)
    elif "target_vol_window" in rules or "target_vol_max_scale_bps" in rules:
        raise ValueError("target_vol_window and target_vol_max_scale_bps require target_vol_bps")
    if rules.get("limit_offset_bps") is not None and (rules.get("execution_price") or rules.get("carry_unfilled_days")):
        raise ValueError("limit_offset_bps requires execution_price=open and no carry")
    if rules.get("carry_unfilled_days") and rules.get("max_participation_bps") is None:
        raise ValueError("carry_unfilled_days requires max_participation_bps")
    if "short_buffer_k" in rules and rules["short_buffer_k"] == rules.get("bottom_k", 0):
        del rules["short_buffer_k"]
    if "buffer_k" in rules:
        if target:
            raise ValueError("buffer_k cannot be used with target_weights")
        if rules["buffer_k"] < k:
            raise ValueError("buffer_k must be at least top_k")
        if rules["buffer_k"] == k:
            del rules["buffer_k"]


def _account(rules, k, target):
    percentage = rules.get("top_pct") is not None
    if k and percentage:
        raise ValueError("choose top_pct or top_k")
    if not k and not percentage and not target and (not rules.get("initial_margin_bps") or rules.get("buffer_k") is not None):
        raise ValueError("top_k must be positive for cash or buffered long positions")
    if not rules:
        return {}
    text = {}
    for name in _margin.FEATURES:
        column = rules.pop(name, None)
        if column is not None:
            if not isinstance(column, str) or not column:
                raise ValueError(f"{name} requires a nonempty feature name")
            text[name] = str.__str__(column)
    if rules:
        _execution_rules(rules, k, target)
    return text


def _option_digest(options, factor):
    # Bind symbols and contract names, so a catalog can verify the strategy without an open chain.
    raw = json.dumps([options, factor.digest if factor else None], sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _spec(m, strategy, defaults, snapshots=None):
    rules = resolve_strategy(strategy, defaults)
    options = None
    if "legs" in rules:
        from .options import _strategy, describe
        options = _strategy(m, rules)
    factor = rules.pop("factor", "momentum(20)")
    signal = rules.pop("signal", None)
    weights = rules.pop("target_weights", None)
    percentage = rules.get("top_pct") is not None
    k = _bounded_integer("top_k", rules.pop("top_k", 0 if percentage else 1 if options else 10), 0, _margin.USIZE_MAX)
    length = len(m.data.dates)
    start = _bounded_integer("start_day", rules.pop("start_day", 0), 0, length-1)
    end = rules.pop("end_day", None)
    end = length if end is None else _bounded_integer("end_day", end, start+1, length)
    reset = _bounded_integer("reset_day", rules.pop("reset_day", 0), 0, start)
    target = weights is not None
    expected = None
    if "expected_factor_digest" in rules:
        expected = rules.pop("expected_factor_digest")
        if type(expected) is not str or signal is not None or target:
            raise ValueError("expected_factor_digest requires a factor and a string digest")
    text = _account(rules, k, target)
    matrix, code, lookback = None, [], 0
    if signal is not None or target:
        if target and signal is not None:
            raise ValueError("provide either target_weights or signal")
        if target:
            k = 1  # Target weights bypass ranking.
        tier = "EXTERNAL_MATRIX"
        matrix, digest = _snapshot(m.data, weights if target else signal, target,
                                   {} if snapshots is None else snapshots, "initial_margin_bps" in rules)
        if options is not None:
            digest += ":" + _option_digest(describe(m.data,options),None)
    else:
        tier = "VERIFIED_CAUSAL" if m.data.price_mode == "raw" else "SINGLE_SERIES_ADJUSTED"
        compiled = m._factor(factor) if options is None or options["underlying"] is None else None
        if expected is not None and (compiled is None or expected != compiled.digest):
            raise ValueError("expected_factor_digest does not match the compiled factor")
        if compiled:
            code, lookback = compiled.code, compiled.lookback
        digest = compiled.digest if options is None else _option_digest(describe(m.data, options), compiled)
    if options and options["beta_window"]:
        lookback = max(lookback,options["beta_window"])
    if rules:
        lookback = max(lookback, rules.get("vol_window", 0), rules.get("impact_vol_window", 0))
    return _Spec(code=code, reset=reset, matrix=matrix, target=target, k=k, rules=rules, tier=tier,
                 start=start, end=end, text=text, options=options).identified(digest, lookback)


def _batch_metadata(data):
    dates = data.dates
    return cache(lambda i: str(np.datetime64(int(dates[i]), "D"))), _fingerprinter(
        data.dataset_sha256,data.universe_mask_hash,data.price_mode,data.calendar_sha256)


@lru_cache(16)
def _fingerprinter(dataset, universe, mode, calendar):
    canonical = json.JSONEncoder(sort_keys=True, separators=(",", ":")).encode
    prefix = canonical([dataset,universe,mode,_engine.__version__,calendar])[:-1]
    config_json = lru_cache(256)(lambda keys, values: canonical(dict(zip(keys, values, strict=True))))

    def fingerprint(values, config, schedule):
        # Concatenate canonical JSON array fields without re-encoding common rules.
        fields = canonical(values)[1:-1]
        suffix = "null" if schedule is None else canonical(schedule)
        rules = config_json(tuple(config), tuple(config.values()))
        return hashlib.sha256(f"{prefix},{fields},{rules},{suffix}]".encode()).hexdigest()

    return fingerprint


def _feature_names(code, columns=()):
    return sorted({name for op, name in code if op in ("feature", "cs_neutralize")}.union(columns))


def _disclose(result):
    if result["audit_tier"] == "EXTERNAL_MATRIX":
        result.setdefault("warnings", []).append("external_matrix_history_and_signal_timing_are_unverified")
    if result["user_attested_features"]:
        result.setdefault("warnings", []).append("upstream_feature_timing_unverified")
    return result


def _rebase(m, name, reset):
    chain = m.data.options
    return reset and chain is not None and chain.surface and name in chain.surface.names


def _stage_group(m, name, pending, reset):
    if _rebase(m, name, reset):
        return
    if ("group", name) not in pending and not m.handle.has_group(name):
        from .attribution import _groups
        codes, labels = _groups(m.data, name)
        if codes is None or codes.shape not in ((len(m.data.symbols),), m.data.close_atoms.shape):
            raise ValueError(f"missing or invalid group feature {name!r}")
        pending["group", name] = m.handle.register_group, codes.tobytes(), len(labels)


def _stage_code(m, code, pending, reset=0):
    for op, name in code:
        if op == "cs_neutralize":
            _stage_group(m, name, pending, reset)
        elif op == "feature" and (op, name) not in pending and not m.handle.has_feature(name):
            values = m.data.features.get(name)
            if values is None or values.dtype.kind not in "iufb":
                raise ValueError(f"unknown operator or feature: {op} {name}")
            if values.shape not in ((len(m.data.symbols),), m.data.close_atoms.shape):
                raise ValueError("invalid market array shape or stride")
            pending[op, name] = m.handle.register_feature, values, m.data.feature_validity.get(name)


def _commit_columns(pending):
    for (_, name), (register, *args) in pending.items():
        register(name, *args)


def _register(m, code):
    pending = {}
    _stage_code(m, code, pending)
    _commit_columns(pending)
    return code


def _check_config(m, spec):
    if spec.rules or spec.text or spec.options is not None or not spec.k:
        return _engine.effective_rules(spec.rules, spec.text, top_k=spec.k, target=spec.target,
            has_vwap=m is None or m.data.vwap_atoms is not None, options=spec.options)


def _register_specs(m, specs):
    # Validate the entire request before mutating the shared Prepared handle.
    pending = {}
    for spec in specs:
        _stage_columns(m, spec, pending)
    if pending:
        for spec in specs:
            _check_config(m,spec)
        _commit_columns(pending)


def _stage_columns(m, spec, pending):
    _stage_code(m, spec.code, pending, spec.reset)
    text = spec.text
    if not text:
        return
    if "group_feature" in text:
        _stage_group(m, text["group_feature"], pending, spec.reset)
    name = text.get("borrow_rate_feature")
    if name is not None and ("borrow", name) not in pending and not m.handle.has_borrow(name):
        panel = _integer_panel(m.data, "borrow_rate_feature", name, "<i4", 50_000, " bps")
        pending["borrow", name] = m.handle.register_borrow, panel
    name = text.get("spread_feature")
    if name is not None and ("spread", name) not in pending and not m.handle.has_spread(name):
        panel = _integer_panel(m.data, "spread_feature", name, "<i4", 19_998)
        pending["spread", name] = m.handle.register_spread, panel
    name = text.get("volume_feature")
    if name is not None and ("volume", name) not in pending and not m.handle.has_volume(name):
        panel = _integer_panel(m.data, "volume_feature", name, "<i8", 2**63-1)
        pending["volume", name] = m.handle.register_volume, panel


def _integer_panel(data, key, name, dtype, maximum, unit=""):
    source = data.features.get(name)
    if source is None or source.dtype.kind not in "iu" or source.shape not in (
            (len(data.symbols),), data.close_atoms.shape):
        raise ValueError(f"{key} requires a static or daily integer feature")
    mask = data.feature_validity.get(name)
    values = source if mask is None else source[mask]
    # Compare as Python integers before narrowing unsigned inputs.
    if values.size and (int(values.min()) < 0 or int(values.max()) > maximum):
        raise ValueError(f"{key} must be in 0..{maximum}{unit}")
    if mask is None:
        return source.astype(dtype, copy=False).tobytes()
    panel = np.full(source.shape, -1, dtype=dtype)
    panel[mask] = values
    return panel.tobytes()


def _identity(specs, segments):
    if segments is None:
        s, = specs
        return (s.reset, s.start, s.end, s.digest, s.target, s.k), None
    serial = [(s.start, s.end, s.digest, s.target, s.k, rules) for s, rules in zip(specs, segments, strict=True)]
    return (0, specs[0].start, specs[-1].end+1, "schedule", False, 0), serial


def _finish(m, result, specs, *, segments=None, metadata=None):
    if "wide_overflow" in result:
        day, context = result["wide_overflow"]
        result["wide_overflow"] = dict(day=day, context=context)
    data = m.data
    date_label, fingerprint = metadata or _batch_metadata(data)
    values, schedule = _identity(specs, segments)
    reset, start, end = values[:3]
    if segments is None:
        spec, = specs
        features = _feature_names(spec.code, spec.text.values())
        option_rules = (spec.options,) if spec.options is not None else ()
    else:
        features = _feature_names((op for s in specs for op in s.code), (name for s in specs for name in s.text.values()))
        option_rules = [s.options for s in specs if s.options is not None]
    if option_rules:
        from .options import assumptions
        features = assumptions(result,option_rules,features)
    spec_hash = fingerprint(values, result["config"], schedule)
    result.update(dataset_sha256=data.dataset_sha256, universe_mask_hash=data.universe_mask_hash,
                  engine_version=_engine.__version__, calendar_sha256=data.calendar_sha256, reset_day=reset,
                  price_mode=data.price_mode, start_day=start, end_day=end,
                  start_date=date_label(start), end_date=date_label(end-1), spec_hash=spec_hash,
                  uses_external_features=bool(features), user_attested_features=features)
    result["causal_scope"] = _causal_scope(data.price_mode, result["audit_tier"], features)
    if option_rules:
        if result["audit_tier"]!="EXTERNAL_MATRIX":
            result["causal_scope"]["signal_source"] = "options" if schedule is None else "schedule"
        from .options import describe, unpack
        if segments is None:
            result["options"] = describe(data,option_rules[0])
            if spec.matrix is not None:
                result["input_sha256"] = spec.input_sha256
        unpack(result,data)
        if result.get("option_path_gaps"):
            result.setdefault("warnings", []).append("intraday_path_unavailable")
    if result.pop("estimated_volume", False):
        result["causal_scope"]["execution"] = "previous_session_volume"
        result.setdefault("warnings", []).append("previous_session_volume_estimate")
    if result.pop("missing_volume", False):
        result.setdefault("warnings", []).append("missing_execution_volume")
    if data.warnings:
        notes = data._notices(reset,end)[0]
        if notes:
            result["market_warnings"] = list(notes)
            result["warnings"] = [*notes,*result.get("warnings",())]
    mode = result["config"]["delist_mode"]
    if mode == "haircut":
        result.setdefault("warnings", []).append("delist_haircut_proxy_enabled")
    elif mode == "off" and data.delist_price_atoms is not None:
        result.setdefault("warnings", []).append("delist_price_ignored")
    return _disclose(result)


def evaluate_batch(market, strategies, *, threads=None, detail=False, include_returns=False, **rules):
    """Snapshot each distinct external matrix once, on first use in this call."""
    return _planned_batch(prepare_market(market), strategies, {}, threads=threads, detail=detail,
                           include_returns=include_returns, **rules)[0]


def _planned_batch(m, strategies, snapshots, guard=None, scope=None, /, *, threads=None, detail=False, include_returns=False, **rules):
    specs = [_spec(m, strategy, rules, snapshots) for strategy in strategies]
    if guard is not None:
        guard((spec.reset, spec.end) for spec in specs)
    return _evaluate_specs(m, specs, threads=threads, detail=detail, include_returns=include_returns,
                           bounds_count=len(specs) if scope == "cv_train" else 0), specs


def _evaluate_specs(m, specs, *, threads=None, detail=False, include_returns=False, bounds_count=0):
    if threads is not None:
        threads = _bounded_integer("threads",threads,1,_margin.USIZE_MAX)
    if type(detail) is not bool or type(include_returns) is not bool:
        raise TypeError("detail and include_returns must be booleans")
    _register_specs(m, specs)
    results = _engine.evaluate_batch(m.handle, specs, threads or 0, detail, include_returns, bounds_count=bounds_count)
    metadata = _batch_metadata(m.data)
    return [_finish(m, result, (spec,), metadata=metadata)
            for result, spec in zip(results, specs)]


_DEFAULT_K = object()
_DEFAULT_FACTOR = object()


def evaluate(market, factor=_DEFAULT_FACTOR, *, signal=None, target_weights=None, top_k=_DEFAULT_K,
             detail=True, threads=None, include_returns=False, **rules):
    if top_k is not _DEFAULT_K:
        rules["top_k"] = top_k
    strategy = dict(signal=signal, target_weights=target_weights)
    if factor is not _DEFAULT_FACTOR:
        strategy["factor"] = factor
    return evaluate_batch(market, [strategy], threads=threads, detail=detail, include_returns=include_returns, **rules)[0]


def _description(spec):
    if spec.options is not None and spec.matrix is None:
        row = dict(signal_source="options", top_k=spec.k)
        if spec.code:
            row["factor_code"] = [list(op) for op in spec.code]
        return row
    if spec.target:
        return dict(signal_source="target_weights", input_sha256=spec.input_sha256)
    if spec.matrix is not None:
        return dict(signal_source="signal", top_k=spec.k, input_sha256=spec.input_sha256)
    return dict(signal_source="factor", top_k=spec.k, factor_code=[list(op) for op in spec.code])


def _schedule_description(specs, data):
    segments = []
    for spec in specs:
        part = _description(spec)
        if spec.options is not None:
            from .options import describe
            part["options"] = describe(data,spec.options)
        part.update(signal_start=spec.start, signal_end=spec.end, top_k=spec.k,
                    controls=_segment_rules(spec.rules, spec.text))
        segments.append(part)
    return dict(signal_source="schedule", schedule_specs=segments)


def _segment_rules(rules, text=None):
    return dict(rebalance_every=rules.get("rebalance_every", 1), buffer_k=rules.get("buffer_k"),
                bottom_k=rules.get("bottom_k", 0), short_buffer_k=rules.get("short_buffer_k"),
                long_weight_bps=rules.get("long_weight_bps", 10000), short_weight_bps=rules.get("short_weight_bps", 0),
                weighting=_margin.WEIGHTING[rules.get("weighting", 0)], vol_window=rules.get("vol_window"),
                max_participation_bps=rules.get("max_participation_bps"), impact_bps=rules.get("impact_bps", 0),
                impact_vol_window=rules.get("impact_vol_window"),
                impact_vol_fallback_bps=rules.get("impact_vol_fallback_bps"),
                limit_offset_bps=rules.get("limit_offset_bps"), carry_unfilled_days=rules.get("carry_unfilled_days", 0),
                group_feature=text.get("group_feature") if text else None,
                **{k:rules.get(k) for k in _margin.PORTFOLIO},
                **{k:rules[k]/100 for k in _margin.PERCENTAGES if k in rules})


def _experiment(spec_hash, selection_hash):
    return hashlib.sha256((spec_hash+selection_hash).encode()).hexdigest()


def _evaluate_prepared_schedule(m, specs, tier, *, detail=True):
    if not specs or any(s.reset for s in specs):
        raise ValueError("continuous schedule requires segments with uninterrupted history")
    segments = [_segment_rules(s.rules, s.text) for s in specs]
    _register_specs(m, specs)
    result = _engine.evaluate_schedule(m.handle, specs, detail, tier)
    for key in dict.fromkeys(k for row in segments for k in row):
        if any(row.get(key) != segments[0].get(key) for row in segments[1:]):
            result["config"][key] = None  # Mixed settings are reported per fold.
    if any(row != segments[0] for row in segments[1:]):
        result["schedule"] = [dict(signal_start=s.start, signal_end=s.end, **controls)
                              for s, controls in zip(specs, segments)]
    return _finish(m, result, specs, segments=segments)


def factor_values(market, factor):
    m = prepare_market(market)
    raw = _engine.scores(m.handle, _register(m, m._factor(factor).code))
    return np.frombuffer(raw, dtype="<f8").reshape(len(m.data.dates), -1)


def _study(seed):
    seed = _bounded_integer("seed", seed, 0, 2**32-1)
    import optuna
    return optuna.create_study(direction="maximize", storage=optuna.storages.InMemoryStorage(),
                               sampler=optuna.samplers.TPESampler(seed=seed))


def _objective_score(value):
    """Reject non-real scores before Optuna or float() converts them."""
    if not _finite(value):
        raise ValueError("objective must return a finite real score")
    return float(value)


def optimize(market, objective, n_trials=20, seed=42):
    """Maximize objective(trial, prepared_market) with reproducible in-memory trials."""
    n_trials = _bounded_integer("n_trials", n_trials, 1, _margin.USIZE_MAX)
    m = prepare_market(market)
    study = _study(seed)
    study.optimize(lambda trial: _objective_score(objective(trial, m)), n_trials=n_trials)
    return study


def factor_analysis(market, factor=_DEFAULT_FACTOR, groups=10, *, return_mode="close_to_close",
                    horizon: int = 1, factors=None, controls=None):
    """Daily equal-weight strata and IC over the next horizon sessions.

    Each factor's stability row reports finite IC coverage and rank IC by
    consecutive signal periods. Disjoint holding windows may share endpoints.
    Paired spread uses only dates with both tails.
    """
    from .diagnostics import _batch, _info, _provenance, _study_groups
    horizon = _bounded_integer("horizon", horizon, 1, _margin.USIZE_MAX)
    groups = _study_groups(groups, return_mode)
    m = prepare_market(market)
    if factors is not None or controls is not None or isinstance(factor, (list, tuple)):
        return _batch(m, factor, factors, controls, groups, [horizon], [], return_mode)
    if factor is _DEFAULT_FACTOR:
        factor = "momentum(20)"
    compiled = m._factor(factor)
    result = _engine.factor_analysis(m.handle, _register(m, compiled.code), groups, horizon, return_mode)
    result.update(_provenance(m.data,compiled.code), groups=int(groups), **_info(factor,compiled))
    return result
