"""Static research reports for terminals, Jupyter and offline browsers."""
from collections.abc import Mapping
from contextlib import ExitStack
import json
from math import isfinite
import os
from pathlib import Path
import stat

import numpy as np

TIERS = {"EXTERNAL_MATRIX": 0, "SINGLE_SERIES_ADJUSTED": 1, "VERIFIED_CAUSAL": 2}
_IDENTITY = ("dataset_sha256", "universe_mask_hash", "price_mode", "engine_version", "calendar_sha256")
_WINDOW = ("reset_day", "start_day", "end_day", "start_date", "end_date")


def _causal_scope(mode, tier, features):
    return dict(price_mode=mode, signal_source="external_matrix" if tier == "EXTERNAL_MATRIX" else "factor",
                user_attested_features=features, upstream_pit_verified=False)


def provenance(records, market_warnings=(), warnings=()):
    rows = list(records)
    if (len(rows) == 1 and rows[0].get("audit_tier") in TIERS
            and all(type(rows[0].get(k)) is str for k in _IDENTITY)):
        row = rows[0]
        tier = row.get("audit_tier", "EXTERNAL_MATRIX")
        identity = {k: row.get(k) for k in _IDENTITY}
        mixed = False
    else:
        tier = min((r.get("audit_tier", "EXTERNAL_MATRIX") for r in rows), key=lambda t: TIERS.get(t, -1),
                   default="EXTERNAL_MATRIX")
        values = {k: {r[k] for r in rows if k in r} for k in _IDENTITY}
        identity = {k: next(iter(v)) if len(v) == 1 else None for k, v in values.items()}
        mixed = any(len(v) > 1 for v in values.values())
    # A continuous ledger may merge provenance with many training intervals.
    # Never overwrite its window with an aggregate of different intervals.
    if rows and all(all(r.get(k) == rows[0].get(k) for k in _WINDOW) for r in rows):
        identity.update((k, rows[0][k]) for k in _WINDOW if k in rows[0])
    notes = list(dict.fromkeys([*market_warnings, *(w for r in rows for w in r.get("market_warnings", ())) ]))
    warnings = list(dict.fromkeys([*notes, *warnings, *(w for r in rows for w in r.get("warnings", ())) ]))
    if mixed:
        tier = "EXTERNAL_MATRIX"
        if "mixed_market_provenance" not in warnings:
            warnings.append("mixed_market_provenance")
    features = sorted({str(v) for r in rows for v in r.get("user_attested_features", ())})
    scope = _causal_scope(identity["price_mode"], tier, features)
    if "previous_session_volume_estimate" in warnings:
        scope["execution"] = "previous_session_volume"
    if "option_quote_simulation" in warnings and tier!="EXTERNAL_MATRIX":
        sources = {r.get("causal_scope",{}).get("signal_source","factor") for r in rows}
        scope["signal_source"] = next(iter(sources)) if len(sources)==1 else "mixed"
    return dict(audit_tier=tier, **identity, causal_scope=scope,
                uses_external_features=any(r.get("uses_external_features") for r in rows),
                user_attested_features=features,
                market_warnings=notes, warnings=warnings)


def _nullable_floats(data):
    finite = np.isfinite(data)
    return data if finite.all() else np.where(finite, data, None)


def _plain(value):
    kind = type(value)
    if kind is float:
        return value if isfinite(value) else None
    if value is None or kind is str or kind is int or kind is bool:
        return value
    if kind is list or kind is tuple:
        return [_plain(v) for v in value]
    if isinstance(value, ResearchResult):
        return value.to_dict()
    if kind is dict or isinstance(value, Mapping):
        return {str(k): v if (v is None or (t := type(v)) is int or (t is float and isfinite(v))
                             or t is str or t is bool) else _plain(v)
                for k, v in value.items() if k != "returns_bytes"}
    if isinstance(value, np.ndarray):
        if kind is np.ndarray and value.size >= 128 and value.dtype.type is np.float64:
            # Check the same snapshot we export, even for writable input.
            return _nullable_floats(value.copy()).tolist()
        return _plain(value.tolist())
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, np.generic):
        # Long double has no Python scalar counterpart. Its item() is
        # another NumPy scalar of the same type, including for complex data.
        if isinstance(value, np.longdouble):
            number = float(value)
            if np.isfinite(value) and (not isfinite(number) or number == 0 and value != 0):
                raise ValueError("report number outside float range")
            return _plain(number)
        item = value.item()
        if type(item) is kind:
            raise TypeError(f"unsupported report scalar {kind.__name__}")
        return _plain(item)
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def json_text(value):
    return json.dumps(_plain(value), allow_nan=False, ensure_ascii=False, separators=(",", ":"))


