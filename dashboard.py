"""Read-only, password-protected trading dashboard."""
import csv
import datetime
import hashlib
import hmac
import io
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse
from zoneinfo import ZoneInfo

from store import Store

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
REMEMBER_SECONDS = 90 * 24 * 3600

PRICE_BUCKETS = {
    "0.97-0.98": (0.965, 0.985),
    "0.99": (0.985, 0.995),
}

CSV_FIELDS = [
    "day",
    "closes_at",
    "series",
    "status",
    "price",
    "qty",
    "fees",
    "pnl",
    "unrealized_pnl",
    "trade_drawdown",
    "peak_equity",
    "live_equity",
]

LOGIN_PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0e13;color:#e6eaf2;font:16px system-ui,sans-serif}
form{width:min(320px,90vw);display:grid;gap:12px;background:#141922;border:1px solid #232b38;border-radius:12px;padding:20px}
h1{font-size:18px;margin:0}p{margin:0;color:#f0565b;font-size:14px}
input,button{font:inherit;padding:10px;border-radius:8px;border:1px solid #232b38;background:#0b0e13;color:inherit}
button{background:#4c8dff;border-color:#4c8dff;color:#fff;cursor:pointer}
</style>
<form method="post" action="/login"><h1>Trading dashboard</h1>{error}
<input type="hidden" name="username" value="dashboard" autocomplete="username">
<input type="password" name="password" placeholder="Password" aria-label="Password" autocomplete="current-password" required autofocus>
<button>Sign in</button></form></html>"""


def session_token(password: str, expires: int) -> str:
    """Signed with the password, so changing the password signs everyone out."""
    signature = hmac.new(password.encode(), f"session:{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def _normalize_price(raw_price) -> float:
    p = float(raw_price)
    return p / 100.0 if p > 1.5 else p


def _matches_price_filter(trade: Dict, price_filter: str) -> bool:
    if not price_filter or price_filter == "all":
        return True
    p = _normalize_price(trade.get("price", 0.0))
    if price_filter in PRICE_BUCKETS:
        lo, hi = PRICE_BUCKETS[price_filter]
        return lo <= p < hi
    try:
        target = _normalize_price(price_filter)
        return abs(p - target) < 1e-6
    except ValueError:
        return True


def _parse_optional_float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned == "" or cleaned.lower() == "all":
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _estimate_unrealized_pnl(trade: Dict, marks: Optional[Dict[str, float]] = None) -> float:
    """Best-effort live mark-to-market PnL for open/pending trades."""
    if trade.get("status") not in ("open", "pending"):
        return 0.0
    if trade.get("unrealized_pnl") is not None:
        return float(trade["unrealized_pnl"])

    qty = float(trade.get("qty") or 0.0)
    entry = _normalize_price(trade.get("price", 0.0))
    fees = float(trade.get("fees") or 0.0)

    mark_raw = trade.get("mark_price")
    if mark_raw is None and marks:
        ticker = trade.get("ticker") or trade.get("market_ticker") or trade.get("series")
        if ticker and ticker in marks:
            mark_raw = marks[ticker]

    if mark_raw is not None and qty > 0:
        mark = _normalize_price(mark_raw)
        side = str(trade.get("side", "yes")).lower()
        if side in ("no", "sell", "short"):
            gross = (entry - mark) * qty
        else:
            gross = (mark - entry) * qty
        return gross - fees

    # Fallback when no live mark exists: worst-case entry cost exposure is already
    # a conservative lower bound only if explicitly needed; keep 0.0 if unknown.
    return 0.0


def _load_live_marks(store: Store, mode: str) -> Dict[str, float]:
    """Safely pull optional mark prices from Store if implemented."""
    for attr in ("live_marks", "marks", "quotes", "latest_prices"):
        fn = getattr(store, attr, None)
        if callable(fn):
            try:
                data = fn(mode)
                if isinstance(data, dict):
                    return {str(k): float(v) for k, v in data.items() if v is not None}
            except TypeError:
                try:
                    data = fn()
                    if isinstance(data, dict):
                        return {str(k): float(v) for k, v in data.items() if v is not None}
                except Exception:
                    pass
            except Exception:
                pass
    return {}


def _annotate_live_drawdown(trades: List[Dict], marks: Optional[Dict[str, float]] = None) -> Tuple[List[Dict], Dict]:
    """Compute running equity, per-trade drawdown, and live (open + closed) drawdown."""
    ordered = sorted(
        (dict(t) for t in trades),
        key=lambda t: (float(t.get("closes_at") or t.get("created_at") or 0.0), str(t.get("id", ""))),
    )

    realized_equity = 0.0
    peak_equity = 0.0
    max_closed_dd = 0.0
    max_trade_dd = 0.0
    max_live_dd = 0.0
    open_unrealized_total = 0.0

    # Pre-sum open/pending unrealized PnL so live equity reflects active positions.
    for t in ordered:
        if t.get("status") in ("open", "pending"):
            u = _estimate_unrealized_pnl(t, marks)
            t["unrealized_pnl"] = round(u, 4)
            open_unrealized_total += u
        else:
            t["unrealized_pnl"] = 0.0

    for t in ordered:
        status = t.get("status")
        if status in ("won", "lost", "void"):
            realized_equity += float(t.get("pnl") or 0.0)
            trade_live_equity = realized_equity + open_unrealized_total
        else:
            # Open/pending trade: evaluate live equity at this point with its mark.
            trade_live_equity = realized_equity + float(t.get("unrealized_pnl") or 0.0)

        peak_equity = max(peak_equity, realized_equity, trade_live_equity)
        closed_dd = max(0.0, peak_equity - realized_equity) if status in ("won", "lost", "void") else 0.0
        trade_dd = max(0.0, peak_equity - trade_live_equity)
        live_dd = max(0.0, peak_equity - (realized_equity + open_unrealized_total))

        t["peak_equity"] = round(peak_equity, 4)
        t["live_equity"] = round(trade_live_equity, 4)
        t["trade_drawdown"] = round(trade_dd, 4)
        t["live_drawdown"] = round(live_dd, 4)

        max_closed_dd = max(max_closed_dd, closed_dd)
        max_trade_dd = max(max_trade_dd, trade_dd)
        max_live_dd = max(max_live_dd, live_dd)

    summary = {
        "realized_equity": realized_equity,
        "unrealized_pnl": open_unrealized_total,
        "live_equity": realized_equity + open_unrealized_total,
        "peak_equity": peak_equity,
        "closed_drawdown": max_closed_dd,
        "max_trade_drawdown": max_trade_dd,
        "live_drawdown": max_live_dd,
    }
    return ordered, summary


def _matches_drawdown_filter(
    trade: Dict,
    min_dd: Optional[float],
    max_dd: Optional[float],
) -> bool:
    """Filter by live/trade drawdown magnitude (non-negative dollars)."""
    dd = float(trade.get("trade_drawdown") if trade.get("trade_drawdown") is not None else trade.get("live_drawdown", 0.0))
    if min_dd is not None and dd < min_dd:
        return False
    if max_dd is not None and dd > max_dd:
        return False
    return True


def summarize(trades: List[Dict], tz: str, dd_meta: Optional[Dict] = None) -> Dict:
    zone = ZoneInfo(tz)
    done = [t for t in trades if t["status"] in ("won", "lost", "void")]
    wins = [t["pnl"] for t in done if t["pnl"] > 0]
    losses = [t["pnl"] for t in done if t["pnl"] <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)

    daily: Dict[str, Dict] = {}
    by_series: Dict[str, Dict] = {}
    equity, total, peak, drawdown = [], 0.0, 0.0, 0.0
    streak = best_streak = worst_streak = 0
    for t in done:
        ts = t.get("closes_at") or t.get("created_at") or 0
        day = datetime.datetime.fromtimestamp(ts, zone).date().isoformat()
        for bucket, key in ((daily, day), (by_series, t["series"])):
            row = bucket.setdefault(key, {"pnl": 0.0, "trades": 0, "wins": 0})
            row["pnl"] += t["pnl"]
            row["trades"] += 1
            row["wins"] += t["pnl"] > 0
        total += t["pnl"]
        peak = max(peak, total)
        drawdown = max(drawdown, peak - total)
        equity.append({"t": ts, "v": round(total, 2)})
        streak = max(streak, 0) + 1 if t["pnl"] > 0 else min(streak, 0) - 1
        best_streak, worst_streak = max(best_streak, streak), min(worst_streak, streak)

    n = len(done)
    days = [d["pnl"] for d in daily.values()]
    today = datetime.datetime.now(zone).date().isoformat()
    meta = dd_meta or {}
    return {
        "trades": n,
        "net": total,
        "today": daily.get(today, {}).get("pnl", 0.0),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / n if n else None,
        # The win rate needed to break even at the prices actually paid.
        "break_even": (
            sum(t["price"] + (t["fees"] / t["qty"] if t.get("qty") else 0.0) for t in done) / n
            if n else None
        ),
        "profit_factor": gross_win / gross_loss if gross_loss else None,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
        "avg_win": gross_win / len(wins) if wins else None,
        "avg_loss": -gross_loss / len(losses) if losses else None,
        "expectancy": total / n if n else None,
        "max_drawdown": drawdown,
        "max_trade_drawdown": meta.get("max_trade_drawdown", drawdown),
        "live_drawdown": meta.get("live_drawdown", drawdown),
        "unrealized_pnl": meta.get("unrealized_pnl", 0.0),
        "live_equity": meta.get("live_equity", total),
        "fees": sum(t["fees"] for t in done),
        "streak": streak,
        "best_streak": best_streak,
        "worst_streak": -worst_streak,
        "best_day": max(days) if days else None,
        "worst_day": min(days) if days else None,
        "daily": daily,
        "by_series": by_series,
        "equity": equity,
    }


def _filtered_trades(
    store: Store,
    mode: str,
    tz: str,
    price_filter: str = "all",
    min_dd: Optional[float] = None,
    max_dd: Optional[float] = None,
) -> Tuple[List[Dict], Dict]:
    raw_trades = store.history(mode)
    zone = ZoneInfo(tz)
    marks = _load_live_marks(store, mode)

    price_matched = []
    for t in raw_trades:
        row = dict(t)
        ts = row.get("closes_at") or row.get("created_at") or 0
        row["day"] = datetime.datetime.fromtimestamp(ts, zone).date().isoformat()
        if _matches_price_filter(row, price_filter):
            price_matched.append(row)

    annotated, dd_meta = _annotate_live_drawdown(price_matched, marks)
    filtered = [t for t in annotated if _matches_drawdown_filter(t, min_dd, max_dd)]
    return filtered, dd_meta


def trades_to_csv(trades: List[Dict], include_open: bool = True) -> bytes:
    statuses = {"won", "lost", "void", "open", "pending"} if include_open else {"won", "lost", "void"}
    rows = [t for t in reversed(trades) if t.get("status") in statuses]

    extra_keys = []
    seen = set(CSV_FIELDS)
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                extra_keys.append(k)
    fieldnames = CSV_FIELDS + extra_keys

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue().encode("utf-8-sig")


def payload(
    store: Store,
    mode: str,
    tz: str,
    live: bool,
    price_filter: str = "all",
    min_dd: Optional[float] = None,
    max_dd: Optional[float] = None,
) -> Dict:
    filtered, dd_meta = _filtered_trades(store, mode, tz, price_filter, min_dd, max_dd)
    zone = ZoneInfo(tz)
    return {
        "mode": mode,
        "price_filter": price_filter or "all",
        "price_buckets": ["all", "0.97-0.98", "0.99"],
        "drawdown_filter": {"min_dd": min_dd, "max_dd": max_dd},
        "bot_mode": "live" if live else "practice",
        "timezone": tz,
        "today_date": datetime.datetime.now(zone).date().isoformat(),
        "updated": time.time(),
        "stats": summarize(filtered, tz, dd_meta),
        "open": [t for t in filtered if t["status"] in ("open", "pending")],
        "history": [t for t in reversed(filtered) if t["status"] in ("won", "lost", "void")][:2000],
    }


def make_server(store: Store, password: str, tz: str, live: bool, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, kind: str, body: bytes, extra=()) -> None:
            self.send_response(code)
            for key, value in (
                ("Content-Type", kind), ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"), *extra,
            ):
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _authorized(self) -> bool:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                expires = value.split(".")[0]
                if name == "session" and expires.isdigit() and int(expires) > time.time():
                    if hmac.compare_digest(value.encode(), session_token(password, int(expires)).encode()):
                        return True
            return False

        def _login_page(self, code: int, error: str = "") -> None:
            body = LOGIN_PAGE.replace("{error}", error).encode()
            self._send(code, "text/html; charset=utf-8", body)

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length", "")
            if self.path != "/login" or not length.isdigit() or int(length) > 2000:
                self._send(404, "text/plain", b"Not found")
                return
            form = parse_qs(self.rfile.read(int(length)).decode(errors="replace"))
            # Phones often add a space when pasting.
            given = form.get("password", [""])[0].strip()
            if not hmac.compare_digest(given.encode(), password.encode()):
                time.sleep(1)  # slows down password guessing
                self._login_page(401, "<p>Wrong password. Try again.</p>")
                return
            token = session_token(password, int(time.time()) + REMEMBER_SECONDS)
            cookie = f"session={token}; Max-Age={REMEMBER_SECONDS}; Path=/; HttpOnly; Secure; SameSite=Lax"
            self._send(303, "text/plain", b"", [("Location", "/"), ("Set-Cookie", cookie)])

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if not self._authorized():
                if url.path == "/":
                    self._login_page(200)
                else:
                    self._send(401, "text/plain", b"Sign in first")
                return
            if url.path == "/":
                with open(PAGE, "rb") as f:
                    self._send(200, "text/html; charset=utf-8", f.read())
            elif url.path == "/api/data":
                qs = parse_qs(url.query)
                mode = qs.get("mode", [""])[0]
                if mode not in ("practice", "live"):
                    mode = "live" if live else "practice"
                price_filter = qs.get("price", ["all"])[0].strip()
                min_dd = _parse_optional_float(qs.get("min_dd", [None])[0])
                max_dd = _parse_optional_float(qs.get("max_dd", [None])[0])
                body = json.dumps(payload(store, mode, tz, live, price_filter, min_dd, max_dd)).encode()
                self._send(200, "application/json", body)
            elif url.path == "/api/export":
                qs = parse_qs(url.query)
                mode = qs.get("mode", [""])[0]
                if mode not in ("practice", "live"):
                    mode = "live" if live else "practice"
                price_filter = qs.get("price", ["all"])[0].strip() or "all"
                min_dd = _parse_optional_float(qs.get("min_dd", [None])[0])
                max_dd = _parse_optional_float(qs.get("max_dd", [None])[0])
                include_open = qs.get("include_open", ["1"])[0] in ("1", "true", "yes")

                trades, _ = _filtered_trades(store, mode, tz, price_filter, min_dd, max_dd)
                body = trades_to_csv(trades, include_open=include_open)
                safe_price = "".join(c if c.isalnum() or c in "-." else "_" for c in price_filter)
                filename = f"trades-{mode}-{safe_price}.csv"
                self._send(
                    200,
                    "text/csv; charset=utf-8",
                    body,
                    extra=(
                        ("Content-Disposition", f'attachment; filename="{filename}"; filename*=UTF-8\'\'{quote(filename)}'),
                    ),
                )
            else:
                self._send(404, "text/plain", b"Not found")

        # Uptime checks send HEAD, which is otherwise answered with an error (501).
        do_HEAD = do_GET

        def log_message(self, *args) -> None:
            pass

    return ThreadingHTTPServer(("0.0.0.0", port), Handler)


def start(store: Store, tz: str, live: bool) -> None:
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if not password:
        print("[DASHBOARD] off: set DASHBOARD_PASSWORD to turn it on")
        return
    server = make_server(store, password, tz, live, int(os.getenv("PORT", "8080")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[DASHBOARD] listening on port {server.server_port}")
