"""Signed sensitivities on actual holdings. Model estimates never change the ledger."""
from bisect import bisect_right
from math import fsum, isfinite
from operator import itemgetter

from . import _engine
from .options import _DAY, _RISK, _number

_YEAR = 365*_DAY
_COMPONENTS = _RISK[1:]
_TIME = itemgetter(0)


def _visible(rows, stamp):
    i = bisect_right(rows,stamp,key=_TIME)
    return rows[i-1] if i else None


def _risk(m, date, c, v, mark, source, shocks, since, changes):
    if mark["source"]!="quote":
        return None
    day,at,j = mark["day"],mark["at"],c.underlying
    chain = m.options
    stamp = date*_DAY+at
    end = c.expiry*_DAY+c.expiry_at
    spot = mark["spot_atoms"]
    if not spot and at==chain.closes[day]:
        spot = int(m.close_atoms[day,j])
    if not spot or end<=stamp:
        return None
    curve = _visible(chain.curves[j],stamp)
    _,rate,yield_,borrow,nodes = curve if curve and curve[0]>=since else (0,0.,0.,0.,())
    if nodes:
        import numpy as np
        rate = float(np.interp((end-stamp)/_DAY,*zip(*nodes)))
    values = None
    origin = "model"
    if source=="external":
        end_obs = bisect_right(c.observations,stamp-at+chain.closes[day],key=_TIME)
        for i in range(end_obs-1,-1,-1):
            known,when,name,fields = c.observations[i]
            if known<stamp:
                break
            if when==stamp and None not in fields[:6]:
                values,origin = fields[:6],name
                break
        if values is None:
            return None
    scale = v.shares/v.multiplier
    scenarios = []
    grid = None
    if not values or shocks or changes:
        strike = (v.strike*v.multiplier-v.cash)/v.shares/10000
        dividends = [((ex-stamp)/_YEAR,amount/10000) for known,ex,amount,_ in chain.dividends[j]
                     if since<=known<=stamp<ex<end]
        dividends.sort()
        years = (end-stamp)/_YEAR
        if not values:
            # The chain and ledger already supply typed inputs. The same
            # native pricer as option_risk validates every model domain.
            try:
                status,iv,greeks = _engine.option_risk(spot/10000,strike,years,rate,yield_+borrow,
                    c.put,not c.european,False,dividends,mark["price_atoms"]/10000/scale,True)
            except (ValueError,OverflowError):
                return None
            if status!="ok":
                return None
            values = (iv,*(scale*q for q in greeks[1:]))
        if changes or shocks:
            try:
                moves = _engine.option_grid(spot/10000,strike,years,rate,yield_+borrow,c.put,not c.european,
                                             dividends,values[0],source=="external",changes,shocks)
            except (ValueError,OverflowError):
                moves = [None if any(change) else 0. for change in (*changes,*shocks)]
            grid,scenarios = moves[:len(changes)],moves[len(changes):]
    size = mark["contracts"]*v.multiplier
    return dict(day=day,contract=c.id,underlying=m.symbols[j],source=origin,at=at,stamp=stamp,spot=spot/10000,
        rate=rate,iv=values[0],**{k:q*size for k,q in zip(_COMPONENTS,values[1:])},
        scenarios=[None if x is None else size*scale*x for x in scenarios],
        grid=None if grid is None else [None if x is None else size*scale*x for x in grid])


def grid_spec(grid,start,end):
    if grid is False:
        return None
    if grid is None:
        grid = {}
    if not isinstance(grid,dict) or grid.keys()-{"spot_pct","iv_points","day"}:
        raise ValueError("invalid stress grid")
    from .sdk import _bounded_integer
    result = dict(day=_bounded_integer("day",grid.get("day",end-1),start,end-1))
    for name,default,lo in (("spot_pct",[-20,-10,0,10,20],-100),("iv_points",[-10,0,10,20],-1000)):
        values = grid.get(name,default)
        if not isinstance(values,(tuple,list)) or not 1<=len(values)<=11:
            raise ValueError("expected 1..11 shocks per axis")
        axis = list(map(_number,values))
        if axis!=sorted(set(axis)) or axis[0]<=lo or axis[-1]>1000:
            raise ValueError("stress axes must increase within range")
        result[name] = axis
    return result


def _stress(raw,grid,positions,changes,dates):
    i = grid["day"]-raw["start_day"]
    stock = raw["nav_atoms"][i]
    if stock:
        stock -= sum(raw[k][i] for k in ("cash_atoms","unsettled_atoms","receivable_atoms","option_mark_atoms"))
    pnl = [None if any(p is None or p[k] is None for p in positions) else
           fsum([stock/10000*ds,*(p[k] for p in positions)]) for k,(ds,_) in enumerate(changes)]
    width = len(grid["iv_points"])
    return dict(grid,date=dates[i],stock_value_atoms=stock,positions=len(positions),incomplete_cells=pnl.count(None),
                pnl_usd=[pnl[k:k+width] for k in range(0,len(pnl),width)])


