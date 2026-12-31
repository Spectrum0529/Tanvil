"""Time-ordered research folds over one prepared market."""
from collections import namedtuple
from copy import deepcopy
from functools import wraps
from hashlib import sha256
from inspect import signature
from math import ceil, log

import numpy as np

from . import sdk
from .report import ResearchResult, json_text, provenance
from ._numeric import _centered_sharpe, _integer


def factor_lookback(factor):
    return sdk.compile_factor(factor).lookback


def _returns(result):
    return np.frombuffer(result["returns_bytes"], dtype="<f8")


def _series(r, ledger=None):
    if not len(r):
        return dict(n_obs=0, sharpe=None, net_return=None, annualized_return=None, max_drawdown=None)
    limit = np.finfo(float).max
    with np.errstate(over="ignore", divide="ignore", under="ignore"):
        if ledger is None:
            logs = np.empty(len(r)+1)
            logs[0] = 0.
            np.cumsum(np.log1p(r), out=logs[1:])
            growth = logs[-1]
            net = min(np.expm1(growth), limit)
            depth = abs(np.expm1((logs-np.maximum.accumulate(logs)).min()))
        else:
            base, last = ledger[0], ledger[-1]
            try:
                net = (last-base)/base
            except OverflowError:
                net, growth = limit, log(last)-log(base)
            else:
                growth = np.log1p(net) if net >= -.5 else np.log(last/base)
            peak = base
            depth = 0.
            for value in ledger:
                peak = max(peak, value)
                depth = max(depth, (peak-value)/peak)
        annual = min(np.expm1(growth*(252./len(r))), limit)
    return dict(n_obs=len(r), sharpe=_centered_sharpe(r)[0], net_return=float(net),
                annualized_return=float(annual), max_drawdown=float(depth))


def _scorer(metric):
    if metric not in ("sharpe", "net_return", "annualized_return", "max_drawdown"):
        raise ValueError(f"unsupported validation metric: {metric}")
    return (lambda row: -row[metric]) if metric=="max_drawdown" else (lambda row: row[metric])


def _optuna_trials(objective, evaluate, n_trials, batch_size, seed, score_row, *, submit, consume=None):
    import optuna
    study = sdk._study(seed)
    sig = signature(objective)
    uses_evaluator = False
    try:
        sig.bind(None)
    except TypeError:
        sig.bind(None, None)
        uses_evaluator = True
    records = []
    for start in range(0, n_trials, batch_size):
        trials = [study.ask() for _ in range(min(batch_size, n_trials - start))]
        planned, batch = [], []
        for trial in trials:
            runs = []

            def single(strategy, **rules):
                strategy = {**sdk.resolve_strategy(strategy, {}), **rules}
                result, = evaluate([strategy], bound=True)
                runs.append((strategy, result))
                return deepcopy(result)

            try:
                value = objective(trial, single) if uses_evaluator else objective(trial)
            except optuna.TrialPruned:
                batch.extend((None, None, row, trial.number) for _, row in runs)
                trial.set_user_attr("objective_type", "pruned")
                study.tell(trial, state=optuna.trial.TrialState.PRUNED)
                continue
            if runs or isinstance(value, (int, float, complex, np.number, np.bool_)):
                if len(runs) != 1:
                    raise ValueError("a numeric objective must evaluate one strategy through the bound evaluator")
                strategy, result = runs[0]
                trial.set_user_attr("objective_type", "scalar")
                batch.append((sdk._objective_score(value), strategy, result, trial.number))
            else:
                trial.set_user_attr("objective_type", "strategy")
                strategy = sdk.resolve_strategy(value, {})
                submit(strategy)
                planned.append((trial, strategy))
        if planned:
            results = evaluate([strategy for _, strategy in planned])
            for (trial, strategy), result in zip(planned, results):
                value = score_row(result)
                batch.append((value, strategy, result, trial.number))
        # InMemoryStorage retains the first completed equal optimum. Report
        # in ask order so the public study and the selected strategy agree.
        batch.sort(key=lambda item: item[3])
        for score, _, _, number in batch:
            if score is not None:
                study.tell(number, score)
        if consume is None:
            records.extend((score, row, number) for score, _, row, number in batch)
        elif batch:
            consume(batch)
    return study, records


