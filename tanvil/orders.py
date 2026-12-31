"""Paper-only next-session projections from a frozen signal close."""
from contextlib import nullcontext
from datetime import date

from . import _engine, sdk
from ._local_json import write_json
from ._workspace import Workspace, _workspace_lock
from .report import _plain, provenance


def _date(last, text):
    if text is None:
        return last+1
    value = date.fromisoformat(text) if isinstance(text, str) else None
    if value is None or value.isoformat() != text:
        raise ValueError("next_date must be YYYY-MM-DD")
    day = (value-date(1970,1,1)).days
    if day <= last:
        raise ValueError("next_date must follow the last observed close")
    return day


def plan_orders(session, strategy, *, name=None, next_date=None, **rules):
    """Size the next paper orders, optionally publishing workspace/orders/<name>.json."""
    return _plan_orders(False, session, strategy, name=name, next_date=next_date, **rules)


def _plan_orders(record, /, session, strategy, *, name=None, next_date=None, **rules):
    root = session._workspace
    if name is not None or record:
        if root is None:
            raise ValueError("order export requires a workspace")
        ws = Workspace(root)
        path = ws.order_path(name)
        ws.check()
    m = session.market._bind(root)
    if m.data.price_mode != "raw":
        raise ValueError("order prices and share counts require raw prices")
    last = int(m.data.dates[-1])
    day = _date(last, next_date)
    spec = sdk._spec(m, strategy, rules)
    if spec.end != len(m.data.dates):
        raise ValueError("use a market sliced through the desired signal close")
    session._guard()
    sdk._register_specs(m, (spec,))
    doc = _engine.plan_orders(m.handle, spec, day, history=record)
    if record:
        # The equity estimate can reveal the entire return. Save closes only,
        # without the projected open, before exposing the order file.
        session._record([sdk._finish(m, doc.pop("history"), (spec,))], "full", specs=[spec])
        with _workspace_lock(root, create=True):
            session._guard()
            ws.check()
            session.save()
    doc = sdk._finish(m, doc, (spec,))
    notes = ["paper_only", "reference_last_close_and_volume", "conditional_on_fill", "no_new_corporate_actions"]
    if next_date is None:
        notes.append("unknown_calendar_one_day_accrual")
    doc["unquoted_holdings"] = [m.data.symbols[j] for j in doc.pop("unquoted")]
    if doc["unquoted_holdings"]:
        notes.append("unquoted_holdings_excluded")
    if "option_estimates" in doc:
        notes.append("last_visible_option_quote_no_execution_guarantee")
    doc.update(provenance([doc], warnings=notes))
    bps = doc["config"]["max_participation_bps"]
    estimates = {j:(qty, px, fee) for _, j, qty, px, fee in doc.pop("estimates")}
    orders, blocked = [], []
    for j, held, delta, limit, volume in doc.pop("requests"):
        qty, px, fee = estimates.pop(j, (0, None, 0))
        row = dict(symbol=m.data.symbols[j], side="BUY" if delta > 0 else "SELL", shares=abs(qty),
                   current_shares=held, target_shares=held+delta, estimated_position=held+qty,
                   reference_close_atoms=int(m.data.close_atoms[-1,j]), limit_price_atoms=limit,
                   max_participation_bps=bps, volume_proxy=volume,
                   participation_cap_shares=None if bps is None else volume*bps//10000,
                   price_estimate_atoms=px, fee_estimate_atoms=fee)
        (orders if qty else blocked).append(row)
    if "option_estimates" in doc:
        cs = m.data.options.contracts
        for d,(i,slot),_,qty,price,fee,flow,_,due,at,_,reason in doc.pop("option_estimates"):
            orders.append(dict(asset_type="option",contract=cs[i].id,symbol=m.data.symbols[cs[i].underlying],
                side="BUY" if qty>0 else "SELL",contracts=abs(qty),price_estimate_atoms=price,
                fee_estimate_atoms=fee,cash_estimate_atoms=flow,reference_day=d-1,reference_at=at,
                settlement_lag=due-d,tranche=slot+1,reason=reason))
        for j,i,qty,reason in doc.pop("option_blocked"):
            blocked.append(dict(asset_type="option",symbol=m.data.symbols[j],contract=None if i is None else cs[i].id,
                signed_contracts=qty,reason=reason))
    if estimates:
        raise ArithmeticError("unmatched paper execution")
    doc.update(schema_version=1, paper_only=True, as_of_date=doc["end_date"], execution_date=next_date,
               execution_session="next_trading_session", calendar_days_assumed=day-last,
               order_count=len(orders), orders=orders, blocked=blocked, price_atoms_per_usd=10000)
    doc = _plain(doc)
    # Re-check the seal under the same lock as publication, including late seals.
    with _workspace_lock(root, create=True) if name is not None else nullcontext():
        session._guard()
        if name is not None:
            ws.check()
            write_json(path, doc, limit=32 << 20)
    return doc
