"""Reconcile ordered validation decisions with registered strategy trials, without executing the ledger."""
from copy import deepcopy
from functools import cache
from math import isfinite
from operator import itemgetter
from struct import pack
import json

from . import sdk
from ._decisions import _METRICS, _digest, cv_receipt, wf_receipt
from ._workspace import _SHA
from .report import provenance
from .session import _check_exact, _check_span, _cv_bounds, _factor, _key, _returns_id, _validate_strategy
from .validation import _cv_metrics, _cv_warnings, _cv_windows, _integer, _scorer, _train_reset, _wf_warnings, _wf_windows

_WF = ("train_days", "test_days", "step_days", "purge_days", "expanding", "min_active_bars")
_MARKET = ("dataset_sha256", "universe_mask_hash", "price_mode", "calendar_sha256")
_MAX_EXECUTIONS = 65_536
_metrics = itemgetter(*_METRICS)
_market = itemgetter(*_MARKET)
_identity = itemgetter(*_MARKET, "spec_hash", "reset_day", "engine_version", "audit_tier")


def _match(a, b):
    # Python equality alone accepts False in place of a zero-based index.
    if json.dumps(a, sort_keys=True, allow_nan=False) != json.dumps(b, sort_keys=True, allow_nan=False):
        raise ValueError("validation decision mismatch")


def _winner(scores, counts=None, minimum=0):
    eligible = (i for i,x in enumerate(scores) if x is not None and (counts is None or counts[i] >= minimum))
    return max(eligible, key=scores.__getitem__, default=None)


def _lookback(spec, row):
    units = row.get("options", {}).get("units")
    return max(_factor(spec.code).lookback if spec.code else 0,
               units.get("beta_window",0) if isinstance(units,dict) else 0,
               spec.rules.get("vol_window",0), spec.rules.get("impact_vol_window",0))


def _summary(row, scope):
    """Pin only checked scalars. A Session source may own uncompressed daily arrays."""
    counts = row["n_obs"], row["n_signal_days"], row["n_active"]
    metrics = _metrics(row)
    digest = _returns_id(row)
    if (any(type(x) is not int or not 0 <= x < row["end_day"]-row["start_day"] for x in counts)
            or row["n_active"] > row["n_obs"] or type(row["reset_day"]) is not int
            or any(type(x) is not float or not isfinite(x) for x in metrics)
            or not _SHA.fullmatch(digest or "")):
        raise ValueError("invalid validation summary")
    return digest, counts, pack("<4d", *metrics), _identity(row), _cv_bounds(row, scope)


def _transcript(states, entries, width, arity):
    """Execution records use ask order. A pruned trial alone can have zero or many runs."""
    if type(states) is not list or type(entries) is not list or len(states) != width:
        raise ValueError("incomplete objective transcript")
    cursor = 0
    for number, state in enumerate(states):
        start = cursor
        while cursor < len(entries) and entries[cursor][0] == number:
            slot, digest, score = entries[cursor]
            if (type(slot) is not int or (state == "pruned") != (score is None)
                    or score is not None and (type(score) is not float or not isfinite(score))):
                raise ValueError("invalid objective execution")
            cursor += 1
        if arity == 1 and cursor > start and state != "strategy":
            raise ValueError("objective execution requires a bound evaluator")
        if state not in ("scalar", "strategy", "pruned") or state != "pruned" and cursor-start != 1:
            raise ValueError("invalid objective trial state or execution count")
    if cursor != len(entries):
        raise ValueError("invalid objective execution order")


