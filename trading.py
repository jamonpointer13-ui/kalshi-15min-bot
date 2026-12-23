"""Placing orders, confirming fills and recording results."""
import datetime
import math
import time
import uuid
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import requests

from store import Store

ORDER_PATH = "/portfolio/events/orders"


def day_start(tz: str, now: Optional[float] = None) -> float:
    local = datetime.datetime.fromtimestamp(now or time.time(), ZoneInfo(tz))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def estimated_fee(qty: float, price: float) -> float:
    """Kalshi's standard taker fee. Used for practice trades only."""
    return math.ceil(round(0.07 * qty * price * (1 - price) * 100, 6)) / 100


def order_payload(ticker: str, side: str, price: float, qty: int, client_order_id: str) -> dict:
    # Kalshi quotes every order on the YES side: buying NO at p is an ask at 1 - p.
    # immediate_or_cancel: whatever does not fill right away is canceled.
    return {
        "ticker": ticker,
        "client_order_id": client_order_id,
        "side": "bid" if side == "yes" else "ask",
        "count": f"{qty:.2f}",
        "price": f"{price if side == 'yes' else 1 - price:.4f}",
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
    }


def entry_message(mode: str, ticker: str, side: str, price: float, qty: float) -> str:
    label = "PRACTICE" if mode == "practice" else "LIVE"
    return f"{label} entry: {ticker}\n{side.upper()} x{qty:g} at ${price:.2f} (${qty * price:.2f})"


def enter(
    client, store: Store, notify: Callable[[str], None], mode: str,
    ticker: str, series: str, side: str, price: float, qty: int, closes_at: float,
) -> None:
    cid = str(uuid.uuid4())
    trade = dict(
        client_order_id=cid, ticker=ticker, series=series, side=side, price=price,
        qty=qty, mode=mode, closes_at=closes_at,
    )
    payload = order_payload(ticker, side, price, qty, cid)

    if mode == "practice":
        print(f"[DRY_RUN] {payload}")
        store.add(status="open", fees=estimated_fee(qty, price), **trade)
        notify(entry_message(mode, ticker, side, price, qty))
        return

    # Saved before sending, so a crash or timeout can never lead to a second order.
    store.add(status="pending", **trade)
    try:
        res = client.post(ORDER_PATH, payload)
    except requests.HTTPError as exc:
        code = exc.response.status_code
        if 400 <= code < 500 and code not in (408, 409):
            store.update(cid, status="rejected")
            print(f"[ORDER] {ticker} rejected: HTTP {code} {exc.response.text[:300]}")
            notify(f"LIVE order rejected: {ticker}\n{exc.response.text[:200]}")
        else:
            print(f"[ORDER] {ticker} outcome unknown (HTTP {code}), checking with Kalshi")
        return
    except requests.RequestException as exc:
        print(f"[ORDER] {ticker} outcome unknown ({type(exc).__name__}), checking with Kalshi")
        return

    filled = float(res.get("fill_count") or 0)
    if filled <= 0:
        store.update(cid, status="unfilled", order_id=res.get("order_id"))
        print(f"[ORDER] {ticker} did not fill")
        return
    average = float(res["average_fill_price"])
    cost = average if side == "yes" else 1 - average
    fees = float(res.get("average_fee_paid") or 0) * filled
    store.update(cid, status="open", order_id=res.get("order_id"), price=cost, qty=filled, fees=fees)
    print(f"[ORDER] {ticker} {side} filled {filled:g} at ${cost:.4f}")
    notify(entry_message(mode, ticker, side, cost, filled))


def reconcile(client, store: Store, notify: Callable[[str], None]) -> None:
    """Find out what happened to orders whose response never arrived."""
    for t in store.with_status("pending"):
        orders = client.get("/portfolio/orders", params={"ticker": t["ticker"]}).get("orders", [])
        order = next((o for o in orders if o.get("client_order_id") == t["client_order_id"]), None)
        if order is None:
            # Kalshi's order reads lag a little, so give it two minutes.
            if time.time() - t["opened_at"] > 120:
                store.update(t["client_order_id"], status="unfilled")
            continue
        if order.get("status") == "resting":
            continue
        filled = float(order.get("fill_count_fp") or 0)
        if filled <= 0:
            store.update(t["client_order_id"], status="unfilled", order_id=order.get("order_id"))
            continue
        total = lambda name: float(order.get(f"taker_{name}") or 0) + float(order.get(f"maker_{name}") or 0)
        cost = total("fill_cost_dollars") / filled
        store.update(
            t["client_order_id"], status="open", order_id=order.get("order_id"),
            price=cost, qty=filled, fees=total("fees_dollars"),
        )
        notify(entry_message(t["mode"], t["ticker"], t["side"], cost, filled))


def settle(client, store: Store, notify: Callable[[str], None]) -> None:
    for t in store.with_status("open"):
        if time.time() < t["closes_at"]:
            continue
        try:
            market = client.get(f"/markets/{t['ticker']}").get("market", {})
        except requests.RequestException as exc:
            print(f"[ERR] result check {t['ticker']}: {exc}")
            continue

        value = {"yes": 1.0, "no": 0.0}.get(market.get("result"))
        if value is None and market.get("status") == "finalized":
            raw = market.get("settlement_value_dollars")
            value = None if raw is None else float(raw)
        if value is None:
            continue  # closed but not settled yet

        held = value if t["side"] == "yes" else 1 - value
        pnl = round(t["qty"] * (held - t["price"]) - t["fees"], 4)
        status = "void" if 0 < value < 1 else ("won" if held == 1 else "lost")
        store.update(t["client_order_id"], status=status, pnl=pnl, settled_at=time.time())

        label = "PRACTICE" if t["mode"] == "practice" else "LIVE"
        outcome = f"{status.upper()} {'+' if pnl >= 0 else '-'}${abs(pnl):.2f} after fees"
        print(f"[RESULT] {t['ticker']} {outcome}")
        notify(f"{label} closed: {t['ticker']}\n{outcome}")
