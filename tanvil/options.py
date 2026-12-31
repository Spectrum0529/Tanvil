"""Point-in-time US option chains. Dates use the underlying market's civil calendar."""
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import NamedTuple
import os
import json

import numpy as np

from .data import MarketData, DataError, _Budget, _limit, PANEL_LIMIT
from ._numeric import _finite
from .sdk import Market, _bounded_integer

_DAY = 86400
_MAX = 10**15
_SURFACE = ("iv_atm","iv_skew","iv_term","option_count","iv_count","option_spread_bps")
_FIELDS = ("contract", "at", "available_at", "bid_atoms", "ask_atoms", "bid_size", "ask_size", "spot_atoms")


def _date(value):
    if isinstance(value, (str, np.datetime64)):
        day = np.datetime64(value, "D")
        if str(value) != str(day) or np.isnat(day):
            raise ValueError("expected an ISO calendar date")
        value = day.astype("i8")
    return _bounded_integer("date", value, -10**7, 10**7)


def _flag(value):
    if type(value) is not bool:
        raise ValueError("expected an explicit boolean option rule")
    return value


class _Terms(NamedTuple):
    effective: int
    known: int
    multiplier: int
    shares: int
    cash: int
    strike: int
    contract_ratio: int


class _Contract(NamedTuple):
    id: str
    underlying: int
    put: bool
    european: bool
    cash_settled: bool
    expiry: int
    expiry_at: int
    last_trade: int
    lag: int
    broad_index: bool
    events: tuple
    terms: tuple
    observations: tuple


class _Surface(NamedTuple):
    names: tuple
    filters: tuple
    at: int
    tenor: int
    wing: float

    def refresh(self, data, limits):
        from . import prepare_market
        m = prepare_market(data,lazy_features=True)
        values = _surface(m,dict(self.filters),self.at,self.tenor,self.wing,limits,True)
        columns = {k:values[:,:,_SURFACE.index(k)] for k in self.names}
        valid = {k:v for k,v in data.feature_validity.items() if k not in columns}
        return replace(data,features={**data.features,**columns},feature_validity=valid,limits=limits)


