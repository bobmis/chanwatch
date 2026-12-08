"""Performance statistics and Markdown reports for the paper-trading replay."""

from __future__ import annotations

import math
import random
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Iterable

from .engine import SimParams, Trade
from .parser import ParsedSignal


def _bootstrap_mean_ci(
    values: list[float], iterations: int = 5000, seed: int = 42
) -> tuple[float, float]:
    if len(values) < 2:
        return (0.0, 0.0)
    rng = random.Random(seed)
    means = []
    n = len(values)
    for _ in range(iterations):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    low = means[int(0.025 * iterations)]
    high = means[int(0.975 * iterations) - 1]
    return low, high


def _mean(values: Iterable[float]) -> float:
    values = [v for v in values if v is not None and not math.isnan(v)]
    return statistics.mean(values) if values else 0.0


def _median(values: Iterable[float]) -> float:
    values = [v for v in values if v is not None and not math.isnan(v)]
    return statistics.median(values) if values else 0.0


def _max_drawdown(trades: list[Trade]) -> float:
    filled = sorted(
        [t for t in trades if t.status == "filled" and t.exits],
        key=lambda t: t.exits[-1].ts,
    )
    cumulative = 0.0
    peak = 0.0
    worst = 0.0
    for trade in filled:
        cumulative += trade.pnl
        peak = max(peak, cumulative)
        worst = min(worst, cumulative - peak)
    return abs(worst)


def summarize(trades: list[Trade], mode: str) -> dict:
    subset = [t for t in trades if t.mode == mode]
    filled = [t for t in subset if t.status == "filled"]
    open_trades = [t for t in subset if t.status == "open"]
    expired = [t for t in subset if t.status == "expired"]
    skipped = [t for t in subset if t.status == "skipped"]
    wins = [t for t in filled if t.pnl > 0]
    losses = [t for t in filled if t.pnl <= 0]
    gross_profit = sum(t.pnl for t in wins)
    gross_loss = abs(sum(t.pnl for t in losses))
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else (float("inf") if gross_profit > 0 else 0.0)
    )
    pnls = [t.pnl for t in filled]
    ci_low, ci_high = _bootstrap_mean_ci(pnls)
    fill_base = len(filled) + len(open_trades) + len(expired)
    return {
        "mode": mode,
        "signals": len(subset),
        "filled": len(filled),
        "open": len(open_trades),
        "expired": len(expired),
        "skipped": len(skipped),
        "fill_rate": (len(filled) + len(open_trades)) / fill_base
        if fill_base
        else 0.0,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(filled) if filled else 0.0,
        "total_pnl": sum(pnls),
        "avg_pnl": _mean(pnls),
        "median_pnl": _median(pnls),
        "pnl_ci_low": ci_low,
        "pnl_ci_high": ci_high,
        "avg_r": _mean(t.r_multiple for t in filled),
        "median_r": _median(t.r_multiple for t in filled),
        "profit_factor": profit_factor,
        "max_drawdown": _max_drawdown(filled),
        "total_fees": sum(t.fees for t in filled),
        "avg_hold_hours": _mean(t.hold_ms / 3_600_000 for t in filled),
        "avg_mae": _mean(t.mae for t in filled),
        "avg_mfe": _mean(t.mfe for t in filled),
        "avg_latency_sec": _mean(
            (t.entry_ts - t.signal_ts) / 1000 for t in filled
        ),
    }


def _per_symbol(trades: list[Trade], mode: str) -> list[dict]:
    groups: dict[str, list[Trade]] = defaultdict(list)
    for trade in trades:
        if trade.mode == mode and trade.status == "filled":
            groups[trade.symbol].append(trade)
    rows = []
    for symbol, group in groups.items():
        wins = sum(1 for t in group if t.pnl > 0)
        rows.append(
            {
                "symbol": symbol,
                "trades": len(group),
                "win_rate": wins / len(group) if group else 0.0,
                "pnl": sum(t.pnl for t in group),
                "avg_r": _mean(t.r_multiple for t in group),
            }
        )
    rows.sort(key=lambda row: row["pnl"], reverse=True)
    return rows


