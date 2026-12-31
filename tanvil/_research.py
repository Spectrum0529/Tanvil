"""Compact MCP projections of Tanvil's existing research APIs."""
from contextlib import contextmanager, nullcontext

from . import _margin
from ._workspace import _workspace_lock


_METRICS = ("sharpe", "net_return", "annualized_return", "max_drawdown")
_BACKTEST = (*_METRICS, "spec_hash", "audit_tier", "cash_interest_atoms", "n_signal_days", "n_delistings", "delist_cash_atoms",
             "n_active", "n_obs", "turnover", "fees_atoms", "bankrupt", "config", *_margin.METRICS)
_AUDIT = ("verified", "degraded_by_compression", "n_raw", "n_eff", "n_degenerate_excluded")
_MAX_PAIRS = 4096


def _pick(row, *keys):
    return {key: row[key] for key in keys}


def _backtest(row,*extra):
    fields = _pick(row,*_BACKTEST,*extra)
    if row.get("option_fills") is not None:
        fields.update(_pick(row,"option_fills","option_rejections","option_limit_rejections","option_limit_missing","option_sizing_rejections","option_funding_shortfalls","option_broken_combos","option_candidates",
                            "option_pnl_atoms","option_margin_calls","option_open_risk","option_liquidation_failures",
                            "option_stale_marks","option_path_gaps","hedge_fills","hedge_rejections","open_contracts"))
    return fields


def _cv_summary(result):
    settings = _pick(result, "metric", "purge_days", "embargo_days")
    folds, winners = [], []
    for fold in result["folds"]:
        summary = _pick(fold, "test_start", "test_end", "winner")
        index = fold["winner"]
        if index is not None:
            winner = fold["candidates"][index]
            summary.update(train_score=winner["train_score"], test=_backtest(winner["test"]))
            winners.append(index)
        folds.append(summary)
    switches = sum(a != b for a, b in zip(winners, winners[1:]))
    return dict(**settings, folds=folds, experiment_hash=result["experiment_hash"], parameter_switches=switches)


def _save_html(result, path, root):
    path.parent.mkdir(parents=True, exist_ok=True)
    result.save_html(path)
    return dict(path=path.relative_to(root).as_posix(), bytes=path.stat().st_size,
                **_pick(result, "audit_tier", "warnings"))


