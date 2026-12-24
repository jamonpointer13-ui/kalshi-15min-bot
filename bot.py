import base64
import datetime
import os
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from dotenv import load_dotenv

import dashboard
import trading
from store import Store, default_path

load_dotenv()

# Fake example placeholders for structure only — NEVER put real secrets in GitHub.
EXAMPLE_FAKE_KEY_ID = "fake-key-id-00000000-0000-0000-0000-000000000000"
EXAMPLE_FAKE_PRIVATE_KEY_PEM = """-----BEGIN PRIVATE KEY-----
FAKE_EXAMPLE_ONLY_REPLACE_IN_RAILWAY_VARIABLES
-----END PRIVATE KEY-----"""

MIN_PROB = float(os.getenv("MIN_PROB", "0.99"))
MAX_PROB = float(os.getenv("MAX_PROB", "0.99"))
MAX_ENTRY_SEC = 30.0
MIN_ENTRY_SEC = 1.0
MAX_COMMODITY_ENTRY_SEC = float(os.getenv("MAX_COMMODITY_ENTRY_SEC", "3600"))
# Kalshi reports market volume as a number of contracts ($1 max payout each).
MIN_VOLUME_CONTRACTS = float(os.getenv("MIN_VOLUME_CONTRACTS", "5000"))
RISK_DOLLARS = float(os.getenv("RISK_DOLLARS", "100"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# Live mode stops opening trades for the day once losses reach this (0 = no limit).
MAX_DAILY_LOSS = float(os.getenv("MAX_DAILY_LOSS", "100"))
TIMEZONE = os.getenv("DASHBOARD_TZ", "America/Chicago")
MODE = "practice" if DRY_RUN else "live"
POLL_SECONDS = 2
SERIES_REFRESH_SEC = 300
INCLUDE_COMMODITIES = os.getenv("INCLUDE_COMMODITIES", "true").lower() == "true"

# Optional comma-separated overrides (exact Kalshi series tickers)
EXPLICIT_15M_SERIES = [
    s.strip().upper()
    for s in os.getenv("SERIES_TICKERS", "").split(",")
    if s.strip()
]
EXPLICIT_COMMODITY_SERIES = [
    s.strip().upper()
    for s in os.getenv("COMMODITY_SERIES_TICKERS", "").split(",")
    if s.strip()
]

COMMODITY_KEYWORDS = (
    "gold",
    "copper",
    "silver",
    "platinum",
    "palladium",
    "oil",
    "wti",
    "brent",
    "crude",
    "natgas",
    "natural gas",
    "gasoline",
    "wheat",
    "corn",
)


class KalshiClient:
    def __init__(
        self,
        key_id: str,
        base_url: str,
        key_pem: Optional[str] = None,
        key_path: Optional[str] = None,
    ) -> None:
        self.key_id = key_id
        self.base_url = base_url.rstrip("/")
        pem_bytes: Optional[bytes] = None

        if key_pem and "FAKE_EXAMPLE_ONLY" not in key_pem:
            normalized = key_pem.strip().replace("\\n", "\n")
            pem_bytes = normalized.encode("utf-8")
        elif key_path:
            with open(key_path, "rb") as f:
                pem_bytes = f.read()
        else:
            raise RuntimeError(
                "Missing private key: set KALSHI_PRIVATE_KEY_PEM in Railway Variables "
                "(or KALSHI_PRIVATE_KEY_PATH for a local file)."
            )

        self.private_key = serialization.load_pem_private_key(pem_bytes, password=None)
        self.session = requests.Session()

    def _headers(self, method: str, path: str) -> Dict[str, str]:
        ts = str(int(time.time() * 1000))
        clean_path = urlparse(self.base_url + path).path.split("?")[0]
        msg = f"{ts}{method.upper()}{clean_path}".encode("utf-8")
        if isinstance(self.private_key, ed25519.Ed25519PrivateKey):
            sig = self.private_key.sign(msg)
        else:
            sig = self.private_key.sign(
                msg,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return {
            "Content-Type": "application/json",
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode("utf-8"),
        }

    def get(self, path: str, params: Optional[Dict] = None) -> Dict:
        r = self.session.get(
            self.base_url + path,
            headers=self._headers("GET", path),
            params=params,
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: Dict) -> Dict:
        r = self.session.post(
            self.base_url + path,
            headers=self._headers("POST", path),
            json=body,
            timeout=10,
        )
        r.raise_for_status()
        return r.json()


def discover_series(client: KalshiClient) -> Tuple[List[str], List[str]]:
    """Returns (15m_series, commodity_series)."""
    series_15m: Set[str] = set(EXPLICIT_15M_SERIES)
    commodities: Set[str] = set(EXPLICIT_COMMODITY_SERIES)

    need_catalog = (not EXPLICIT_15M_SERIES) or (INCLUDE_COMMODITIES and not EXPLICIT_COMMODITY_SERIES)
    if need_catalog:
        cursor: Optional[str] = None
        while True:
            params: Dict[str, object] = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = client.get("/series", params=params)
            series_list = data.get("series") or data.get("series_list") or []
            for s in series_list:
                ticker = str(s.get("ticker") or s.get("series_ticker") or "").upper()
                if not ticker:
                    continue
                title = str(s.get("title") or "").lower()
                freq = str(s.get("frequency") or "").lower()
                blob = f"{ticker.lower()} {title} {freq}"

                if not EXPLICIT_15M_SERIES and (
                    "15m" in ticker.lower() or "15 min" in title or "15-min" in title or "15" in freq
                ):
                    series_15m.add(ticker)

                if INCLUDE_COMMODITIES and not EXPLICIT_COMMODITY_SERIES and s.get("category") == "Commodities":
                    if any(kw in blob for kw in COMMODITY_KEYWORDS):
                        commodities.add(ticker)

            cursor = data.get("cursor")
            if not cursor or not series_list:
                break

    if not series_15m:
        series_15m.add("KXBTC15M")

    return sorted(series_15m), sorted(commodities)


def seconds_left(market: Dict) -> Optional[float]:
    raw = market.get("close_time") or market.get("expiration_time")
    if not raw:
        return None
    dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()


def market_volume_contracts(market: Dict) -> float:
    try:
        return float(market.get("volume_fp") or 0)
    except (TypeError, ValueError):
        return 0.0


def pick_side(market: Dict, min_prob: float, max_prob: float) -> Optional[Tuple[str, float]]:
    candidates = []
    for side, key in (("yes", "yes_ask_dollars"), ("no", "no_ask_dollars")):
        val = market.get(key)
        if val is not None:
            px = float(val)
            if min_prob <= px <= max_prob:
                candidates.append((px, side))
    if not candidates:
        return None
    px, side = max(candidates)
    return side, px


def contracts_for_risk(risk_dollars: float, ask_price: float) -> int:
    if ask_price <= 0:
        return 0
    return int(risk_dollars // ask_price)


def notify(text: str) -> None:
    """Send a Telegram message. A failure is logged and never stops the bot."""
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=5,
        )
        if not r.ok:
            print(f"[TELEGRAM] send failed: HTTP {r.status_code}")
    except requests.RequestException as exc:
        # The exception text contains the URL, which holds the token.
        print(f"[TELEGRAM] send failed: {type(exc).__name__}")


def loss_limit_hit(store: Store) -> bool:
    if DRY_RUN or MAX_DAILY_LOSS <= 0:
        return False
    return store.pnl_since("live", trading.day_start(TIMEZONE)) <= -MAX_DAILY_LOSS


def scan_series_group(
    client: KalshiClient,
    label: str,
    series_list: List[str],
    max_entry_sec: float,
    store: Store,
) -> None:
    for series in series_list:
        if store.busy(MODE):  # one trade at a time
            return

        markets = client.get(
            "/markets",
            params={"series_ticker": series, "status": "open", "limit": 50},
        ).get("markets", [])

        for m in markets:
            ticker = m["ticker"]
            if store.traded(ticker, MODE):
                continue

            rem = seconds_left(m)
            if rem is None or not (MIN_ENTRY_SEC <= rem <= max_entry_sec):
                continue

            vol = market_volume_contracts(m)
            if vol <= MIN_VOLUME_CONTRACTS:
                continue

            choice = pick_side(m, MIN_PROB, MAX_PROB)
            if not choice:
                continue

            side, ask = choice
            qty = contracts_for_risk(RISK_DOLLARS, ask)
            if qty <= 0:
                continue

            print(
                f"[ENTRY:{label}] {series} {ticker} vol={vol:.0f} rem={rem:.1f}s "
                f"side={side} ask=${ask:.2f} qty={qty}"
            )
            trading.enter(
                client, store, notify, MODE, ticker, series, side, ask, qty, time.time() + rem
            )
            return


def main() -> None:
    key_id = os.getenv("KALSHI_KEY_ID") or EXAMPLE_FAKE_KEY_ID
    key_pem = os.getenv("KALSHI_PRIVATE_KEY_PEM") or EXAMPLE_FAKE_PRIVATE_KEY_PEM
    key_path = os.getenv("KALSHI_PRIVATE_KEY_PATH")

    if key_id == EXAMPLE_FAKE_KEY_ID:
        raise RuntimeError(
            "KALSHI_KEY_ID is not set in Railway Variables (still using fake example placeholder)."
        )

    client = KalshiClient(
        key_id=key_id,
        base_url=os.getenv("KALSHI_BASE_URL", "https://api.elections.kalshi.com/trade-api/v2"),
        key_pem=key_pem,
        key_path=key_path,
    )
    # Without a volume, Railway wipes the trade history on every deploy, and the
    # one-trade and daily-loss limits depend on it.
    if not DRY_RUN and os.getenv("RAILWAY_ENVIRONMENT_ID") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        raise RuntimeError("Live trading needs a Railway volume attached to this service.")
    store = Store(default_path())
    try:
        dashboard.start(store, TIMEZONE, not DRY_RUN)
    except OSError as exc:
        print(f"[DASHBOARD] could not start: {exc}")
    limit_announced = 0.0
    series_15m: List[str] = []
    series_commodities: List[str] = []
    last_series_refresh = 0.0

    notify(f"Bot started ({'practice' if DRY_RUN else 'LIVE'} mode)")

    while True:
        try:
            if not DRY_RUN:
                trading.reconcile(client, store, notify)
            trading.settle(client, store, notify)
            now_mono = time.monotonic()
            if not series_15m or (now_mono - last_series_refresh) >= SERIES_REFRESH_SEC:
                series_15m, series_commodities = discover_series(client)
                last_series_refresh = now_mono
                print(
                    f"[SERIES] 15m={len(series_15m)} {series_15m} | "
                    f"commodities={len(series_commodities)} {series_commodities}"
                )

            if loss_limit_hit(store):
                today = trading.day_start(TIMEZONE)
                if limit_announced != today:
                    limit_announced = today
                    print("[LIMIT] daily loss limit reached, no more trades today")
                    notify(f"Daily loss limit of ${MAX_DAILY_LOSS:.2f} reached. No more trades today.")
            else:
                scan_series_group(client, "15M", series_15m, MAX_ENTRY_SEC, store)
                if INCLUDE_COMMODITIES and series_commodities:
                    scan_series_group(client, "CMD", series_commodities, MAX_COMMODITY_ENTRY_SEC, store)
        except Exception as exc:
            print(f"[ERR] {exc}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
