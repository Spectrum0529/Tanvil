"""Attribution summaries. Group each close-to-close return by its ending session."""
from decimal import Context, Decimal, MAX_EMAX, MIN_EMIN, localcontext
from sys import float_info

import numpy as np

from . import _engine
from ._numeric import _centered_sharpe


def _regimes(m, start, reset, count):
    """Use only the 20 equal-weight universe returns known at the preceding close."""
    first = max(reset, start-20)
    periods = start + count - 1 - first
    labels = np.full(count, "unknown")
    if periods >= 20:
        weights, pnl = _engine.benchmark_inputs(m.handle, first, periods, bytes(2*len(m.data.symbols)), 1)
        returns = np.where(np.frombuffer(weights, "<f8") > 0, np.frombuffer(pnl, "<f8"), np.nan)
        windows = np.lib.stride_tricks.sliding_window_view(1+returns, 20)
        with np.errstate(over="ignore", under="ignore", invalid="ignore"):
            trend = windows.prod(axis=1)-1
        states = labels[-len(trend):]
        states[:] = np.select([~np.isfinite(trend), trend > 1e-12, trend < -1e-12],
                              ["unknown", "up", "down"], default="flat")
        # Adding one to a large loss can destroy the remaining wealth. Also
        # recheck decisions within the rounding error of the 20-day product.
        uncertain = (windows.min(axis=1) < .5) | (np.abs(np.abs(trend)-1e-12) <= 128*float_info.epsilon)
        daily = {}
        with localcontext(Context(prec=80)):
            for i in np.flatnonzero(uncertain).tolist():
                wealth = Decimal(1)
                for day in range(first+i, first+i+20):
                    if day not in daily:
                        rows = m.handle.benchmark_day(day)
                        daily[day] = sum(Decimal(a)/b for _,a,b in rows)/len(rows)
                    wealth *= daily[day]
                change = wealth-1
                limit = Decimal("1e-12")
                states[i] = ("unknown" if change > float_info.max else "up" if change > limit else
                             "down" if change < -limit else "flat")
    return labels.tolist()


def _recovery(nav, dates):
    peak = sessions = days = 0
    for i in range(1, len(nav)):
        if nav[i] >= nav[peak]:
            if i > peak+1:
                sessions = max(sessions, i-peak)
                days = max(days, int(dates[i])-int(dates[peak]))
            peak = i
    return dict(longest_recovery_sessions=sessions, longest_recovery_days=days,
                open_drawdown_sessions=len(nav)-1-peak, open_drawdown_days=int(dates[-1])-int(dates[peak]))


def _periods(key, labels, nav, returns, traded):
    periods = {}
    for i, label in enumerate(labels):
        periods.setdefault(label, []).append(i)
    for label, indices in periods.items():
        # Within a run the intermediate NAVs cancel. Across disjoint runs
        # link only their endpoints, keeping the integer drop and recovery.
        with localcontext(Context(prec=80, Emax=MAX_EMAX, Emin=MIN_EMIN)):
            end = base = divisor = peak = Decimal(1)
            drawdown = Decimal(0)
            prior = None
            volume = capital = 0
            for i in indices:
                if i != prior:
                    base, divisor = end, divisor*nav[i]
                after = nav[i+1]
                end = base*after
                level = end/divisor
                peak = max(peak, level)
                drawdown = max(drawdown, (peak-level)/peak)
                volume += traded[i]
                capital += after
                prior = i+1
            value = min(float(level-1), float_info.max)
        try:
            turnover = 252*volume/capital if capital else 0.
        except OverflowError:
            turnover = float_info.max
        yield {key:label, "n_obs":len(indices), "net_return":value, "max_drawdown":float(drawdown),
               "sharpe":_centered_sharpe(returns[indices])[0], "turnover":turnover}


def breakdown(m, raw, scenarios, warnings):
    start, n = raw["start_day"], raw["n_obs"]
    dates = m.data.dates[start:start+n+1]
    nav = raw["nav_atoms"][:n+1]
    years = (dates[1:].astype("datetime64[D]").astype("datetime64[Y]").astype("i8")+1970).tolist()
    regimes = _regimes(m, start, raw["reset_day"], n)
    inputs = nav, np.frombuffer(raw["returns_bytes"], "<f8"), raw.pop("audit_traded")
    stress = []
    for multiple in (1, 2, 3):
        r = raw if multiple == 1 else scenarios[multiple]
        if isinstance(r, str):
            warnings.append(f"cost_stress_{multiple}x_unavailable:{r}")
            stress.append(dict(multiple=multiple, unavailable=r))
            continue
        row = {k:r[k] for k in ("n_obs", "net_return", "annualized_return", "sharpe", "max_drawdown",
                                "turnover", "fees_atoms", "bankrupt", "n_margin_calls")}
        stress.append(dict(row, multiple=multiple, final_nav_atoms=nav[-1] if multiple==1 else r["final_nav_atoms"]))
    return dict(by_year=list(_periods("year", years, *inputs)), by_regime=list(_periods("regime", regimes, *inputs)),
                regime_rule="prior_20_sessions_equal_weight_universe", recovery=_recovery(nav, dates),
                cost_stress=stress, scaled_costs="slippage/spread, impact, fees, commissions, sell and dividend tax")
