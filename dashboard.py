"""Read-only, password-protected trading dashboard."""
import datetime
import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from store import Store

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
REMEMBER_SECONDS = 90 * 24 * 3600

PRICE_BUCKETS = {
    "0.97-0.98": (0.965, 0.985),
    "0.99": (0.985, 0.995),
}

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


def summarize(trades: List[Dict], tz: str) -> Dict:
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
        day = datetime.datetime.fromtimestamp(t["closes_at"], zone).date().isoformat()
        for bucket, key in ((daily, day), (by_series, t["series"])):
            row = bucket.setdefault(key, {"pnl": 0.0, "trades": 0, "wins": 0})
            row["pnl"] += t["pnl"]
            row["trades"] += 1
            row["wins"] += t["pnl"] > 0
        total += t["pnl"]
        peak = max(peak, total)
        drawdown = max(drawdown, peak - total)
        equity.append({"t": t["closes_at"], "v": round(total, 2)})
        streak = max(streak, 0) + 1 if t["pnl"] > 0 else min(streak, 0) - 1
        best_streak, worst_streak = max(best_streak, streak), min(worst_streak, streak)

    n = len(done)
    days = [d["pnl"] for d in daily.values()]
    today = datetime.datetime.now(zone).date().isoformat()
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


def payload(store: Store, mode: str, tz: str, live: bool, price_filter: str = "all") -> Dict:
    trades = store.history(mode)
    zone = ZoneInfo(tz)
    filtered = []
    for t in trades:
        t["day"] = datetime.datetime.fromtimestamp(t["closes_at"], zone).date().isoformat()
        if _matches_price_filter(t, price_filter):
            filtered.append(t)
    return {
        "mode": mode,
        "price_filter": price_filter or "all",
        "price_buckets": ["all", "0.97-0.98", "0.99"],
        "bot_mode": "live" if live else "practice",
        "timezone": tz,
        "today_date": datetime.datetime.now(zone).date().isoformat(),
        "updated": time.time(),
        "stats": summarize(filtered, tz),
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
                body = json.dumps(payload(store, mode, tz, live, price_filter)).encode()
                self._send(200, "application/json", body)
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