class _Plan:
    """Resolve every declared dependency before deciding whether replay is possible."""
    def __init__(self, r, trials, limit, checked, declared):
        days = _integer(r["dataset_days"], 4, "dataset_days")
        purge = _integer(r["purge_days"], 1, "purge_days")
        self.score = _scorer(r["metric"])
        cv, dynamic = r["method"] == "purged_cv", "search" in r
        if cv:
            count = _integer(r["n_splits"], 2, "n_splits")
            embargo = _integer(r["embargo_days"], 0, "embargo_days")
            if count > days//2 or dynamic:
                raise ValueError("invalid CV dimensions")
            anchor, stop = "cv_test", days//count
        else:
            train, test, step, _, expanding, active = (r[k] for k in _WF)
            for name, low in (("train_days",2), ("test_days",1), ("step_days",1), ("min_active_bars",1)):
                _integer(r[name], low, name)
            if r["method"] != "walk_forward" or type(expanding) is not bool:
                raise ValueError("invalid walk-forward policy")
            count = 1 + (days-train-purge-test)//step
            anchor, stop = "wf_train", train
        if dynamic:
            kind = r["search"]
            if (type(kind) is not list or len(kind) != 6 or kind[0] != "optuna" or type(kind[1]) is not str
                    or type(r["pool"]) is not list or len(r["pool"]) != 2*count):
                raise ValueError("invalid objective transcript")
            _integer(kind[2], 1, "objective parameters")
            width = _integer(kind[3], 1, "n_trials")
            _integer(kind[4], 1, "batch_size")
            if _integer(kind[5], 0, "seed") + count > 2**32:
                raise ValueError("invalid seed range for walk-forward folds")
        else:
            kind, order = "candidates", r["candidates"]
            if type(order) is not list or not order or len(r["scores"]) != count:
                raise ValueError("invalid validation candidates")
            width = len(order)
        if count < 1 or len(r["winners"]) != count:
            raise ValueError("invalid validation grid")
        if width * count > limit:
            raise ValueError(f"validation grid requires max_pairs >= {width*count}")

        self.keys, self.pairs = set(), {}
        self.report = dict(experiment_hash=r["experiment_hash"], audit_tier=r["audit_tier"],
                           verification_scope="selection_consistency", upstream_pit_verified=False,
                           source_lineage_verified=False,
                           verified=False, skip_reason=r["skip_reason"])
        self.details = dict(folds=[])
        market = None

        def require(key, reset=None):
            nonlocal market
            row = trials[key]
            identity = _market(row)
            if market is None:
                market = identity
                if (row["price_mode"] not in ("raw", "adjusted") or any(not _SHA.fullmatch(row[k])
                        for k in ("dataset_sha256", "universe_mask_hash", "calendar_sha256"))):
                    raise ValueError("invalid validation market")
            if (identity != market or _key(row, row["scope"]) != key or row["dataset_sha256"] != r["dataset_sha256"]
                    or row["engine_version"] != sdk._engine.__version__ or row["dataset_days"] != days
                    or row.get("skip_reason") is not None and not r["skip_reason"]
                    or reset is not None and row["reset_day"] != reset):
                raise ValueError("misaligned validation trial")
            if key not in checked:
                matrix = row["signal_source"] in ("signal", "target_weights")
                if key[0] != "wf_oos" and (row["audit_tier"] == "EXTERNAL_MATRIX") != matrix:
                    raise ValueError("validation tier and input disagree")
                checked[key] = _validate_strategy(row)
            self.keys.add(key)
            return row

        def candidate(key):
            row = require(key)
            spec, = checked[key]
            if (row["config"]["settlement_days"] > purge or not cv and (
                    train < _lookback(spec,row)+1+active or _train_reset(spec,key[1]) != row["reset_day"])):
                raise ValueError("invalid settlement, lookback or training reset")
            return spec, row

        if not dynamic:
            templates = {ref:candidate((anchor,0,stop,ref)) for ref in dict.fromkeys(order)}
            self.details.update(n_candidates=width, n_unique=len(templates))
            identify = sdk._fingerprinter(*market)

            @cache
            def key(ref, scope, a, b, reset):
                spec, row = templates[ref]
                values, serial = sdk._identity([spec.window(a,b,reset)], None)
                k = scope, a, b, identify(values, row["config"], serial)
                require(k, reset)
                return k

        if cv:
            self.warnings = _cv_warnings(embargo,max(_lookback(*pair) for pair in templates.values()))
            windows = _cv_windows(days, count, purge, embargo)
            folds = []
            for scores, (start,end,spans) in zip(r["scores"], windows, strict=True):
                candidates = []
                for ref, score in zip(order, scores, strict=True):
                    keys = tuple(key(ref, "cv_train", *span) for span in spans)
                    segments = [trials[k] for k in keys]
                    test_row = trials[key(ref, "cv_test", max(0,start-1), end, 0)]
                    eligible = any(s["n_obs"] for s in segments) and any(s["n_signal_days"] for s in segments)
                    if eligible != (score is not None) or eligible and (type(score) is not float or not isfinite(score)):
                        raise ValueError("inconsistent CV eligibility or score")
                    expected = pack("<d", score) if eligible else None
                    if declared.setdefault((keys, r["metric"]), expected) != expected:
                        raise ValueError("conflicting CV scores for identical trials")
                    self.pairs[keys] = expected
                    candidates.append(dict(train_segments=segments, train_score=score, test=test_row))
                winner = _winner(scores)
                chosen = candidates[winner] if winner is not None else None
                folds.append(dict(candidates=candidates, winner=winner))
                self.details["folds"].append(dict(test_start=start, test_end=end, eval_start_day=max(0,start-1),
                    train_windows=list(map(list,spans)), winner=winner, n_obs=chosen and chosen["test"]["n_obs"],
                    train_score=chosen and chosen["train_score"], test_spec_hash=chosen and chosen["test"]["spec_hash"],
                    net_return=chosen and chosen["test"]["net_return"]))
            meta = provenance(trials[k] for k in self.keys)
            _match(r, cv_receipt(days, meta, r["metric"], purge, embargo, folds))
            return

        self.warnings = _wf_warnings(step,test)
        windows = _wf_windows(days, train, test, step, purge, expanding)
        oos = "wf_oos", windows[0].test_start-1, windows[-1].test_end, r["experiment_hash"]
        self.oos = oos
        actual = require(oos, 0)
        winners, counts, pool, specs, controls = [], [], [], [], []
        for i,(a,b,start,stop,end) in enumerate(windows):
            if dynamic:
                states, batch = r["pool"][2*i:2*i+2]
                _transcript(states, batch, width, kind[2])
                keys = [("wf_train",a,b,digest) for _,digest,_ in batch]
                for k in dict.fromkeys(keys):
                    candidate(k)
                pool.append(states)
            else:
                keys = [key(ref,"wf_train",a,b,_train_reset(templates[ref][0],a)) for ref in order]
                batch = [(None,k[-1],self.score(trials[k])) for k in keys]
            pool.append(batch)
            scores = [entry[2] for entry in batch]
            activity = [trials[k]["n_active"] for k in keys]
            counts.append(activity)
            if dynamic and any(states[number] == "strategy" and score.hex() != self.score(trials[k]).hex()
                               for (number,_,score), k in zip(batch, keys)):
                raise ValueError("objective strategy score mismatch")
            winner = _winner(scores, activity, active)
            if winner is None:
                raise ValueError("missing eligible walk-forward winner")
            winners.append(batch[winner][0] if dynamic else winner)
            selected = keys[winner]
            spec, = checked[selected]
            specs.append(spec.window(start-1,stop-1,0))
            controls.append(sdk._segment_rules(spec.rules,spec.text))
            if (spec.reset != _train_reset(spec, a)
                    or any(actual["config"][k] != v for k,v in trials[selected]["config"].items() if k not in controls[-1])):
                raise ValueError("winner account or history mismatch")
            self.details["folds"].append(dict(train_windows=[[a,b,spec.reset]], winner=winners[-1],
                test_start=start,test_end=stop,planned_test_end=end,signal_start=start-1,signal_end=stop-1,
                n_obs=max(0,min(stop,oos[1]+1+actual["n_obs"])-start),
                train_score=scores[winner],selection_spec_hash=selected[-1]))
        training = provenance(trials[k] for k in self.keys if k != oos)
        tier = "EXTERNAL_MATRIX" if dynamic else training["audit_tier"]
        inputs = [kind,pool,tier,r["metric"],*(r[k] for k in _WF)]
        values, serial = sdk._identity(specs,controls)
        if (tier != actual["audit_tier"] or training["user_attested_features"] != actual["user_attested_features"]
                or _digest(inputs) != actual["selection_hash"]
                or sdk._fingerprinter(*market)(values,actual["config"],serial) != actual["spec_hash"]):
            raise ValueError("walk-forward selection or execution mismatch")
        _match(r,wf_receipt(days,actual,inputs,winners,counts))
        self.details.update(continuous_spec_hash=actual["spec_hash"], continuous_net_return=actual["net_return"])

    def verify(self, metrics):
        reason = self.report["skip_reason"]
        for pair, expected in self.pairs.items():
            values = metrics.get(pair)
            if values is None:
                reason = reason or "exact_training_returns_unavailable"
            elif expected is not None and expected != pack("<d", self.score(values)):
                raise ValueError("CV training score mismatch")
        if reason:
            return dict(self.report, skip_reason=reason)
        return dict(self.report, verified=True, **deepcopy(self.details))