def _technical_params(trades: list[Trade], mode: str = "follow") -> dict:
    filled = [t for t in trades if t.mode == mode and t.status == "filled"]
    sl_dist = [abs(t.entry_price - t.sl) / t.entry_price for t in filled]
    tp1_dist = [
        abs(t.tps[0] - t.entry_price) / t.entry_price for t in filled if t.tps
    ]
    rr1 = [
        abs(t.tps[0] - t.entry_price) / abs(t.entry_price - t.sl)
        for t in filled
        if t.tps and abs(t.entry_price - t.sl) > 0
    ]
    return {
        "avg_sl_distance": _mean(sl_dist),
        "avg_tp1_distance": _mean(tp1_dist),
        "avg_rr_tp1": _mean(rr1),
        "avg_tp_count": _mean(len(t.tps) for t in filled),
        "avg_leverage": _mean(t.leverage for t in filled),
        "avg_hold_hours": _mean(t.hold_ms / 3_600_000 for t in filled),
        "avg_latency_sec": _mean((t.entry_ts - t.signal_ts) / 1000 for t in filled),
        "leverage": Counter(t.leverage for t in filled),
        "entry_types": Counter(t.entry_type for t in filled),
        "symbols": Counter(t.symbol for t in filled),
    }


def _fmt_pct(value: float) -> str:
    return f"{value:.2%}"


def _fmt_pf(value: float) -> str:
    if math.isinf(value):
        return "∞"
    return f"{value:.2f}"


def _month_key(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def _monthly(trades: list[Trade]) -> dict[str, dict[str, list[Trade]]]:
    months: dict[str, dict[str, list[Trade]]] = defaultdict(
        lambda: {"follow": [], "fade": []}
    )
    for trade in trades:
        if trade.status == "filled":
            months[_month_key(trade.signal_ts)][trade.mode].append(trade)
    return months


def _fmt_ts(ms: int) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M"
    )


