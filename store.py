"""Trade history in SQLite, shared by the bot and the dashboard."""
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Dict, List

COLUMNS = (
    "client_order_id", "order_id", "ticker", "series", "side", "price", "qty",
    "fees", "mode", "status", "pnl", "opened_at", "closes_at", "settled_at",
)


def default_path() -> str:
    if os.getenv("DB_PATH"):
        return os.environ["DB_PATH"]
    return os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "trades.db")


class Store:
    """Statuses: pending (order outcome unknown), open, won, lost, void,
    unfilled and rejected. `price` is the cost per contract of the side held."""

    def __init__(self, path: str) -> None:
        self.path = path
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_order_id TEXT UNIQUE NOT NULL,
                    order_id TEXT, ticker TEXT NOT NULL, series TEXT NOT NULL,
                    side TEXT NOT NULL, price REAL NOT NULL, qty REAL NOT NULL,
                    fees REAL NOT NULL DEFAULT 0, mode TEXT NOT NULL,
                    status TEXT NOT NULL, pnl REAL, opened_at REAL NOT NULL,
                    closes_at REAL NOT NULL, settled_at REAL)"""
            )

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _rows(self, sql: str, args=()) -> List[Dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute(sql, args)]

    def add(self, **trade) -> None:
        trade.setdefault("opened_at", time.time())
        keys = [k for k in COLUMNS if k in trade]
        with self._db() as db:
            db.execute(
                f"INSERT INTO trades ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                [trade[k] for k in keys],
            )

    def update(self, client_order_id: str, **changes) -> None:
        keys = [k for k in COLUMNS if k in changes]
        with self._db() as db:
            db.execute(
                f"UPDATE trades SET {','.join(k + '=?' for k in keys)} WHERE client_order_id=?",
                [changes[k] for k in keys] + [client_order_id],
            )

    def traded(self, ticker: str, mode: str) -> bool:
        return bool(self._rows("SELECT 1 FROM trades WHERE ticker=? AND mode=?", (ticker, mode)))

    def busy(self, mode: str) -> bool:
        """True while a trade is in progress. Practice frees up when the market
        closes; live also waits for the result, so the loss limit counts it."""
        for t in self._rows(
            "SELECT status, closes_at FROM trades WHERE mode=? AND status IN ('pending','open')", (mode,)
        ):
            if t["status"] == "pending" or mode == "live" or t["closes_at"] > time.time():
                return True
        return False

    def with_status(self, status: str) -> List[Dict]:
        return self._rows("SELECT * FROM trades WHERE status=? ORDER BY id", (status,))

    def history(self, mode: str) -> List[Dict]:
        return self._rows(
            "SELECT * FROM trades WHERE mode=? AND status IN ('pending','open','won','lost','void') "
            "ORDER BY closes_at, id",
            (mode,),
        )

    def pnl_since(self, mode: str, since: float) -> float:
        rows = self._rows(
            "SELECT COALESCE(SUM(pnl), 0) AS total FROM trades WHERE mode=? AND closes_at>=?", (mode, since)
        )
        return rows[0]["total"]
