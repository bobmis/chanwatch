"""Push notifications to WeChat via WxPusher / ServerChan.

Delivery is queue-based so that:

* messages are pushed in order,
* temporary network / server errors are retried with exponential backoff,
* a permanently broken channel (bad token, exhausted quota) is disabled with
  a clear log line instead of blocking the queue forever.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Callable, Protocol

import requests

from config import Config
from store import StateStore
from textfmt import (
    MAX_SERVERCHAN_TITLE,
    MAX_WXPUSHER_SUMMARY,
    MessageView,
    Notification,
    build_notification,
    truncate,
)

log = logging.getLogger("chanwatch.notify")

REQUEST_TIMEOUT = 15.0


class NotifyError(Exception):
    """Base class for notifier errors."""

    permanent = False


class RetryableNotifyError(NotifyError):
    """Temporary error: retry with backoff."""

    permanent = False


class PermanentNotifyError(NotifyError):
    """Configuration/API error: disable this notifier for the current run."""

    permanent = True


class Notifier(Protocol):
    name: str

    def send(self, note: Notification) -> None:  # pragma: no cover - protocol
        ...


def _post_json(session: requests.Session, url: str, payload: dict) -> dict:
    try:
        response = session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        raise RetryableNotifyError(f"网络错误: {e}") from e
    if response.status_code == 429 or response.status_code >= 500:
        raise RetryableNotifyError(
            f"HTTP {response.status_code}: {response.text[:200]}"
        )
    if response.status_code >= 400:
        raise PermanentNotifyError(
            f"HTTP {response.status_code}: {response.text[:200]}"
        )
    try:
        data = response.json()
    except ValueError as e:
        raise PermanentNotifyError(f"响应不是 JSON: {response.text[:200]}") from e
    if not isinstance(data, dict):
        raise PermanentNotifyError(f"响应格式异常: {data!r}")
    return data


class WxPusherNotifier:
    """https://wxpusher.zjiecode.com/

    The endpoint accepts JSON and answers {"code": 1000, "success": true} on
    success.  Codes 1005/1006/1007 are server-side/network errors and are
    retried; other non-1000 codes are treated as configuration errors.
    """

    name = "wxpusher"
    URL = "https://wxpusher.zjiecode.com/api/send/message"

    def __init__(
        self,
        app_token: str,
        uids: list[str] | None = None,
        topic_ids: list[int] | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.app_token = app_token
        self.uids = list(uids or [])
        self.topic_ids = list(topic_ids or [])
        self._session = session or requests.Session()

    def build_payload(self, note: Notification) -> dict:
        payload = {
            "appToken": self.app_token,
            "content": note.content,
            "summary": truncate(note.summary, MAX_WXPUSHER_SUMMARY),
            "contentType": 3,  # markdown
        }
        if self.uids:
            payload["uids"] = self.uids
        if self.topic_ids:
            payload["topicIds"] = self.topic_ids
        return payload

    def send(self, note: Notification) -> None:
        data = _post_json(self._session, self.URL, self.build_payload(note))
        code = data.get("code")
        if code == 1000:
            return
        message = f"WxPusher 推送失败: code={code} msg={data.get('msg')}"
        if code in (1005, 1006, 1007):
            raise RetryableNotifyError(message)
        raise PermanentNotifyError(message)


class ServerChanNotifier:
    """https://sct.ftqq.com/

    Free plans are limited to 5 messages/day; this notifier is therefore
    optional and disabled by default.
    """

    name = "serverchan"

    def __init__(self, send_key: str, session: requests.Session | None = None) -> None:
        self.send_key = send_key
        self._session = session or requests.Session()

    @property
    def url(self) -> str:
        return f"https://sctapi.ftqq.com/{self.send_key}.send"

    def build_payload(self, note: Notification) -> dict:
        return {
            "title": truncate(note.title, MAX_SERVERCHAN_TITLE),
            "desp": note.content,
        }

    def send(self, note: Notification) -> None:
        try:
            response = self._session.post(
                self.url, data=self.build_payload(note), timeout=REQUEST_TIMEOUT
            )
        except requests.RequestException as e:
            raise RetryableNotifyError(f"网络错误: {e}") from e
        if response.status_code == 429 or response.status_code >= 500:
            raise RetryableNotifyError(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        if response.status_code >= 400:
            raise PermanentNotifyError(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        try:
            data = response.json()
        except ValueError as e:
            raise PermanentNotifyError(f"响应不是 JSON: {response.text[:200]}") from e
        code = data.get("code") if isinstance(data, dict) else None
        if code == 0:
            return
        raise PermanentNotifyError(
            f"Server酱 推送失败: code={code} msg={data.get('message') if isinstance(data, dict) else data}"
        )


def build_notifiers(cfg: Config) -> list[Notifier]:
    notifiers: list[Notifier] = []
    if cfg.wxpusher.enabled and cfg.wxpusher.app_token:
        notifiers.append(
            WxPusherNotifier(
                app_token=cfg.wxpusher.app_token,
                uids=cfg.wxpusher.uids,
                topic_ids=cfg.wxpusher.topic_ids,
            )
        )
    if cfg.serverchan.enabled and cfg.serverchan.send_key:
        notifiers.append(ServerChanNotifier(cfg.serverchan.send_key))
    return notifiers


class Dispatcher:
    """Ordered delivery queue with retry/backoff."""

    def __init__(
        self,
        store: StateStore,
        notifiers: list[Notifier],
        dry_run: bool = False,
        max_queue: int = 1000,
    ) -> None:
        self.store = store
        self.notifiers = list(notifiers)
        self.dry_run = dry_run
        self._queue: asyncio.Queue[
            tuple[MessageView, str, Callable[[], None] | None]
        ] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task | None = None

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="notify-worker")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def wait_idle(self) -> None:
        await self._queue.join()

    async def enqueue(
        self,
        view: MessageView,
        username: str,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        if self.dry_run:
            note = build_notification(view)
            log.info("[dry-run] %s\n%s", note.title, note.content)
            self.store.advance_pushed(username, view.msg_id)
            self.store.save()
            if on_done:
                on_done()
            return
        await self._queue.put((view, username, on_done))

    # ------------------------------------------------------------------- worker

    async def run(self) -> None:
        while True:
            view, username, on_done = await self._queue.get()
            try:
                await self._deliver(view)
                self.store.advance_pushed(username, view.msg_id)
                self.store.save()
            finally:
                if on_done:
                    on_done()
                self._queue.task_done()

    async def _deliver(self, view: MessageView) -> None:
        note = build_notification(view)
        pending = list(self.notifiers)
        delay = 1.0

        while pending:
            retryable = False
            for notifier in list(pending):
                try:
                    await asyncio.to_thread(notifier.send, note)
                except PermanentNotifyError as e:
                    log.error("推送渠道 %s 已停用: %s", notifier.name, e)
                    pending.remove(notifier)
                    if notifier in self.notifiers:
                        self.notifiers.remove(notifier)
                except RetryableNotifyError as e:
                    retryable = True
                    log.warning("推送渠道 %s 暂时失败: %s", notifier.name, e)
                except Exception as e:  # defensive: never kill the worker silently
                    retryable = True
                    log.exception("推送渠道 %s 发生未知错误: %s", notifier.name, e)
                else:
                    log.info(
                        "已推送【%s】#%d -> %s", view.title, view.msg_id, notifier.name
                    )
                    pending.remove(notifier)

            if not self.notifiers:
                raise RuntimeError("所有推送渠道均不可用，请检查 config.json 后重启。")
            if not pending:
                return
            if not retryable:
                # One or more notifiers were removed; loop again immediately
                # for the rest, but guard against a busy loop.
                await asyncio.sleep(0.1)
                continue
            await asyncio.sleep(delay + random.uniform(0, 0.5))
            delay = min(delay * 2, 300.0)

        if not self.notifiers:
            raise RuntimeError("所有推送渠道均不可用，请检查 config.json 后重启。")