def build_markdown(
    signals: list[ParsedSignal],
    trades: list[Trade],
    params: SimParams,
    symbol_map: dict[str, str],
    generated_at: datetime | None = None,
    title: str | None = None,
    live: bool = False,
) -> str:
    generated_at = generated_at or datetime.now(timezone.utc)
    entries = [s for s in signals if s.kind == "entry"]
    follow = summarize(trades, "follow")
    fade = summarize(trades, "fade")
    tech = _technical_params(trades, "follow")

    lines: list[str] = []
    lines.append(f"# {title or 'Chinapump 频道跟单模拟报告'}")
    lines.append("")
    lines.append(f"- 生成时间（UTC）：{generated_at:%Y-%m-%d %H:%M:%S}")
    if live:
        lines.append("- 模式：**实时模拟**（频道新消息触发，行情轮询更新；未下真实订单）")
    lines.append(f"- 解析消息：{len(signals)} 条，完整入场信号：{len(entries)} 条")
    if entries:
        lines.append(
            f"- 信号时间范围（UTC）：{_fmt_ts(min(s.ts_ms for s in entries))} ~ "
            f"{_fmt_ts(max(s.ts_ms for s in entries))}"
        )
    lines.append(
        f"- 模拟口径：固定 {params.margin:g}U 保证金/单；杠杆按信号（缺省 {params.default_leverage}x，"
        "区间取下限）；手续费 {:.3%}/边；滑点 {:.3%}/边；3 个 TP 按 30/30/40 分批"
        "（2 个 50/50，4 个均分）；触及 TP1 后止损移至保本。".format(
            params.fee, params.slippage
        )
    )
    lines.append(
        f"- 限价单成交窗口：{params.fill_window_ms // 3_600_000} 小时；"
        f"最长持仓：{params.max_hold_ms // 3_600_000} 小时；同 K 线止损优先。"
    )
    lines.append("")

    lines.append("## 总览")
    lines.append("")
    lines.append(
        "| 指标 | 正向跟单 (follow) | 反向跟单 (fade) |\n"
        "| --- | ---: | ---: |"
    )
    rows = [
        ("信号数", "signals", "d"),
        ("成交 / 未成交 / 跳过 / 持仓中", None, None),
        ("成交率", "fill_rate", "pct"),
        ("胜率", "win_rate", "pct"),
        ("总盈亏 (U)", "total_pnl", "money"),
        ("平均每单盈亏 (U)", "avg_pnl", "money"),
        ("平均每单 95% CI", None, "ci"),
        ("中位每单盈亏 (U)", "median_pnl", "money"),
        ("平均 R", "avg_r", "r"),
        ("中位 R", "median_r", "r"),
        ("盈亏比", "profit_factor", "pf"),
        ("最大回撤 (U)", "max_drawdown", "dd"),
        ("手续费合计 (U)", "total_fees", "money"),
        ("平均持仓 (小时)", "avg_hold_hours", "h"),
        ("平均 MAE", "avg_mae", "pct"),
        ("平均 MFE", "avg_mfe", "pct"),
        ("信号→成交 (秒)", "avg_latency_sec", "sec"),
    ]
    for label, key, kind in rows:
        if key is None:
            if kind == "ci":
                cell_f = f"[{follow['pnl_ci_low']:+.2f}, {follow['pnl_ci_high']:+.2f}]"
                cell_b = f"[{fade['pnl_ci_low']:+.2f}, {fade['pnl_ci_high']:+.2f}]"
            else:
                cell_f = (
                    f"{follow['filled']} / {follow['expired']} / "
                    f"{follow['skipped']} / {follow['open']}"
                )
                cell_b = (
                    f"{fade['filled']} / {fade['expired']} / "
                    f"{fade['skipped']} / {fade['open']}"
                )
        else:
            if kind == "pct":
                cell_f, cell_b = _fmt_pct(follow[key]), _fmt_pct(fade[key])
            elif kind == "money":
                cell_f, cell_b = f"{follow[key]:+.2f}", f"{fade[key]:+.2f}"
            elif kind == "dd":
                cell_f, cell_b = f"{follow[key]:.2f}", f"{fade[key]:.2f}"
            elif kind == "pf":
                cell_f, cell_b = _fmt_pf(follow[key]), _fmt_pf(fade[key])
            elif kind == "r":
                cell_f, cell_b = f"{follow[key]:+.2f}", f"{fade[key]:+.2f}"
            elif kind == "h":
                cell_f, cell_b = f"{follow[key]:.1f}", f"{fade[key]:.1f}"
            elif kind == "sec":
                cell_f, cell_b = f"{follow[key]:.0f}", f"{fade[key]:.0f}"
            else:
                cell_f, cell_b = str(follow[key]), str(fade[key])
        lines.append(f"| {label} | {cell_f} | {cell_b} |")
    lines.append("")
    if follow["open"] or fade["open"]:
        lines.append(
            "> 总盈亏、胜率、R 只统计已平仓交易；等待成交/持仓中单列在下方“持仓中”表。"
        )
        lines.append("")

    open_trades = [t for t in trades if t.status == "open"]
    if open_trades:
        lines.append("## 持仓中（实时模拟）")
        lines.append("")
        lines.append(
            "| 信号 | 币种 | 模式 | 方向 | 入场价 | 止损 | TP1 | 浮动盈亏 (U) | 说明 |"
        )
        lines.append(
            "| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- |"
        )
        for trade in sorted(open_trades, key=lambda t: (t.signal_ts, t.mode)):
            direction = "多" if trade.direction > 0 else "空"
            mode_label = "正向" if trade.mode == "follow" else "反向"
            tp1 = trade.tps[0] if trade.tps else 0.0
            has_entry = trade.entry_ts > 0
            entry_text = f"{trade.entry_price:g}" if has_entry else "-"
            sl_text = f"{trade.sl:g}" if trade.sl else "-"
            tp_text = f"{tp1:g}" if tp1 else "-"
            note = (
                "持仓中（按最新价估算）" if has_entry else "等待成交"
            )
            lines.append(
                f"| {trade.signal_id} | {trade.symbol} | {mode_label} | {direction} | "
                f"{entry_text} | {sl_text} | {tp_text} | "
                f"{trade.pnl:+.2f} | {note} |"
            )
        lines.append("")

    lines.append("## 技术面参数（成交单）")
    lines.append("")
    lines.append("| 参数 | 数值 |\n| --- | ---: |")
    lines.append(f"| 平均止损距离 | {_fmt_pct(tech['avg_sl_distance'])} |")
    lines.append(f"| 平均 TP1 距离 | {_fmt_pct(tech['avg_tp1_distance'])} |")
    lines.append(f"| 平均 TP1 盈亏比 (RR) | {tech['avg_rr_tp1']:.2f} |")
    lines.append(f"| 平均止盈个数 | {tech['avg_tp_count']:.1f} |")
    lines.append(f"| 平均杠杆 | {tech['avg_leverage']:.1f}x |")
    lines.append(
        "| 杠杆分布 | "
        + ", ".join(f"{k}x:{v}" for k, v in sorted(tech["leverage"].items()))
        + " |"
    )
    lines.append(
        "| 入场方式 | "
        + ", ".join(f"{k}:{v}" for k, v in tech["entry_types"].items())
        + " |"
    )
    lines.append("")

    lines.append("## 分币种（正向跟单）")
    lines.append("")
    lines.append("| 币种 | 成交 | 胜率 | 总盈亏 (U) | 平均 R |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for row in _per_symbol(trades, "follow")[:20]:
        lines.append(
            f"| {row['symbol']} | {row['trades']} | {_fmt_pct(row['win_rate'])} | "
            f"{row['pnl']:+.2f} | {row['avg_r']:+.2f} |"
        )
    lines.append("")

    months = _monthly(trades)
    if months:
        lines.append("## 按月表现")
        lines.append("")
        lines.append(
            "| 月份 | 正向成交 | 正向盈亏 (U) | 正向胜率 | 反向成交 | 反向盈亏 (U) | 反向胜率 |"
        )
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for month in sorted(months):
            group = months[month]
            cells = [month]
            for mode in ("follow", "fade"):
                subset = group[mode]
                wins = sum(1 for t in subset if t.pnl > 0)
                cells.append(str(len(subset)))
                cells.append(f"{sum(t.pnl for t in subset):+.2f}")
                cells.append(_fmt_pct(wins / len(subset)) if subset else "-")
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    lines.append("## 成交明细（前 60 单）")
    lines.append("")
    lines.append(
        "| 信号 | 币种 | 模式 | 方向 | 入场时间 (UTC) | 入场价 | 止损 | TP1 | 出场原因 | 盈亏 (U) | R |"
    )
    lines.append("| ---: | --- | --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: |")
    filled_trades = sorted(
        (t for t in trades if t.status == "filled"),
        key=lambda t: (t.signal_ts, t.mode),
    )
    for trade in filled_trades[:60]:
        direction = "多" if trade.direction > 0 else "空"
        mode_label = "正向" if trade.mode == "follow" else "反向"
        tp1 = trade.tps[0] if trade.tps else 0.0
        lines.append(
            f"| {trade.signal_id} | {trade.symbol} | {mode_label} | {direction} | "
            f"{_fmt_ts(trade.entry_ts)} | {trade.entry_price:g} | {trade.sl:g} | {tp1:g} | "
            f"{trade.close_reason} | {trade.pnl:+.2f} | {trade.r_multiple:+.2f} |"
        )
    lines.append("")

    expired = sorted(
        (t for t in trades if t.status == "expired"),
        key=lambda t: (t.signal_ts, t.mode),
    )
    if expired:
        lines.append("## 未成交的限价信号")
        lines.append("")
        lines.append("| 信号 | 币种 | 方向 | 入场区间 | 说明 |")
        lines.append("| ---: | --- | --- | ---: | --- |")
        seen: set[int] = set()
        for trade in expired:
            if trade.signal_id in seen:
                continue
            seen.add(trade.signal_id)
            signal = next(
                (s for s in entries if s.msg_id == trade.signal_id), None
            )
            if signal and signal.entry_low is not None:
                entry_range = f"{signal.entry_low:g}-{signal.entry_high:g}"
            else:
                entry_range = "市价"
            direction = "多" if trade.direction > 0 else "空"
            lines.append(
                f"| {trade.signal_id} | {trade.symbol} | {direction} | {entry_range} | "
                f"{', '.join(trade.notes) or '未触及'} |"
            )
        lines.append("")

    # Verdict.
    follow_pnl = follow["total_pnl"]
    fade_pnl = fade["total_pnl"]
    if follow["filled"] < 10:
        verdict = (
            "样本量小于 10 单，统计意义有限，建议先积累更多信号再下结论。"
        )
    elif follow_pnl > 0 and fade_pnl <= 0:
        verdict = "该 KOL 的正向跟单为正收益、反向为负收益，初步符合“高手”特征。"
    elif fade_pnl > 0 and follow_pnl <= 0:
        verdict = "该 KOL 的正向跟单为负收益、反向为正收益，初步符合“乐色/反向”特征。"
    elif follow_pnl > 0 and fade_pnl > 0:
        verdict = "正向和反向都为正收益，可能受行情 Beta、样本偏差或成本假设影响，需谨慎。"
    else:
        verdict = "正向和反向均为负收益，扣掉手续费和滑点后暂不具备跟单价值。"

    lines.append("## 初步结论")
    lines.append("")
    lines.append(f"- 正向跟单总盈亏：**{follow_pnl:+.2f} U**，平均 R：**{follow['avg_r']:+.2f}**，胜率 {_fmt_pct(follow['win_rate'])}。")
    lines.append(f"- 反向跟单总盈亏：**{fade_pnl:+.2f} U**，平均 R：**{fade['avg_r']:+.2f}**，胜率 {_fmt_pct(fade['win_rate'])}。")
    lines.append(
        f"- 平均每单盈亏 95% 置信区间（bootstrap）：正向 "
        f"[{follow['pnl_ci_low']:+.2f}, {follow['pnl_ci_high']:+.2f}] U，反向 "
        f"[{fade['pnl_ci_low']:+.2f}, {fade['pnl_ci_high']:+.2f}] U。"
    )
    follow_sig = follow["pnl_ci_low"] > 0 or follow["pnl_ci_high"] < 0
    fade_sig = fade["pnl_ci_low"] > 0 or fade["pnl_ci_high"] < 0
    if not follow_sig and not fade_sig:
        lines.append(
            "- **统计显著性：正向和反向的平均盈亏都无法与 0 区分（95% CI 跨 0），"
            "当前样本不足以判定“高手/乐色”，需要更长样本或独立验证期。**"
        )
    if follow["median_pnl"] > 0 and follow["avg_pnl"] < 0:
        lines.append(
            f"- 收益分布为负偏度：正向中位数 {follow['median_pnl']:+.2f} U，但均值 "
            f"{follow['avg_pnl']:+.2f} U，少数大额亏损主导了总结果；高胜率不等于正期望。"
        )
    rr1 = tech["avg_rr_tp1"]
    if rr1 > 0:
        breakeven_follow = 1.0 / (1.0 + rr1)
        breakeven_fade = 1.0 / (1.0 + 1.0 / rr1)
        lines.append(
            f"- 技术面：平均 TP1/SL 距离比 **{rr1:.2f}**。按 TP1 计，正向跟单打平所需胜率约 "
            f"**{breakeven_follow:.1%}**，实际 {_fmt_pct(follow['win_rate'])}；反向镜像的盈亏比约 "
            f"**{1.0 / rr1:.2f}**，打平所需胜率约 **{breakeven_fade:.1%}**，实际 {_fmt_pct(fade['win_rate'])}。"
        )
    lines.append(f"- {verdict}")
    lines.append("")

    # Skipped and expired details.
    skipped = [t for t in trades if t.status == "skipped"]
    if skipped:
        reasons = Counter()
        for trade in skipped:
            reason = trade.notes[0] if trade.notes else "unknown"
            reasons[f"{trade.symbol}: {reason}"] += 1
        lines.append("## 跳过/数据不足")
        lines.append("")
        for reason, count in reasons.most_common(20):
            lines.append(f"- {reason} × {count}")
        lines.append("")

    lines.append("## 说明与局限")
    lines.append("")
    if live:
        lines.append(
            "- 本报告为实时模拟：只统计频道文本信号，图片信号、VIP 群信号和人工管理消息没有纳入。"
        )
    else:
        lines.append(
            "- 本报告只回放公开频道的文本信号；频道里的图片信号、VIP 群信号和人工提前平仓没有纳入。"
        )
    lines.append("- 限价单按区间边界保守成交；同一 1 分钟 K 线同时触发止损和止盈时按止损优先。")
    lines.append("- 未计入资金费率、盘口深度和真实滑点；小市值币种的偏差会更大。")
    lines.append("- 反向跟单按同一成交价、镜像止损/止盈计算，不代表可以实际成交在同一价格。")
    if live:
        lines.append(
            "- 信号消息若被编辑/删除，实时模拟不会回溯修改已生成的模拟单；网络中断期间靠补漏消息恢复。"
        )
    lines.append("- 历史回放结果不代表未来收益，也不构成投资建议。")
    lines.append("")
    return "\n".join(lines)
