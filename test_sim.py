"""Offline tests for the signal parser and paper-trading engine."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import Config, SimulationConfig, load_config
from sim.engine import Kline, SimParams, Trade, simulate
from sim.live import LiveSimulator
from sim.parser import parse_message
from sim.report import build_markdown


def row(text: str, msg_id: int = 1, date: str = "2026-11-02T00:00:00+00:00") -> dict:
    return {"id": msg_id, "date": date, "text": text}


class ParserTest(unittest.TestCase):
    def test_basic_three_tp_limit(self) -> None:
        signal = parse_message(
            row(
                "#BTC 多\n\n進場：80080-78990\n\n止損位置:77900\n\n分批止盈\nTP1 : 81100\nTP2 : 82600\nTP3 : 84200"
            )
        )
        self.assertTrue(signal.valid)
        self.assertEqual(signal.symbol, "BTC")
        self.assertEqual(signal.direction, 1)
        self.assertEqual(signal.entry_type, "limit")
        self.assertAlmostEqual(signal.entry_low, 78990)
        self.assertAlmostEqual(signal.entry_high, 80080)
        self.assertAlmostEqual(signal.sl, 77900)
        self.assertEqual(len(signal.tps), 3)

    def test_four_tp_with_leverage(self) -> None:
        signal = parse_message(
            row(
                "#BTC/USDT  空  📉\n\n進場：78750-79580\n\n止損：80700\n\n"
                "分批止盈：77700-76300-75500-74000\n\n75-100x"
            )
        )
        self.assertTrue(signal.valid)
        self.assertEqual(signal.symbol, "BTC")
        self.assertEqual(signal.direction, -1)
        self.assertEqual(signal.leverage, 75)
        self.assertEqual(len(signal.tps), 4)
        self.assertEqual(signal.tps[0], 77700)

    def test_disclaimer_percent_is_not_tp(self) -> None:
        signal = parse_message(
            row(
                "#SOL  限价空\n\n進場：118.68-115.93\n\n止損位置:121\n 分批止盈\n"
                "TP1 : 112.9\nTP2 : 109\nTP3 : 104.5\n\n"
                "(⚠️建議使用倉位 1%-5%，觸及 TP1 鎖定利潤並移动保本止損)"
            )
        )
        self.assertTrue(signal.valid)
        self.assertEqual(signal.tps, [112.9, 109.0, 104.5])

    def test_market_no_reference(self) -> None:
        signal = parse_message(
            row(
                "#JCT｜做空\n\n進場：市價\n止損：0.0105\n\n"
                "止盈：0.00869 - 0.00791 - 0.00696 - 0.00481\n\n10x"
            )
        )
        self.assertTrue(signal.valid)
        self.assertEqual(signal.entry_type, "market")
        self.assertIsNone(signal.entry_ref)
        self.assertEqual(signal.direction, -1)

    def test_symbol_without_hash(self) -> None:
        signal = parse_message(
            row(
                "SNDK    限價空    📉\n\n🎯進場區間： 1380-1350\n\n❌止損位置：1410\n\n"
                "💰 分批止盈：\n1️⃣TP1: 1300\n2️⃣TP2: 1260\n3️⃣TP3: 1220"
            )
        )
        self.assertTrue(signal.valid)
        self.assertEqual(signal.symbol, "SNDK")

    def test_promo_is_not_entry(self) -> None:
        signal = parse_message(
            row(
                "🔥做單總是沒方向❓進場就止損❓想在幣圈賺錢，別再單打獨鬥\n\n"
                "👑成为會員方式（任選其一）\n⛔️會費188U/月\n📥 詳詢助理"
            )
        )
        self.assertFalse(signal.valid)


class EngineTest(unittest.TestCase):
    def _signal(self, text: str):
        return parse_message(row(text))

    def test_long_partial_take_profit(self) -> None:
        signal = self._signal(
            "#BTC 多\n進場：市價-100\n止損：95\n止盈：105-110"
        )
        start = signal.ts_ms
        klines = [
            Kline(start, 100, 100.5, 99.5, 100, 1),
            Kline(start + 60_000, 100, 105.1, 99.8, 105, 1),
            Kline(start + 120_000, 105, 110.1, 104.9, 110, 1),
            Kline(start + 180_000, 110, 111, 109, 110, 1),
        ]
        params = SimParams(fee=0, slippage=0, margin=100, max_hold_ms=10**9)
        trade = simulate(signal, klines, params, "follow")
        self.assertEqual(trade.status, "filled")
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "tp2"])
        self.assertAlmostEqual(trade.pnl, 75.0, places=6)
        self.assertGreater(trade.r_multiple, 0)

    def test_same_candle_stop_wins(self) -> None:
        signal = self._signal(
            "#BTC 多\n進場：市價-100\n止損：95\n止盈：105"
        )
        start = signal.ts_ms
        klines = [
            Kline(start, 100, 110, 94, 100, 1),  # both TP and SL inside one candle
        ]
        params = SimParams(fee=0, slippage=0, margin=100, max_hold_ms=10**9)
        trade = simulate(signal, klines, params, "follow")
        self.assertEqual(trade.status, "filled")
        self.assertEqual(trade.close_reason, "sl")
        self.assertAlmostEqual(trade.pnl, -50.0, places=6)

    def test_limit_entry_and_no_fill(self) -> None:
        signal = self._signal(
            "#BTC 多\n進場：95-100\n止損：90\n止盈：108"
        )
        start = signal.ts_ms
        filled = [
            Kline(start, 102, 102.5, 99.5, 100, 1),  # low touches 100
            Kline(start + 60_000, 100, 109, 99.9, 108, 1),
        ]
        params = SimParams(fee=0, slippage=0, margin=100, max_hold_ms=10**9)
        trade = simulate(signal, filled, params, "follow")
        self.assertEqual(trade.status, "filled")
        self.assertAlmostEqual(trade.entry_price, 100)

        unfilled = [Kline(start, 102, 102.5, 101, 102, 1)]
        expired = simulate(signal, unfilled, params, "follow")
        self.assertEqual(expired.status, "expired")

    def test_fade_mirrors_direction(self) -> None:
        signal = self._signal(
            "#BTC 多\n進場：市價-100\n止損：95\n止盈：110"
        )
        start = signal.ts_ms
        # Price rises to 110: the follower takes profit, the fader hits the
        # mirrored stop at 105.
        klines = [
            Kline(start, 100, 100.2, 99.8, 100, 1),
            Kline(start + 60_000, 100, 110.2, 99.9, 110, 1),
        ]
        params = SimParams(fee=0, slippage=0, margin=100, max_hold_ms=10**9)
        follow = simulate(signal, klines, params, "follow")
        fade = simulate(signal, klines, params, "fade")
        self.assertGreater(follow.pnl, 0)
        self.assertEqual(fade.direction, -1)
        self.assertAlmostEqual(fade.sl, 105)
        self.assertEqual(fade.close_reason, "sl")
        self.assertLess(fade.pnl, 0)

    def test_trade_dict_roundtrip(self) -> None:
        signal = self._signal("#BTC 多\n進場：市價-100\n止損：95\n止盈：105")
        start = signal.ts_ms
        klines = [Kline(start, 100, 106, 99, 105, 1)]
        params = SimParams(fee=0, slippage=0, margin=100, max_hold_ms=10**9)
        trade = simulate(signal, klines, params, "follow")
        restored = Trade.from_dict(trade.to_dict())
        self.assertEqual(restored.signal_id, trade.signal_id)
        self.assertEqual(restored.status, trade.status)
        self.assertEqual(len(restored.exits), len(trade.exits))
        self.assertAlmostEqual(restored.pnl, trade.pnl)


class ConfigTest(unittest.TestCase):
    def test_simulation_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "api_id": 1,
                        "api_hash": "a" * 32,
                        "channels": ["test"],
                        "data_dir": "data",
                        "simulation": {
                            "enabled": False,
                            "margin": 50,
                            "leverage": 5,
                            "modes": ["follow"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(path)
            self.assertFalse(cfg.simulation.enabled)
            self.assertEqual(cfg.simulation.margin, 50)
            self.assertEqual(cfg.simulation.leverage, 5)
            self.assertEqual(cfg.simulation.modes, ["follow"])
            self.assertEqual(cfg.simulation.fee, 0.0005)


class LiveTest(unittest.TestCase):
    def test_on_message_persists_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                simulation=SimulationConfig(enabled=True),
            )
            simulator = LiveSimulator(cfg, reports_dir=root / "reports")
            try:
                simulator.on_message(
                    "testchannel",
                    101,
                    "2026-11-02T00:00:00+00:00",
                    "#BTC 多\n進場：市價-100\n止損：95\n止盈：105-110",
                )
                # Duplicate message IDs are ignored.
                simulator.on_message(
                    "testchannel",
                    101,
                    "2026-11-02T00:00:00+00:00",
                    "#BTC 多\n進場：市價-100\n止損：95\n止盈：105-110",
                )
                # A non-entry message is ignored.
                simulator.on_message("testchannel", 102, "", "大家好")
            finally:
                simulator.market.close()

            lines = (
                (root / "data" / "live" / "signals.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            )
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["channel"], "testchannel")
            self.assertEqual(record["id"], 101)

    def test_live_report_marks_open_positions(self) -> None:
        signal = parse_message(
            row("#BTC 多\n進場：市價-100\n止損：95\n止盈：105", date="2026-11-02T00:00:00+00:00")
        )
        trade = Trade(
            signal_id=signal.msg_id,
            channel=signal.channel,
            symbol="BTC",
            mode="follow",
            direction=1,
            entry_type="market",
            leverage=10,
            signal_ts=signal.ts_ms,
            entry_ts=signal.ts_ms,
            entry_price=100,
            sl=95,
            tps=[105],
            status="open",
            close_reason="data_end",
            pnl=1.25,
        )
        markdown = build_markdown(
            [signal],
            [trade],
            SimParams(),
            {"BTC": "BTCUSDT"},
            title="测试报告",
            live=True,
        )
        self.assertIn("# 测试报告", markdown)
        self.assertIn("实时模拟", markdown)
        self.assertIn("持仓中", markdown)
        self.assertIn("BTC", markdown)

    def test_tick_opens_then_closes(self) -> None:
        class FakeMarket:
            def __init__(self) -> None:
                self.klines_data = []

            def load_symbols(self):
                return {"BTC": {"symbol": "BTCUSDT", "status": "TRADING"}}

            def binance_symbol(self, base):
                return "BTCUSDT" if base == "BTC" else None

            def klines(self, symbol, start_ms, end_ms, refresh_today=False):
                return list(self.klines_data)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                simulation=SimulationConfig(enabled=True, report_every_hours=1),
            )
            simulator = LiveSimulator(cfg, reports_dir=root / "reports")
            fake = FakeMarket()
            real_market = simulator.market
            simulator.market = fake
            try:
                simulator.on_message(
                    "testchannel",
                    201,
                    (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                    "#BTC 多\n進場：市價-100\n止損：95\n止盈：105",
                )
                start = simulator._records[0]
                signal = parse_message(start, channel="testchannel")
                fake.klines_data = [
                    Kline(signal.ts_ms, 100, 100, 99, 100, 1),
                ]
                simulator.tick()
                open_trade = simulator._trades[("testchannel", 201, "follow")]
                self.assertEqual(open_trade.status, "open")

                fake.klines_data.append(
                    Kline(signal.ts_ms + 60_000, 100, 106, 100, 105, 1)
                )
                simulator.tick()
                closed = simulator._trades[("testchannel", 201, "follow")]
                self.assertEqual(closed.status, "filled")
                self.assertEqual(closed.close_reason, "all_tp")
                self.assertGreater(closed.pnl, 0)

                events = [
                    json.loads(line)
                    for line in (root / "data" / "live" / "events.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                ]
                kinds = [event["event"] for event in events]
                self.assertEqual(kinds.count("filled"), 2)  # follow + fade
                self.assertEqual(kinds.count("closed"), 2)
                follow_events = [e for e in events if e["mode"] == "follow"]
                self.assertEqual([e["event"] for e in follow_events], ["filled", "closed"])
                self.assertTrue((root / "reports" / "live-latest.md").exists())
            finally:
                simulator.market = real_market
                simulator.market.close()

    def test_untouched_limit_is_pending_not_expired(self) -> None:
        class FakeMarket:
            def __init__(self) -> None:
                self.klines_data = []

            def load_symbols(self):
                return {"BTC": {"symbol": "BTCUSDT", "status": "TRADING"}}

            def binance_symbol(self, base):
                return "BTCUSDT" if base == "BTC" else None

            def klines(self, symbol, start_ms, end_ms, refresh_today=False):
                return list(self.klines_data)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                simulation=SimulationConfig(enabled=True, max_hold_hours=1),
            )
            simulator = LiveSimulator(cfg, reports_dir=root / "reports")
            fake = FakeMarket()
            real_market = simulator.market
            simulator.market = fake
            try:
                simulator.on_message(
                    "testchannel",
                    301,
                    (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                    "#BTC 多\n進場：95-98\n止損：90\n止盈：105",
                )
                signal = parse_message(
                    simulator._records[0], channel="testchannel"
                )
                # Price stays above the buy range: order is still waiting.
                fake.klines_data = [Kline(signal.ts_ms, 100, 101, 99, 100, 1)]
                simulator.tick()
                trade = simulator._trades[("testchannel", 301, "follow")]
                self.assertEqual(trade.status, "open")
                self.assertEqual(trade.close_reason, "pending")
                self.assertEqual(trade.entry_ts, 0)
                self.assertEqual(trade.pnl, 0)
            finally:
                simulator.market = real_market
                simulator.market.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
