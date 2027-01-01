"""Synthetic USD ledger, independent journals and precision checks."""
from decimal import Decimal, localcontext
import hashlib, json, math
from pathlib import Path
import numpy as np
import tanvil as tv

USD = 10_000
initial = 10_000 * USD
premium = 200 * USD

def market(end):
    a = np.array([[x*USD] for x in (100,100,end,end)], dtype=np.int64)
    one = np.ones_like(a)
    return tv.MarketData(np.arange(4),("S0",),a,a,a,a,one*100000,one,one,0*one,-one,
                         one.astype("u1"), {"sector":np.array(["A"])})

def journal(end,side,fee):
    # T+1 option delivery. A debit on exercise triggers a stock sale on the final day.
    stock = side <= 0
    delivered = side != 0 and end > 100
    extra = (9 if side == 1 else 7) if delivered else 0
    strike = 100 * 100 * USD
    last = 100 * end * USD
    trades = [(1,0,100,100*USD,0)] if stock else []
    if side == 1 and delivered:
        trades.append((3,0,-100,end*USD,0))
    fill = -side * premium - fee
    settle = -side * strike - extra if delivered else 0
    cash = initial - stock*strike
    holdings = [0,stock*strike,0 if delivered and side < 0 else last if stock or delivered else 0,
                last if stock and not delivered else 0]
    balances = [initial,cash+min(0,fill),cash+fill,cash+fill+settle]
    pending = [0,max(0,fill),settle,last if delivered and side==1 else 0]
    marks = [0,side*premium,0,0]
    nav = [sum(columns) for columns in zip(balances,pending,marks,holdings)]
    expected = dict(trades=trades, cash_atoms=balances, unsettled_atoms=pending, nav_atoms=nav,
                    receivable_atoms=[0]*4,fees_atoms=fee+extra)
    if side:
        expected.update(option_mark_atoms=marks,option_pnl_atoms=fill+side*max(last-strike,0)-extra)
    return expected

def stats(nav):
    with localcontext() as c:
        c.prec=60
        values = list(map(Decimal,nav))
        r = [(b-a)/a for a,b in zip(values,values[1:])]
        mu = sum(r)/len(r)
        variance = sum((x-mu)**2 for x in r)/(len(r)-1)
        dd = max((max(values[:i+1])-x)/max(values[:i+1]) for i,x in enumerate(values))
        return dict(net_return=float((values[-1]-values[0])/values[0]),max_drawdown=float(dd),
                    sharpe=float(mu*(Decimal(252)/variance).sqrt()))

def check():
    result = {}
    for end in (95,105):
        stocks = market(end)
        chain = tv.with_options(stocks,[dict(id="C",underlying="S0",right="call",strike_atoms=100*USD,expiry=2)],
            [dict(date=d,contract="C",at=57000,bid_atoms=2*USD,ask_atoms=2*USD,bid_size=50,ask_size=50) for d in (0,1)])
        for side in (0,1,-1):
            case = f"{('stock','long-call','covered-call')[side]}-{end}"
            fee = 13 if side else 0
            spec = dict(initial_cash_atoms=initial, rebalance_every=50)
            if side:
                spec.update(underlying="S0",legs=[dict(contract="C",quantity=side)],stock=side<0,
                            fee_atoms=fee,exercise_fee_atoms=9,assignment_fee_atoms=7)
            else:
                spec.update(factor="close",top_k=1)
            data = chain if side else stocks
            r = tv.evaluate(data,**spec)
            expected = journal(end,side,fee)
            for k,v in expected.items():
                assert r[k] == v, (case,k,r[k],v)
            if side:
                events = r["option_events"]
                terminal = "expiry" if end<100 else "exercise" if side>0 else "assignment"
                assert [(e["day"],e["event"],e["fee_atoms"]) for e in events] == [
                    (1,"fill",fee),(2,terminal,expected["fees_atoms"]-fee)]
                assert events[0]["cash_atoms"] == -side*premium-fee
                assert events[1]["shares"] == (100*side if end>100 else 0)
                expected.update(option_events=events)
            else:
                assert "option_events" not in r
                attached = tv.evaluate(chain,**spec)
                assert all(attached[k]==v for k,v in expected.items())
            residual = tv.attribution(data,spec)["accounting_residual_atoms"]
            assert type(residual) is int and residual == 0
            floats = {}
            for k,want in stats(expected["nav_atoms"]).items():
                assert math.isclose(r[k],want,rel_tol=1e-12,abs_tol=1e-12), (case,k,r[k],want)
                floats[k] = r[k]
            result[case] = dict(postings=expected,residual=residual,statistics=floats)
    return result

if __name__=="__main__":
    assert __debug__
    cases = check()
    assert len(cases)==6
    posted = {k:v["postings"] for k,v in cases.items()}
    digest = hashlib.sha256(json.dumps(posted,sort_keys=True).encode()).hexdigest()
    assert digest=="d2f88a8d409c480c638d2b1760bbf993959420014822f70e0f69ef1e09f69839"