class SelectionAudit:
    """One market. Limit slots per experiment and all recorded callback executions independently."""
    def __init__(self, receipts, trials, *, max_pairs=4096, max_pending_bytes=32 << 20,
                 max_executions=_MAX_EXECUTIONS):
        max_pairs = _integer(max_pairs,1,"max_pairs")
        max_executions = _integer(max_executions,1,"max_executions")
        self.limit = _integer(max_pending_bytes,0,"max_pending_bytes")
        self.pending_bytes = 0
        self.buffers, self.waiting, self.metrics = {}, {}, {}
        self.results, self.required, self.required_pairs, self.optional = set(), set(), set(), {}
        try:
            receipts = list(receipts)
            self.executions = sum(len(r["pool"][i]) for r in receipts if "search" in r
                                  for i in range(1,len(r["pool"]),2))
            if self.executions > max_executions:
                raise ValueError(f"objective transcripts require max_executions >= {self.executions}")
            checked, declared = {}, {}
            self.plans = [_Plan(r,trials,max_pairs,checked,declared) for r in receipts]
            self.source = {k:_summary(trials[k], k[0]) for k in checked}
            self.oos = {p.oos:p.warnings for p in self.plans if hasattr(p,"oos")}
        except (KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as exc:
            raise ValueError("invalid validation decision or trial reference") from exc
        for plan in self.plans:
            if not plan.report["skip_reason"]:
                self.required.update(plan.keys)
                self.required_pairs.update(plan.pairs)
            for pair in plan.pairs:
                for key in pair:
                    self.waiting.setdefault(key,set()).add(pair)

    def _complete(self, pair, value):
        self.metrics[pair] = value
        for key in pair:
            self.waiting[key].remove(pair)
            if not self.waiting[key]:
                del self.waiting[key]
                self.optional.pop(key,None)
                self.pending_bytes -= len(self.buffers.pop(key,{}).get("returns_bytes",b""))
            elif key in self.buffers and self.waiting[key].isdisjoint(self.required_pairs):
                self.optional[key] = None

    def feed(self, scope, results):
        """Call after verifying execution identities, before releasing exact returns."""
        for row in results:
            key = _key(row, scope)
            source = self.source.get(key)
            if source is None:
                continue
            if key in self.results or row.get("scope",scope) != scope or _summary(row, scope) != source:
                raise ValueError("duplicate or mismatched validation result")
            if scope=="wf_oos" and not all(w in row["warnings"] for w in self.oos[key]):
                raise ValueError("missing walk-forward timing warning")
            _check_span(row)
            raw = row.get("returns_bytes")
            if raw is not None:
                _check_exact(row,raw)
            self.results.add(key)
            if key not in self.waiting:
                continue
            if raw is not None:
                self.buffers[key] = dict(returns_bytes=raw, cv_nav_atoms=tuple(row["cv_nav_atoms"]),
                                         config={"initial_cash_atoms":row["config"]["initial_cash_atoms"]},
                                         **{k:row[k] for k in _METRICS})
                self.pending_bytes += len(raw)
            for pair in tuple(self.waiting[key]):
                if raw is None:
                    self._complete(pair,None)
                elif all(k in self.buffers for k in pair):
                    self._complete(pair,_cv_metrics([self.buffers[k] for k in pair]))
            # Evidence for an unavailable experiment cannot displace a replayable pair.
            if key in self.buffers and self.waiting[key].isdisjoint(self.required_pairs):
                self.optional[key] = None
            while self.pending_bytes > self.limit:
                victim = next(reversed(self.optional), key)
                for pair in tuple(self.waiting[victim]):
                    self._complete(pair,None)

    def finish(self):
        if not self.required <= self.results:
            raise ValueError("incomplete validation replay")
        # Only optional external CV pairs can still be incomplete.
        for key in tuple(self.buffers):
            for pair in tuple(self.waiting.get(key,())):
                self._complete(pair,None)
        return [p.verify(self.metrics) for p in self.plans]


def replay(receipt, rows, *, max_pairs=4096, max_executions=_MAX_EXECUTIONS, guard=None):
    """Input is a single market's checked Session mapping. Never fill gaps from another catalog."""
    audit = SelectionAudit([receipt], rows, max_pairs=max_pairs, max_executions=max_executions)
    if guard is not None:
        guard((rows[k]["reset_day"],rows[k]["end_day"]) for k in audit.source)
    for key,row in rows.items():
        if key in audit.source:
            audit.feed(key[0],[row])
    return audit.finish()[0]