def _wf_starts(days, train_days, test_days, step_days=None, purge_days=1, **_):
    return range(train_days + purge_days, days - test_days + 1, test_days if step_days is None else step_days)


_WalkWindow = namedtuple("_WalkWindow", "train_start train_end test_start test_end planned_test_end")


def _wf_window(index, count, train, test, step, purge, expanding):
    # Overlap hands control to the next winner. A gap never extends a
    # window, and the final winner keeps the complete planned test period.
    base = index * step
    start = base + train + purge
    end = start + (min(test, step) if index + 1 < count else test)
    return _WalkWindow(0 if expanding else base, base + train, start, end, start + test)


def _wf_windows(days, train, test, step, purge, expanding):
    count = len(_wf_starts(days, train, test, step, purge))
    return [_wf_window(i, count, train, test, step, purge, expanding) for i in range(count)]


def _wf_settings(train_days, test_days, step_days, purge_days, expanding, min_active_bars):
    train = _integer(train_days, 2, "train_days")
    test = _integer(test_days, 1, "test_days")
    if type(expanding) is not bool:
        raise ValueError("expanding must be a boolean")
    step = test if step_days is None else _integer(step_days, 1, "step_days")
    return train, test, step, _integer(purge_days, 1, "purge_days"), _integer(min_active_bars, 1, "min_active_bars")


def _wf_templates(m, candidates, first_window, train_days, active, purge, settlement, snapshots):
    first, last = first_window[:2]
    templates = [sdk._spec(m, dict(s, start_day=first, end_day=last), {}, snapshots) for s in candidates]
    minimum_purge = max(s.rules.get("settlement_days", settlement) for s in templates)
    if purge < minimum_purge:
        raise ValueError(f"purge_days is shorter than candidate settlement_days (minimum {minimum_purge})")
    minimum_train = max(s.lookback for s in templates) + 1 + active
    if train_days < minimum_train:
        raise ValueError(f"train_days must cover factor lookback, one execution bar and min_active_bars (minimum {minimum_train})")
    return templates, minimum_train, minimum_purge


def _wf_warnings(step, test):
    if step == test:
        return []
    return ["overlapping_oos_folds_use_latest_selection" if step < test
            else "oos_gaps_carry_inventory_without_rebalancing"]


def _cv_warnings(embargo, lookback):
    return ["embargo_shorter_than_lookback"] if embargo < lookback else []


def _train_reset(spec, start):
    return start if spec.rules.get("vol_window") or spec.rules.get("impact_vol_window") else 0


def _cv_window(days, splits, purge, embargo, i):
    start, end = i * days // splits, (i + 1) * days // splits
    spans = [(a,b,r) for a,b,r in ((0,start-purge,0),(end+embargo,days,end)) if b-a >= 2]
    if not spans:
        raise ValueError("purge and embargo leave no usable training segment")
    return start, end, spans


def _cv_windows(days, splits, purge, embargo):
    return (_cv_window(days,splits,purge,embargo,i) for i in range(splits))


def _cv_metrics(segments):
    daily = [_returns(r) for r in segments]
    if len(segments) == 1:
        r, row = daily[0], segments[0]
        if not len(r):
            return _series(r)
        return dict(n_obs=len(r), sharpe=_centered_sharpe(r)[0],
                    **{k: row[k] for k in ("net_return", "annualized_return", "max_drawdown")})

    # A purged fold has at most two disjoint training accounts. Put the
    # left peak and the right trough in the same integer units. Together
    # with each account's own drawdown this covers every peak/trough pair.
    left, right = segments
    a, b = (row["config"]["initial_cash_atoms"] for row in segments)
    close, _, peak = left["cv_nav_atoms"]
    end, low, _ = right["cv_nav_atoms"]
    metrics = _series(np.concatenate(daily), [a*b, peak*b, close*low, close*end])
    if metrics["n_obs"]:
        metrics["max_drawdown"] = max(metrics["max_drawdown"], left["max_drawdown"], right["max_drawdown"])
    return metrics


def _with_selection(call):
    @wraps(call)
    def run(*args, **kwargs):
        book = kwargs.get("session")
        if book is None or book._workspace is None:
            return call(*args, **kwargs)
        # A callback can evaluate more trials. Only publication must wait
        # for every active validation to finish recording its decision.
        token = object()
        with book._changing():
            book._validations.add(token)
        try:
            return call(*args, **kwargs)
        finally:
            book._validations.remove(token)
    run.__signature__ = signature(call)
    return run


