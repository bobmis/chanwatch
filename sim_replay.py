#!/usr/bin/env python3
"""Historical replay of Chinapump signals on Binance USDT-M futures.

Usage::

    python sim_replay.py --limit 500
    python sim_replay.py --modes follow,fade --margin 100 --max-hold-hours 168

The script parses the archived channel messages, fetches/caches 1m candles,
simulates every complete entry signal in follow and fade modes, and writes a
Markdown report plus JSONL artifacts.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from config import ConfigError, load_config  # noqa: E402
from sim.engine import SimParams, Trade, simulate  # noqa: E402
from sim.market import BinanceFutures, http_proxy_from_config  # noqa: E402
from sim.parser import ParsedSignal, parse_messages  # noqa: E402
from sim.report import build_markdown, summarize  # noqa: E402

log = logging.getLogger("chanwatch.sim.replay")


def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    )
    root = logging.getLogger("chanwatch")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)
    root.propagate = False


def load_rows(path: Path, limit: int) -> list[dict]:
    rows = [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]
    rows.sort(key=lambda r: (r.get("date") or "", int(r.get("id") or 0)))
    if limit > 0:
        rows = rows[-limit:]
    return rows


def skipped_trade(signal: ParsedSignal, mode: str, reason: str) -> Trade:
    return Trade(
        signal_id=signal.msg_id,
        channel=signal.channel,
        symbol=signal.symbol or "",
        mode=mode,
        direction=signal.direction,
        entry_type=signal.entry_type or "",
        leverage=signal.leverage,
        signal_ts=signal.ts_ms,
        status="skipped",
        notes=[reason],
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Chinapump 频道历史回放模拟（币安 USDT 永续）"
    )
    parser.add_argument(
        "--samples",
        type=Path,
        default=BASE_DIR / "data" / "samples" / "sample.jsonl",
        help="频道历史消息 JSONL（用 python -m sim.fetch_history 生成）",
    )
    parser.add_argument(
        "--channel",
        default="channel",
        help="报告里显示的频道名（不影响解析，默认 channel）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=BASE_DIR / "config.json",
        help="用于读取代理配置；也可以用 --http-proxy 覆盖",
    )
    parser.add_argument("--limit", type=int, default=0, help="只回放最近 N 条消息")
    parser.add_argument("--margin", type=float, default=100.0, help="每单保证金 U")
    parser.add_argument("--default-leverage", type=int, default=10)
    parser.add_argument(
        "--max-leverage",
        type=int,
        default=0,
        help="杠杆上限，0 表示完全按信号（例如 10 可避免高杠杆强平干扰）",
    )
    parser.add_argument("--fee", type=float, default=0.0005, help="单边手续费率")
    parser.add_argument("--slippage", type=float, default=0.0002, help="单边滑点率")
    parser.add_argument(
        "--fill-window-hours", type=float, default=24.0, help="限价单成交窗口"
    )
    parser.add_argument(
        "--max-hold-hours", type=float, default=168.0, help="最长持仓时间"
    )
    parser.add_argument(
        "--no-move-sl-be",
        action="store_true",
        help="TP1 后不把止损移到保本",
    )
    parser.add_argument(
        "--modes", default="follow,fade", help="follow、fade 或两者，逗号分隔"
    )
    parser.add_argument(
        "--symbols", default="", help="只模拟这些币种，逗号分隔，例如 BTC,ETH"
    )
    parser.add_argument("--http-proxy", default="", help="行情 HTTP 代理，例如 http://127.0.0.1:7897")
    parser.add_argument(
        "--data-dir", type=Path, default=BASE_DIR / "data" / "sim"
    )
    parser.add_argument(
        "--out-dir", type=Path, default=BASE_DIR / "reports"
    )
    parser.add_argument("--report-name", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(args.data_dir)

    if not args.samples.exists():
        print(f"找不到样本文件: {args.samples}")
        print("可以先运行 python -m sim.fetch_history 或使用已有的 data/samples 文件。")
        return 2

    # Proxy for Binance: derive from config's Telegram proxy unless overridden.
    http_proxy = args.http_proxy
    if not http_proxy:
        try:
            cfg = load_config(args.config)
            http_proxy = http_proxy_from_config(cfg.proxy)
        except ConfigError:
            http_proxy = None
    log.info("行情代理: %s", http_proxy or "直连")

    rows = load_rows(args.samples, args.limit)
    signals = parse_messages(rows, channel=args.channel)
    entries = [s for s in signals if s.kind == "entry"]

    # Persist the parse result for inspection.
    parsed_path = args.data_dir / "parsed_signals.jsonl"
    with parsed_path.open("w", encoding="utf-8") as f:
        for signal in signals:
            f.write(json.dumps(signal.to_dict(), ensure_ascii=False) + "\n")
    log.info(
        "解析 %d 条消息 -> %d 条完整信号（%s）",
        len(rows),
        len(entries),
        parsed_path,
    )

    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        entries = [s for s in entries if (s.symbol or "") in wanted]

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for mode in modes:
        if mode not in ("follow", "fade"):
            print(f"未知模式: {mode}")
            return 2

    params = SimParams(
        margin=args.margin,
        default_leverage=args.default_leverage,
        max_leverage=args.max_leverage,
        fee=args.fee,
        slippage=args.slippage,
        fill_window_ms=int(args.fill_window_hours * 3600 * 1000),
        max_hold_ms=int(args.max_hold_hours * 3600 * 1000),
        move_sl_to_be_after_tp1=not args.no_move_sl_be,
    )

    market = BinanceFutures(
        cache_path=args.data_dir / "market.db",
        http_proxy=http_proxy or None,
    )
    try:
        market.load_symbols()
    except Exception as e:
        print(f"获取币安合约列表失败: {e}")
        return 1

    trades: list[Trade] = []
    symbol_map: dict[str, str] = {}
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)

    total = len(entries)
    for index, signal in enumerate(entries, 1):
        base = (signal.symbol or "").upper()
        binance_symbol = market.binance_symbol(base) if base else None
        if not binance_symbol:
            for mode in modes:
                trades.append(skipped_trade(signal, mode, "not on Binance Futures"))
            log.info(
                "[%d/%d] #%d %s 跳过：币安无此合约", index, total, signal.msg_id, base
            )
            continue
        symbol_map[base] = binance_symbol

        start_ms = signal.ts_ms
        end_ms = min(
            start_ms + params.fill_window_ms + params.max_hold_ms, now_ms
        )
        try:
            klines = market.klines(binance_symbol, start_ms, end_ms)
        except Exception as e:
            for mode in modes:
                trades.append(skipped_trade(signal, mode, f"market data error: {e}"))
            log.warning(
                "[%d/%d] #%d %s 行情失败：%s", index, total, signal.msg_id, base, e
            )
            continue

        if not klines:
            for mode in modes:
                trades.append(skipped_trade(signal, mode, "no market data"))
            log.info(
                "[%d/%d] #%d %s 跳过：没有行情数据", index, total, signal.msg_id, base
            )
            continue

        for mode in modes:
            trade = simulate(signal, klines, params, mode)
            trades.append(trade)

        follow = next((t for t in trades if t.signal_id == signal.msg_id and t.mode == "follow"), None)
        status = follow.status if follow else "?"
        pnl = follow.pnl if follow else 0.0
        log.info(
            "[%d/%d] #%d %s %s %s -> %s pnl=%+.2f",
            index,
            total,
            signal.msg_id,
            base,
            "L" if signal.direction > 0 else "S",
            signal.entry_type,
            status,
            pnl,
        )

    trades_path = args.data_dir / "trades.jsonl"
    with trades_path.open("w", encoding="utf-8") as f:
        for trade in trades:
            f.write(json.dumps(trade.to_dict(), ensure_ascii=False) + "\n")

    generated = datetime.now(timezone.utc)
    report = build_markdown(
        signals,
        trades,
        params,
        symbol_map,
        generated,
        title=f"{args.channel} 频道跟单模拟报告",
    )
    stamp = generated.strftime("%Y%m%d-%H%M")
    name = args.report_name or f"sim-{args.channel}-{stamp}.md"
    report_path = args.out_dir / name
    report_path.write_text(report, encoding="utf-8")

    follow = summarize(trades, "follow")
    fade = summarize(trades, "fade")
    print()
    print(f"完整信号: {len(entries)} 条；币安支持: {len(symbol_map)} 个币种")
    print(
        f"正向: 成交 {follow['filled']} 单，胜率 {follow['win_rate']:.1%}，"
        f"总盈亏 {follow['total_pnl']:+.2f} U，平均R {follow['avg_r']:+.2f}"
    )
    print(
        f"反向: 成交 {fade['filled']} 单，胜率 {fade['win_rate']:.1%}，"
        f"总盈亏 {fade['total_pnl']:+.2f} U，平均R {fade['avg_r']:+.2f}"
    )
    print(f"报告: {report_path}")
    print(f"交易明细: {trades_path}")

    market.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