def _series(m,raw,rows):
    start,end = raw["start_day"],raw["end_day"]
    series = dict(date=m.dates[start:end].astype("datetime64[D]").astype(str).tolist(),
                  stock_delta=[],option_delta=[],margin_utilization=[],margin_atoms=[],delta=[],gamma=[],vega=[],theta=[])
    complete = 0
    for i,((stock,margin),nav) in enumerate(zip(raw["audit_option_account"],raw["nav_atoms"],strict=True)):
        marks = rows.get(i+start,())
        available = all(marks)
        complete += int(available and stock is not None)
        series["stock_delta"].append(stock)
        series["margin_atoms"].append(margin)
        series["margin_utilization"].append(margin/nav if nav>0 else None)
        for k in ("delta","gamma","vega","theta"):
            value = fsum(x[k] for x in marks) if available else None
            if k=="delta":
                series["option_delta"].append(value)
                value = value+stock if available and stock is not None else None
            series[k].append(value)
    return series,complete


def explain(m, raw, shocks, grid):
    for shock in shocks:
        if not isinstance(shock,dict) or shock.keys()-{"spot","volatility","rate","days"}:
            raise ValueError("unknown stress input")
        if any(not isfinite(_number(x)) for x in shock.values()) or shock.get("days",0)<0:
            raise ValueError("invalid shock")
    bumps = [(s.get("spot",0.),s.get("volatility",0.),s.get("rate",0.),s.get("days",0.)/365) for s in shocks]
    source = raw["options"]["risk_source"]
    last = raw["end_day"]-1
    dates = m.dates
    since = int(dates[raw["reset_day"]])*_DAY
    chain = m.options
    prior,exposures,by_day = {},[],{}
    stressed = []
    changes = [(s/100,v/100) for s in grid["spot_pct"] for v in grid["iv_points"]] if grid else []
    parts = dict.fromkeys(_COMPONENTS,0.)
    unpriced = intervals = priced = explained = other = 0
    # Trades include exercise cash and the stock delivered at its actual settlement mark.
    fees = sum(e["fee_atoms"] for e in raw["option_events"])
    trades = fees+sum(e["cash_atoms"]+e["shares"]*e["price_atoms"] for e in raw["option_events"])
    if (day := raw.get("bankruptcy_day")) is not None:
        trades += raw["option_mark_atoms"][day-raw["start_day"]]
    changed = {(e["day"],e["contract"]) for e in raw["option_events"]}
    for mark in raw["option_marks"]:
        day,name = mark["day"],mark["contract"]
        c = chain.contracts[chain.ids[name]]
        date = int(dates[day])
        v = _visible(c.terms,date)
        stress = grid and day==grid["day"]
        row = _risk(m,date,c,v,mark,source,bumps if day==last else (),since,changes if stress else ())
        matrix = row.pop("grid") if row else None
        if stress:
            stressed.append(matrix)
        by_day.setdefault(day,[]).append(row)
        if row is None:
            unpriced += 1
        else:
            exposures.append(row)
        value = mark["contracts"]*v.multiplier*mark["price_atoms"]
        trades += value if day==last else 0
        if name in prior:
            old,terms,start,base = prior[name]
            if (day,name) not in changed and day==old["day"]+1 and terms==v and mark["contracts"]==old["contracts"]:
                intervals += 1
                move = value-base
                trades -= move
                if start and row and start["source"]==row["source"]:
                    ds = row["spot"]-start["spot"]
                    moves = (ds,.5*ds*ds,row["iv"]-start["iv"],(row["stamp"]-start["stamp"])/_YEAR,
                               row["rate"]-start["rate"])
                    for k,dx in zip(_COMPONENTS,moves):
                        parts[k] += start[k]*dx
                    priced += 1
                    explained += move
                else:
                    other += move
        prior[name] = mark,v,row,value
    if trades+explained+other-fees!=raw["option_pnl_atoms"]:
        raise ArithmeticError("option posting mismatch")
    parts["residual"] = explained/10000-fsum(parts.values())
    daily,count = _series(m,raw,by_day)
    closing = by_day.get(last,())
    complete = all(closing)
    latest = dict(day=last,complete=complete,**{k:fsum(x[k] for x in closing) if complete else None for k in _COMPONENTS})
    scenarios = []
    latest.update(portfolio_delta=daily["delta"][-1],margin_utilization=daily["margin_utilization"][-1])
    for i,shock in enumerate(shocks):
        priced_rows = [x["scenarios"][i] for x in closing if x and x["scenarios"][i] is not None]
        scenarios.append(dict(shock=shock,priced=len(priced_rows),total=len(closing),
                             pnl_usd=fsum(priced_rows) if len(priced_rows)==len(closing) else None))
    return dict(source=source,daily=daily,complete_days=count,stress=_stress(raw,grid,stressed,changes,daily["date"]) if grid else None,
        actual_atoms=raw["option_pnl_atoms"],explained_atoms=explained,
        trades_and_events_atoms=trades,other_mark_atoms=other,fees_atoms=fees,parts_usd=parts if priced else None,
        intervals=intervals,priced_intervals=priced,unpriced_marks=unpriced,latest=latest,scenarios=scenarios),exposures