@_with_selection
def walk_forward(market, candidates_or_objective, *, train_days, test_days, step_days=None,
                 purge_days=1, expanding=False, metric="sharpe", n_trials=None, batch_size=None,
                 seed=42, session=None, **rules):
    """Train on purged windows and carry one OOS ledger forward.

    First submission (objective return or bound evaluation) freezes each
    matrix for its lifetime. New signals require new objects. Dynamic searches
    accept at most batch_size distinct non-weak-referenceable matrices.
    A caller retaining a submitted source also retains its original snapshot.
    Dynamic winners save only signal rows required for their OOS execution.
    """
    m = sdk.prepare_market(market)
    if session is not None:
        session._check(m)
        m = m._bind(session._workspace)
    train_days, test_days, step, purge, active = _wf_settings(
        train_days, test_days, step_days, purge_days, expanding, rules.pop("min_active_bars", 2))
    score_row = _scorer(metric)
    objective = candidates_or_objective if callable(candidates_or_objective) else None
    threads = rules.pop("threads", None)

    if objective is None:
        # A generator may update and yield the same mapping again.
        candidates = sdk._candidates(candidates_or_objective, rules)
        if not candidates:
            raise ValueError("no candidate strategies")
    windows = _wf_windows(len(m.data.dates), train_days, test_days, step, purge, expanding)
    if not windows:
        raise ValueError("market has no complete walk-forward fold")
    if session is not None:
        session._guard([(0, windows[-1].test_end)])
    snapshots = {}
    settlement = sdk._engine.effective_rules({})["settlement_days"]

    trained_specs = {}

    def train(candidates, windows, *, bound=False):
        if objective is not None:
            candidates = [sdk.resolve_strategy(s, rules) for s in candidates]
            for candidate in candidates:
                candidate["reset_day"] = 0
        templates, _, _ = _wf_templates(m, candidates, windows[0], train_days, active, purge, settlement, snapshots)

        jobs = [spec.window(start, end, _train_reset(spec, start))
                for start, end, *_ in windows for spec in templates]
        results = sdk._evaluate_specs(m, jobs, threads=threads, include_returns=session is not None or bound)
        if session is not None:
            session._record(results, "wf_train", specs=jobs)
        # Bound Optuna calls may finish out of ask order. Release handles as
        # each batch is consumed and keep only the winning OOS slice.
        trained_specs.update((id(r), job) for r, job in zip(results, jobs))
        return results

    def submit(strategy):
        sdk._freeze_submission(m, strategy, rules, snapshots)

    winners, training_meta, pool, positions, counts = [], [], [], [], []
    specs = []
    if objective is None:
        flat = iter(train(candidates, windows))
        kind = "candidates"
    else:
        n_trials = 20 if n_trials is None else _integer(n_trials, 1, "n_trials")
        batch_size = 1 if batch_size is None else _integer(batch_size, 1, "batch_size")
        seed = _integer(seed,0,"seed")
        if seed + len(windows) > 2**32:
            raise ValueError("invalid seed range for walk-forward folds")
        snapshots = sdk._TrialSnapshots(batch_size)
        kind = ("optuna", getattr(objective, "__qualname__", type(objective).__qualname__),
                len(signature(objective).parameters), n_trials, batch_size, seed)
    for i, window in enumerate(windows):
        signal_start = window.test_start - 1
        signal_end = window.test_end - 1
        best, fold_meta = None, None
        scores = []
        if session is not None:
            counts.append([])

        def consume(batch):
            nonlocal best, fold_meta
            rows = [row for _, _, row, _ in batch]
            if session is not None:
                counts[-1].extend(row["n_active"] for row in rows)
            fold_meta = provenance(rows if fold_meta is None else [fold_meta, *rows])
            for score, _, row, number in batch:
                trained = trained_specs.pop(id(row))
                scores.append((number, row["spec_hash"], score))
                if score is not None and row["n_active"] >= active and (best is None or score > best[2]):
                    # The handle freezes the exact trained values independently of the source.
                    best = (trained, row["spec_hash"], score, number if number is not None else len(scores)-1)

        if objective is None:
            consume([(score_row(row), strategy, row, None)
                     for strategy, row in zip(candidates, flat)])
        else:
            study, _ = _optuna_trials(objective, lambda jobs, **options: train(jobs, [window], **options),
                                      n_trials, batch_size, seed + i, score_row, submit=submit, consume=consume)
            types = [t.user_attrs["objective_type"] for t in study.get_trials(deepcopy=False)]
            pool.append(types)
        pool.append(scores)
        if best is None:
            raise ValueError(f"fold {i}: no candidate reached min_active_bars={active}")
        trained, selected_hash, score, number = best
        positions.append(number)
        source = "objective" if objective is not None and types[number] == "scalar" else metric
        # Keep the full training digest, but only the winning dynamic signal rows.
        specs.append(trained.window(signal_start, signal_end, 0, trim=objective is not None))
        winners.append((selected_hash, score, source))
        del best, trained
        training_meta.append(fold_meta)

    warnings = _wf_warnings(step,test_days)
    # The live execution discloses the signals actually run. A saved
    # decision must also account for the non-replayable Python objective.
    live = provenance(training_meta)["audit_tier"]
    tier = "EXTERNAL_MATRIX" if objective is not None else live
    if objective is not None and session is not None:
        warnings.append("unlinked_validation_selection")
    actual = sdk._evaluate_prepared_schedule(m, specs, tier if session is not None else live)
    meta = provenance([*training_meta, actual], warnings=warnings)
    actual.update(meta)
    selection = [kind,pool,tier,metric,train_days,test_days,step,purge,expanding,active]
    actual["selection_hash"] = sha256(json_text(selection).encode()).hexdigest()
    actual["experiment_hash"] = sdk._experiment(actual["spec_hash"],actual["selection_hash"])
    evidence = {}
    if session is not None:
        session._record([actual], "wf_oos", schedule_specs=specs)
        from ._decisions import wf_receipt
        evidence["selection"] = wf_receipt(len(m.data.dates), actual, selection, positions, counts)
    returns = _returns(actual)
    base = actual["start_day"]
    trades = {}
    for day, _, qty, px, _ in actual["trades"]:
        trades[day] = trades.get(day, 0) + abs(qty) * px
    for event in actual.get("option_events", ()):
        if event["event"] == "fill":
            day = event["day"]
            trades[day] = trades.get(day, 0) + event["notional_atoms"]
    folds = []
    previous_turnover = None
    keys = []
    for spec, window, (selected_hash, score, source) in zip(specs, windows, winners):
        signal_start, signal_end = spec.start, spec.end
        start, end = signal_start + 1, signal_end + 1
        r = returns[signal_start-base:signal_end-base]
        observed_end = start + len(r)
        nav_sum = sum(actual["nav_atoms"][start-base:observed_end-base])
        traded = sum(trades.get(day, 0) for day in range(start, observed_end))
        daily_turnover = traded / nav_sum if nav_sum > 0 else 0.
        turnover = daily_turnover * 252 if len(r) else None
        controls = sdk._segment_rules(spec.rules, spec.text)
        key = (spec.digest, spec.target, spec.k, tuple(sorted(controls.items())))
        keys.append(key)
        if spec.options is not None:
            from .options import describe
            controls["options"] = describe(m.data,spec.options)
        folds.append(dict(train_start=window.train_start, train_end=window.train_end, test_start=start, test_end=end,
                          factor_code=[list(op) for op in spec.code], top_k=spec.k,
                          **controls,
                          selection_spec_hash=selected_hash, train_score=score, train_score_source=source,
                          first_trade_day=next((day for day in range(start, end) if day in trades), None),
                          oos=_series(r, actual["nav_atoms"][signal_start-base:observed_end-base]),
                          turnover=turnover, period_turnover=daily_turnover * len(r) if len(r) else None,
                          turnover_jump=None if previous_turnover is None or turnover is None else turnover-previous_turnover))
        previous_turnover = turnover
    if session is not None:
        from ._decisions import capture
        evidence["selection_id"] = capture(session,evidence["selection"],meta["warnings"])
    return ResearchResult("Walk-forward", dict(**meta, **evidence, folds=folds, purge_days=purge, step_days=step,
                          metric=metric, experiment_hash=actual["experiment_hash"], continuous=actual, single_continuous_ledger=True,
                          parameter_switches=sum(a != b for a, b in zip(keys, keys[1:]))), records=[actual])


