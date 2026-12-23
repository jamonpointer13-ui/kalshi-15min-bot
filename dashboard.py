"""Read-only, password-protected trading dashboard."""
import base64
import datetime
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
        "break_even": sum(t["price"] + t["fees"] / t["qty"] for t in done) / n if n else None,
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


def payload(store: Store, mode: str, tz: str, live: bool) -> Dict:
    trades = store.history(mode)
    zone = ZoneInfo(tz)
    for t in trades:
        t["day"] = datetime.datetime.fromtimestamp(t["closes_at"], zone).date().isoformat()
    return {
        "mode": mode,
        "bot_mode": "live" if live else "practice",
        "timezone": tz,
        "today_date": datetime.datetime.now(zone).date().isoformat(),
        "updated": time.time(),
        "stats": summarize(trades, tz),
        "open": [t for t in trades if t["status"] in ("open", "pending")],
        "history": [t for t in reversed(trades) if t["status"] in ("won", "lost", "void")][:2000],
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
            self.wfile.write(body)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                given = base64.b64decode(header[6:]).decode().split(":", 1)[1]
            except (ValueError, IndexError):
                return False
            if hmac.compare_digest(given.encode(), password.encode()):
                return True
            time.sleep(1)  # slows down password guessing
            return False

        def do_GET(self) -> None:
            if not self._authorized():
                self._send(401, "text/plain", b"Password required",
                           [("WWW-Authenticate", 'Basic realm="Trading dashboard"')])
                return
            url = urlparse(self.path)
            if url.path == "/":
                with open(PAGE, "rb") as f:
                    self._send(200, "text/html; charset=utf-8", f.read())
            elif url.path == "/api/data":
                mode = parse_qs(url.query).get("mode", [""])[0]
                if mode not in ("practice", "live"):
                    mode = "live" if live else "practice"
                body = json.dumps(payload(store, mode, tz, live)).encode()
                self._send(200, "application/json", body)
            else:
                self._send(404, "text/plain", b"Not found")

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
