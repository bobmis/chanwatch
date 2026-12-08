"""Configuration loading and validation for chanwatch.

The config is a JSON file (config.json).  Secrets may also be supplied via
environment variables so that they don't have to be written to disk:

    TG_API_ID, TG_API_HASH, TG_PHONE, TG_PASSWORD, TG_PROXY,
    WXPUSHER_TOKEN, WXPUSHER_UIDS, SERVERCHAN_KEY, CHANWATCH_DATA_DIR
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_POLL_INTERVAL = 45
MIN_POLL_INTERVAL = 10
MAX_POLL_INTERVAL = 3600


class ConfigError(Exception):
    """Raised when the configuration is missing or invalid."""


@dataclass
class WxPusherConfig:
    enabled: bool = False
    app_token: str = ""
    uids: list[str] = field(default_factory=list)
    topic_ids: list[int] = field(default_factory=list)


@dataclass
class ServerChanConfig:
    enabled: bool = False
    send_key: str = ""


@dataclass
class SimulationConfig:
    """Real-time paper trading settings (Binance USDT-M futures)."""

    enabled: bool = True
    margin: float = 100.0
    leverage: int = 10
    max_leverage: int = 10
    modes: list[str] = field(default_factory=lambda: ["follow", "fade"])
    poll_interval_sec: int = 60
    report_every_hours: float = 24.0
    fill_window_hours: float = 24.0
    max_hold_hours: float = 168.0
    fee: float = 0.0005
    slippage: float = 0.0002
    http_proxy: str = ""


@dataclass
class Config:
    api_id: int = 0
    api_hash: str = ""
    phone: str = ""
    password: str = ""
    proxy: str = ""
    channels: list[str] = field(default_factory=list)
    poll_interval_sec: int = DEFAULT_POLL_INTERVAL
    initial_backfill: int = 0
    push_edits: bool = False
    push_deletes: bool = False
    data_dir: Path = Path("data")
    wxpusher: WxPusherConfig = field(default_factory=WxPusherConfig)
    serverchan: ServerChanConfig = field(default_factory=ServerChanConfig)
    simulation: SimulationConfig = field(default_factory=SimulationConfig)

    # ------------------------------------------------------------------ paths

    @property
    def session_path(self) -> Path:
        return self.data_dir / "chanwatch.session"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def messages_dir(self) -> Path:
        return self.data_dir / "messages"

    @property
    def live_dir(self) -> Path:
        return self.data_dir / "live"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "chanwatch.log"

    # ---------------------------------------------------------------- helpers

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.messages_dir.mkdir(parents=True, exist_ok=True)

    def enabled_notifiers(self) -> list[str]:
        names = []
        if self.wxpusher.enabled and self.wxpusher.app_token:
            names.append("wxpusher")
        if self.serverchan.enabled and self.serverchan.send_key:
            names.append("serverchan")
        return names

    def validate(self, require_push: bool = True) -> None:
        """Validate the configuration, raising ConfigError with all problems."""
        problems: list[str] = []

        if self.api_id <= 0 or self.api_id > 2**31:
            problems.append(
                "api_id 未配置或无效。请在 https://my.telegram.org 申请后填入 config.json。"
            )
        if len(self.api_hash) != 32:
            problems.append(
                "api_hash 未配置或格式不对（应为 32 位十六进制字符串）。"
            )
        if not self.channels:
            problems.append("channels 不能为空，至少填写一个频道用户名。")
        for name in self.channels:
            if not name.strip():
                problems.append("channels 中存在空字符串。")
                break
        if self.poll_interval_sec < MIN_POLL_INTERVAL:
            problems.append(
                f"poll_interval_sec 不能小于 {MIN_POLL_INTERVAL} 秒（避免触发 Telegram 限流）。"
            )
        if self.initial_backfill < 0:
            problems.append("initial_backfill 不能为负数。")

        if self.proxy:
            try:
                parse_proxy(self.proxy)
            except ConfigError as e:
                problems.append(str(e))

        if self.wxpusher.enabled:
            if not self.wxpusher.app_token:
                problems.append("wxpusher.enabled 为 true，但 app_token 为空。")
            if not self.wxpusher.uids and not self.wxpusher.topic_ids:
                problems.append(
                    "wxpusher 至少需要配置 uids 或 topic_ids 之一。"
                )
        if self.serverchan.enabled and not self.serverchan.send_key:
            problems.append("serverchan.enabled 为 true，但 send_key 为空。")

        sim = self.simulation
        if sim.enabled:
            if sim.margin <= 0:
                problems.append("simulation.margin 必须大于 0。")
            if not (1 <= sim.leverage <= 125):
                problems.append("simulation.leverage 必须在 1-125 之间。")
            if sim.max_leverage and not (1 <= sim.max_leverage <= 125):
                problems.append("simulation.max_leverage 必须在 0-125 之间（0 表示不封顶）。")
            bad_modes = [m for m in sim.modes if m not in ("follow", "fade")]
            if bad_modes or not sim.modes:
                problems.append("simulation.modes 只能是 follow / fade 的组合。")
            if sim.poll_interval_sec < 15:
                problems.append("simulation.poll_interval_sec 不能小于 15 秒。")
            if sim.report_every_hours <= 0:
                problems.append("simulation.report_every_hours 必须大于 0。")
            if not (0 <= sim.fee <= 0.05):
                problems.append("simulation.fee 应在 0-0.05 之间。")
            if not (0 <= sim.slippage <= 0.05):
                problems.append("simulation.slippage 应在 0-0.05 之间。")
            if sim.fill_window_hours <= 0:
                problems.append("simulation.fill_window_hours 必须大于 0。")
            if sim.max_hold_hours <= 0:
                problems.append("simulation.max_hold_hours 必须大于 0。")

        if require_push and not self.enabled_notifiers():
            problems.append(
                "没有启用任何推送渠道。请启用 wxpusher 或 serverchan，"
                "或使用 `run --dry-run` 仅做本地预览。"
            )

        if problems:
            raise ConfigError("\n".join(f"- {p}" for p in problems))


# --------------------------------------------------------------------------
# Phone


def normalize_phone(raw: str) -> str:
    """Normalize a phone number to international format and sanity-check it.

    Accepts "+8613800000000", "8613800000000", "008613800000000",
    "13800000000" (Chinese mobile) and numbers with spaces/dashes.
    """
    value = re.sub(r"[\s\-()]", "", (raw or "").strip())
    if not value:
        raise ConfigError("手机号不能为空。")
    if value.startswith("00"):
        value = "+" + value[2:]
    elif not value.startswith("+"):
        if len(value) == 11 and value.startswith("1"):
            # Chinese mobile number entered without country code.
            value = "+86" + value
        else:
            value = "+" + value

    if value.startswith("+86"):
        digits = value[3:]
        if not digits.isdigit() or not (10 <= len(digits) <= 11):
            raise ConfigError(
                "中国区号码格式不对：+86 后面应为 10-11 位数字（手机号 11 位），"
                f"你输入的是 {len(digits)} 位。请检查是否多输/少输了数字。"
            )
    if not re.fullmatch(r"\+\d{5,15}", value):
        raise ConfigError(
            f"手机号格式无效: {raw!r}，请使用国际格式，例如 +8613800000000。"
        )
    return value


# --------------------------------------------------------------------------
# Proxy


def parse_proxy(raw: str) -> dict | None:
    """Parse a proxy URL into a Telethon proxy dict.

    Supported schemes: socks5, socks5h, socks4, http, https.
    Clash mixed ports (such as 127.0.0.1:7897) accept both socks5 and http.
    """
    raw = (raw or "").strip()
    if not raw:
        return None

    url = urlparse(raw)
    scheme = url.scheme.lower()
    if not url.hostname:
        raise ConfigError(f"代理地址无效: {raw!r}（示例: socks5://127.0.0.1:7897）")

    if scheme in ("socks5", "socks5h", "socks4"):
        proxy_type = scheme[:6]  # "socks5" / "socks4"
        default_port = 1080
        rdns = scheme != "socks4"
    elif scheme in ("http", "https"):
        proxy_type = "http"
        default_port = 8080
        rdns = False
    else:
        raise ConfigError(
            f"不支持的代理协议 {scheme!r}，仅支持 socks5/socks5h/socks4/http/https。"
        )

    return {
        "proxy_type": proxy_type,
        "addr": url.hostname,
        "port": url.port or default_port,
        "username": url.username or None,
        "password": url.password or None,
        "rdns": rdns,
    }


# --------------------------------------------------------------------------
# Loading


def _first_str(env_name: str | None, value: object) -> str:
    if env_name:
        env_value = os.getenv(env_name)
        if env_value:
            return env_value.strip()
    if value is None:
        return ""
    return str(value).strip()


def _first_int(env_name: str | None, value: object) -> int:
    text = _first_str(env_name, value)
    if not text:
        return 0
    try:
        return int(text)
    except ValueError as e:
        raise ConfigError(f"{env_name or 'api_id'} 不是整数: {text!r}") from e


def _str_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ConfigError(f"期望字符串或字符串数组，实际为 {type(value).__name__}")


def _int_list(value: object) -> list[int]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        try:
            return [int(item) for item in value]
        except (TypeError, ValueError) as e:
            raise ConfigError("topic_ids 必须是整数数组") from e
    raise ConfigError("topic_ids 必须是整数数组")


def _int_value(value: object, name: str, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{name} 必须是整数，实际为 {value!r}") from e


def _float_value(value: object, name: str, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{name} 必须是数字，实际为 {value!r}") from e


def _bool_value(env_name: str | None, value: object, default: bool) -> bool:
    if env_name:
        env_value = os.getenv(env_name)
        if env_value is not None and env_value.strip():
            return env_value.strip().lower() not in ("0", "false", "no", "off")
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _normalize_channels(value: object) -> list[str]:
    names = _str_list(value)
    normalized: list[str] = []
    for name in names:
        name = name.strip()
        if name.startswith("https://t.me/"):
            name = name[len("https://t.me/"):]
        elif name.startswith("t.me/"):
            name = name[len("t.me/"):]
        name = name.lstrip("@").strip("/")
        if name and name not in normalized:
            normalized.append(name)
    return normalized


def load_config(path: str | Path) -> Config:
    """Load config from *path* and apply environment overrides."""
    path = Path(path)
    raw: dict = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as e:
            raise ConfigError(f"配置文件 {path} 不是合法 JSON: {e}") from e
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件 {path} 的顶层必须是 JSON 对象。")

    base_dir = path.resolve().parent
    data_raw = _first_str("CHANWATCH_DATA_DIR", raw.get("data_dir")) or "data"
    data_dir = Path(data_raw)
    if not data_dir.is_absolute():
        data_dir = base_dir / data_dir

    wp_raw = raw.get("wxpusher") or {}
    sc_raw = raw.get("serverchan") or {}
    sim_raw = raw.get("simulation") or {}
    if not isinstance(wp_raw, dict) or not isinstance(sc_raw, dict):
        raise ConfigError("wxpusher / serverchan 配置必须是 JSON 对象。")
    if not isinstance(sim_raw, dict):
        raise ConfigError("simulation 配置必须是 JSON 对象。")

    wxpusher_token = _first_str("WXPUSHER_TOKEN", wp_raw.get("app_token"))
    wxpusher_enabled = bool(
        wp_raw.get("enabled", bool(os.getenv("WXPUSHER_TOKEN")))
    )
    serverchan_key = _first_str("SERVERCHAN_KEY", sc_raw.get("send_key"))
    serverchan_enabled = bool(
        sc_raw.get("enabled", bool(os.getenv("SERVERCHAN_KEY")))
    )

    cfg = Config(
        api_id=_first_int("TG_API_ID", raw.get("api_id")),
        api_hash=_first_str("TG_API_HASH", raw.get("api_hash")),
        phone=_first_str("TG_PHONE", raw.get("phone")),
        password=_first_str("TG_PASSWORD", raw.get("password")),
        proxy=_first_str("TG_PROXY", raw.get("proxy")),
        channels=_normalize_channels(raw.get("channels")),
        poll_interval_sec=_int_value(
            raw.get("poll_interval_sec"), "poll_interval_sec", DEFAULT_POLL_INTERVAL
        ),
        initial_backfill=_int_value(
            raw.get("initial_backfill"), "initial_backfill", 0
        ),
        push_edits=bool(raw.get("push_edits", False)),
        push_deletes=bool(raw.get("push_deletes", False)),
        data_dir=data_dir,
        wxpusher=WxPusherConfig(
            enabled=wxpusher_enabled,
            app_token=wxpusher_token,
            uids=_str_list(
                os.getenv("WXPUSHER_UIDS") or wp_raw.get("uids")
            ),
            topic_ids=_int_list(wp_raw.get("topic_ids")),
        ),
        serverchan=ServerChanConfig(
            enabled=serverchan_enabled,
            send_key=serverchan_key,
        ),
        simulation=SimulationConfig(
            enabled=_bool_value(
                os.getenv("CHANWATCH_SIMULATION"), sim_raw.get("enabled"), True
            ),
            margin=_float_value(sim_raw.get("margin"), "simulation.margin", 100.0),
            leverage=_int_value(sim_raw.get("leverage"), "simulation.leverage", 10),
            max_leverage=_int_value(
                sim_raw.get("max_leverage"), "simulation.max_leverage", 10
            ),
            modes=_str_list(sim_raw.get("modes")) or ["follow", "fade"],
            poll_interval_sec=_int_value(
                sim_raw.get("poll_interval_sec"), "simulation.poll_interval_sec", 60
            ),
            report_every_hours=_float_value(
                sim_raw.get("report_every_hours"),
                "simulation.report_every_hours",
                24.0,
            ),
            fill_window_hours=_float_value(
                sim_raw.get("fill_window_hours"),
                "simulation.fill_window_hours",
                24.0,
            ),
            max_hold_hours=_float_value(
                sim_raw.get("max_hold_hours"), "simulation.max_hold_hours", 168.0
            ),
            fee=_float_value(sim_raw.get("fee"), "simulation.fee", 0.0005),
            slippage=_float_value(
                sim_raw.get("slippage"), "simulation.slippage", 0.0002
            ),
            http_proxy=_first_str(None, sim_raw.get("http_proxy")),
        ),
    )
    return cfg


def mask_secret(value: str, keep: int = 4) -> str:
    """Mask a secret for logs: keep only a short prefix."""
    if not value:
        return "(未配置)"
    if len(value) <= keep:
        return "*" * len(value)
    return value[:keep] + "*" * min(len(value) - keep, 8)
