"""Render research results for terminals, notebooks and offline browsers."""
from itertools import islice
from math import isfinite
from operator import itemgetter

import numpy as np

from . import _margin
from .report import _IDENTITY, _WINDOW, _panel

CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none';"
CSS = """
.tanvil-rpt{max-width:960px;margin:1rem auto;padding:24px;background:#fff;color:#182935;
font:15px/1.55 system-ui,sans-serif;border:1px solid #ced8dd;border-radius:8px;color-scheme:light}
.tanvil-rpt h1,.tanvil-rpt h2{line-height:1.2;color:#173b4a}
.tanvil-rpt h1{font-size:1.65rem;margin:0 0 .65rem}.tanvil-rpt h2{font-size:1.13rem}
.tanvil-rpt p{margin:.3rem 0 .7rem}.tanvil-rpt .audit{background:#edf4f6;padding:12px;border-left:4px solid #28667b}
.tanvil-rpt .verified{border-color:#28644b}.tanvil-rpt .chart-grid{display:grid;gap:14px;
grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr))}
.tanvil-rpt figure{margin:0;border:1px solid #d9e3e9;border-radius:6px;padding:8px;background:#fff}
.tanvil-rpt svg{display:block;width:100%;height:auto;background:#fff;color:#182935}
.tanvil-rpt figcaption{margin:.2rem .5rem;color:#263f50}.tanvil-rpt summary{cursor:pointer;padding:.5rem 0}
.tanvil-rpt table{border-collapse:collapse;width:100%;color:#182935;background:#fff}
.tanvil-rpt th,.tanvil-rpt td{text-align:start;padding:.3rem .5rem;border-bottom:1px solid #d9e3e9}
.tanvil-rpt .table-wrap{overflow:auto}.tanvil-rpt .number{text-align:end;font-variant-numeric:tabular-nums}
"""


_PORTFOLIO = ("weighting", "vol_window", "max_participation_bps", "impact_bps")
_EXTENDED = {"execution_price": "open", "limit_offset_bps": None, "carry_unfilled_days": 0,
             "group_feature": None, "max_group_weight_bps": None, "max_group_net_weight_bps": None,
             "target_vol_bps": None, "target_vol_window": None, "target_vol_max_scale_bps": None,
             "max_turnover_bps": None, "borrow_rate_feature": None,
             "spread_feature": None, "volume_feature": None,
             "impact_vol_window": None, "impact_vol_fallback_bps": None,
             "delist_mode": "explicit", "delist_haircut_bps": None, "delist_stale_days": None}
_EXTENDED_ITEMS = tuple(_EXTENDED.items())
_EXTENDED_VALUES = itemgetter(*_EXTENDED)
_EXTENDED_DEFAULTS = tuple(_EXTENDED.values())
_MARGIN_CONFIG = (*_PORTFOLIO, *_margin.LEGS, *_margin.ACCOUNT, "max_weight_bps", "cash_rate_bps")


def _margin_accounts(data):
    """Report one account for a continuous ledger, each test account for CV."""
    row = data.get("continuous", data)
    if row.get("config"):
        if row["config"].get("initial_margin_bps") is not None:
            yield "", row
        return
    for i, trial in enumerate(data.get("trials", ()), 1):
        if trial.get("config", {}).get("initial_margin_bps") is not None:
            yield f" trial {i}", trial
    for i, fold in enumerate(data.get("folds", ()), 1):
        if "test" in fold and fold["test"].get("config", {}).get("initial_margin_bps") is not None:
            yield f" fold {i}", fold["test"]
        for candidate in fold.get("candidates", ()):
            test = candidate["test"]
            if test.get("config", {}).get("initial_margin_bps") is not None:
                yield f" fold {i} / {candidate['candidate']}", test


