"""Read-only dashboard projections. Never resolve a market or instantiate Session."""
import base64
from copy import deepcopy
from hashlib import sha256
import heapq
import json
from math import isfinite
import os
from pathlib import Path
import stat
from threading import Lock

import numpy as np

from . import _engine, dsr, pbo
from ._research import _AUDIT, _METRICS, _pick
from ._tool_schema import TOOLS, validate
from ._workspace import _SHA, _inspect, _path, _summarize, disclose
from .report import TIERS, provenance
from .session import SCOPES, _PRIMARY, _catalog, _decode, _has_screens, _pack, _trial_pool


_KEY = _PRIMARY.split(",")
_COHORT = ("dataset_sha256", "universe_mask_hash", *_KEY[2:-1])
_WHERE = " AND ".join(f"{field}=?" for field in _KEY[:-1])
_SORT = (*_METRICS, "turnover", "cash_interest_atoms", "eval_count", "borrow_fee_atoms",
         "n_margin_calls", "avg_gross_exposure", "avg_net_exposure")
_DSR = {"risk_free_rate", "benchmark_sharpe", "prior_trials"}
_PBO = {"n_blocks", "purge_bars", "embargo_bars", "metric", "max_combinations", "seed", "allow_approximate"}
_MAX_REPORT = 5 << 20


class ReportTooLarge(ValueError):
    """A report exceeded the preview limit."""


class TrialViewChanged(ValueError):
    """The query or its matching trial records changed between pages."""
    code = "TRIAL_VIEW_CHANGED"


def _unsigned(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value)>19:
        raise ValueError("expected unsigned integer")
    return int(value)


def _validate_filters(filters):
    for key, value in filters.items():
        if key in ("start_day", "end_day"):
            minimum = 1 if key == "end_day" else 0
            if type(value) is not int or not minimum <= value < 2**63:
                raise ValueError(f"invalid {key}")
        elif not isinstance(value, str) or (
            key in ("dataset", "universe") and not _SHA.fullmatch(value)
            or key == "scope" and value not in SCOPES
            or key == "price_mode" and value not in ("raw", "adjusted")
            or key == "audit_tier" and value not in TIERS
        ):
            raise ValueError(f"invalid {key}")
    if filters.get("start_day", 0) >= filters.get("end_day", 2**63):
        raise ValueError("end_day must follow start_day")