class Research:
    """One market's latest results per tool and per diagnostic panel."""

    def __init__(self, workspace, *, research_only=False):
        self.workspace = workspace
        self.research_only = research_only
        self._reports = {}
        self._panels = {}

    @contextmanager
    def _publish(self, market, writing=True, *, read=False):
        # Recheck after native computation, serializing only publication with seal changes.
        root = self.workspace.root
        with _workspace_lock(root, create=writing, read=read) if writing or read else nullcontext():
            if writing or market is not None:
                self.workspace.check(market)
            if market is not None:
                market._guard(root)
            yield

    def _session(self, market):
        from .session import Session

        self.workspace.check()
        return Session(market, workspace=self.workspace.root, max_return_bytes=32 << 20)

    @contextmanager
    def _capture(self, market, *, diagnostic=False, handoff=None):
        session = self._session(market) if self.research_only or not diagnostic else None
        try:
            yield session
        finally:
            # Preserve completed trials even when selection or presentation fails.
            # Diagnostics can consult the whole market, including outside the trial.
            if session is not None and session._pending:
                with self._publish(market if diagnostic else None):
                    if handoff is not None:
                        handoff.before_save()
                        if session._selections:
                            session._selection_handoff = handoff.summary
                    session.save()

    def _remember(self, source, result):
        self._reports[source] = self._reports["latest"] = result
        if source == "validate":
            self._panels[result["method"]] = result
        elif source == "overfit_audit":
            for name in ("dsr","pbo"):
                previous = self._panels.get(name,{})
                if any(previous.get(k)!=result.get(k) for k in ("screening","trial_pool")):
                    self._panels.pop(name,None)
            self._panels.update(result["panels"])
        else:
            self._panels[source] = result

    def _combined(self):
        from .report import report

        if not self._panels:
            raise ValueError("no validation, overfit audit or attribution cached for this market")
        # Prefer a ledger with NAV for the primary chart. Each panel retains its own provenance.
        primary = self._panels.get("attribution") or self._panels.get("walk_forward")
        return report(primary or next(iter(self._panels.values())), title="Combined research diagnostics",
                      **self._panels)

    def evaluate_batch(self, market, strategies, *, metric="sharpe", _handoff=None, **rules):
        from .report import _plain, provenance
        from .validation import _scorer

        score_row = _scorer(metric)
        with self._capture(market, handoff=_handoff) as session:
            batch = session.evaluate_batch(strategies, **rules)
        results = [dict(candidate=i, **_backtest(row),
                        warnings=provenance([row])["warnings"])
                   for i, row in enumerate(batch)]
        summary = dict(metric=metric, results=results, session_unique_trials=session.unique_trials,
                       **_pick(batch, "audit_tier", "warnings", "user_attested_features"))
        if _handoff is not None:
            # Keep the complete input-order mapping even when the ranked display is truncated.
            summary["handoff"] = dict(_handoff.summary, spec_hashes=[row["spec_hash"] for row in results])
            if _handoff.summary["screen_overlaps_evaluation"]:
                summary["warnings"] = [*summary["warnings"], "screen_overlaps_evaluation"]
        results.sort(key=score_row, reverse=True)
        return _plain(summary)

    def validate(self, market, strategies, *, method="walk_forward", preview=False, _handoff=None, **options):
        from .report import ResearchResult, _plain, provenance
        from .validation import _wf_starts

        # Both validators expand a candidate grid before Session can compress it.
        if type(preview) is not bool or preview and method != "walk_forward":
            raise ValueError("preview=true requires walk_forward")
        if method == "walk_forward":
            if {"n_splits", "embargo_days"} & options.keys():
                raise ValueError("n_splits and embargo_days require purged_cv")
            if not {"train_days", "test_days"} <= options.keys():
                raise ValueError("walk_forward requires train_days and test_days")
            count = len(_wf_starts(len(market.data.dates), **options))
        elif method == "purged_cv":
            if {"train_days", "test_days", "step_days", "expanding", "min_active_bars"} & options.keys():
                raise ValueError("walk_forward options are invalid for purged_cv")
            count = options.get("n_splits", 5)
        else:
            raise ValueError("unknown validation method")
        if count * len(strategies) > _MAX_PAIRS:
            raise ValueError(f"validation exceeds {_MAX_PAIRS} fold-strategy pairs ({count} folds x {len(strategies)} candidates)")
        if preview:
            from ._research_workflow import preview_walk
            return preview_walk(self, market, strategies, _handoff, options, _MAX_PAIRS)
        with self._capture(market, handoff=_handoff) as session:
            run = session.walk_forward if method == "walk_forward" else session.purged_cv
            result = run(strategies, **options)
        details = {}
        if method == "walk_forward":
            from .sdk import _segment_rules
            summary = _pick(result, "metric", "purge_days", "step_days", "experiment_hash", "parameter_switches")
            keys = _segment_rules({})
            summary["folds"] = [_pick(fold, "train_start", "train_end", "test_start", "test_end",
                                      "selection_spec_hash", "train_score", "top_k", "oos", "turnover", *keys)
                                for fold in result["folds"]]
            for row, fold in zip(summary["folds"], result["folds"]):
                row.update((k, fold[k]) for k in _margin.PERCENTAGES if k in fold)
            continuous = result["continuous"]
            summary["continuous"] = _backtest(continuous)
            details["continuous"] = {**summary["continuous"], **provenance([continuous]),
                                     **_pick(continuous, "experiment_hash", "nav_atoms")}
            if "schedule" in continuous:
                details["continuous"]["schedule"] = continuous["schedule"]
        else:
            summary = _cv_summary(result)
        summary.update(method=method, n_folds=len(summary["folds"]), session_unique_trials=session.unique_trials,
                       selection_id=result["selection_id"],selection_hash=result["selection"]["selection_hash"],
                       **_pick(result, "audit_tier", "warnings", "user_attested_features"))
        if _handoff is not None:
            summary["handoff"] = dict(_handoff.summary, spec_hashes=result["selection"]["candidates"])
        self._remember("validate", ResearchResult(result.title, {**summary, **provenance([result._data]), **details}))
        return _plain(summary)

    def overfit_audit(self, market, *, method="both", **options):
        from .report import ResearchResult, _plain, provenance

        window = {key: options.pop(key) for key in ("scope", "start_day", "end_day") if key in options}
        dsr_options = {key: options.pop(key) for key in ("risk_free_rate", "benchmark_sharpe", "prior_trials")
                       if key in options}
        if method not in ("both", "dsr", "pbo") or method == "dsr" and options or method == "pbo" and dsr_options:
            raise ValueError("incompatible overfit audit method and options")
        session = self._session(market)
        panels, summary = {}, {}
        if method in ("both", "dsr"):
            dsr = session.dsr(**window, **dsr_options)
            # The SDK omits verified if the estimate itself is unavailable.
            summary["dsr"] = _pick({"verified": None, **dsr._data}, *_AUDIT, "audit_tier", "warnings",
                                   "dsr", "dsr_null", "psr", "trial_spec_hash", "trial_experiment_hash",
                                   "sharpe_annualized", "n_obs", "common_start_day", "common_end_day")
            # Put the audit statistics first in the HTML panel's bounded table.
            panels["dsr"] = {**summary["dsr"], **dsr._data}
        if method in ("both", "pbo"):
            pbo = session.pbo(**window, **options)
            # CSCV reports eligible and excluded counts, but no DSR verification or effective N.
            stats = _pick(pbo, "audit_tier", "warnings", "pbo", "prob_oos_loss", "metric", "n_strategies",
                          "n_degenerate_excluded", "n_blocks", "approximate", "sampled", "n_combinations",
                          "total_combinations", "mc_standard_error", "common_start_day", "common_end_day")
            summary["pbo"] = dict(**stats, n_raw=pbo["n_strategies"] + pbo["n_degenerate_excluded"],
                                  degraded_by_compression=pbo["approximate"], verified=None, n_eff=None)
            panels["pbo"] = {**summary["pbo"], **pbo._data}
        meta = provenance(panels.values())
        overview = dict(method=method, scope=window.get("scope", "full"),
                        **_pick(summary.get("dsr") or summary["pbo"], *_AUDIT))
        first = next(iter(panels.values()))
        overview["trial_pool"] = first["trial_pool"]
        screening = first.get("screening")
        if any(p.get("screening")!=screening for p in panels.values()):
            raise ValueError("screening history changed during calculation, repeat overfit_audit")
        if screening:
            overview["screening"] = screening
        self._remember("overfit_audit", ResearchResult("Overfit audit", dict(**overview, **meta, panels=panels)))
        return _plain(dict(**summary, **overview, **_pick(meta, "audit_tier", "warnings", "user_attested_features")))

    def attribution(self, market, strategy=None, *, trial_id=None, export_html=None, export_diagnostic=None,
                    _frame=None, **options):
        from .attribution import _attribution
        from .report import ResearchResult, _plain, provenance

        from ._diagnostic_file import attribution_summary, _diagnostic_bytes
        from ._local_json import _atomic_write, _write_pair
        if (strategy is None)==(trial_id is None):
            raise ValueError("choose strategy or trial_id")
        if export_diagnostic is not None:
            self.workspace.check()
            diagnostic = self.workspace.diagnostic_path(export_diagnostic)
        path = self.workspace.report_path(export_html) if export_html is not None else None
        if trial_id is None:
            with self._capture(market, diagnostic=True) as session:
                result = _attribution(session, market, strategy, **options)
        else:
            from ._ui_data import _trial_key
            from ._replay import check_attribution, replay_attribution
            key = _trial_key(trial_id)
            book = self._session(market)
            if tuple(key[:3])!=book._identity or tuple(key[3:]) not in book._rows:
                raise ValueError("unknown trial_id on this market")
            result = replay_attribution(book,key[3],key[-1],options)
        summary = _backtest(result,"warnings", "user_attested_features", "accounting_residual_atoms",
                        "group_by", "counterfactual")
        compact, symbols = attribution_summary(result._data)
        summary.update(compact)
        brinson = compact["brinson"]
        if brinson:
            linked = brinson["linked_by_group"]
            ordered = sorted(linked, key=lambda group: abs(linked[group]), reverse=True)
            summary["brinson"] = {**brinson, "linked_by_group": {k: linked[k] for k in ordered[:20]}}
            if len(linked) > 20:
                summary["truncated_fields"]["brinson_groups"] = len(linked)
        report = ResearchResult(result.title, {**summary, **provenance([result._data]), "symbols": symbols,
                                "brinson": brinson,
                                **_pick(result, "nav_atoms", "benchmark_nav_atoms")})
        if result.get("option_risk") is not None:
            report._data["option_risk"] = result["option_risk"]
        if result.get("option_events") is not None:
            report._data["options"] = result["options"]
            for key in ("option_events","option_marks","hedge_events"):
                report._data[key] = result[key][:100]
                report._data[key+"_total"] = len(result[key])
        # Include actual output sizes and the caller's encoded JSON-RPC id before any write.
        files = []
        root = self.workspace.root
        if export_diagnostic is not None:
            raw = _diagnostic_bytes(result)
            files.append((diagnostic,raw))
        if path is not None:
            html = report.to_html().encode("utf-8")
            files.append((path,html))
            summary["report"] = dict(path=path.relative_to(root).as_posix(),bytes=len(html),
                                     **_pick(report,"audit_tier","warnings"))
        if export_diagnostic is not None:
            summary["diagnostic"] = dict(path=diagnostic.relative_to(root).as_posix(),bytes=len(raw))
        response = _plain(summary)
        if _frame is not None:
            response = _frame(response)
        with self._publish(market, bool(files), read=trial_id is not None and not files):
            if trial_id is not None:
                check_attribution(book,result)
            if export_diagnostic is not None:
                self.workspace.check()
            if len(files)==2:
                _write_pair(*files)
            elif files:
                _atomic_write(*files[0])
            self._remember("attribution", report)
        return response

    def export_report(self, market, name, *, strategy=None, source="latest", kind="html", next_date=None, **rules):
        if kind == "orders":
            from .orders import _plan_orders

            if strategy is None or source != "latest":
                raise ValueError("order export requires a strategy and no cached source")
            doc = _plan_orders(self.research_only, self._session(market), strategy,
                               name=name, next_date=next_date, **rules)
            path = self.workspace.order_path(name)
            summary = _pick(doc, "audit_tier", "warnings", "paper_only", "spec_hash", "as_of_date",
                            "execution_date", "status", "order_count", "user_attested_features")
            return dict(summary, blocked_count=len(doc["blocked"]), path=path.relative_to(self.workspace.root).as_posix())
        if next_date is not None:
            raise ValueError("next_date requires kind=orders")
        path = self.workspace.report_path(name)
        if strategy is not None:
            from . import sdk
            from .report import report

            if source != "latest":
                raise ValueError("choose a strategy or a cached report source")
            with self._capture(market, diagnostic=True) as session:
                if session is None:
                    row, = sdk.evaluate_batch(market._bind(self.workspace.root), [strategy], detail=True, **rules)
                else:
                    row, = session.evaluate_batch([strategy], detail=True, **rules)
            result = report(row, title="Backtest")
        else:
            if rules:
                raise ValueError("execution rules require a strategy")
            if source == "combined":
                result = self._combined()
            elif source in self._reports:
                result = self._reports[source]
            else:
                raise ValueError(f"no {source} result for this market in the current session")
        panels = result.get("panels",{})
        attribution = panels.get("attribution",result)
        frozen = attribution.get("trial_id") is not None
        with self._publish(market if strategy is not None or frozen else None):
            if frozen:
                from ._replay import check_attribution
                check_attribution(self._session(market),attribution)
            if panel := panels.get("dsr") or panels.get("pbo"):
                from .session import Session, _trial_pool
                from ._screens import check_summary
                saved = panel["trial_pool"]
                window = _pick(saved,"scope","start_day","end_day")
                book = Session(market,workspace=self.workspace.root,max_return_bytes=32 << 20)
                rows = book._stat_records(**window)
                if _trial_pool(rows,**window)!=saved:
                    raise ValueError("trial pool changed, repeat overfit_audit before exporting")
                check_summary(self.workspace.root,market,panel.get("screening"))
            return _save_html(result, path, self.workspace.root)
