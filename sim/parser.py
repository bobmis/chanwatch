"""Parse trading signals from Chinapump channel messages.

The channel uses several templates over time, e.g.::

    #BTC 多
    進場：80080-78990
    止損位置:77900
    分批止盈
    TP1 : 81100
    TP2 : 82600
    TP3 : 84200

    📤 #ETH 多
    進場：1982-1948
    分批止盈：2023-2078-2128-2178
    止損：1913
    50-100x

    #SOL 限价空
    進場：118.68-115.93
    止損位置:121
    TP1 : 112.9 ...

The parser only returns fully specified entry signals (symbol + direction +
entry + stop loss + at least one take profit); everything else is classified
as update/management/other so that it can be inspected later.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Matches integers, thousands separators and decimal numbers, including
# malformed ones like "0.0.046" that are fixed later.
NUM = r"\d[\d,]*(?:\.\d+)*"

_FULLWIDTH = str.maketrans(
    {
        "，": ",",
        "：": ":",
        "；": ";",
        "（": "(",
        "）": ")",
        "－": "-",
        "—": "-",
        "–": "-",
        "｜": "|",
        "／": "/",
        "％": "%",
    }
)

_LONG_WORDS = [
    r"做多",
    r"多單",
    r"多单",
    r"買入",
    r"买入",
    r"看漲",
    r"看涨",
    r"(?:限價|限价|市價|市价)\s*多",
    r"多\s*(?:📈|⬆️|↑)",
    r"#\s*[A-Za-z][A-Za-z0-9]{1,14}\s*(?:[｜|]\s*)?多(?!少)",
]
_SHORT_WORDS = [
    r"做空",
    r"空單",
    r"空单",
    r"賣出",
    r"卖出",
    r"看跌",
    r"(?:限價|限价|市價|市价)\s*空",
    r"空\s*(?:📉|⬇️|↓)",
    r"#\s*[A-Za-z][A-Za-z0-9]{1,14}\s*(?:[｜|]\s*)?空(?!投|間|间|倉|仓)",
]

_MGMT_WORDS = [
    "減倉",
    "减仓",
    "出局",
    "平倉",
    "平仓",
    "離場",
    "离场",
    "止盈",
    "止損",
    "止损",
    "保本",
    "保蓝",
    "保藍",
    "移動止損",
    "移动止损",
    "提損",
    "提损",
    "持有",
    "補倉",
    "补仓",
    "翻倍",
]

# Words that are almost always marketing, not an entry signal.
_PROMO_WORDS = [
    "會員",
    "会员",
    "助理",
    "入群",
    "加入",
    "會費",
    "会费",
    "翻倉",
    "翻仓",
    "活動",
    "活动",
    "註冊",
    "注册",
    "邀請",
    "邀请",
    "勝率",
    "胜率",
    "戰績",
    "战绩",
    "統計",
    "统计",
    "報單",
    "报单",
    "反饋",
    "反馈",
    "體驗",
    "体验",
    "直播",
    "帶單",
    "带单",
]


def normalize(text: str) -> str:
    text = (text or "").translate(_FULLWIDTH)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    # Emoji keycap digits: 1️⃣ -> 1
    text = re.sub(r"([0-9])\ufe0f?\u20e3", r"\1", text)
    text = text.replace("\ufe0f", "")
    text = re.sub(r"[ \t]+", " ", text)
    return text


def parse_number(token: str) -> float | None:
    """Parse a number token, fixing common typos like 0.0.046."""
    token = token.replace(",", "").strip()
    if not token:
        return None
    if token.count(".") > 1:
        parts = [p for p in token.split(".") if p]
        if len(parts) >= 2:
            token = parts[0] + "." + parts[-1]
        else:
            token = parts[0] if parts else token
    try:
        return float(token)
    except ValueError:
        return None


def _numbers(text: str) -> list[float]:
    out: list[float] = []
    for token in re.findall(NUM, text):
        value = parse_number(token)
        if value is not None and value > 0:
            out.append(value)
    return out


def _first_number(text: str) -> float | None:
    values = _numbers(text)
    return values[0] if values else None


def _detect_direction(text: str) -> int | None:
    long_hits = sum(len(re.findall(p, text)) for p in _LONG_WORDS)
    short_hits = sum(len(re.findall(p, text)) for p in _SHORT_WORDS)
    if long_hits and short_hits:
        return None
    if long_hits:
        return 1
    if short_hits:
        return -1
    return None


_SYMBOL_BLACKLIST = {
    "VIP",
    "TP",
    "SL",
    "USDT",
    "USD",
    "CPI",
    "NFP",
    "PMI",
    "GDP",
    "FOMC",
    "AI",
    "APP",
}


def _extract_symbols(text: str) -> list[str]:
    seen: list[str] = []
    for raw in re.findall(r"#\s*([A-Za-z][A-Za-z0-9]{1,14})", text):
        symbol = raw.upper()
        if symbol not in seen:
            seen.append(symbol)
    if seen:
        return seen

    # Some templates omit the "#", e.g. "SNDK    限價空".
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    match = re.match(r"^([A-Z][A-Z0-9]{1,9})(?:/USDT)?(?=\s|[｜|])", first_line)
    if match:
        symbol = match.group(1)
        if symbol not in _SYMBOL_BLACKLIST and not symbol.startswith("TP"):
            seen.append(symbol)
    return seen


def _extract_sl(text: str) -> float | None:
    match = re.search(
        rf"(?:止損|止损|SL)\s*(?:位置|價位|价位)?\s*:?\s*(?:放在|放|在)?\s*({NUM})",
        text,
        re.IGNORECASE,
    )
    return parse_number(match.group(1)) if match else None


def _extract_leverage(text: str, default: int = 10) -> int:
    match = re.search(rf"({NUM})\s*(?:-\s*({NUM}))?\s*[xX倍]", text)
    if not match:
        return default
    low = parse_number(match.group(1))
    high = parse_number(match.group(2)) if match.group(2) else None
    if low is None:
        return default
    # Use the lower bound of a range: conservative and avoids liquidation.
    value = int(low)
    if high is not None and high < value:
        value = int(high)
    if value < 1 or value > 125:
        return default
    return value


def _extract_entry(text: str) -> tuple[str | None, float | None, float | None, float | None, bool]:
    """Return (entry_type, low, high, reference, is_addon)."""
    is_addon = bool(re.search(r"補倉|补仓|加倉|加仓", text))

    # Market entry: 進場：市價-0.4185 / 進場：市價 / 市價-1236
    market = re.search(
        rf"(?:進場|入场|入場|进场|市價|市价|現價|现价)\s*:?\s*(?:市價|市价|現價|现价)\s*(?:-\s*({NUM}))?",
        text,
    )
    if market:
        ref = parse_number(market.group(1)) if market.group(1) else None
        return "market", None, None, ref, is_addon

    # Entry section with a range/list: 進場：80080-78990 / 進場區間: 1340-1310
    section = re.search(
        r"(?:進場|入场|入場|进场|進場區間|入场区间)\s*(?:區間|区间)?\s*:?\s*([^\n]{0,80})",
        text,
    )
    if section:
        values = _numbers(section.group(1))
        if len(values) == 1:
            return "limit", values[0], values[0], None, is_addon
        if len(values) >= 2:
            low, high = min(values[0], values[1]), max(values[0], values[1])
            return "limit", low, high, None, is_addon

    # 回測81000-80000 做多 / 回测...
    pullback = re.search(rf"(?:回測|回测)\s*({NUM})\s*(?:-\s*|~|至)\s*({NUM})", text)
    if pullback:
        a = parse_number(pullback.group(1))
        b = parse_number(pullback.group(2))
        if a is not None and b is not None:
            return "limit", min(a, b), max(a, b), None, is_addon

    return None, None, None, None, is_addon


def _extract_tps(
    text: str,
    direction: int,
    entry_low: float | None,
    entry_high: float | None,
    entry_ref: float | None,
    sl: float | None,
) -> list[float]:
    candidates: list[float] = []

    # Explicit TP1/TP2/TP3/TP4 lines.  The digit is mandatory so that the "1"
    # in "TP1" is not mistaken for a price.
    for match in re.finditer(rf"TP\s*([1-4])\s*:?\s*({NUM})", text, re.IGNORECASE):
        value = parse_number(match.group(2))
        if value is not None:
            candidates.append(value)
    for match in re.finditer(rf"TP\s*:\s*({NUM})", text, re.IGNORECASE):
        value = parse_number(match.group(1))
        if value is not None:
            candidates.append(value)

    # Sections introduced by 止盈 / 目標 / 目标 / 分批止盈.  The optional
    # newline handles templates where the numbers are on the next line, while
    # the TP-prefix removal below keeps "TP1" from being read as price 1.
    for match in re.finditer(
        r"(?:分批止盈|止盈|目標|目标)[ \t]*:?[ \t]*(?:\n[ \t]*)?([^\n]*)", text
    ):
        chunk = match.group(1)
        # Cut at advice/risk/leverage text if it leaked into the chunk.
        chunk = re.split(
            r"(?:止損|止损|SL|建議|建议|倉位|仓位|風險|风险|⚠|[0-9]+\s*[xX倍])",
            chunk,
        )[0]
        # Drop percentages like "1%-5%" so they are not treated as TPs.
        chunk = re.sub(rf"{NUM}\s*%", " ", chunk)
        chunk = re.sub(r"TP\s*[1-4]", " ", chunk, flags=re.IGNORECASE)
        candidates.extend(_numbers(chunk))

    # Remove duplicates while keeping order.
    unique: list[float] = []
    for value in candidates:
        if value not in unique:
            unique.append(value)

    reference_low = entry_low
    reference_high = entry_high
    reference = entry_ref
    if reference_low is None and reference is None and sl is not None:
        # Market entry without a reference price: use the stop level only for
        # a rough side check, the engine validates against the real fill.
        reference = sl

    valid: list[float] = []
    for value in unique:
        if direction > 0:
            ref = reference_high if reference_high is not None else reference
            if ref is None:
                continue
            if value <= ref * 1.0005:
                continue
            distance = value / ref - 1
        else:
            ref = reference_low if reference_low is not None else reference
            if ref is None:
                continue
            if value >= ref * 0.9995:
                continue
            distance = 1 - value / ref
        if distance < 0.0005 or distance > 2.0:
            continue
        valid.append(value)

    # TPs should be ordered from nearest to farthest.
    valid.sort(reverse=direction < 0)
    return valid


def _looks_like_promo(text: str) -> bool:
    hits = sum(1 for word in _PROMO_WORDS if word in text)
    return hits >= 2


@dataclass
class ParsedSignal:
    channel: str
    msg_id: int
    date: str
    ts_ms: int
    kind: str  # entry | update | management | other
    symbol: str | None = None
    extra_symbols: list[str] = field(default_factory=list)
    direction: int = 0  # 1 long, -1 short
    entry_type: str | None = None  # market | limit
    entry_low: float | None = None
    entry_high: float | None = None
    entry_ref: float | None = None
    sl: float | None = None
    tps: list[float] = field(default_factory=list)
    leverage: int = 10
    is_addon: bool = False
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)
    raw_text: str = ""

    @property
    def valid(self) -> bool:
        return self.kind == "entry"

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "msg_id": self.msg_id,
            "date": self.date,
            "ts_ms": self.ts_ms,
            "kind": self.kind,
            "symbol": self.symbol,
            "extra_symbols": self.extra_symbols,
            "direction": self.direction,
            "entry_type": self.entry_type,
            "entry_low": self.entry_low,
            "entry_high": self.entry_high,
            "entry_ref": self.entry_ref,
            "sl": self.sl,
            "tps": self.tps,
            "leverage": self.leverage,
            "is_addon": self.is_addon,
            "confidence": self.confidence,
            "reasons": self.reasons,
            "raw_text": self.raw_text,
        }


def parse_message(row: dict[str, Any], channel: str = "ChinapumpWXC011") -> ParsedSignal:
    raw = row.get("text") or ""
    text = normalize(raw)
    ts_ms = 0
    date = row.get("date") or ""
    if date:
        try:
            from datetime import datetime

            dt = datetime.fromisoformat(date.replace("Z", "+00:00"))
            ts_ms = int(dt.timestamp() * 1000)
        except ValueError:
            ts_ms = 0

    signal = ParsedSignal(
        channel=channel,
        msg_id=int(row.get("id") or 0),
        date=date,
        ts_ms=ts_ms,
        kind="other",
        raw_text=raw,
    )

    symbols = _extract_symbols(text)
    if symbols:
        signal.symbol = symbols[0]
        signal.extra_symbols = symbols[1:]

    direction = _detect_direction(text)
    entry_type, entry_low, entry_high, entry_ref, is_addon = _extract_entry(text)
    sl = _extract_sl(text)
    signal.is_addon = is_addon

    has_mgmt = any(word in text for word in _MGMT_WORDS)
    if has_mgmt and entry_type is None:
        signal.kind = "management"
        signal.reasons.append("management/update words without entry")
        return signal
    if entry_type is None and sl is None:
        signal.kind = "other"
        if _looks_like_promo(text):
            signal.reasons.append("promotion")
        return signal
    if entry_type is None:
        signal.kind = "update"
        signal.reasons.append("stop/TP update without entry")
        signal.sl = sl
        return signal

    # Geometry fallback for direction.
    if direction is None and sl is not None:
        if entry_low is not None and entry_high is not None:
            mid = (entry_low + entry_high) / 2
        else:
            mid = entry_ref
        if mid is not None:
            if sl < mid:
                direction = 1
            elif sl > mid:
                direction = -1

    signal.direction = direction or 0
    signal.entry_type = entry_type
    signal.entry_low = entry_low
    signal.entry_high = entry_high
    signal.entry_ref = entry_ref
    signal.sl = sl
    signal.leverage = _extract_leverage(text)

    if direction is None:
        signal.reasons.append("direction ambiguous")
        signal.kind = "update"
        return signal
    if sl is None:
        signal.reasons.append("missing stop loss")
        signal.kind = "update"
        return signal
    if entry_type == "limit" and (entry_low is None or entry_high is None):
        signal.reasons.append("missing entry")
        signal.kind = "update"
        return signal

    tps = _extract_tps(text, direction, entry_low, entry_high, entry_ref, sl)
    signal.tps = tps
    if not tps:
        signal.reasons.append("no valid take profit")
        signal.kind = "update"
        return signal

    # Sanity checks on stop distance.
    if entry_type == "limit":
        mid = ((entry_low or 0) + (entry_high or 0)) / 2
    else:
        mid = entry_ref
    if mid:
        sl_distance = abs(mid - sl) / mid
        if not (0.0005 <= sl_distance <= 0.30):
            signal.reasons.append(f"implausible stop distance {sl_distance:.2%}")
            signal.kind = "update"
            return signal
    if entry_type == "limit":
        if direction > 0 and sl >= (entry_low or 0):
            signal.reasons.append("long stop is not below entry")
            signal.kind = "update"
            return signal
        if direction < 0 and sl <= (entry_high or 0):
            signal.reasons.append("short stop is not above entry")
            signal.kind = "update"
            return signal
    elif entry_ref is not None:
        if direction > 0 and sl >= entry_ref:
            signal.reasons.append("long stop is not below entry")
            signal.kind = "update"
            return signal
        if direction < 0 and sl <= entry_ref:
            signal.reasons.append("short stop is not above entry")
            signal.kind = "update"
            return signal

    signal.kind = "entry"
    signal.confidence = 0.9
    if is_addon:
        signal.reasons.append("add-on signal")
    return signal


def parse_messages(rows: list[dict[str, Any]], channel: str = "ChinapumpWXC011") -> list[ParsedSignal]:
    signals = [parse_message(row, channel) for row in rows]
    signals.sort(key=lambda s: (s.ts_ms, s.msg_id))
    return signals