def _trial_id(key):
    payload = json.dumps(key, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _trial_key(token):
    try:
        key = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if (not isinstance(key, list) or len(key) != len(_KEY) or not isinstance(key[-1], str)
                or not key[-1] or _trial_id(key) != token):
            raise ValueError
        _validate_filters(dict(zip(_KEY[:-1], key)))
        return key
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("invalid trial_id") from exc


def _public(row, token):
    if row.get("factor_code"):
        from .expr import _display
        row["factor_label"] = _display(row["factor_code"])
    row["trial_id"] = token
    if "option_fills" in row:
        row["includes_stock"] = any(not s.get("options") or s["options"]["stock"]
                                    for s in row.get("schedule_specs") or [row])
    row["has_exact_returns"] = "returns_bytes" in row
    row.setdefault("experiment_hash", None)
    row.pop("returns_bytes", None)
    row.pop("return_blocks", None)
    return row


def _sample(nav, drawdown, limit):
    if len(nav) <= limit:
        return range(len(nav))
    # Endpoints are mandatory. Preserve the NAV envelope and the deepest
    # underwater point per bucket, which need not coincide with the NAV low.
    keep = {0, len(nav) - 1}
    room = limit - 2
    if room:
        buckets = max(1, room // 3)
        edges = np.linspace(1, len(nav) - 1, buckets + 1, dtype=int)
        for left, right in zip(edges, edges[1:]):
            for index in (drawdown[left:right].argmin(), nav[left:right].argmax(), nav[left:right].argmin()):
                keep.add(int(left + index))
                if len(keep) == limit:
                    break
    return sorted(keep)


class _RoundedTotalLoss(ValueError):
    """A positive balance can be lost when the stored return rounds to -1."""


def _curve_values(row):
    """Return normalized NAV (None if out of range), drawdown and approximation status."""
    from itertools import accumulate
    from math import exp, expm1, log1p
    from ._numeric import _restore_nav

    returns = np.frombuffer(row["returns_bytes"], "<f8")
    initial = row.get("config", {}).get("initial_cash_atoms")
    bankrupt = row.get("bankrupt", False)
    if bankrupt and not len(returns):  # Bankruptcy on the baseline.
        return np.array([0.]), np.array([-1.]), False

    nav = np.empty(len(returns)+1)
    if initial:
        # Try the common case in one vectorized pass. At most 2^52 atoms
        # makes consecutive gains distinguishable. Require exact roundtrip
        # of every saved return before using the inferred integer amounts.
        if initial <= 2**52 and not bankrupt:
            nav[0] = initial
            np.add(returns, 1., out=nav[1:])
            # This is only a round-trip probe. Fall through on a lost exponent.
            with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                np.cumprod(nav, out=nav)
            np.rint(nav, out=nav)
            if (nav.min() > 0 and nav.max() <= 2**52
                    and np.array_equal(np.diff(nav)/nav[:-1], returns)):
                peak = np.maximum.accumulate(nav)
                return nav/initial, (nav-peak)/peak, False
        try:
            values = _restore_nav(returns, initial, bankrupt)
        except ValueError:
            pass  # Validate the rates independently before drawing an approximation.
        else:
            peaks = accumulate(values, max)
            return np.asarray([v/initial for v in values]), np.asarray([(v-p)/p for v,p in zip(values, peaks)]), False

    # With ambiguous postings only the rates are known. Track growth from
    # the last peak separately, even if adding a rate to 1 would erase it.
    live = returns[:-1] if bankrupt else returns
    if (bankrupt and returns[-1] != -1.) or not np.isfinite(live).all() or live.min(initial=0.) < -1.:
        raise ValueError("inconsistent saved returns or bankruptcy")
    if np.any(live == -1.):
        raise _RoundedTotalLoss("Cannot reconstruct NAV at the precision of the saved returns")
    nav[0] = 1.
    drawdown = np.zeros_like(nav)
    growth = below_peak = 0.
    for i, rate in enumerate(live, 1):
        step = log1p(rate)
        growth += step
        below_peak = min(0., below_peak + step)
        drawdown[i] = expm1(below_peak)
        if nav is not None:
            try:
                nav[i] = exp(growth)
            except OverflowError:
                nav = None
            else:
                if not nav[i]:  # Underflow is not bankruptcy.
                    nav = None
    if bankrupt:
        drawdown[-1] = -1.
        if nav is not None:
            nav[-1] = 0.
    return nav, drawdown, True


def _curve(row, token, limit):
    if "return_blocks" in row:
        blocks = row["return_blocks"].tolist()
        return dict(_public(row, token), compressed_only=True, blocks=blocks, points=[])
    nav, drawdown, approximate = _curve_values(row)
    logarithmic = nav is None
    log_zero = logarithmic and row.get("bankrupt", False)
    if logarithmic:
        # Keep the entire series in one unit, including any later recovery.
        rates = np.frombuffer(row["returns_bytes"], "<f8")
        nav = np.zeros(len(rates)+1)
        # Zero has no finite log. The mandatory terminal point is encoded
        # as null and never participates in the interior sampling buckets.
        stop = len(nav) - int(log_zero)
        with np.errstate(under="ignore"):
            np.log1p(rates[:stop-1], out=nav[1:stop])
            np.cumsum(nav[:stop], out=nav[:stop])
    result = dict(_public(row, token), compressed_only=False, approximate_path=approximate, points=[], blocks=[])
    result["log_points" if logarithmic else "points"] = [
        [row["start_day"] + i, None if log_zero and i == len(nav)-1 else float(nav[i]), float(drawdown[i])]
        for i in _sample(nav, drawdown, limit)]
    return result


def _artifacts(workspace, folder, suffix):
    root = workspace.root / folder
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            if not _inspect(directory, directory=True):
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        path = Path(entry.path)
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)  # Reparse points are rejected before scandir.
                        elif path.suffix.lower() == suffix:
                            # _inspect already checked this directory and its parents.
                            # On Windows DirEntry.stat can omit the link count.
                            name = _path(path.relative_to(root)).as_posix()
                            info = path.lstat()
                            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                    and not getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                                yield name, info
                    except (OSError, ValueError):
                        continue
        except (OSError, ValueError):
            continue


def _stamp(info):
    return (info.st_size, info.st_mtime_ns, info.st_ino) if info else None


def _catalog_digest(root):
    digest = sha256()
    for name in ("catalog.sqlite3", "memory.sqlite3"):
        for suffix in ("", "-journal", "-shm", "-wal"):
            path = root / (name + suffix)
            info = _inspect(path)
            digest.update(repr((suffix, _stamp(info))).encode())
            if suffix == "-wal" and info and info.st_size:
                # Windows can defer mtime updates while SQLite reuses WAL frames.
                # Both the generation header and all frames matter, even at fixed size.
                with path.open("rb") as stream:
                    header = stream.read(32)
                    content = sha256(header)
                    while chunk := stream.read(256 << 10):
                        content.update(chunk)
                digest.update(header)
                digest.update(content.digest())
    return digest.digest()


def _parquets(root, datasets):
    return {row["sha256"]: _stamp(_inspect(root / (row["sha256"] + ".parquet"))) for row in datasets}


class Dashboard:
    def __init__(self, workspace):
        self.workspace = workspace
        self._overview_lock = Lock()
        self._cached = None

    def memory(self):
        from ._memory import _projection
        return _projection(self.workspace, dashboard=True)

    def reviews(self, query):
        from ._mcp_research import query_memory
        if query.keys()-{"hypothesis_id","offset","limit","view_id","section"}:
            raise ValueError("unknown review filter")
        args = {k:_unsigned(v) if k in ("offset","limit") else v for k,v in query.items()}
        kind = "review" if "hypothesis_id" in args else "reviews"
        validate(dict(kind=kind,**args),TOOLS["query_memory"][1])
        return query_memory(self.workspace,kind,**args)

    def selections(self, query):
        from ._mcp_research import query_memory
        if query.keys()-{"selection_id","fold","offset","limit","section","view_id"}:
            raise ValueError("unknown selection filter")
        args = {k:_unsigned(v) if k in ("fold","offset","limit") else v for k,v in query.items()}
        kind = "selection" if "selection_id" in args else "selections"
        validate(dict(kind=kind,**args),TOOLS["query_memory"][1])
        return query_memory(self.workspace,kind,**args)

    def screens(self, query):
        from ._memory import ResearchMemory
        if query.keys() - {"dataset_sha256", "offset", "limit"}:
            raise ValueError("unknown screen filter")
        page = ResearchMemory(self.workspace.root)._page(
            "screens", query.get("dataset_sha256"), _unsigned(query.get("limit", "20")),
            _unsigned(query.get("offset", "0")), newest_first=True)
        # The picker needs neither ancestry nor formulas. Disclose the complete
        # warnings only when opening a checked record, including rejected studies.
        page["screens"] = [_pick(r, "screen_id", "dataset_sha256", "kind", "status", "created_at",
                                 "start_day", "end_day") for r in page["screens"]]
        return page

    def screen(self, query):
        from ._memory import ResearchMemory
        if query.keys() != {"screen_id"}:
            raise ValueError("expected screen_id")
        record = ResearchMemory(self.workspace.root).get_screen(query["screen_id"])
        record.pop("programs")
        return record

    def overview(self):
        with self._overview_lock:
            return self._overview()

    def _overview(self):
        root = self.workspace.root
        reports = sorted((name, _stamp(info)) for name, info in _artifacts(self.workspace, "reports", ".html"))
        diagnostics = sorted((name, _stamp(info)) for name, info in _artifacts(self.workspace, "diagnostics", ".json"))
        result = dict(workspace=str(root), version=_engine.__version__, status="empty", error=None,
                      reports_count=len(reports), screens_count=0, datasets=[], cohorts=[])
        digest = sha256(repr((reports, diagnostics)).encode())
        try:
            before = _catalog_digest(root)
            digest.update(before)
            if self._cached and self._cached[0] == before:
                cached = self._cached[1]
                files = _parquets(root, cached["datasets"])
                probe = digest.copy()
                probe.update(repr(files).encode())
                if probe.hexdigest() == cached["fingerprint"]:
                    return deepcopy(cached)

            self._cached = None
            with _catalog(root, overview=True) as db:
                if db is not None:
                    datasets, cohorts, screens = self._summary(db)
                    files = _parquets(root, datasets)
                    for dataset in datasets:
                        stamp = files[dataset["sha256"]]
                        dataset.update(parquet_exists=stamp is not None, parquet_bytes=stamp and stamp[0])
                    result.update(status="ok", datasets=datasets, cohorts=cohorts, screens_count=screens)
                else:
                    files = {}
            digest.update(repr(files).encode())
            result["fingerprint"] = digest.hexdigest()
            # A concurrent commit can race the private copy. Never label an
            # earlier snapshot with a later commit's digest or cache an error.
            if before == _catalog_digest(root):
                self._cached = before, deepcopy(result)
        except (OSError, ValueError) as exc:
            self._cached = None
            digest.update(repr(exc).encode())
            result.update(status="error", error=str(exc), datasets=[], cohorts=[], fingerprint=digest.hexdigest())
        return result

    @staticmethod
    def _summary(db):
        groups = {}

        def collect(row):
            key = tuple(row[field] for field in _COHORT)
            if key not in groups:
                _validate_filters(dict(zip(_KEY[:-1], key)))
                groups[key] = dict(_pick(row, *_COHORT, "start_date", "end_date"), count=0, eval_count=0,
                                   compressed=0, margin_trials=0, margin_calls=0)
            group = groups[key]
            group["margin_trials"] += int(row["config"].get("initial_margin_bps") is not None)
            group["margin_calls"] += row.get("n_margin_calls", 0)
            group["count"] += 1
            group["eval_count"] += row["eval_count"]
            group["compressed"] += int("return_blocks" in row)

        summary = _summarize(db, visit=collect, limit=None)
        return summary["datasets"], list(groups.values()), summary.get("research_screens", 0)

    @staticmethod
    def _trial_view(db, where, params, query):
        """Bind the filtered rows without sorting by score or fetching return series."""
        stamp = sha256(json.dumps(query, sort_keys=True, separators=(",", ":")).encode())
        # The stored checksum covers metadata and returns, but deliberately
        # excludes eval_count. Rowid breaks ties in the actual page ordering.
        rows = db.execute("SELECT rowid,eval_count,checksum FROM research_trials NOT INDEXED"
                          + where + " ORDER BY rowid", params)
        total = 0
        for total, (rowid, count, checksum) in enumerate(rows, 1):
            stamp.update(rowid.to_bytes(8, "big", signed=True))
            stamp.update(count.to_bytes(8, "big"))
            stamp.update(checksum)
        return total, stamp.hexdigest()

    def trials(self, *, sort="sharpe", order="desc", limit="50", offset="0", fingerprint=None,
               view_id=None, _frame_limited=False, **filters):
        if sort not in _SORT or order not in ("asc", "desc"):
            raise ValueError("invalid sort or order")
        if filters.keys() - {*_KEY[:-1], "audit_tier"}:
            raise ValueError("unknown trial filter")

        limit, offset = _unsigned(limit), _unsigned(offset)
        if not 1 <= limit <= 200 or offset >= 2**63:
            raise ValueError("invalid trial limit or offset")
        for field in ("start_day", "end_day"):
            if field in filters:
                filters[field] = _unsigned(filters[field])
        _validate_filters(filters)

        # Only closed-set column names and directions enter SQL. Sort row IDs,
        # leaving potentially large binary series out of the pagination buffer.
        clauses = ["json_extract(metadata, '$.audit_tier')=?" if key == "audit_tier" else f"{key}=?"
                   for key in filters]
        metric = sort if sort == "eval_count" else f"json_extract(metadata, '$.{sort}')"
        params = tuple(filters.values())
        if fingerprint is not None:
            if (not isinstance(fingerprint, str) or not 1 <= len(fingerprint) <= 64
                    or any(c not in "0123456789abcdefABCDEF" for c in fingerprint)):
                raise ValueError("expected 1..64 hex digits for fingerprint")
            # trial_key is the experiment hash for scheduled trials; these also
            # have a spec_hash, and researchers can paste either fingerprint.
            clauses.append("(trial_key GLOB ? OR spec_hash GLOB ?)")
            fingerprint = fingerprint.lower()
            params += (fingerprint + "*",) * 2
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        page = dict(trials=[], total=0)
        with _catalog(self.workspace.root) as db:
            if db is not None:
                # A single UI page needs no cursor. MCP may shrink even a
                # one-page query after encoding, so prepare its view here.
                if view_id is None and not _frame_limited:
                    page["total"] = db.execute("SELECT count(*) FROM research_trials" + where, params).fetchone()[0]
                if view_id is not None or _frame_limited or page["total"] > limit:
                    query = (sort, order, fingerprint, filters)
                    page["total"], current = self._trial_view(db, where, params, query)
                    if page["total"]:
                        page["view_id"] = current
            if view_id is not None and view_id != page.get("view_id"):
                raise TrialViewChanged("trial view changed, reload from the first page")
            if offset < page["total"]:
                ids = db.execute(f"SELECT rowid FROM research_trials{where} ORDER BY {metric} {order}, rowid "
                                 "LIMIT ? OFFSET ?", (*params, limit, offset))
                for (rowid,) in ids:
                    record = db.execute("SELECT * FROM research_trials WHERE rowid=?", (rowid,)).fetchone()
                    page["trials"].append(_public(_decode(record), _trial_id([record[k] for k in _KEY])))
                disclose(self.workspace.root, db, page["trials"])
        return page

    def curves(self, trial_ids, max_points=1000):
        if not isinstance(trial_ids, list) or not 1 <= len(trial_ids) <= 8:
            raise ValueError("expected 1..8 trial IDs")
        if type(max_points) is not int or not 2 <= max_points <= 10000:
            raise ValueError("max_points must be in 2..10000")
        curves = []
        with _catalog(self.workspace.root) as db:
            for token in trial_ids:
                key = _trial_key(token)
                record = db and db.execute(f"SELECT * FROM research_trials WHERE {_WHERE} AND trial_key=?",
                                           key).fetchone()
                if record is None:
                    raise ValueError("unknown trial_id")
                row = _decode(record)
                try:
                    curve = _curve(row, token, max_points)
                except _RoundedTotalLoss:
                    if len(trial_ids) == 1:
                        raise
                    curve = dict(_public(row, token), compressed_only=False,
                                 path_unavailable="rounded_total_loss", points=[], blocks=[])
                curves.append(curve)
            disclose(self.workspace.root,db,curves)
        return dict(curves=curves)

    def audit(self, cohort, **options):
        if not isinstance(cohort, dict) or cohort.keys() != set(_COHORT):
            raise ValueError("provide exactly one complete cohort")
        key = tuple(cohort[k] for k in _COHORT)
        _validate_filters(dict(zip(_KEY[:-1], key)))
        if options.keys() - _DSR - _PBO:
            raise ValueError("unknown audit option")
        schema = TOOLS["overfit_audit"][1]["properties"]
        for name, value in options.items():
            validate(value, schema[name], name)
        if options.get("purge_bars", 1) + options.get("embargo_bars", 0) >= 2**63:
            raise ValueError("purge and embargo exceed the bar index range")
        rows = []
        screening = None
        with _catalog(self.workspace.root) as db:
            if db is not None:
                # Match Session._load ordering (including the tie break for DSR)
                # and _stat_records precision without retaining mixed exact blobs.
                mixed = db.execute(f"SELECT 1 FROM research_trials WHERE {_WHERE} AND blocks IS NOT NULL LIMIT 1",
                                   key).fetchone()
                for record in db.execute(f"SELECT * FROM research_trials WHERE {_WHERE} ORDER BY rowid", key):
                    row = _decode(record)
                    rows.append(_pack(row,comparison=True) if mixed and "returns_bytes" in row else row)
                disclose(self.workspace.root,db,rows)
                if rows and _has_screens(db):
                    from ._screens import annotate, summary
                    screening = summary(db, self.workspace.root, cohort["dataset_sha256"],
                                        cohort["price_mode"], cohort["end_day"])
        if not rows:
            raise ValueError("unknown or empty cohort")
        try:
            with np.errstate(over="raise", invalid="raise"):
                score = dsr(rows, **_pick(options, *(options.keys() & _DSR)))
                # Compressed moments use Python floats. Check before to_dict()
                # turns infinity into the same null as an unavailable estimate.
                for field in ("sr_bar", "sharpe_annualized", "se_hac", "se_null", "sr_star_null",
                              "sr_star_cluster", "cluster_variance"):
                    value = score.get(field)
                    # Scaled projections can return a finite standard error
                    # even when the variance exceeds the dashboard's range.
                    if value is not None and not isfinite(value*value if field in ("se_hac","se_null") else value):
                        raise OverflowError(field)
                d = score.to_dict()
                d["trial_pool"] = _trial_pool(rows)
                d.setdefault("verified", None)
                result = dict(**_pick(d, *_AUDIT), scope=cohort["scope"], dsr=d)
                if screening is not None:
                    annotate(d, screening)
                    result["screening"] = screening
                try:
                    estimate = pbo(rows, **_pick(options, *(options.keys() & _PBO)))
                except ValueError as exc:
                    return dict(**result, **provenance([d]), pbo=None, histogram=None, pbo_error=str(exc))
        except ArithmeticError as exc:
            raise ValueError("audit input outside numeric range") from exc
        # As in Research.overfit_audit, verification and effective N are DSR
        # diagnostics. CSCV has its own exclusions and precision disclosure.
        p = estimate.to_dict()
        p["trial_pool"] = d["trial_pool"]
        p.update(verified=None, n_eff=None, n_raw=len(rows), degraded_by_compression=p["approximate"])
        if screening is not None:
            annotate(p, screening)
        counts, edges = np.histogram(p["logits"], bins=24)
        return dict(**result, **provenance([d, p]), pbo=p,
                    histogram=dict(counts=counts.tolist(), edges=edges.tolist()))

    def reports(self):
        return self._listing("reports", ".html")

    def diagnostics(self):
        return self._listing("diagnostics", ".json")

    def diagnostic(self, path):
        from ._diagnostic_file import read_diagnostic
        return read_diagnostic(self.workspace.diagnostic_path(path))

    def _listing(self, folder, suffix):
        total = 0

        def entries():
            nonlocal total
            for name, info in _artifacts(self.workspace, folder, suffix):
                total += 1
                yield -info.st_mtime_ns, name, info.st_size

        newest = heapq.nsmallest(256, entries())
        return {"total":total, folder:[dict(path=name, bytes=size, mtime=-time / 1e9)
                                      for time, name, size in newest]}

    def report(self, path):
        if not isinstance(path, str):
            raise ValueError("expected a relative .html report name")
        try:
            target = self.workspace.report_path(path)
            info = _inspect(target)
            if not info:
                raise ValueError("report is missing")
            if info.st_size > _MAX_REPORT:
                raise ReportTooLarge("report exceeds 5 MiB")
            with target.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(info, opened) or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode):
                    raise ValueError("report changed while opening")
                data = stream.read(_MAX_REPORT + 1)
            if len(data) > _MAX_REPORT:
                raise ReportTooLarge("report exceeds 5 MiB")
            return dict(path=target.relative_to(self.workspace.root / "reports").as_posix(),
                        bytes=len(data), html=data.decode("utf-8"))
        except OSError as exc:
            raise ValueError("unreadable report") from exc
