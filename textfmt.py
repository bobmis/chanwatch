"""Format channel messages into push notifications."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

MAX_BODY_CHARS = 3000
MAX_SERVERCHAN_TITLE = 32
MAX_WXPUSHER_SUMMARY = 20


@dataclass
class MessageView:
    """A channel message, independent of the Telegram client library."""

    channel: str  # username used to build the t.me link
    title: str  # channel title
    msg_id: int
    date_ts: int
    text: str
    link: str
    media_label: str = ""
    kind: str = "new"  # new | edit | delete


@dataclass
class Notification:
    title: str
    summary: str
    content: str
    url: str


def truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def format_time(timestamp: int) -> str:
    if not timestamp:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def build_notification(view: MessageView) -> Notification:
    """Build a Markdown notification for WxPusher / ServerChan."""
    when = format_time(view.date_ts)
    body = (view.text or "").strip()

    if view.kind == "delete":
        body = f"消息 #{view.msg_id} 已被删除"
        head = f"🗑 删除消息 · 【{view.title}】· {when}"
    elif view.kind == "edit":
        if view.media_label:
            body = f"{view.media_label}\n{body}" if body else view.media_label
        head = f"✏️ 编辑 · 【{view.title}】· {when}"
    else:
        if view.media_label:
            body = f"{view.media_label}\n{body}" if body else view.media_label
        head = f"【{view.title}】· {when}"

    if not body:
        body = "[无文本内容]"
    body = truncate(body, MAX_BODY_CHARS)

    content = f"**{head}**\n\n{body}\n\n[原文链接]({view.link})"

    summary_text = _one_line(view.text) or view.media_label or "新消息"
    summary = f"{view.title}: {truncate(summary_text, MAX_WXPUSHER_SUMMARY)}"
    title = truncate(f"{view.title} {when}", MAX_SERVERCHAN_TITLE)

    return Notification(title=title, summary=summary, content=content, url=view.link)


def test_notification() -> Notification:
    content = (
        "**chanwatch 测试消息**\n\n"
        "如果你在微信里看到这条消息，说明推送配置成功。\n\n"
        "接下来的频道消息会以类似格式到达。"
    )
    return Notification(
        title="chanwatch 测试消息",
        summary="chanwatch 测试消息",
        content=content,
        url="https://t.me/",
    )