@dataclass(frozen=True, slots=True)
class _Chain:
    contracts: tuple
    offsets: tuple
    quotes: bytes
    closes: tuple
    curves: tuple
    dividends: tuple
    stock_quotes: tuple
    surface: _Surface | None = None
    ids: object = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        names = {c.id:i for i,c in enumerate(self.contracts)}
        if len(names) != len(self.contracts):
            raise ValueError("duplicate option contract")
        settlements = {}
        for c in self.contracts:
            for day, kind, price, observed in c.events:
                if kind == "settle":
                    series = (c.underlying, c.expiry, c.expiry_at)
                    if day != c.events[-1][0] or settlements.setdefault(series, (observed, price)) != (observed, price):
                        raise ValueError("inconsistent or repeated cash settlement")
        object.__setattr__(self, "ids", MappingProxyType(names))

    @property
    def surface_spec(self):
        if s := self.surface:
            return {k:_SURFACE.index(k) for k in s.names},dict(s.filters),s.at,s.tenor,s.wing

    def header(self):
        return json.dumps((self.contracts,self.offsets,self.closes,self.curves,self.dividends,self.stock_quotes),
                          ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()

    def bind(self, m, budget, digest, limits):
        if (m.price_mode != "raw" or len(self.offsets) != len(m.dates)+1 or type(self.quotes) is not bytes
                or self.offsets[-1]*64 != len(self.quotes)):
            raise ValueError("option chain requires an aligned raw market")
        _check_quotes(self.offsets[-1]+sum(map(len,self.stock_quotes)),limits)
        header = self.header()
        budget.reserve(len(header) + len(self.quotes), "option chain")
        digest.update(b"options-v1")
        digest.update(len(header).to_bytes(8, "little"))
        digest.update(header)
        digest.update(self.quotes)
        if self.surface:
            digest.update(json.dumps(self.surface,allow_nan=False).encode())

    def slice(self, dates, a, b):
        left, right = self.offsets[a], self.offsets[b]
        first, last = int(dates[a]), int(dates[b-1])
        ids, cs = [], []
        for i, c in enumerate(self.contracts):
            terms = tuple(t for t in c.terms if t.known <= last)
            if terms:
                ids.append(i)
                cs.append(c._replace(terms=terms, events=tuple(e for e in c.events if first <= e[0] <= last),
                                     observations=tuple(v for v in c.observations if first <= v[1]//_DAY and v[0]//_DAY <= last)))
        quotes = self.quotes[left*64:right*64]
        if len(ids) < len(self.contracts) and quotes:
            rows = np.frombuffer(quotes, "<i8").reshape(-1,8).copy()
            kept = np.asarray(ids, dtype="<i8")
            for start in range(0,len(rows),65536):
                old = rows[start:start+65536,0]
                new = kept.searchsorted(old)
                if (new == len(kept)).any() or not np.array_equal(kept[new],old):
                    raise ValueError("quote for an unknown or unlisted contract")
                old[:] = new
            quotes = rows.tobytes()
        visible = lambda panel: tuple(tuple(v for v in group if first <= v[0]//_DAY <= last) for group in panel)
        return _Chain(tuple(cs), tuple(x-left for x in self.offsets[a:b+1]), quotes, self.closes[a:b],
                      visible(self.curves),visible(self.dividends),visible(self.stock_quotes),self.surface)


def _contract(symbols, first, raw, events, published, closes):
    d = dict(raw)
    name = d.pop("id", None)
    right = d.pop("right", None)
    if not isinstance(name, str) or not 0 < len(name) <= 100 or right not in ("call", "put"):
        raise ValueError("expected an option id and call or put")
    underlying = symbols[d.pop("underlying", None)]
    expiry = _date(d.pop("expiry"))
    last = _date(d.pop("last_trade_date", expiry))
    expiry_at = _bounded_integer("expiry_at",d.pop("expiry_at",closes.get(expiry,57600)),0,_DAY-1)
    cutoff = _bounded_integer("cutoff", d.pop("cutoff",expiry_at if last==expiry else 57600), 0, _DAY-1)
    if (last,cutoff)>(expiry,expiry_at):
        raise ValueError("last trade must precede or equal expiry")
    style, settlement = d.pop("style", "american"), d.pop("settlement","physical")
    if style not in ("american", "european") or settlement not in ("physical","cash"):
        raise ValueError("invalid option style or settlement")
    lag = _bounded_integer("lag", d.pop("lag",1), 0, 10)
    broad = _flag(d.pop("broad_index",False))
    if broad and settlement!="cash":
        raise ValueError("broad index options require cash settlement")
    changes = d.pop("adjustments", ())
    d["effective"] = d.pop("listed", first)
    terms = []
    for row in [d, *changes]:
        v = dict(row)
        effective = _date(v.pop("effective"))
        known = _date(v.pop("known",effective))
        mult = _bounded_integer("multiplier",v.pop("multiplier",100),1,10**6)
        shares = _bounded_integer("shares",v.pop("shares",mult),1,10**6)
        cash = _bounded_integer("cash_atoms",v.pop("cash_atoms",0),-_MAX,_MAX)
        strike = _bounded_integer("strike_atoms",v.pop("strike_atoms"),1,_MAX)
        ratio = _bounded_integer("contract_ratio",v.pop("contract_ratio",1),1,10000)
        if ratio!=1 and (not terms or ratio*(strike*mult-cash)!=terms[-1].strike*terms[-1].multiplier-terms[-1].cash):
            raise ValueError("contract_ratio must preserve the aggregate exercise amount")
        if v or known > effective or effective > expiry or terms and effective <= terms[-1].effective:
            raise ValueError("invalid terms, unknown fields or unordered adjustments")
        terms.append(_Terms(effective, known, mult, shares, cash, strike, ratio))
    notices = tuple(sorted(events.pop(name, ())))
    for date, kind, _, observed in notices:
        if kind == "settle":
            if settlement != "cash" or date < expiry or not terms[0].effective <= observed <= expiry:
                raise ValueError("invalid cash settlement")
        elif kind == "mark":
            if observed < terms[0].effective:
                raise ValueError("invalid option mark")
        elif (settlement != "physical" or not terms[0].effective <= date <= expiry
              or date < expiry and (style == "european" or kind == "lapse")):
            raise ValueError("event outside option exercise window")
    return _Contract(name, underlying, right=="put", style=="european", settlement=="cash",
                     expiry, expiry_at, last*_DAY+cutoff, lag, broad, notices, tuple(terms), tuple(published.pop(name,())))


_EXTERNAL = ("iv","delta","gamma","vega","theta","rho","volume","open_interest")


def _clock(day, at):
    return _date(day)*_DAY + _bounded_integer("at",at,0,_DAY-1)


def _inputs(symbols, curves, dividends, observations, budget):
    panels = [[[] for _ in symbols] for _ in range(2)]
    published = {}
    for index, records in enumerate((curves,dividends,observations)):
        for raw in records:
            x = dict(raw)
            if index == 2:
                group = published.setdefault(x.pop("contract"),[])
                date,at = x.pop("date"),x.pop("at")
                when = _clock(date,at)
                known = _clock(x.pop("available_day",date),x.pop("available_at",at))
                source = x.pop("source")
                values = tuple(_number(x.pop(key)) if key in x else None for key in _EXTERNAL)
                if (known < when or not isinstance(source,str) or not 0<len(source)<=100 or not any(v is not None for v in values)
                        or any(v is not None and abs(v)>1e15 for v in values[2:6])
                        or values[0] is not None and not 0<values[0]<=100 or values[1] is not None and abs(values[1])>100
                        or any(v is not None and (not v.is_integer() or not 0<=v<=2**53) for v in values[6:])):
                    raise ValueError("invalid external option observation")
                record = (known,when,source,values)
            else:
                group = panels[index][symbols[x.pop("underlying")]]
                if index==0:
                    points = x.pop("tenors",None)
                    if points is not None and ("rate" in x or not isinstance(points,(list,tuple)) or not 1<=len(points)<=64):
                        raise ValueError("choose one flat rate or 1..64 dated yields")
                    budget.reserve(64*len(points or ()), "yield curve nodes")
                    nodes = tuple((_bounded_integer("tenor days",d,1,36500),_number(r)) for d,r in points or ())
                    rates = tuple(_number(x.pop(k,0.)) for k in ("rate","dividend_yield","borrow"))
                    if (any(b[0]<=a[0] for a,b in zip(nodes,nodes[1:]))
                            or max((abs(r) for _,r in nodes),default=abs(rates[0]))+sum(map(abs,rates[1:]))>1.):
                        raise ValueError("invalid rate inputs")
                    record = (_clock(x.pop("date"),x.pop("at",0)), *rates,nodes)
                else:
                    known = _clock(x.pop("known"),x.pop("at",0))
                    ex = _clock(x.pop("ex_date"),34200)
                    day = ex//_DAY
                    # Do not query the next row of a backtest to infer a holiday.
                    cum = _date(x.pop("last_cum_date",day-(3 if day%7==4 else 1)))
                    record = (known,ex,_bounded_integer("cash_atoms", x.pop("cash_atoms"),1,_MAX),cum)
                    if ex<=known or not day-10<=cum<day or record in group or any(y[1]==ex and y[3]!=cum for y in group):
                        raise ValueError("invalid or duplicate dividend")
            if x or group and (record[0]<group[-1][0] or index!=1 and record[0]==group[-1][0]):
                raise ValueError("unknown fields or ambiguous publication order")
            group.append(record)
    return (tuple(map(tuple,panels[0])),tuple(map(tuple,panels[1])),published)


def _stock_quotes(symbols, records, calendar):
    groups = [[] for _ in symbols]
    for row in records:
        q = dict(row)
        group = groups[symbols[q.pop("underlying")]]
        day,at = _date(q.pop("date")),q.pop("at")
        stamp = _clock(day,at)
        known = _clock(day,q.pop("available_at",at))
        bid,ask,bids,asks = (_bounded_integer(k,q.pop(k),0,_MAX) for k in _FIELDS[3:7])
        if (q or day not in calendar or not 0<bid<=ask or known<stamp or group and stamp<=group[-1][0]):
            raise ValueError("invalid or out-of-order underlying quote")
        group.append((stamp,known,bid,ask,bids,asks))
    return tuple(map(tuple,groups))


def _check_quotes(count,limits):
    if count>_limit(limits,"panel_cells",PANEL_LIMIT):
        raise DataError("PANEL_LIMIT","option quote limit exceeded")


def _chain(m, contracts, quotes, events, limits, curves, dividends, observations, closes, stock_quotes,clip_closes):
    budget = _Budget(limits)
    budget.reserve(64*len(quotes) + 256*len(contracts) + 64*len(events), "option inputs")
    _check_quotes(len(quotes)+len(stock_quotes),limits)
    budget.reserve(128*(len(curves)+len(dividends)+len(observations)+len(stock_quotes)), "option observations")
    calendar = {int(date): i for i, date in enumerate(m.dates)}
    ends = [57600]*len(calendar)
    session_closes = {}
    clipped = 0
    entries = closes.items() if hasattr(closes,"items") else (() if closes is None else closes)
    for d,t in entries:
        day = _date(int(d) if isinstance(d,str) and d.removeprefix("-").isdigit() else d)
        end = _bounded_integer("close",t,34200,_DAY-1)
        if day in session_closes:
            raise ValueError(f"duplicate close date {d}")
        # A contract can expire beyond the slice. Keep its known cutoff.
        session_closes[day] = end
        if day in calendar:
            ends[calendar[day]] = end
        elif clip_closes and (day < m.dates[0] or day > m.dates[-1]):
            clipped += 1
        else:
            raise ValueError(f"close date {d} is not a market session")
    symbols = {name:i for i,name in enumerate(m.symbols)}
    curves,dividends,published = _inputs(symbols,curves,dividends,observations,budget)
    by_name = {}
    for row in events:
        e = dict(row)
        name, day, kind = e.pop("contract"), _date(e.pop("date")), e.pop("event")
        observed = day
        if kind in ("settle","mark"):
            value = _bounded_integer("value_atoms", e.pop("value_atoms"), 0, _MAX)
            observed = _date(e.pop("observed"))
            if observed > day:
                raise ValueError("price cannot be published before observation")
        elif kind in ("assign","exercise"):
            value = _bounded_integer("quantity",e.pop("quantity"),1,10**8)
        elif kind == "lapse":
            value = 0
        else:
            raise ValueError("unknown option event")
        group = by_name.setdefault(name, [])
        if e or day not in calendar or any(x[0] == day for x in group):
            raise ValueError("invalid or duplicate option event")
        group.append((day,kind,value,observed))
    first = int(m.dates[0])
    cs = tuple(_contract(symbols,first,row,by_name,published,session_closes) for row in contracts)
    ids = {c.id:i for i,c in enumerate(cs)}
    if not cs or len(ids) != len(cs) or by_name or published:
        raise ValueError("empty, duplicate or unidentified option contract")
    if isinstance(quotes, np.ndarray):
        if quotes.dtype != "<i8" or quotes.shape != (len(quotes),9) or np.ma.isMaskedArray(quotes):
            raise ValueError("expected int64 rows of date, contract index and seven quote fields")
        days, rows = quotes[:,0], quotes[:,1:]
        for a in range(0,len(days),65536):
            # Keep the previous row so a date reversal across blocks is visible.
            part = days[max(a-1,0):a+65536]
            dates = part[np.concatenate(([True], part[1:] != part[:-1]))]
            if (dates[1:] < dates[:-1]).any() or not np.isin(dates, m.dates).all():
                raise ValueError("quotes require ordered market dates")
        offsets = tuple(map(int,np.searchsorted(days,m.dates))) + (len(rows),)
    else:
        rows = np.empty((len(quotes),8),dtype="<i8")
        counts = [0]*len(calendar)
        for i, raw in enumerate(quotes):
            q = dict(raw)
            day, name = calendar[_date(q.pop("date"))], q.pop("contract")
            at = _bounded_integer("at", q.pop("at"), 0, _DAY-1)
            known = _bounded_integer("available_at", q.pop("available_at",at), at, _DAY-1)
            values = [_bounded_integer(k,q.pop(k),0,_MAX) for k in _FIELDS[3:7]]
            spot = _bounded_integer("spot_atoms",q.pop("spot_atoms",0),0,_MAX)
            if q or values[1] < values[0] or values[1] == 0 and any(values[2:]):
                raise ValueError("invalid or crossed quote")
            rows[i] = (ids[name], at, known, *values, spot)
            counts[day] += 1
            if i and (day,ids[name],at) <= previous:
                raise ValueError("quotes must be unique and ordered by date, contract index and time")
            previous = day,ids[name],at
        offsets = (0, *map(int,np.cumsum(counts)))
    return _Chain(cs,offsets,rows.tobytes(),tuple(ends),curves,dividends,_stock_quotes(symbols,stock_quotes,calendar)),clipped


def with_options(market, contracts, quotes, *, events=(), limits=None, curves=(), dividends=(),
                 observations=(), closes=None, stock_quotes=(), workspace=None, clip_closes=False):
    """Attach a sparse immutable chain. Prices use USD atoms and times use seconds in New York."""
    m = market.data if isinstance(market,Market) else market
    if not isinstance(m, MarketData) or m.options is not None or m.price_mode != "raw":
        raise ValueError("supply a raw underlying market without an existing option chain")
    warnings = m.warnings
    try:
        options = dict(events=events,curves=curves,dividends=dividends,observations=observations,closes=closes,stock_quotes=stock_quotes)
        if isinstance(contracts,(str,os.PathLike)) or isinstance(quotes,(str,os.PathLike)):
            from ._option_io import inputs
            contracts,quotes,synthetic = inputs(contracts,quotes,options,limits)
            if synthetic and "synthetic_market" not in warnings:
                warnings += ("synthetic_market",)
        chain,clipped = _chain(m,contracts,quotes,limits=limits,clip_closes=_flag(clip_closes),**options)
        if clipped:
            i = warnings.index("synthetic_market") if "synthetic_market" in warnings else len(warnings)
            warnings = warnings[:i]+(f"closes_clipped={clipped}",)+warnings[i:]
        if workspace is None and isinstance(quotes,np.ndarray):
            from . import _engine
            _engine.validate_option_quotes(m.dates.tolist(),chain.offsets,chain.quotes,
                [(c.terms[0].effective,c.last_trade) for c in chain.contracts])
    except (TypeError, KeyError, OverflowError) as e:
        raise ValueError(f"invalid option input {e}") from e
    result = replace(m, options=chain, limits=limits, warnings=warnings, **m._derived(market._parents))
    return _Budget(limits).derived(result,limits,workspace) if workspace is not None else result


def _legs(legs):
    if not isinstance(legs,(list,tuple)) or not 1<=len(legs)<=8:
        raise ValueError("expected 1..8 option legs")
    for leg in legs:
        if not isinstance(leg,dict):
            raise ValueError("invalid option leg")
        yield dict(leg)


def _leg(leg,chain,j):
    qty = _bounded_integer("quantity",leg.pop("quantity",None),-100,100)
    row = dict(id=None,quantity=qty,put=None,dte=None,strike_atoms=None,moneyness_bps=None,delta=None)
    if "contract" in leg:
        key = leg.pop("contract")
        idx = chain.ids.get(key) if isinstance(key,str) else None
        if idx is None or chain.contracts[idx].underlying!=j:
            raise ValueError("invalid contract or underlying")
        row["id"] = idx
    else:
        side = leg.pop("right",None)
        if side not in ("call","put"):
            raise ValueError("expected call or put")
        row.update(put=side=="put",dte=_bounded_integer("dte",leg.pop("dte",None),0,36500))
        if "delta" in leg:
            value = _number(leg.pop("delta"))
            if not 0 < value*(-1 if row["put"] else 1) <= 1:
                raise ValueError("delta must be signed for the specified right")
            row["delta"] = value
        elif "strike_atoms" in leg:
            row["strike_atoms"] = _bounded_integer("strike_atoms",leg.pop("strike_atoms"),1,_MAX)
        else:
            row["moneyness_bps"] = _bounded_integer("moneyness_bps",leg.pop("moneyness_bps",0),-9999,10**6)
    if not qty or leg:
        raise ValueError("unknown leg fields, ambiguous selector or zero quantity")
    return row


_CAPS = ("max_net_delta","max_net_gamma","max_net_vega","max_net_theta")


def _units(value):
    size = dict(size_by="fixed",units=1,beta_window=None,beta_bps=None)
    if isinstance(value,dict):
        keys = value.keys() & {"nav_bps","max_loss_bps","portfolio_bps","gross_bps"}
        if len(keys)!=1:
            raise ValueError("choose exactly one sizing budget")
        key, = keys
        extra = value.keys() - keys
        if extra and (key!="portfolio_bps" or extra not in ({"beta_window"},{"beta_bps"})):
            raise ValueError("only portfolio_bps allows beta_window or beta_bps")
        size.update(size_by=key,units=_bounded_integer(key,value[key],1,10000 if key=="max_loss_bps" else 100000))
        for name in extra:
            bounds = (2,10000) if name=="beta_window" else (1,100000)
            size[name] = _bounded_integer(name,value[name],*bounds)
    elif isinstance(value,str) and value=="covered":
        size["size_by"] = value
    else:
        size["units"] = _bounded_integer("units",value,1,10**6)
    return size


def _strategy(m, rules):
    chain = m.data.options
    if chain is None:
        raise ValueError("option strategy requires a chain")
    symbol = rules.pop("underlying",None)
    ranked = (rules.get("factor") is not None)+(rules.get("signal") is not None)+(rules.get("target_weights") is not None)
    if ranked + (symbol is not None) != 1:
        raise ValueError("choose one underlying, factor, signal or target_weights")
    stock = _flag(rules.pop("stock",False))
    if not ranked and any(rules.get(k) is not None for k in ("top_k","top_pct","buffer_k")):
        raise ValueError("rank controls require a ranked selection")
    if (rules.get("bottom_k") or rules.get("bottom_pct") or rules.get("target_weights") is not None) and not (ranked and stock):
        raise ValueError("stock short legs and target weights require stock=True and a portfolio selector")
    j = None if ranked else m.data.symbols.index(symbol)
    index = rules.pop("hedge_underlying",None)
    if index is not None and not stock:
        raise ValueError("hedge_underlying requires stock exposure")
    hedge = None if index is None else m.data.symbols.index(index)
    native = [_leg(leg,chain,j if hedge is None else hedge) for leg in _legs(rules.pop("legs"))]
    if len(native)>1 and len({tuple(v for k,v in leg.items() if k!="quantity") for leg in native})!=len(native):
        raise ValueError("duplicate option leg")
    def number(key,low,high,default=None):
        if key not in rules:
            return default
        value = rules.pop(key)
        return None if value is None and default is None else _bounded_integer(key,value,low,high)
    risk = number("naked_margin_bps",0,10000,0)
    naked = _flag(rules.pop("allow_naked",bool(risk)))
    if risk and (not naked or risk<1000):
        raise ValueError("naked_margin_bps requires uncovered risk and a house floor of at least 1000")
    if naked and not rules.get("initial_margin_bps"):
        raise ValueError("uncovered shorts require a margin account")
    wheel = _flag(rules.pop("wheel",False))
    if wheel and (stock or ranked or naked or len(native)!=2 or {x["put"] for x in native}!={True,False}
                  or any(x["quantity"]!=-1 for x in native)):
        raise ValueError("wheel requires one short dynamic put and call on a single underlying")
    execution = rules.pop("execution","combo")
    source = rules.pop("risk_source","model")
    if source not in ("model","external") or execution not in ("combo","legged"):
        raise ValueError("invalid risk source or execution")
    tranches = number("tranches",1,52,1)
    interval = number("tranche_days",1,365,7 if tranches>1 else None)
    if interval is not None and (tranches==1 or wheel or any(x["id"] is not None for x in native)):
        raise ValueError("tranche_days requires multiple tranches and dynamic legs without a wheel")
    rule = dict(underlying=j,stock=stock,hedge_underlying=hedge,legs=native,wheel=wheel,risk_source=source,
        tranches=tranches,tranche_days=interval,
        hedge_band=number("hedge_band",0,10**9),execution=execution,entry_at=number("entry_at",34200,_DAY-2),allow_naked=naked,naked_margin_bps=risk,stale_days=number("stale_days",0,5,0),
        **_units(rules.pop("units",1)),fee_atoms=number("fee_atoms",0,_MAX,0),
        exercise_fee_atoms=number("exercise_fee_atoms",0,_MAX,0),assignment_fee_atoms=number("assignment_fee_atoms",0,_MAX,0),
        early_assignment=_flag(rules.pop("early_assignment",True)),
        all_or_none=_flag(rules.pop("all_or_none",False)),net_limit_atoms=number("net_limit_atoms",-10**18,10**18),
        exit_unselected=_flag(rules.pop("exit_unselected",False)),exit_dte=number("exit_dte",0,36500),
        roll_dte=number("roll_dte",0,36500),hold_days=number("hold_days",1,10**6),
        take_profit_bps=number("take_profit_bps",1,10**8),stop_loss_bps=number("stop_loss_bps",1,10**8),
        max_age=number("max_age",0,_DAY-1),max_spread_bps=number("max_spread_bps",0,20000),
        min_open_interest=number("min_open_interest",0,2**53),min_volume=number("min_volume",0,2**53),
        dte_tolerance=number("dte_tolerance",0,36500))
    rule["limits"] = (None,)*4
    if not rules.keys().isdisjoint(_CAPS):
        rule["limits"] = tuple(_number(v) if (v:=rules.pop(k,None)) is not None else None for k in _CAPS)
        if any(x is not None and x<0 for x in rule["limits"]):
            raise ValueError("Greek limits must be nonnegative")
    size = rule["size_by"]
    if size!="fixed" and (execution!="combo" or wheel):
        raise ValueError("dynamic option sizing requires a simultaneous package")
    if size in ("covered","portfolio_bps","gross_bps"):
        first = native[0]
        contract = chain.contracts[first["id"]] if first["id"] is not None else None
        put = contract.put if contract else first["put"]
        if size=="covered":
            if not stock or hedge is not None or len(native)!=1 or first["quantity"]>=0 or put or contract and contract.cash_settled:
                raise ValueError("covered sizing requires stock and a physical short call")
        elif hedge is None or len(native)!=1 or not put or first["quantity"]<=0:
            raise ValueError("portfolio sizing requires an index or ETF protective put")
    if rule["hedge_band"] is not None and (stock or wheel or execution!="combo" or rule["entry_at"] is None
            or not rules.get("initial_margin_bps")):
        raise ValueError("delta hedging requires margin, entry_at, simultaneous legs and dedicated hedge shares")
    if execution=="legged" and (rule["all_or_none"] or rule["net_limit_atoms"] is not None):
        raise ValueError("legged execution cannot guarantee a net limit or full completion")
    if rule["roll_dte"] is not None and (rule["exit_dte"] is not None or any(x["id"] is not None for x in native)):
        raise ValueError("rolling requires dynamic legs without a conflicting exit")
    return rule


def describe(m, rule):
    out = {key:v for key,v in rule.items() if v is not None}
    limits = out.pop("limits")
    if limits!=(None,)*4:
        out.update((k,x) for k,x in zip(_CAPS,limits) if x is not None)
    # Match the plain text recovered from JSON even for NumPy symbols.
    # Use the original Unicode content, never a subclass's display format.
    for key in ("execution", "risk_source"):
        out[key] = str.__str__(out[key])
    mode = str.__str__(out.pop("size_by"))
    if mode=="covered":
        out["units"] = mode
    elif mode!="fixed":
        out["units"] = {mode:out["units"],**{k:out.pop(k) for k in ("beta_window","beta_bps") if k in out}}
    for key in ("underlying","hedge_underlying"):
        if key in out:
            out[key] = str.__str__(m.symbols[out[key]])
    out["legs"] = []
    for row in rule["legs"]:
        leg = {key:v for key,v in row.items() if v is not None}
        if "id" in leg:
            leg["contract"] = str.__str__(m.options.contracts[leg.pop("id")].id)
        else:
            leg["right"] = "put" if leg.pop("put") else "call"
        out["legs"].append(leg)
    return out


def assumptions(result, rules, features):
    # Attribute configured inputs without enumerating future vendor observations.
    notes = result.setdefault("warnings", [])
    if result.get("option_open_risk"):
        notes.append("option_collateral_deficit")
    notes.extend(("option_quote_simulation", "option_exercise_scenario"))
    if any(r["execution"]=="combo" and not r["wheel"] and len(r["legs"])>1 for r in rules):
        notes.append("synthetic_multileg_execution")
    if any(r["allow_naked"] for r in rules):
        notes.append("strategy_based_option_margin")
    if any(r["naked_margin_bps"] for r in rules):
        notes.append("research_margin_haircut")
    if any(r["risk_source"]=="external" or r["min_volume"] is not None
           or r["min_open_interest"] is not None for r in rules):
        features = sorted({*features,"option_observations"})
    return features


def unpack(result, m):
    if "option_events" not in result:
        return
    cs = m.options.contracts
    result["hedge_events"] = [dict(day=d,underlying=m.symbols[j],decision_at=t,at=at,target_shares=target,
                                   shares=qty,price_atoms=px,fee_atoms=fee)
                              for d,j,t,at,target,qty,px,fee in result["hedge_events"]]
    locate = m.dates.searchsorted
    events = []
    for d,(i,slot),kind,qty,px,fee,cash,shares,due,at,decision,reason in result["option_events"]:
        c = cs[i]
        e = dict(day=d,contract=c.id,tranche=slot+1,event=kind,contracts=qty,price_atoms=px,fee_atoms=fee,cash_atoms=cash,
                 shares=shares,settle_day=due,at=at,reason=reason,decision_day=None,decision_at=None)
        if kind=="fill":
            # The signed cash posting already includes the active multiplier and subtracts fees.
            e.update(decision_day=int(locate(decision//_DAY)),decision_at=decision%_DAY,available_at=at,
                     last_trade_day=c.last_trade//_DAY,cutoff=c.last_trade%_DAY,notional_atoms=abs(cash+fee))
        elif kind!="split" and reason!="ex_dividend":
            notice = next((x for x in c.events if x[0]==m.dates[d]),None)
            if notice and notice[1] != "mark":
                obs = int(locate(notice[3]))
                e.update(observed_day=obs if obs<len(m.dates) and m.dates[obs]==notice[3] else None,published_day=d,
                         observed_date=notice[3],published_date=notice[0])
            else:
                e["reason"] = "expiry_intrinsic"
        events.append(e)
    result["option_events"] = events
    marks = []
    for d,i,slot,n,px,source,age,clock in result["option_marks"]:
        at,known,spot = clock or (None,None,None)
        mark = dict(day=d,contract=cs[i].id,tranche=slot+1,contracts=n,price_atoms=px,source=source,age=age,
                    at=at,available_at=known,spot_atoms=spot)
        if source in ("notice","pending"):
            mark.update(observed_date=int(m.dates[d-age]),published_date=int(m.dates[d]))
        marks.append(mark)
    result["option_marks"] = marks
    result["option_positions"] = [dict(contract=cs[i].id,tranche=slot+1,contracts=qty,mark_atoms=px)
                                  for i,slot,qty,px in result["option_positions"]]


_RISK = ("price","delta","gamma","vega","theta","rho")


def _number(x):
    if not isinstance(x, (float, int, np.integer, np.floating)) or not _finite(x):
        raise ValueError("expected a finite option model input")
    return float(x)


def option_risk(right, spot, strike, years, *, volatility=None, premium=None, rate=0., dividend_yield=0.,
                borrow=0., style="american", forward=False, dividends=(), shocks=()):
    """Price or invert one option. Times are ACT/365 years, rates are decimal, cash dividends are (time, USD)."""
    from . import _engine
    if (right not in ("call","put") or style not in ("american","european") or
            (volatility is None)==(premium is None) or len(shocks)>256 or len(dividends)>200):
        raise ValueError("choose one price or volatility and a valid option model")
    s,k,t,r,q,b = map(_number,(spot,strike,years,rate,dividend_yield,borrow))
    cash = [(_number(d),_number(x)) for d,x in dividends]
    status,iv,greeks = _engine.option_risk(s,k,t,r,q+b,right=="put",style=="american",_flag(forward),cash,
        _number(volatility if premium is None else premium),premium is not None)
    result = dict(zip(_RISK,greeks or (None,)*6),status=status,iv=iv)
    if status=="expired":
        result["price"] = max(0.,(s-k)*(1 if right=="call" else -1))
    if len(shocks) and greeks is None:
        raise ValueError("scenario needs a valid initial valuation")
    for shock in shocks:
        if not isinstance(shock,dict) or shock.keys()-{"spot","volatility","rate","days"}:
            raise ValueError("unknown stress input")
        ds,dv,dr,days = (_number(shock.get(key,0.)) for key in ("spot","volatility","rate","days"))
        dt = days/365
        if not 0<=dt<=t:
            raise ValueError("invalid scenario horizon")
        bumped = option_risk(right,s+ds,k,t-dt,rate=r+dr,dividend_yield=q,borrow=b,style=style,
            forward=forward,volatility=iv+dv,dividends=[(d-dt,x) for d,x in cash if d>dt])
        if bumped["price"] is None:
            raise ValueError(f"unreliable scenario valuation {bumped['status']}")
        pnl = bumped["price"]-result["price"]
        parts = dict(zip(_RISK[1:],(v*w for v,w in zip(greeks[1:],(ds,.5*ds*ds,dv,dt,dr)))))
        parts["residual"] = pnl-sum(parts.values())
        result.setdefault("scenarios",[]).append(dict(price=bumped["price"],pnl=pnl,parts=parts))
    return result


def _filters(m,underlying,right,risk,min_dte,max_dte,moneyness_bps,max_age):
    if m.data.options is None or right not in ("call","put",None) or risk not in ("model","external",None):
        raise ValueError("invalid chain, right or risk source")
    j = m.data.symbols.index(underlying) if underlying is not None else None
    lo = _bounded_integer("min_dte",min_dte,0,36500)
    return dict(underlying=j,put=None if right is None else right=="put",risk=(None,"model","external").index(risk),
        min_dte=lo,max_dte=_bounded_integer("max_dte",max_dte,lo,36500),
        moneyness_bps=None if moneyness_bps is None else _bounded_integer("moneyness_bps",moneyness_bps,0,10**6),
        max_age=None if max_age is None else _bounded_integer("max_age",max_age,0,_DAY-1))


def option_chain(market, day, *, underlying=None, right=None, at=None, risk="model", min_dte=0, max_dte=36500,
                 moneyness_bps=None, max_age=None, limit=1000, threads=0):
    """Count all eligible contracts, returning at most limit rows in contract order."""
    from . import _engine, prepare_market
    m = prepare_market(market)
    chain = m.data.options
    filters = _filters(m,underlying,right,risk,min_dte,max_dte,moneyness_bps,max_age)
    day = _bounded_integer("day",day,0,len(m.data.dates)-1)
    at = chain.closes[day] if at is None else _bounded_integer("at",at,0,_DAY-1)
    date = int(m.data.dates[day])
    count,names,counts,sample = _engine.option_chain(m.handle,day,at,filters,
        _bounded_integer("limit",limit,0,100000),_bounded_integer("threads",threads,0,1024))
    quotes = np.frombuffer(chain.quotes,"<i8").reshape(-1,8)
    rows = []
    for i,obs,values,status in sample:
        row = dict(zip(_FIELDS,map(int,quotes[i])))
        c = chain.contracts[row["contract"]]
        v = next(t for t in reversed(c.terms) if t.effective<=date)
        row.update(contract=c.id,underlying=m.data.symbols[c.underlying],right="put" if c.put else "call",
            status=status,dte=c.expiry-date,expiry=c.expiry,expiry_at=c.expiry_at,strike_atoms=v.strike,multiplier=v.multiplier,
            shares=v.shares,cash_atoms=v.cash,source=risk,observed_day=date,observed_at=row["at"],
            available_day=date,volume=None,open_interest=None)
        row.update(zip(_EXTERNAL,values))
        def clock(n):
            known,when,source,_ = c.observations[n]
            return dict(source=source,observed_day=when//_DAY,observed_at=when%_DAY,
                        available_day=known//_DAY,available_at=known%_DAY)
        latest = max((n for n in obs if n is not None),key=lambda n:c.observations[n][1],default=None)
        if latest is not None:
            row["observation"] = clock(latest)
            for k,n in enumerate(obs[1:],6):
                if n is not None:
                    row[_EXTERNAL[k]] = c.observations[n][3][k]
                    if n!=latest:
                        row[_EXTERNAL[k]+"_observation"] = clock(n)
            if risk=="external":
                row.update(clock(latest if obs[0] is None else obs[0]),quote_available_at=row["available_at"])
        rows.append(row)
    return dict(contracts=count,underlyings=names,valid=counts.get("ok",0),statuses=counts,rows=rows)


def _surface(m,filters,at,tenor,wing,limits,attach,threads=0):
    from . import _engine
    t,n = m.data.close_atoms.shape
    _Budget(limits).reserve(t*n*len(_SURFACE)*8,"option surface")
    buf = _engine.option_features(m.handle,filters,at,tenor,wing,attach,threads)
    return np.frombuffer(buf,"<f8").reshape(t,n,len(_SURFACE))


def option_features(market, *, tenor=30, wing_bps=500, risk="model", attach=False, workspace=None, limits=None,
                    underlying=None, right=None, at=None, min_dte=0, max_dte=36500, moneyness_bps=None,
                    max_age=None, threads=0):
    """Underlying-level fixed maturity surface. Missing brackets stay NaN."""
    from . import prepare_market
    m = prepare_market(market)
    filters = _filters(m,underlying,right,risk,min_dte,max_dte,moneyness_bps,max_age)
    cutoff = _DAY-1 if at is None else _bounded_integer("at",at,0,_DAY-1)
    tenor = _bounded_integer("tenor",tenor,1,36500)
    wing = _bounded_integer("wing_bps",wing_bps,1,9999)/10000
    names = _SURFACE
    if _flag(attach) and set(names).intersection(m.data.features):
        raise ValueError("option features would overwrite an existing column")
    if workspace is not None and not attach:
        raise ValueError("persisting option features requires attach=True")
    panel = _surface(m,filters,cutoff,tenor,wing,limits,attach,_bounded_integer("threads",threads,0,1024))
    features = {key:panel[:,:,i] for i,key in enumerate(names)}
    if not attach:
        return features
    chain = replace(m.data.options,surface=_Surface(names,tuple(filters.items()),cutoff,tenor,wing))
    result = replace(m.data,options=chain,features={**m.data.features,**features},limits=limits,
                     **m.data._derived(m._parents))
    return _Budget(limits).derived(result,limits,workspace) if workspace is not None else result


def option_study(market, *, score="iv", horizon=5, groups=5, fee_atoms=0, exercise_fee_atoms=0, start_day=0, end_day=None,
                 signal_end_day=None, exclude=(), limit=0, threads=0, underlying=None, right=None,
                 risk="model", min_dte=0, max_dte=36500, moneyness_bps=None, max_age=None):
    """Long premium returns. Average observations within a name, then names within a date."""
    from . import _engine, prepare_market
    m = prepare_market(market)
    filters = _filters(m,underlying,right,risk,min_dte,max_dte,moneyness_bps,max_age)
    n = len(m.data.dates)
    end = n if end_day is None else _bounded_integer("end_day",end_day,1,n)
    start = _bounded_integer("start_day",start_day,0,end-1)
    stop = end if signal_end_day is None else _bounded_integer("signal_end_day",signal_end_day,start+1,end)
    scores = (*_EXTERNAL[:6],"spread_bps","volume","open_interest")
    if score not in scores or len(exclude)>1024:
        raise ValueError("unknown option score or too many exclusions")
    windows = [(_bounded_integer("excluded start",a,0,n-1),_bounded_integer("excluded end",b,a+1,n)) for a,b in exclude]
    spec = dict(start=start,stop=stop,end=end,score=scores.index(score),horizon=_bounded_integer("horizon",horizon,1,3650),
        groups=_bounded_integer("groups",groups,2,20),fee=_bounded_integer("fee_atoms",fee_atoms,0,_MAX),
        exercise_fee=_bounded_integer("exercise_fee_atoms",exercise_fee_atoms,0,_MAX),
        sample=_bounded_integer("limit",limit,0,10000),exclude=windows)
    names,contracts,name_days,valid,status,stats,rows = _engine.option_study(m.handle,spec,filters,
        _bounded_integer("threads",threads,0,1024))
    sample = [dict(contract=m.data.options.contracts[i].id,signal_day=d,entry_day=d+1,label_end_day=e,
        pnl_atoms=pnl,score=x,**{"return":ret}) for i,d,e,pnl,ret,x in rows]
    total = sum(status.values())
    means, counts = zip(*stats)
    filters.pop("put")
    warnings = [*m.data._notices(start,end,windows)[0],"option_quote_simulation","option_exercise_scenario"]
    if risk=="external" or score in ("volume","open_interest"):
        warnings.append("external_option_observations")
    return dict(dataset_sha256=m.data.dataset_sha256,engine_version=_engine.__version__,score=score,horizon=horizon,
        audit_tier="VERIFIED_CAUSAL",warnings=warnings,sessions=counts[0],ic_sessions=counts[1],
        rank_ic_sessions=counts[2],group_sessions=list(counts[3:]),
        observations=total,valid=valid,outcomes=status,coverage=valid/total if total else None,contracts=contracts,
        underlyings=names,underlying_sessions=name_days,mean_return=means[0],ic=means[1],rank_ic=means[2],
        group_returns=list(means[3:]),sample=sample,weighting="equal_underlying",denominator="entry_premium_plus_fee",
        start_day=start,signal_end_day=stop,end_day=end,exclude=windows,fee_atoms=fee_atoms,exercise_fee_atoms=exercise_fee_atoms,
        filters=dict(filters,underlying=underlying,right=right,risk=risk))