def _execution(data, *, inherited=None):
    row = data.get("continuous", data)
    meta = {k: row.get(k) for k in (*_IDENTITY, *_WINDOW, "spec_hash", "experiment_hash",
                                    "common_start_day", "common_end_day", "scope")}
    if data.get("selection_id"):
        meta.update(selection_id=data["selection_id"], selection_hash=data.get("selection",data).get("selection_hash"))
    if row.get("verification_scope")=="recorded_execution":
        from ._diagnostic_file import replay_fields
        meta.update(replay_fields(row))
    if inherited is None:
        # The primary identity is shared by JSON and HTML. Its configuration
        # already lives on the result (or continuous ledger).
        return meta
    if "screening" in data:
        meta["screening"] = data["screening"]
    if "trial_pool" in data:
        meta["trial_pool"] = data["trial_pool"]
    config = row.get("config")
    if config and "weighting" in config:
        margin = config.get("initial_margin_bps") is not None
        rules = {k: config.get(k) for k in (_MARGIN_CONFIG if margin else _PORTFOLIO)}
        for k, default in _EXTENDED_ITEMS:
            value = config.get(k, default)
            if value != default:
                rules[k] = value
        rules.update((k, config[k]) for k in _margin.PERCENTAGES if k in config)
        if rules != inherited.get("config"):
            meta["config"] = rules
        if margin:
            meta.update((k, row.get(k)) for k in _margin.METRICS)
    elif data.get("trials") or data.get("folds"):
        accounts = {}
        total = 0
        for total, (label, account) in enumerate(_margin_accounts(data), 1):
            if total <= 256:
                accounts[label.strip()] = _execution(account, inherited={})
        if accounts:
            meta["margin_accounts"] = accounts
        if total > 256:
            meta["margin_accounts_total"] = total
    if row.get("schedule") and row["schedule"] != inherited.get("schedule"):
        meta["schedule"] = row["schedule"]
    return meta


