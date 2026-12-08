"""Real-time paper trading on top of the Telegram channel watcher.

Every complete entry signal is tracked in two books (follow and fade) with a
fixed margin.  A background task polls Binance 1m candles, re-runs the same
engine used by the historical replay, persists fills/closes to JSONL and
writes a periodic Markdown report.  No real orders are ever placed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from config import Config
from .engine import SimParams, Trade, simulate
from .market import BinanceFutures, http_proxy_from_config
from .parser import ParsedSignal, parse_message
from .report import build_markdown

log = logging.getLogger("chanwatch.sim.live")


def _iso_date(value: object) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, (int, float)) and value:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    return ""


def _is_conclusive(trade: Trade | None) -> bool:
    if trade is None:
        return False
    if trade.status == "open":
        return False
    if trade.status == "filled":
        return trade.close_reason != "data_end"
    return trade.status in ("expired", "skipped")


class LiveSimulator:
    """Paper-trading book fed by ``ChannelWatcher`` and Binance klines."""

    def __init__(self, cfg: Config, reports_dir: Path | None = None) -> None:
        self.cfg = cfg
        self.settings = cfg.simulation
        self.data_dir = cfg.live_dir
        self.reports_dir = reports_dir or (Path(__file__).resolve().parent.parent / "reports")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

        proxy = self.settings.http_proxy or http_proxy_from_config(cfg.proxy)
        self.market = BinanceFutures(self.data_dir / "market.db", http_proxy=proxy)
        self.params = SimParams(
            margin=self.settings.margin,
            default_leverage=self.settings.leverage,
            max_leverage=self.settings.max_leverage,
            fee=self.settings.fee,
            slippage=self.settings.slippage,
            fill_window_ms=int(self.settings.fill_window_hours * 3_600_000),
            max_hold_ms=int(self.settings.max_hold_hours * 3_600_000),
            move_sl_to_be_after_tp1=True,
        )
        self.modes = list(self.settings.modes) or ["follow", "fade"]

        self.signals_path = self.data_dir / "signals.jsonl"
        self.trades_path = self.data_dir / "trades.jsonl"
        self.events_path = self.data_dir / "events.jsonl"

        self._lock = threading.RLock()
        self._records: list[dict] = []
        self._record_keys: set[tuple[str, int]] = set()
        self._trades: dict[tuple[str, int, str], Trade] = {}
        self._event_keys: set[str] = set()
        self._symbol_map: dict[str, str] = {}

        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._tick_lock = threading.Lock()
        self._last_report = 0.0
        self._closed = False

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._wake = asyncio.Event()
        await asyncio.to_thread(self._load)
        self._task = asyncio.create_task(self._loop(), name="live-sim")
        log.info(
            "实时模拟已启动：%s 保证金/单，杠杆 %sx（上限 %sx），模式 %s，行情轮询 %ss",
            f"{self.params.margin:g}U",
            self.params.default_leverage,
            self.params.max_leverage or "无",
            "+".join(self.modes),
            self.settings.poll_interval_sec,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("实时模拟任务退出异常")
        # A cancelled to_thread() keeps running; wait for an in-flight tick
        # before touching the SQLite connection from the finalizer thread.
        await asyncio.to_thread(self._wait_tick)
        try:
            await asyncio.to_thread(self._finalize)
        finally:
            self.market.close()

    def wake(self) -> None:
        event = self._wake
        if event is not None:
            event.set()

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self._tick)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("实时模拟刷新失败（下一轮重试）")
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=max(15, self.settings.poll_interval_sec)
                )
            except asyncio.TimeoutError:
                pass
            finally:
                if self._wake is not None:
                    self._wake.clear()

    def _tick(self) -> None:
        with self._tick_lock:
            if not self._closed:
                self.tick()

    def _wait_tick(self) -> None:
        with self._tick_lock:
            pass

    # ---------------------------------------------------------------- intake

    def on_message(
        self, channel: str, msg_id: int, date: object, text: str
    ) -> None:
        """Called from the Telegram event handler for every new message."""
        if not text or not msg_id:
            return
        date_iso = _iso_date(date)
        try:
            signal = parse_message(
                {"id": msg_id, "date": date_iso, "text": text}, channel=channel
            )
        except Exception:
            log.exception("实时模拟解析消息失败: %s #%s", channel, msg_id)
            return
        if signal.kind != "entry" or not signal.valid:
            return

        key = (channel, int(msg_id))
        with self._lock:
            if key in self._record_keys:
                return
            self._record_keys.add(key)
            record = {
                "channel": channel,
                "id": int(msg_id),
                "date": date_iso,
                "text": text,
            }
            self._records.append(record)
            self._records.sort(key=lambda r: (r.get("date") or "", int(r.get("id") or 0)))
            self._append_line(self.signals_path, record)

        log.info(
            "实时模拟信号 %s #%s %s %s %s 入场=%s SL=%s TP=%s 杠杆=%sx",
            channel,
            msg_id,
            signal.symbol,
            "多" if (signal.direction or 0) > 0 else "空",
            signal.entry_type,
            f"{signal.entry_low:g}-{signal.entry_high:g}"
            if signal.entry_type == "limit" and signal.entry_low is not None
            else signal.entry_ref or "市价",
            f"{signal.sl:g}" if signal.sl else "-",
            "/".join(f"{tp:g}" for tp in signal.tps[:4]) or "-",
            signal.leverage or self.settings.leverage,
        )
        self.wake()

    # -------------------------------------------------------------- refresh

    def tick(self) -> None:
        """Recompute all active paper trades and emit state-change events."""
        with self._lock:
            records = list(self._records)
        if not records:
            return

        try:
            self.market.load_symbols()
        except Exception as e:
            log.warning("实时模拟：获取币安合约列表失败：%s", e)
            self._write_snapshot()
            return

        now_ms = int(time.time() * 1000)
        by_symbol: dict[str, list[ParsedSignal]] = defaultdict(list)
        unresolved: list[ParsedSignal] = []

        for record in records:
            channel = str(record.get("channel") or "")
            msg_id = int(record.get("id") or 0)
            previous = [self._trades.get((channel, msg_id, m)) for m in self.modes]
            if previous and all(_is_conclusive(p) for p in previous):
                continue

            try:
                signal = parse_message(record, channel=channel)
            except Exception:
                log.exception("实时模拟重新解析失败: %s #%s", channel, msg_id)
                continue
            if signal.kind != "entry" or not signal.valid:
                continue

            if (
                now_ms - signal.ts_ms
                > self.params.fill_window_ms + self.params.max_hold_ms + 3_600_000
            ):
                # A signals file can outlive its trades snapshot.  Do not try
                # to rebuild months of candles for an orphaned old signal.
                for mode in self.modes:
                    key = (signal.channel, signal.msg_id, mode)
                    if self._trades.get(key) is not None:
                        continue
                    trade = Trade(
                        signal_id=signal.msg_id,
                        channel=signal.channel,
                        symbol=signal.symbol or "",
                        mode=mode,
                        direction=signal.direction,
                        entry_type=signal.entry_type or "",
                        leverage=signal.leverage or self.settings.leverage,
                        signal_ts=signal.ts_ms,
                        status="skipped",
                        notes=["outside live simulation window"],
                    )
                    self._trades[key] = trade
                    self._emit(trade, "skipped")
                if all(
                    self._trades.get((signal.channel, signal.msg_id, m))
                    is not None
                    for m in self.modes
                ):
                    continue

            binance = self.market.binance_symbol(signal.symbol or "")
            if not binance:
                unresolved.append(signal)
                continue
            self._symbol_map[signal.symbol or ""] = binance
            by_symbol[binance].append(signal)

        for signal in unresolved:
            for mode in self.modes:
                key = (signal.channel, signal.msg_id, mode)
                if _is_conclusive(self._trades.get(key)):
                    continue
                trade = Trade(
                    signal_id=signal.msg_id,
                    channel=signal.channel,
                    symbol=signal.symbol or "",
                    mode=mode,
                    direction=signal.direction,
                    entry_type=signal.entry_type or "",
                    leverage=signal.leverage or self.settings.leverage,
                    signal_ts=signal.ts_ms,
                    status="skipped",
                    notes=["not on Binance Futures"],
                )
                self._trades[key] = trade
                self._emit(trade, "skipped")

        for binance_symbol, signals in by_symbol.items():
            start_ms = min(s.ts_ms for s in signals)
            try:
                klines = self.market.klines(
                    binance_symbol,
                    start_ms,
                    now_ms + 60_000,
                    refresh_today=True,
                )
            except Exception as e:
                log.warning(
                    "实时模拟：%s 行情获取失败，保留上一轮结果：%s", binance_symbol, e
                )
                continue
            if not klines:
                log.warning("实时模拟：%s 暂无行情数据", binance_symbol)
                continue

            for signal in signals:
                for mode in self.modes:
                    key = (signal.channel, signal.msg_id, mode)
                    previous = self._trades.get(key)
                    if _is_conclusive(previous):
                        continue
                    try:
                        trade = simulate(signal, klines, self.params, mode)
                    except Exception:
                        log.exception(
                            "实时模拟计算失败: %s #%s %s",
                            signal.channel,
                            signal.msg_id,
                            mode,
                        )
                        continue
                    if trade.status == "filled" and trade.close_reason == "data_end":
                        trade.status = "open"
                    window_open = (
                        now_ms < signal.ts_ms + self.params.fill_window_ms
                    )
                    if trade.status == "expired" and window_open:
                        # In live mode the candles only extend to "now"; an
                        # untouched limit order is still pending, not expired.
                        trade.status = "open"
                        trade.close_reason = "pending"
                        trade.direction = (
                            signal.direction if mode == "follow" else -signal.direction
                        )
                        trade.notes.append("waiting for fill")
                    if _is_conclusive(previous) and not _is_conclusive(trade):
                        # A transient data gap must not reopen a closed trade.
                        continue
                    self._trades[key] = trade
                    if trade.status == "filled" or (
                        trade.status == "open" and trade.entry_ts
                    ):
                        self._emit(trade, "filled")
                    if trade.status == "expired":
                        self._emit(trade, "expired")
                    elif trade.status == "skipped":
                        self._emit(trade, "skipped")
                    elif _is_conclusive(trade):
                        self._emit(trade, "closed")

        self._write_snapshot()
        self._maybe_report()

    # -------------------------------------------------------------- events

    def _emit(self, trade: Trade, event: str) -> None:
        key = f"{trade.channel}:{trade.signal_id}:{trade.mode}:{event}"
        if key in self._event_keys:
            return
        self._event_keys.add(key)
        payload = {
            "key": key,
            "event": event,
            "ts": int(time.time()),
            "channel": trade.channel,
            "signal_id": trade.signal_id,
            "symbol": trade.symbol,
            "mode": trade.mode,
            "direction": trade.direction,
            "status": trade.status,
            "close_reason": trade.close_reason,
            "entry_ts": trade.entry_ts,
            "entry_price": trade.entry_price,
            "sl": trade.sl,
            "tps": trade.tps,
            "pnl": trade.pnl,
            "r_multiple": trade.r_multiple,
            "notes": trade.notes,
        }
        with self._lock:
            self._append_line(self.events_path, payload)

        if event == "filled" and trade.entry_ts:
            log.info(
                "模拟成交 %s #%d %s %s @%g SL=%g TP=%s",
                trade.channel,
                trade.signal_id,
                trade.symbol,
                "正向" if trade.mode == "follow" else "反向",
                trade.entry_price,
                trade.sl,
                "/".join(f"{tp:g}" for tp in trade.tps[:4]) or "-",
            )
        elif event == "closed":
            log.info(
                "模拟平仓 %s #%d %s %s 原因=%s 盈亏=%+.2fU R=%+.2f",
                trade.channel,
                trade.signal_id,
                trade.symbol,
                "正向" if trade.mode == "follow" else "反向",
                trade.close_reason,
                trade.pnl,
                trade.r_multiple,
            )
        elif event == "expired":
            log.info(
                "限价未成交 %s #%d %s %s",
                trade.channel,
                trade.signal_id,
                trade.symbol,
                "正向" if trade.mode == "follow" else "反向",
            )
        elif event == "skipped":
            log.info(
                "模拟跳过 %s #%d %s %s: %s",
                trade.channel,
                trade.signal_id,
                trade.symbol,
                "正向" if trade.mode == "follow" else "反向",
                ", ".join(trade.notes) or "unknown",
            )

    # --------------------------------------------------------------- files

    def _append_line(self, path: Path, payload: dict) -> None:
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("实时模拟写入失败: %s", path)

    def _write_snapshot(self) -> None:
        with self._lock:
            trades = sorted(
                self._trades.values(),
                key=lambda t: (t.signal_ts, t.channel, t.signal_id, t.mode),
            )
        tmp = self.trades_path.with_suffix(".jsonl.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                for trade in trades:
                    f.write(json.dumps(trade.to_dict(), ensure_ascii=False) + "\n")
            os.replace(tmp, self.trades_path)
        except OSError:
            log.exception("实时模拟写入交易快照失败: %s", self.trades_path)

    def _load(self) -> None:
        self._load_records()
        self._load_trades()
        self._load_events()
        try:
            self.market.load_symbols()
        except Exception as e:
            log.warning("实时模拟：启动时获取币安合约列表失败，稍后重试：%s", e)

    def _load_records(self) -> None:
        if not self.signals_path.exists():
            return
        rows = self._read_jsonl(self.signals_path)
        for row in rows:
            channel = str(row.get("channel") or "")
            try:
                msg_id = int(row.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if not channel or not msg_id:
                continue
            key = (channel, msg_id)
            if key in self._record_keys:
                continue
            self._record_keys.add(key)
            self._records.append(
                {
                    "channel": channel,
                    "id": msg_id,
                    "date": _iso_date(row.get("date")),
                    "text": str(row.get("text") or ""),
                }
            )
        self._records.sort(key=lambda r: (r.get("date") or "", int(r.get("id") or 0)))
        log.info("实时模拟：载入 %d 条历史信号", len(self._records))

    def _load_trades(self) -> None:
        if not self.trades_path.exists():
            return
        for row in self._read_jsonl(self.trades_path):
            try:
                trade = Trade.from_dict(row)
            except (TypeError, ValueError):
                continue
            key = (trade.channel, trade.signal_id, trade.mode)
            if _is_conclusive(trade):
                self._trades[key] = trade
        log.info("实时模拟：载入 %d 条已完成交易", len(self._trades))

    def _load_events(self) -> None:
        if not self.events_path.exists():
            return
        for row in self._read_jsonl(self.events_path):
            key = row.get("key")
            if key:
                self._event_keys.add(str(key))

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict]:
        rows: list[dict] = []
        try:
            with path.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict):
                        rows.append(item)
        except OSError:
            log.exception("读取失败: %s", path)
        return rows

    # --------------------------------------------------------------- report

    def _maybe_report(self, force: bool = False) -> None:
        if not force and self._last_report > 0:
            interval = self.settings.report_every_hours * 3600
            if time.monotonic() - self._last_report < interval:
                return
        with self._lock:
            records = list(self._records)
            trades = list(self._trades.values())
        if not records:
            return
        self._last_report = time.monotonic()

        signals = []
        for record in records:
            try:
                signals.append(
                    parse_message(record, channel=str(record.get("channel") or ""))
                )
            except Exception:
                continue

        generated = datetime.now(timezone.utc)
        try:
            markdown = build_markdown(
                signals,
                trades,
                self.params,
                self._symbol_map,
                generated,
                title="频道实时跟单模拟报告",
                live=True,
            )
        except Exception:
            log.exception("实时模拟生成报告失败")
            return

        report_path = self.reports_dir / f"live-{generated:%Y%m%d-%H%M%S}.md"
        latest_path = self.reports_dir / "live-latest.md"
        try:
            report_path.write_text(markdown, encoding="utf-8")
            latest_path.write_text(markdown, encoding="utf-8")
        except OSError:
            log.exception("实时模拟写入报告失败: %s", report_path)
            return
        log.info("实时模拟报告已更新: %s", report_path)

    def _finalize(self) -> None:
        if self._closed:
            self._write_snapshot()
            self._maybe_report(force=True)
