"""Binance USDT-M futures market data with a local SQLite kline cache.

Only public endpoints are used.  Requests go through the configured HTTP
proxy because Binance is not directly reachable from the target network.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import requests

log = logging.getLogger("chanwatch.sim.market")

FAPI = "https://fapi.binance.com"
DAY_MS = 24 * 60 * 60 * 1000


@dataclass
class Kline:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def _day_start_ms(ms: int) -> int:
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return int(
        datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp() * 1000
    )


def http_proxy_from_config(proxy: str, override: str | None = None) -> str | None:
    """Return an HTTP proxy URL usable by requests.

    Clash-style mixed ports accept both SOCKS5 and HTTP on the same port, so a
    socks5:// URL is converted to http:// for the market-data client.
    """
    if override:
        return override
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    if proxy.startswith("socks5://"):
        return "http://" + proxy[len("socks5://"):]
    if proxy.startswith("socks5h://"):
        return "http://" + proxy[len("socks5h://"):]
    if proxy.startswith("socks4://"):
        return "http://" + proxy[len("socks4://"):]
    return proxy


class BinanceFutures:
    def __init__(
        self,
        cache_path: Path,
        http_proxy: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.http_proxy = http_proxy
        self.timeout = timeout
        self.session = requests.Session()
        if http_proxy:
            self.session.proxies.update({"http": http_proxy, "https": http_proxy})
        self._conn = sqlite3.connect(self.cache_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS klines (
                symbol TEXT NOT NULL,
                open_time INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                PRIMARY KEY (symbol, open_time)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fetched_days (
                symbol TEXT NOT NULL,
                day INTEGER NOT NULL,
                PRIMARY KEY (symbol, day)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS symbols (
                base TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                status TEXT,
                onboard_ms INTEGER,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self._conn.commit()
        self._symbols: dict[str, dict] | None = None
        self._today_fetched: set[tuple[str, int]] = set()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------- HTTP

    def _get(self, path: str, params: dict | None = None) -> object:
        url = f"{FAPI}{path}"
        for attempt in range(4):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == 3:
                    raise RuntimeError(f"行情请求失败: {e}") from e
                time.sleep(1.5 * (attempt + 1))
                continue
            if response.status_code in (429, 418):
                wait = int(response.headers.get("Retry-After", "5"))
                log.warning("Binance 限流 %s，等待 %s 秒", response.status_code, wait)
                time.sleep(min(wait, 60))
                continue
            if response.status_code >= 500:
                if attempt == 3:
                    raise RuntimeError(f"Binance 服务错误 HTTP {response.status_code}")
                time.sleep(1.5 * (attempt + 1))
                continue
            if response.status_code >= 400:
                raise RuntimeError(
                    f"Binance HTTP {response.status_code}: {response.text[:200]}"
                )
            return response.json()
        raise RuntimeError("Binance 请求重试次数用尽")

    # --------------------------------------------------------- symbols

    def load_symbols(self, max_age: int = 24 * 3600) -> dict[str, dict]:
        if self._symbols is not None:
            return self._symbols

        cached = self._conn.execute(
            "SELECT base, symbol, status, onboard_ms, updated_at FROM symbols"
        ).fetchall()
        if cached:
            updated = max(row[4] for row in cached)
            if time.time() - updated < max_age:
                self._symbols = {
                    row[0]: {
                        "symbol": row[1],
                        "status": row[2],
                        "onboard_ms": row[3],
                    }
                    for row in cached
                }
                return self._symbols

        log.info("刷新币安合约列表...")
        info = self._get("/fapi/v1/exchangeInfo")
        rows = []
        for item in info.get("symbols", []):
            if item.get("quoteAsset") != "USDT":
                continue
            if item.get("contractType") != "PERPETUAL":
                continue
            base = item.get("baseAsset", "").upper()
            if not base:
                continue
            rows.append(
                (
                    base,
                    item.get("symbol"),
                    item.get("status"),
                    int(item.get("onboardDate") or 0),
                )
            )
        now = int(time.time())
        with self._conn:
            self._conn.execute("DELETE FROM symbols")
            self._conn.executemany(
                "INSERT OR REPLACE INTO symbols(base, symbol, status, onboard_ms, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [(r[0], r[1], r[2], r[3], now) for r in rows],
            )
        self._symbols = {
            r[0]: {"symbol": r[1], "status": r[2], "onboard_ms": r[3]} for r in rows
        }
        return self._symbols

    def binance_symbol(self, base: str) -> str | None:
        info = self.load_symbols().get(base.upper())
        if not info:
            return None
        if info.get("status") != "TRADING":
            return None
        return info["symbol"]

    # ---------------------------------------------------------- klines

    def _fetch_day(self, symbol: str, day_ms: int) -> list[Kline]:
        end_ms = day_ms + DAY_MS
        payload = self._get(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": "1m",
                "startTime": day_ms,
                "endTime": end_ms - 1,
                "limit": 1500,
            },
        )
        out: list[Kline] = []
        for row in payload if isinstance(payload, list) else []:
            out.append(
                Kline(
                    open_time=int(row[0]),
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                )
            )
        return out

    def _store_day(self, symbol: str, day_ms: int, klines: Iterable[Kline]) -> None:
        rows = [
            (symbol, k.open_time, k.open, k.high, k.low, k.close, k.volume)
            for k in klines
        ]
        with self._conn:
            if rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO klines"
                    "(symbol, open_time, open, high, low, close, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
            self._conn.execute(
                "INSERT OR REPLACE INTO fetched_days(symbol, day) VALUES (?, ?)",
                (symbol, day_ms),
            )

    def ensure_range(
        self, symbol: str, start_ms: int, end_ms: int, refresh_today: bool = False
    ) -> None:
        """Fetch and cache all 1m candles in [start_ms, end_ms).

        ``refresh_today`` re-fetches the current UTC day on every call, which
        live trading needs because that day keeps growing.  Replay leaves it
        off so a day is fetched at most once per process.
        """
        now_ms = int(time.time() * 1000)
        end_ms = min(end_ms, now_ms + 60_000)
        if end_ms <= start_ms:
            return
        today = _day_start_ms(now_ms)
        day = _day_start_ms(start_ms)
        while day <= end_ms:
            fetched = self._conn.execute(
                "SELECT 1 FROM fetched_days WHERE symbol = ? AND day = ?",
                (symbol, day),
            ).fetchone()
            is_today = day >= today
            if not fetched or (is_today and refresh_today):
                if is_today and not refresh_today and (symbol, day) in self._today_fetched:
                    break
                try:
                    klines = self._fetch_day(symbol, day)
                except RuntimeError as e:
                    # Invalid/delisted symbols: remember and stop trying.
                    if "Invalid symbol" in str(e) or "-1121" in str(e):
                        log.warning("币安无此合约: %s", symbol)
                        with self._conn:
                            self._conn.execute(
                                "INSERT OR REPLACE INTO fetched_days(symbol, day) VALUES (?, ?)",
                                (symbol, day),
                            )
                        day += DAY_MS
                        continue
                    raise
                self._store_day(symbol, day, klines)
                if is_today:
                    self._today_fetched.add((symbol, day))
                log.debug(
                    "缓存 %s %s (%d 根)",
                    symbol,
                    datetime.fromtimestamp(day / 1000, tz=timezone.utc).date(),
                    len(klines),
                )
                time.sleep(0.15)
            # Do not mark the current day as complete; it is still growing.
            if is_today:
                break
            day += DAY_MS

    def klines(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int,
        refresh_today: bool = False,
    ) -> list[Kline]:
        self.ensure_range(symbol, start_ms, end_ms, refresh_today=refresh_today)
        rows = self._conn.execute(
            "SELECT open_time, open, high, low, close, volume FROM klines "
            "WHERE symbol = ? AND open_time >= ? AND open_time < ? "
            "ORDER BY open_time",
            (symbol, start_ms, end_ms),
        ).fetchall()
        return [Kline(*row) for row in rows]

    def first_open_after(self, symbol: str, ts_ms: int) -> Kline | None:
        start = _day_start_ms(ts_ms)
        rows = self.klines(symbol, start, ts_ms + DAY_MS)
        for kline in rows:
            if kline.open_time >= ts_ms:
                return kline
        return None