def _text(value):
    # Match html.escape(quote=True) without loading the HTML decoder's entity table.
    return (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#x27;"))


def _number(value):
    if value is None:
        return "—"
    if isinstance(value, (float, np.floating)):
        return format(value, ".5g") if isfinite(value) else "—"
    return str(value)


def _scalars(data):
    ignore = {"audit_tier", "dataset_sha256", "universe_mask_hash", "spec_hash", "price_mode", *_margin.METRICS}
    return [(k, v) for k, v in data.items() if k not in ignore and isinstance(v, (str, int, float, bool))]


def _extrema(values, markers=()):
    n = len(values)
    if n <= 400:
        return np.arange(n)
    keep = [[0, n-1, *markers]]
    # Same contiguous buckets and first-tie rule as array_split, with at
    # most two vectorized reductions per extremum instead of 197 gathers.
    width, extra = divmod(n - 2, 197)
    start = 1
    for rows, size in ((extra, width + 1), (197 - extra, width)):
        if rows:
            end = start + rows * size
            block = values[start:end].reshape(rows, size)
            offsets = np.arange(start, end, size)
            keep.append(offsets + block.argmin(axis=1))
            keep.append(offsets + block.argmax(axis=1))
            start = end
    return np.asarray(sorted(set(np.concatenate(keep))), dtype=np.intp)


def _figure(title, elements, note="", height=200):
    label = _text(title)
    return (f'<figure><svg viewBox="0 0 560 {height}" role="img" aria-label="{label}">'
            f'<rect width="560" height="{height}" fill="#fff"/>'
            f'{elements}</svg><figcaption>{label}{_text(note)}</figcaption></figure>')


def _line(title, values, benchmark=None, drawdown=False):
    x = np.asarray(values, dtype=float)
    if len(x) < 2 or not np.isfinite(x).all():
        return ""
    y = None if benchmark is None else np.asarray(benchmark, dtype=float)
    if y is not None and (y.shape != x.shape or not np.isfinite(y).all()):
        y = None
    high = np.maximum.accumulate(x)
    water = 1. - np.divide(x, high, out=np.ones_like(x), where=high > 0.)
    peak, trough = int(x.argmax()), int(water.argmax())
    series = -water if drawdown else x
    low, top = float(series.min()), float(series.max())
    if y is not None and not drawdown:
        low, top = min(low, float(y.min())), max(top, float(y.max()))
    if drawdown and top == low:
        low = top - 1.
    spread = top - low or 1.
    if not isfinite(spread):
        return ""

    def point(i, value):
        return (30 + i/(len(x)-1)*510, 174 - (value-low)/spread*148)

    def trace(data, color, extra=()):
        # Keep scalar coordinates when NumPy reports underflow.
        ids = _extrema(data, extra)
        if np.geterr()["under"] == "ignore":
            xs, ys = point(ids, data[ids])
            pairs = zip(xs.tolist(), ys.tolist())
        else:
            pairs = (point(i, float(data[i])) for i in ids.tolist())
        points = " ".join(f"{a:.2f},{b:.2f}" for a, b in pairs)
        return f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2"/>'

    marker = trough if drawdown else peak
    px, py = point(marker, series[marker])
    items = '<path d="M30 15V174H540" stroke="#b1c3cd" fill="none"/>'
    if y is not None and not drawdown:
        items += trace(y, "#886331")
    items += trace(series, "#236881", (peak, trough))
    items += f'<circle cx="{px:.2f}" cy="{py:.2f}" r="4" fill="#236881"><title>day {marker} · {_number(series[marker])}</title></circle>'
    note = f" · day {marker} · {_number(series[marker])}"
    if not drawdown:
        note += f" atoms · USD {series[marker]/10_000:,.2f} (10,000 atoms = 1 USD)"
    return _figure(title, items, note)


def _bars(title, names, values, horizontal=False, allow_gaps=False):
    values = np.asarray(values, dtype=float)
    observed = np.isfinite(values)
    if not values.size or (not allow_gaps and not observed.all()):
        return ""
    maximum = max(float(np.max(np.abs(values), where=observed, initial=0.)), np.finfo(float).tiny)
    bars = []
    missing = []
    height = len(values) * 18 + 32 if horizontal and len(values) > 11 else 200
    spacing = (height - 45 if horizontal else 510) / len(values)
    for i, (name, value) in enumerate(zip(names, values)):
        if not observed[i]:
            missing.append(str(name))
            continue
        scaled = float(value)/maximum
        color = "#286e85" if value >= 0 else "#a05233"
        label = f"<title>{_text(name)} · {_text(_number(value))}</title>"
        if horizontal:
            x, y, w, h = 375+min(0., scaled)*150, 18+i*spacing, abs(scaled)*150, min(12, spacing*.8)
            bars.append(f'<text x="12" y="{27+i*spacing:.2f}" fill="#182935" font-size="9">{_text(str(name)[:26])}</text>')
        else:
            x, y, w, h = 30+i*spacing, 99-max(0., scaled)*75, spacing*.83, abs(scaled)*75
        bars.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" fill="{color}">{label}</rect>')
    axis = f'M375 15V{height-17}' if horizontal else 'M24 99H540'
    note = " · No observations in " + ", ".join(missing) if missing else ""
    return _figure(title, f'<path d="{axis}" stroke="#b1c3cd"/>' + "".join(bars), note, height)


def _risk_points(x):
    finite = np.flatnonzero(np.isfinite(x))
    return finite[_extrema(x[finite])]


def _sensitivity(title, dates, values):
    """Keep true extrema and break the stroke across missing snapshots."""
    x = np.asarray(values,dtype=float)
    known = np.isfinite(x)
    if not known.any():
        return _figure(title,'<text x="30" y="100">No priced observations</text>')
    low,high = float(x[known].min()),float(x[known].max())
    span = high-low or 1.
    if not isfinite(span):
        return ""
    missing = (~known).cumsum()
    def y(v):
        return 102 if high==low else 169-(v-low)/span*134
    path = []
    points = _risk_points(x).tolist()
    for k,i in enumerate(points):
        op = "L" if k and missing[points[k-1]]==missing[i] else "M"
        path.append(f'{op}{35+490*i/max(1,len(x)-1):.2f} {y(float(x[i])):.2f}')
        if op=="M" and (k+1==len(points) or missing[points[k+1]]!=missing[i]):
            path.append("h0.1")
    zero = f'<path d="M35 {y(0):.2f}h490" stroke="#adbec6"/>' if low<=0<=high else ""
    labels = (f'<text x="35" y="20">{_number(high)}</text><text x="35" y="193">{_number(low)}</text>'
              f'<text x="525" y="20" text-anchor="end">{int(known.sum())} / {len(x)} days</text>')
    line = f'<path d="{" ".join(path)}" stroke="#007967" fill="none" stroke-width="2" stroke-linecap="round"/>'
    return _figure(title,labels+zero+line,f" · {dates[0]} – {dates[-1]}")


def _table(caption, headings, rows):
    header = "".join(f'<th scope="col">{_text(h)}</th>' for h in headings)
    body = "".join("<tr>" + "".join(f"<td>{_text(_number(v))}</td>" for v in row) + "</tr>" for row in rows)
    return (f'<div class="table-wrap"><table><caption>{_text(caption)}</caption>'
            f'<thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>')


def _portfolio_rows(label, data):
    """Show actual per-fold settings when a continuous run changes rules."""
    row = data.get("continuous", data)
    folds = data.get("folds", ())
    if row.get("config") and not row.get("schedule") and not (folds and "weighting" in folds[0]):
        yield label, row["config"]
    if not folds:
        for i, segment in enumerate(row.get("schedule") or (), 1):
            yield f"{label} segment {i}", segment
    for i, trial in enumerate(data.get("trials", ()), 1):
        if trial.get("config"):
            yield f"{label} trial {i}", trial["config"]
    for i, fold in enumerate(folds, 1):
        if "weighting" in fold:
            yield f"{label} fold {i}", fold
        elif fold.get("test", {}).get("config"):
            yield f"{label} fold {i}", fold["test"]["config"]
        elif "candidates" in fold:
            for candidate in fold["candidates"]:
                if candidate["test"].get("config"):
                    yield f"{label} fold {i} / {candidate['candidate']}", candidate["test"]["config"]


def _source_labels(sources):
    """Compact consecutive indices while preserving order and group names."""
    parts = []
    prefix = None
    for label in sources:
        stem, space, num = label.rpartition(" ")
        if not space or not num.isascii() or not num.isdecimal() or num.startswith("0"):
            prefix = None
            parts.append(label)
            continue
        i = int(num)
        if stem != prefix or i != last + 1:
            first = num if stem == prefix else label
            parts.append(first)
        else:
            parts[-1] = f"{first}–{num}"
        prefix, last = stem, i
    return ", ".join(parts)


def _portfolio_table(data, panels):
    groups = {}
    active = set()
    has_margin = False
    wf = panels.get("walk_forward", {})
    duplicated = (not data.get("folds") and wf.get("folds") and (
        (bool(data.get("experiment_hash")) and data["experiment_hash"] == wf.get("experiment_hash")) or
        (bool(data.get("spec_hash")) and data["spec_hash"] == wf.get("continuous", {}).get("spec_hash"))))
    for label, panel in (("Primary", data), *panels.items()):
        if label == "Primary" and duplicated:
            continue
        if (label == "walk_forward" and data.get("folds") and
                (data["folds"] is panel.get("folds") or
                 data.get("experiment_hash") and data["experiment_hash"] == panel.get("experiment_hash"))):
            continue
        parent = panel.get("continuous", panel).get("config") or {}
        margin = parent.get("initial_margin_bps") is not None
        inherited_values = tuple(parent.get(k, default) for k, default in _EXTENDED_ITEMS)
        for source, config in _portfolio_rows(label, panel):
            if "weighting" not in config:
                continue
            key = (config["weighting"], config.get("vol_window"),
                   config.get("max_participation_bps"), config.get("impact_bps"))
            legs = ()
            if margin or config.get("initial_margin_bps") is not None:
                has_margin = True
                legs = tuple(config.get(k) for k in _margin.LEGS)
            if config is parent:
                values = inherited_values
            else:
                try:
                    values = _EXTENDED_VALUES(config)
                except KeyError:
                    values = tuple(config.get(k, v) for k, v in zip(_EXTENDED, inherited_values))
            overrides = ()
            if values != _EXTENDED_DEFAULTS:
                overrides = tuple((k, v) for (k, default), v in zip(_EXTENDED_ITEMS, values) if v != default)
                active.update(k for k, _ in overrides)
            for k in _margin.PERCENTAGES:
                if k in config:
                    overrides += ((k, config[k]),)
                    active.add(k)
            groups.setdefault((key, legs, overrides), []).append(source)
    extra = tuple(k for k in (*_EXTENDED, *_margin.PERCENTAGES) if k in active)
    columns = ("Source", *_PORTFOLIO, *(_margin.LEGS if has_margin else ()), *extra)
    rows = []
    for (rules, legs, overrides), sources in groups.items():
        label = "All sources" if len(groups) == 1 and len(sources) > 1 else _source_labels(sources)
        if has_margin and not legs:
            legs = (None,) * len(_margin.LEGS)
        values = dict(overrides)
        rows.append((label, *rules, *legs, *(values.get(k, _EXTENDED.get(k)) for k in extra)))
    return columns, rows


def _fragment(result):
    data, panels = result._data, result.get("panels", {})
    panels = {name: _panel(value) for name, value in panels.items()}
    wf, cv = panels.get("walk_forward", {}), panels.get("purged_cv", {})
    dsr, pbo = panels.get("dsr", {}), panels.get("pbo", {})
    attr = panels.get("attribution", {})
    kind = result.get("audit_tier", "EXTERNAL_MATRIX")
    style = "audit verified" if kind == "VERIFIED_CAUSAL" else "audit"
    data_hash = str(result.get("dataset_sha256") or "unavailable")[:12]
    features = ", ".join(map(str, result.get("user_attested_features", ()))) or "None"
    warnings = "".join(f"<li>{_text(w)}</li>" for w in result.get("warnings", ()))
    primary = data.get("continuous", data)
    nav = primary.get("nav_atoms", [])
    bench = primary.get("benchmark_nav_atoms")
    if bench is None and len(nav) and attr.get("benchmark_nav_atoms") is not None:
        identity = data.get("primary") or _execution(data)
        if (identity.get("start_day") is not None and attr.get("start_day") is not None
                and all(identity.get(k) is not None and identity[k] == attr.get(k)
                        for k in ("dataset_sha256", "spec_hash"))):
            candidate = attr["benchmark_nav_atoms"]
            offset = identity["start_day"] - attr["start_day"]
            if 0 <= offset and offset + len(nav) <= len(candidate) and candidate[offset] > 0:
                bench = [v/candidate[offset]*nav[0] for v in candidate[offset:offset+len(nav)]]
    plots = [_line("Net asset value", nav, bench), _line("Drawdown", nav, drawdown=True)]
    folds = wf.get("folds", data.get("folds", ()))
    if any("oos" in fold for fold in folds):
        observed = [fold.get("oos", {}) for fold in folds]
        returns = [row.get("net_return") if row.get("n_obs") != 0 else None for row in observed]
        labels = [f"Fold {i}" for i in range(1, len(folds)+1)]
        plots.append(_bars("Walk-forward out-of-sample return", labels, returns, allow_gaps=True))
    sample = pbo.get("logits", data.get("logits"))
    if sample is not None and len(sample):
        counts, limits = np.histogram(sample, bins=24)
        plots.append(_bars("CSCV logit distribution (per-split mean)", [f"{a:.2f} to {b:.2f}" for a,b in zip(limits,limits[1:])], counts))
    attr = attr or data
    linked = getattr(attr, "_brinson_fields", None)
    brinson = linked("linked_by_group") if linked else attr.get("brinson")
    contributions = (brinson or {}).get("linked_by_group", {})
    ordered = sorted(contributions, key=lambda name: abs(contributions[name]), reverse=True)[:20]
    plots.append(_bars("Linked Brinson contributions", ordered, [contributions[k] for k in ordered], horizontal=True))
    securities = sorted(attr.get("symbols", ()), key=lambda row: row.get("net_pnl_atoms", 0), reverse=True)
    if len(securities) > 30:
        rest = securities[15:-15]
        securities = securities[:15] + securities[-15:] + [
            {"symbol": f"Other ({len(rest)})", "net_pnl_atoms": sum(s.get("net_pnl_atoms",0) for s in rest),
             "borrow_fee_atoms": sum(s.get("borrow_fee_atoms", 0) for s in rest)}]
    tables = [_table("Summary", ("Metric", "Value"), _scalars(data)[:24])]
    if attr.get("verification_scope")=="recorded_execution":
        from ._diagnostic_file import replay_fields
        tables.append(_table("Recorded trial · execution and precision", ("Field", "Value"),
                             replay_fields(attr).items()))
    if screening := (data.get("screening") or dsr.get("screening") or pbo.get("screening")):
        tables.append(_table("Screening history · excluded from strategy trial counts",
                             ("Metric", "Value"), screening.items()))
    if primary.get("option_fills") is not None:
        tables.append(_table("Options", ("Metric", "Value"),
                             ((k,v) for k,v in _scalars(primary) if k.startswith(("option_","hedge_")) or k=="open_contracts")))
        if rules := primary.get("options"):
            tables.append(_table("Strategy", ("Rule", "Setting"), rules.items()))
        for key, title, fields in (
            ("option_events", "Option events", ("day","contract","tranche","event","contracts","price_atoms","fee_atoms",
                "cash_atoms","shares","settle_day","decision_at","at","reason")),
            ("hedge_events", "Stock delta hedges", ("day","underlying","decision_at","at","shares","target_shares",
                "price_atoms","fee_atoms")),
            ("option_marks", "Option marks", ("day","contract","tranche","contracts","price_atoms","source","age","at","available_at"))):
            if rows := primary.get(key):
                total = primary.get(key+"_total",len(rows))
                tables.append(_table(f"{title} · {min(100,total)} of {total}", fields,
                                     ([r.get(k) for k in fields] for r in rows[:100])))
    if risk := attr.get("option_risk"):
        tables.append(_table("Option risk · explanatory only", ("Metric", "Value"),
                             [*_scalars(risk),*(risk.get("parts_usd") or {}).items()]))
        if daily := risk.get("daily"):
            for key,title in (("delta","Net Delta · sum of equivalent shares"),("gamma","Net Gamma · shares per USD"),
                              ("vega","Net Vega · USD per 1.0 IV"),("theta","Net Theta · USD per year"),
                              ("margin_utilization","Option margin / NAV")):
                plots.append(_sensitivity(title,daily["date"],daily[key]))
        if stress := risk.get("stress"):
            tables.append(_table(f'Spot × IV · portfolio P&L (USD) · {stress["date"]} · day {stress["day"]}',
                ["Spot / IV",*(f"{v:+g} vol pts" for v in stress["iv_points"])],
                ([f"{s:+g}%",*row] for s,row in zip(stress["spot_pct"],stress["pnl_usd"]))))
        if risk.get("scenarios"):
            tables.append(_table("Closing option shocks", ("Shock","P&L (USD)"),
                                 ((x["shock"],x["pnl_usd"]) for x in risk["scenarios"])))
    columns, settings = _portfolio_table(data, panels)
    if settings:
        tables.append(_table("Portfolio construction", columns, settings))
    accounts = {}
    if "bottom_k" in columns:
        for label, panel in (("Primary", data), *panels.items()):
            for suffix, account in _margin_accounts(panel):
                key = account.get("spec_hash") or (label, suffix)
                accounts.setdefault(key, (label + suffix, account))
    if accounts:
        fields = (*_margin.ACCOUNT, "max_weight_bps", "cash_rate_bps", "cash_interest_atoms", *_margin.METRICS)
        tables.append(_table("Margin account", ("Source", "Metric", "Value"),
            ((source, k, row.get(k, row["config"].get(k))) for source, row in islice(accounts.values(), 20) for k in fields)))
        if len(accounts) > 20:
            tables.append(f"<p>{len(accounts)-20} additional margin accounts omitted.</p>")
    for label, section in (("Deflated Sharpe", dsr), ("CSCV", pbo), ("Purged cross-validation", cv)):
        if section:
            tables.append(_table(label, ("Metric", "Value"), _scalars(section)[:16]))
    if detail := attr.get("breakdown"):
        metrics = ("n_obs", "net_return", "sharpe", "max_drawdown", "turnover")
        for title, key, rows in (("Calendar year", "year", detail["by_year"]),
                                 ("Market regime · prior 20 sessions", "regime", detail["by_regime"]),
                                 ("Cost stress · " + detail["scaled_costs"], "multiple", detail["cost_stress"])):
            fields = (key, *metrics) + (("unavailable",) if key == "multiple" else ())
            tables.append(_table(title, fields, ([row.get(k) for k in fields] for row in rows)))
        tables.append(_table("Drawdown recovery", ("Metric", "Value"), detail["recovery"].items()))
    if securities:
        borrow = (attr.get("config") or {}).get("initial_margin_bps") is not None
        headings = ("Symbol", "Sector", "Net P&L (atoms)") + (("Borrow fee (atoms)",) if borrow else ())
        tables.append(_table("Security contributions", headings,
            [(s["symbol"], s.get("sector", ""), s.get("net_pnl_atoms")) +
             ((s.get("borrow_fee_atoms"),) if borrow else ()) for s in securities]))
    graph = ''.join(plots)
    return (f'<style>{CSS}</style><article class="tanvil-rpt"><header><h1>{_text(result.title)}</h1>'
            f'<div class="{style}"><strong>{_text(kind)}</strong> · dataset {_text(data_hash)}'
            f'<br>Attested features · {_text(features)}'
            '<br>Upstream point-in-time availability is unverified.'
            + (f'<ul>{warnings}</ul>' if warnings else '') + '</div></header>'
            + (f'<section class="chart-grid" aria-label="Research charts">{graph}</section>' if graph else '')
            + f'<details><summary>Research diagnostics</summary>{"".join(tables)}</details></article>')