@_with_selection
def purged_cv(market, strategies, *, n_splits=5, purge_days=1, embargo_days=None, metric="sharpe",
              session=None, **rules):
    """Restart right-side HFQ at test_end and warm factors during embargo.

    A shorter-than-lookback embargo does not guarantee full window isolation.
    External features, matrices and upstream adjusted prices are user inputs
    whose dependence on held-out observations cannot be checked here.
    """
    m = sdk.prepare_market(market)
    if session is not None:
        session._check(m)
        m = m._bind(session._workspace)
        session._guard([(0, len(m.data.dates))])
    threads = rules.pop("threads", None)
    strategies = sdk._candidates(strategies, rules)
    if not strategies:
        raise ValueError("no candidate strategies")
    length = len(m.data.dates)
    splits = _integer(n_splits, 2, "n_splits")
    if splits > length // 2:
        raise ValueError("each test fold must contain at least two bars")
    score_row = _scorer(metric)
    snapshots = {}
    specs = [sdk._spec(m, {**s, "start_day": 0, "end_day": length, "reset_day": 0}, {}, snapshots)
             for s in strategies]
    settlement = sdk._engine.effective_rules({})["settlement_days"]
    min_purge = max(1, max(s.rules.get("settlement_days", settlement) for s in specs))
    purge = _integer(purge_days, min_purge, "purge_days")
    lookback = max(s.lookback for s in specs)
    embargo = max(ceil(.01 * length), lookback) if embargo_days is None else _integer(embargo_days, 0, "embargo_days")
    warnings = _cv_warnings(embargo,lookback)
    tests, jobs = [], []
    fold_ranges = list(_cv_windows(length, splits, purge, embargo))
    for start, end, ranges in fold_ranges:
        jobs.extend(s.window(*span) for s in specs for span in ranges)
        tests.extend(s.window(max(0, start-1), end, 0) for s in specs)
    results = sdk._evaluate_specs(m, jobs + tests, threads=threads, include_returns=True, bounds_count=len(jobs))
    trained, evaluated = results[:len(jobs)], results[len(jobs):]
    if session is not None:
        session._record(trained, "cv_train", specs=jobs)
        session._record(evaluated, "cv_test", specs=tests)
    else:
        for row in evaluated:
            row["scope"] = "cv_test"
    folds = []
    offset = 0
    for i, (start, end, ranges) in enumerate(fold_ranges):
        candidates = []
        for j, tested in enumerate(evaluated[i*len(strategies):(i+1)*len(strategies)]):
            segments = trained[offset:offset+len(ranges)]
            offset += len(ranges)
            metrics = _cv_metrics(segments)
            signals = sum(r["n_signal_days"] for r in segments)
            eligible = bool(signals and metrics["n_obs"])
            candidates.append(dict(candidate=j, train_score=score_row(metrics) if eligible else None,
                                   eligible=eligible, n_signal_days=signals,
                                   train_metrics=metrics, train_segments=[dict(
                                       start_day=r["start_day"], end_day=r["end_day"], reset_day=r["reset_day"],
                                       first_trade_day=r["first_trade_day"], n_obs=r["n_obs"], n_signal_days=r["n_signal_days"],
                                       spec_hash=r["spec_hash"]) for r in segments],
                                   test={k: v for k, v in tested.items() if k != "returns_bytes"}))
        eligible = [c for c in candidates if c["eligible"]]
        folds.append(dict(test_start=start, test_end=end, eval_start_day=max(0, start-1), candidates=candidates,
                          winner=max(eligible, key=lambda c: c["train_score"])["candidate"] if eligible else None))
    meta = provenance(results, warnings=warnings)
    evidence = {}
    if session is not None:
        from ._decisions import cv_receipt
        evidence["selection"] = cv_receipt(length, meta, metric, purge, embargo, folds)
        from ._decisions import capture
        evidence["selection_id"] = capture(session,evidence["selection"],meta["warnings"])
        evidence["experiment_hash"] = evidence["selection"]["experiment_hash"]
    return ResearchResult("Purged cross-validation", dict(**meta, **evidence, folds=folds, metric=metric,
                          purge_days=purge, embargo_days=embargo, factor_lookback=lookback,
                          right_hfq_origin="test_end", full_window_embargo=embargo >= lookback,
                          continuous_equity_curve=False,
                          purpose="Held-out robustness across separated periods"), records=evaluated)