def _get(value):
    if isinstance(value, ResearchResult):
        return value._data
    return value.to_dict() if hasattr(value, "to_dict") else dict(value or {})


def _panel(value):
    # Read existing views directly. Copying an attribution Mapping would
    # expand all day-by-group postings even when only its identity is needed.
    return value if isinstance(value, Mapping) else _get(value)


class ResearchResult:
    """Structured research diagnostics with a shared rich representation."""
    def __init__(self, title, data, *, records=()):
        self.title = str(title)
        self._data = data
        self.records = list(records)

    def __getitem__(self, key):
        return self._data[key]

    def get(self, key, default=None):
        return self._data.get(key, default)

    def to_dict(self):
        return _plain(self._data)

    def to_json(self):
        return json_text(self._data)

    def __repr__(self):
        from ._render import _number, _scalars
        fields = _scalars(self._data)
        summary = ", ".join(f"{name}={_number(value)}" for name, value in fields[:4])
        return f"{self.title}\n  Audit: {self.get('audit_tier', 'EXTERNAL_MATRIX')}\n  {summary or 'Research diagnostics'}\n  Warnings: {len(self.get('warnings', []))}"

    def _repr_html_(self):
        from ._render import _fragment
        return _fragment(self)

    def to_html(self):
        from ._render import CSP, _execution, _text
        meta = _execution(self._data, inherited={})
        meta.update((k, self.get(k)) for k in ("audit_tier", "causal_scope", "user_attested_features", "warnings"))
        if self.get("panels"):
            meta["primary"] = self.get("primary") or _execution(self._data)
            meta["panels"] = {k: _execution(_panel(v), inherited=meta) for k, v in self["panels"].items()}
            meta.update((k, self.get(k)) for k in _IDENTITY)
        block = json_text(meta)
        for char in "<>&\u2028\u2029":
            block = block.replace(char, "\\u%04x" % ord(char))
        return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
                f'<title>{_text(self.title)}</title></head><body>{self._repr_html_()}'
                f'<script type="application/json" id="tanvil-provenance">{block}</script></body></html>')

    def save_html(self, path):
        """Save under trusted, stable parents in a private directory.

        Path checks and atomic replacement cannot guard against concurrent
        directory or link substitution. Keep the working directory stable too.
        """
        import tempfile
        path = Path(path)
        _check_destination(path)
        with ExitStack() as cleanup:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                             prefix=".tanvil-", suffix=".html", delete=False) as stream:
                temp = Path(stream.name)
                cleanup.callback(temp.unlink, missing_ok=True)
                stream.write(self.to_html())
            _check_destination(path)
            os.replace(temp, path)
        return path


def _check_destination(path):
    destination = Path.cwd() / path
    for part in (*reversed(destination.parents), destination):
        try:
            info = part.lstat()
        except FileNotFoundError as exc:
            if part == destination:
                return
            raise FileNotFoundError(f"report parent directory does not exist: {part}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ValueError(f"report path contains a symbolic link or reparse point: {part}")
        if part != destination and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(f"report parent directory required: {part}")


def report(result, *, title=None, walk_forward=None, purged_cv=None, dsr=None, pbo=None, attribution=None):
    panels = dict(walk_forward=walk_forward, purged_cv=purged_cv, dsr=dsr, pbo=pbo, attribution=attribution)
    data = dict(_get(result))
    attached = {**data.get("panels", {}), **{k: _get(v) for k, v in panels.items() if v is not None}}
    wf = attached.get("walk_forward", {})
    if (wf and data.get("experiment_hash") != wf.get("experiment_hash")
            and any("oos" in fold for fold in data.get("folds", ()))):
        raise ValueError("conflicting walk-forward experiment_hash for primary and attached folds")
    if attached:
        from ._render import _execution
        data["panels"] = attached
        data.setdefault("primary", _execution(data))
    data.update(provenance([data, *attached.values()]))
    return ResearchResult(title or getattr(result, "title", "Tanvil research report"), data)
