"""Event-driven paper-trading engine.

Each signal is simulated twice: as a follower (same direction as the KOL) and
as a fader (opposite direction at the same fill, with mirrored stop/targets).
Both runs use the same candles, fees and slippage so the comparison is fair.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .market import Kline
from .parser import ParsedSignal

MAINTENANCE_MARGIN = 0.005


@dataclass
class SimParams:
    margin: float = 100.0
    default_leverage: int = 10
    max_leverage: int = 0  # 0 = use the signal leverage as-is
    fee: float = 0.0005  # taker, per side
    slippage: float = 0.0002  # per side
    fill_window_ms: int = 24 * 3600 * 1000
    max_hold_ms: int = 7 * 24 * 3600 * 1000
    move_sl_to_be_after_tp1: bool = True
    max_tp_distance: float = 2.0


@dataclass
class Exit:
    ts: int
    price: float
    fraction: float
    reason: str
    pnl: float
    fee: float


@dataclass
class Trade:
    signal_id: int
    channel: str
    symbol: str
    mode: str  # follow | fade
    direction: int
    entry_type: str
    leverage: int
    signal_ts: int
    entry_ts: int = 0
    entry_price: float = 0.0
    entry_ref: float | None = None
    sl: float = 0.0
    tps: list[float] = field(default_factory=list)
    status: str = "skipped"  # filled | expired | skipped
    close_reason: str = ""
    exits: list[Exit] = field(default_factory=list)
    pnl: float = 0.0
    fees: float = 0.0
    r_multiple: float = 0.0
    mae: float = 0.0
    mfe: float = 0.0
    hold_ms: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "signal_id": self.signal_id,
            "channel": self.channel,
            "symbol": self.symbol,
            "mode": self.mode,
            "direction": self.direction,
            "entry_type": self.entry_type,
            "leverage": self.leverage,
            "signal_ts": self.signal_ts,
            "entry_ts": self.entry_ts,
            "entry_price": self.entry_price,
            "entry_ref": self.entry_ref,
            "sl": self.sl,
            "tps": self.tps,
            "status": self.status,
            "close_reason": self.close_reason,
            "exits": [
                {
                    "ts": e.ts,
                    "price": e.price,
                    "fraction": e.fraction,
                    "reason": e.reason,
                    "pnl": e.pnl,
                    "fee": e.fee,
                }
                for e in self.exits
            ],
            "pnl": self.pnl,
            "fees": self.fees,
            "r_multiple": self.r_multiple,
            "mae": self.mae,
            "mfe": self.mfe,
            "hold_ms": self.hold_ms,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Trade":
        fields = {
            key: value
            for key, value in data.items()
            if key in cls.__dataclass_fields__ and key != "exits"
        }
        exits = [
            Exit(
                ts=int(item.get("ts") or 0),
                price=float(item.get("price") or 0),
                fraction=float(item.get("fraction") or 0),
                reason=str(item.get("reason") or ""),
                pnl=float(item.get("pnl") or 0),
                fee=float(item.get("fee") or 0),
            )
            for item in data.get("exits") or []
        ]
        fields["exits"] = exits
        return cls(**fields)


def tp_weights(count: int) -> list[float]:
    if count <= 0:
        return []
    if count == 1:
        return [1.0]
    if count == 2:
        return [0.5, 0.5]
    if count == 3:
        return [0.3, 0.3, 0.4]
    # Four or more targets: equal parts.
    return [1.0 / count] * count


def _slip(price: float, side: int, rate: float) -> float:
    """Apply slippage against the trader (side=+1 buy, -1 sell)."""
    return price * (1.0 + rate * side)


def _find_entry(
    signal: ParsedSignal, klines: list[Kline], fill_window_ms: int
) -> tuple[int, float] | None:
    """Return (entry_ts, raw_entry_price) or None if the order never filled."""
    start = signal.ts_ms
    end = start + fill_window_ms
    relevant = [k for k in klines if start <= k.open_time <= end]
    if not relevant:
        return None
    first = relevant[0]

    if signal.entry_type == "market":
        return first.open_time, first.open

    low = signal.entry_low
    high = signal.entry_high
    if low is None or high is None:
        return None

    if signal.direction > 0:
        # Buy limit: marketable when the first price is at/below the upper bound.
        if first.open <= high:
            return first.open_time, first.open
        for kline in relevant:
            if kline.low <= high:
                # Conservative: assume the fill at the upper bound of the range.
                return kline.open_time, high
    else:
        # Sell limit: marketable when the first price is at/above the lower bound.
        if first.open >= low:
            return first.open_time, first.open
        for kline in relevant:
            if kline.high >= low:
                return kline.open_time, low
    return None


def _mirror_levels(entry: float, sl: float, tps: list[float]) -> tuple[float, list[float]]:
    mirrored_sl = 2.0 * entry - sl
    mirrored_tps = [2.0 * entry - tp for tp in tps]
    return mirrored_sl, mirrored_tps


def simulate(
    signal: ParsedSignal,
    klines: list[Kline],
    params: SimParams,
    mode: str,
) -> Trade:
    if not signal.valid or signal.symbol is None:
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
            notes=["invalid signal"],
        )

    trade = Trade(
        signal_id=signal.msg_id,
        channel=signal.channel,
        symbol=signal.symbol,
        mode=mode,
        direction=signal.direction,
        entry_type=signal.entry_type or "",
        leverage=signal.leverage or params.default_leverage,
        signal_ts=signal.ts_ms,
        entry_ref=signal.entry_ref,
    )

    filled = _find_entry(signal, klines, params.fill_window_ms)
    if filled is None:
        trade.status = "expired"
        trade.close_reason = "not_filled"
        trade.notes.append("limit order not filled within window")
        return trade

    raw_entry_ts, raw_entry = filled
    leverage = max(1, min(125, signal.leverage or params.default_leverage))
    if params.max_leverage > 0:
        leverage = min(leverage, params.max_leverage)
    trade.leverage = leverage

    direction = signal.direction if mode == "follow" else -signal.direction
    entry_price = _slip(raw_entry, direction, params.slippage)
    trade.direction = direction
    trade.entry_ts = raw_entry_ts
    trade.entry_price = entry_price

    if mode == "fade":
        sl, tps = _mirror_levels(raw_entry, signal.sl or 0.0, signal.tps)
    else:
        sl, tps = signal.sl or 0.0, list(signal.tps)

    # The stop must be on the losing side of the actual fill.  A gap that puts
    # the fill beyond the stop is treated as invalid instead of inventing a new
    # stop level.
    if direction > 0 and sl >= entry_price * 0.9995:
        trade.status = "skipped"
        trade.notes.append("entry beyond stop")
        return trade
    if direction < 0 and sl <= entry_price * 1.0005:
        trade.status = "skipped"
        trade.notes.append("entry beyond stop")
        return trade

    if direction > 0:
        keep = [tp for tp in tps if tp > entry_price * 1.0005]
    else:
        keep = [tp for tp in tps if tp < entry_price * 0.9995]
    tps = sorted(keep, reverse=direction < 0)[:4]
    trade.sl = sl
    trade.tps = tps

    if not tps or sl <= 0:
        trade.status = "skipped"
        trade.notes.append("invalid levels")
        return trade

    notional = params.margin * leverage
    qty = notional / entry_price

    # Liquidation price: stop cannot be placed beyond it.
    if direction > 0:
        liquidation = entry_price * (1.0 - 1.0 / leverage + MAINTENANCE_MARGIN)
        if sl < liquidation:
            sl = liquidation
            trade.notes.append("stop capped at liquidation")
    else:
        liquidation = entry_price * (1.0 + 1.0 / leverage - MAINTENANCE_MARGIN)
        if sl > liquidation:
            sl = liquidation
            trade.notes.append("stop capped at liquidation")
    trade.sl = sl

    planned_risk = qty * abs(entry_price - sl)
    entry_fee = notional * params.fee
    total_pnl = -entry_fee
    total_fees = entry_fee

    weights = tp_weights(len(tps))
    remaining = 1.0
    sl_current = sl
    tp_index = 0
    mae = 0.0
    mfe = 0.0
    close_reason = ""
    exits: list[Exit] = []

    start_index = next(
        (i for i, k in enumerate(klines) if k.open_time >= raw_entry_ts), 0
    )
    last_close = entry_price
    hold_deadline = raw_entry_ts + params.max_hold_ms

    for kline in klines[start_index:]:
        if kline.open_time > hold_deadline:
            close_price = _slip(kline.open, -direction, params.slippage)
            pnl, fee = _close_portion(
                qty, remaining, entry_price, close_price, direction, params.fee
            )
            total_pnl += pnl
            total_fees += fee
            exits.append(
                Exit(
                    ts=kline.open_time,
                    price=close_price,
                    fraction=remaining,
                    reason="timeout",
                    pnl=pnl,
                    fee=fee,
                )
            )
            remaining = 0.0
            close_reason = "timeout"
            break

        last_close = kline.close
        if direction > 0:
            mae = min(mae, kline.low / entry_price - 1.0)
            mfe = max(mfe, kline.high / entry_price - 1.0)
            sl_hit = kline.low <= sl_current
            tp_hit = tp_index < len(tps) and kline.high >= tps[tp_index]
        else:
            mae = min(mae, 1.0 - kline.high / entry_price)
            mfe = max(mfe, 1.0 - kline.low / entry_price)
            sl_hit = kline.high >= sl_current
            tp_hit = tp_index < len(tps) and kline.low <= tps[tp_index]

        if sl_hit:
            # If the stop and a target are both inside one candle, the stop is
            # assumed to have been hit first (conservative).
            reason = "be" if sl_current == entry_price else "sl"
            close_price = _slip(sl_current, -direction, params.slippage)
            pnl, fee = _close_portion(
                qty, remaining, entry_price, close_price, direction, params.fee
            )
            total_pnl += pnl
            total_fees += fee
            exits.append(
                Exit(
                    ts=kline.open_time,
                    price=close_price,
                    fraction=remaining,
                    reason=reason,
                    pnl=pnl,
                    fee=fee,
                )
            )
            remaining = 0.0
            close_reason = reason
            break

        if tp_hit:
            tp_price = tps[tp_index]
            close_price = _slip(tp_price, -direction, params.slippage)
            fraction = weights[tp_index]
            pnl, fee = _close_portion(
                qty, fraction, entry_price, close_price, direction, params.fee
            )
            total_pnl += pnl
            total_fees += fee
            exits.append(
                Exit(
                    ts=kline.open_time,
                    price=close_price,
                    fraction=fraction,
                    reason=f"tp{tp_index + 1}",
                    pnl=pnl,
                    fee=fee,
                )
            )
            remaining -= fraction
            tp_index += 1
            if tp_index == 1 and params.move_sl_to_be_after_tp1:
                sl_current = entry_price
            if remaining <= 1e-9:
                close_reason = "all_tp"
                remaining = 0.0
                break

    if remaining > 1e-9:
        close_price = _slip(last_close, -direction, params.slippage)
        pnl, fee = _close_portion(
            qty, remaining, entry_price, close_price, direction, params.fee
        )
        total_pnl += pnl
        total_fees += fee
        exits.append(
            Exit(
                ts=klines[-1].open_time if klines else raw_entry_ts,
                price=close_price,
                fraction=remaining,
                reason="data_end",
                pnl=pnl,
                fee=fee,
            )
        )
        close_reason = close_reason or "data_end"

    trade.status = "filled"
    trade.close_reason = close_reason or "data_end"
    trade.exits = exits
    trade.pnl = total_pnl
    trade.fees = total_fees
    trade.mae = mae
    trade.mfe = mfe
    trade.hold_ms = (exits[-1].ts - raw_entry_ts) if exits else 0
    trade.r_multiple = total_pnl / planned_risk if planned_risk > 0 else 0.0
    return trade


def _close_portion(
    qty: float,
    fraction: float,
    entry: float,
    exit_price: float,
    direction: int,
    fee_rate: float,
) -> tuple[float, float]:
    portion = qty * fraction
    fee = portion * exit_price * fee_rate
    pnl = portion * (exit_price - entry) * direction - fee
    return pnl, fee
