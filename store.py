"""Local state and message archive for chanwatch.

Two kinds of files are kept under data_dir:

* state.json -- per-channel bookkeeping.  ``last_seen_id`` is the newest
  message ID received from any source; ``last_pushed_id`` is the newest
  message ID whose notification was delivered successfully.  The gap between
  them is re-fetched after a restart, which makes delivery crash-safe.
* messages/messages-YYYY-MM-DD.jsonl -- append-only archive of every new
  message (one JSON object per line), kept for later signal analysis.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("chanwatch.store")

STATE_VERSION = 1


@dataclass
class ChannelState:
    username: str = ""
    channel_id: int = 0
    title: str = ""
    last_seen_id: int = 0
    last_pushed_id: int = 0


class StateStore:
    """Thread-safe, crash-safe per-channel state."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._channels: dict[str, ChannelState] = {}
        self.load()

    # ------------------------------------------------------------------ io

    def load(self) -> None:
        with self._lock:
            self._channels = {}
            if not self.path.exists():
                return
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                log.warning("状态文件 %s 读取失败，将按空状态启动: %s", self.path, e)
                return

            channels = data.get("channels") or {}
            if not isinstance(channels, dict):
                log.warning("状态文件 %s 格式不正确，将按空状态启动", self.path)
                return
            for username, raw in channels.items():
                if not isinstance(raw, dict):
                    continue
                self._channels[str(username)] = ChannelState(
                    username=str(username),
                    channel_id=int(raw.get("channel_id") or 0),
                    title=str(raw.get("title") or ""),
                    last_seen_id=int(raw.get("last_seen_id") or 0),
                    last_pushed_id=int(raw.get("last_pushed_id") or 0),
                )

    def save(self) -> None:
        with self._lock:
            payload = {
                "version": STATE_VERSION,
                "channels": {
                    name: asdict(state) for name, state in self._channels.items()
                },
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                tmp.replace(self.path)
            except OSError as e:
                log.error("写入状态文件 %s 失败: %s", self.path, e)
                raise

    # -------------------------------------------------------------- queries

    def get_state(self, username: str) -> ChannelState:
        """Return a copy of the channel state (safe to read outside the lock)."""
        with self._lock:
            state = self._channels.get(username)
            if state is None:
                state = ChannelState(username=username)
                self._channels[username] = state
            return ChannelState(**asdict(state))

    # ------------------------------------------------------------- mutation

    def set_meta(self, username: str, channel_id: int, title: str) -> None:
        with self._lock:
            state = self._channels.setdefault(username, ChannelState(username=username))
            state.channel_id = channel_id
            state.title = title

    def set_baseline(self, username: str, seen: int, pushed: int) -> None:
        with self._lock:
            state = self._channels.setdefault(username, ChannelState(username=username))
            state.last_seen_id = max(state.last_seen_id, seen)
            state.last_pushed_id = max(state.last_pushed_id, pushed)

    def advance_seen(self, username: str, msg_id: int) -> bool:
        """Record that msg_id was received.  Returns True if it advanced."""
        with self._lock:
            state = self._channels.setdefault(username, ChannelState(username=username))
            if msg_id > state.last_seen_id:
                state.last_seen_id = msg_id
                return True
            return False

    def advance_pushed(self, username: str, msg_id: int) -> bool:
        """Record that msg_id was delivered.  Returns True if it advanced."""
        with self._lock:
            state = self._channels.setdefault(username, ChannelState(username=username))
            if msg_id > state.last_pushed_id:
                state.last_pushed_id = msg_id
                return True
            return False


class MessageArchive:
    """Append-only JSONL archive, one file per local day."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, record: dict[str, Any]) -> Path:
        timestamp = record.get("date") or time.time()
        try:
            day = datetime.fromtimestamp(int(timestamp)).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            day = datetime.now().strftime("%Y-%m-%d")
        path = self.directory / f"messages-{day}.jsonl"
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
        return path
