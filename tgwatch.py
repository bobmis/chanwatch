"""Telegram side of chanwatch: login, channel resolution, live updates, catch-up.

The watcher combines two sources:

* live updates from Telethon (sub-second latency),
* a periodic ``messages.getHistory`` catch-up from ``last_pushed_id`` that
  recovers messages missed while the process was down or disconnected.

Deduplication is done by message ID, so the two sources can safely overlap.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime

from telethon import TelegramClient, events, utils
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.types import Channel, Message, MessageService

from config import Config, ConfigError, normalize_phone, parse_proxy
from notify import Dispatcher
from store import MessageArchive, StateStore
from textfmt import MessageView

log = logging.getLogger("chanwatch.tg")

CATCH_UP_BATCH = 200


@dataclass
class ChannelRef:
    username: str
    entity: Channel

    @property
    def title(self) -> str:
        return getattr(self.entity, "title", None) or self.username


def create_client(cfg: Config) -> TelegramClient:
    """Create a Telethon client with the stored session and proxy."""
    cfg.ensure_dirs()
    return TelegramClient(
        str(cfg.session_path),
        cfg.api_id,
        cfg.api_hash,
        proxy=parse_proxy(cfg.proxy),
        timeout=30,
        connection_retries=10,
        retry_delay=2,
        auto_reconnect=True,
        request_retries=5,
    )


async def _with_flood_wait(coro_func, *args, **kwargs):
    """Call an async function, waiting out FLOOD_WAIT automatically."""
    while True:
        try:
            return await coro_func(*args, **kwargs)
        except FloodWaitError as e:
            seconds = int(getattr(e, "seconds", 30)) + 1
            log.warning("Telegram 限流 FLOOD_WAIT，等待 %d 秒后重试", seconds)
            await asyncio.sleep(seconds)


# --------------------------------------------------------------------------
# Login / resolution


def _prompt_phone() -> str:
    """Ask for a phone number until it passes basic validation."""
    while True:
        try:
            raw = input("请输入手机号（国际格式，例如 +8613800000000）: ")
        except EOFError as e:
            raise RuntimeError(
                "没有可用的输入终端，无法登录。请在有交互的 CMD/PowerShell 窗口中运行。"
            ) from e
        if not raw.strip():
            print("手机号不能为空，请重新输入。")
            continue
        try:
            return normalize_phone(raw)
        except ConfigError as e:
            print(f"{e}\n请重新输入。")


async def login(cfg: Config) -> None:
    """Interactive first login and channel join."""
    client = create_client(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("未登录，开始登录流程（验证码会发到 Telegram 客户端或短信）。")
            phone = normalize_phone(cfg.phone) if cfg.phone else _prompt_phone()
            password = cfg.password or None
            await client.start(phone=phone, password=password)
        else:
            print("已有会话，无需重新登录。")

        me = await client.get_me()
        name = " ".join(part for part in (me.first_name, me.last_name) if part)
        print(f"已登录: {name or '(无名)'} id={me.id} @{me.username or ''}")

        refs = await resolve_channels(client, cfg.channels)
        print("频道检查完成：")
        for ref in refs:
            print(f"  - {ref.title} (@{ref.username}) id={ref.entity.id} 已加入")
    finally:
        await client.disconnect()


async def resolve_channels(
    client: TelegramClient, usernames: list[str], join: bool = True
) -> list[ChannelRef]:
    refs: list[ChannelRef] = []
    for username in usernames:
        entity = await _resolve_one(client, username)
        if join:
            entity = await _ensure_joined(client, username, entity)
        refs.append(ChannelRef(username=username, entity=entity))
    return refs


async def _resolve_one(client: TelegramClient, username: str) -> Channel:
    try:
        entity = await _with_flood_wait(client.get_entity, username)
    except UsernameNotOccupiedError as e:
        raise RuntimeError(
            f"频道 @{username} 不存在（USERNAME_NOT_OCCUPIED）。请检查用户名是否拼写正确。"
        ) from e
    except UsernameInvalidError as e:
        raise RuntimeError(f"频道用户名 @{username} 无效。") from e
    except ChannelPrivateError as e:
        raise RuntimeError(
            f"频道 @{username} 是私有的，当前账号无权访问。"
        ) from e
    except ValueError as e:
        raise RuntimeError(
            f"无法解析 @{username}：{e}。请确认用户名正确，或已在账号中关注该频道。"
        ) from e

    if not isinstance(entity, Channel):
        raise RuntimeError(f"@{username} 解析结果不是频道（{type(entity).__name__}）。")
    return entity


async def _ensure_joined(
    client: TelegramClient, username: str, entity: Channel
) -> Channel:
    try:
        await _with_flood_wait(client, JoinChannelRequest(entity))
        log.info("已加入频道 %s (@%s)", getattr(entity, "title", username), username)
        # Re-fetch so that the cached entity reflects the membership state.
        try:
            refreshed = await _with_flood_wait(client.get_entity, username)
            if isinstance(refreshed, Channel):
                entity = refreshed
        except Exception as e:  # non-fatal: joining already succeeded
            log.debug("刷新频道实体失败（忽略）: %s", e)
    except UserAlreadyParticipantError:
        log.info("账号已在频道 %s (@%s) 中", getattr(entity, "title", username), username)
    except InviteRequestSentError as e:
        raise RuntimeError(
            f"频道 @{username} 需要管理员批准才能加入，当前无法读取消息。"
        ) from e
    except ChannelPrivateError as e:
        raise RuntimeError(f"频道 @{username} 已私有化或账号被限制，无法加入。") from e
    return entity


# --------------------------------------------------------------------------
# Media label


def media_label(msg: Message | None) -> str:
    if msg is None:
        return ""
    if getattr(msg, "photo", None):
        return "[图片]"
    if getattr(msg, "gif", None):
        return "[GIF]"
    if getattr(msg, "video", None):
        return "[视频]"
    if getattr(msg, "voice", None):
        return "[语音]"
    if getattr(msg, "audio", None):
        return "[音频]"
    if getattr(msg, "sticker", None):
        return "[贴纸]"
    if getattr(msg, "contact", None):
        return "[联系人]"
    if getattr(msg, "geo", None):
        return "[位置]"
    if getattr(msg, "poll", None):
        return "[投票]"
    file = getattr(msg, "file", None)
    if file is not None:
        name = getattr(file, "name", None)
        return f"[文件] {name}" if name else "[文件]"
    return "[媒体]" if getattr(msg, "media", None) else ""


# --------------------------------------------------------------------------
# Watcher


class ChannelWatcher:
    def __init__(
        self,
        client: TelegramClient,
        cfg: Config,
        store: StateStore,
        archive: MessageArchive,
        dispatcher: Dispatcher,
        simulator=None,
    ) -> None:
        self.client = client
        self.cfg = cfg
        self.store = store
        self.archive = archive
        self.dispatcher = dispatcher
        self.simulator = simulator
        self.refs: list[ChannelRef] = []
        self._by_peer: dict[int, ChannelRef] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._inflight: set[tuple[str, int, str]] = set()

    # ---------------------------------------------------------------- startup

    async def start(self) -> None:
        self.refs = await resolve_channels(self.client, self.cfg.channels, join=True)
        for ref in self.refs:
            self._by_peer[utils.get_peer_id(ref.entity)] = ref
            self._locks[ref.username] = asyncio.Lock()
            self.store.set_meta(ref.username, ref.entity.id, ref.title)

            state = self.store.get_state(ref.username)
            if state.last_seen_id == 0 and state.last_pushed_id == 0:
                await self._init_baseline(ref)
        self.store.save()

        entities = [ref.entity for ref in self.refs]
        self.client.add_event_handler(
            self._on_new_message, events.NewMessage(chats=entities)
        )
        if self.cfg.push_edits:
            self.client.add_event_handler(
                self._on_edit_message, events.MessageEdited(chats=entities)
            )
        if self.cfg.push_deletes:
            self.client.add_event_handler(
                self._on_delete_messages, events.MessageDeleted(chats=entities)
            )

        log.info(
            "频道监听已就绪: %s",
            ", ".join(f"{ref.title}(@{ref.username})" for ref in self.refs),
        )

    async def _init_baseline(self, ref: ChannelRef) -> None:
        """First run: either establish a baseline or backfill N messages."""
        if self.cfg.initial_backfill > 0:
            messages = await _with_flood_wait(
                self.client.get_messages, ref.entity, limit=self.cfg.initial_backfill
            )
            messages = [
                m
                for m in messages
                if isinstance(m, Message) and not isinstance(m, MessageService)
            ]
            messages.sort(key=lambda m: m.id)
            if messages:
                first = messages[0].id
                self.store.set_baseline(ref.username, first - 1, first - 1)
                self.store.save()
                log.info(
                    "首次运行：补发 %s 最近 %d 条消息（%d..%d）",
                    ref.username,
                    len(messages),
                    messages[0].id,
                    messages[-1].id,
                )
                for msg in messages:
                    await self._accept(ref, msg, kind="new", source="backfill")
                return

        latest = await _with_flood_wait(self.client.get_messages, ref.entity, limit=1)
        base = 0
        if latest:
            base = max((m.id for m in latest if isinstance(m, Message)), default=0)
        self.store.set_baseline(ref.username, base, base)
        self.store.save()
        log.info(
            "首次运行：%s 建立基线 msg_id=%d（不推送历史消息）", ref.username, base
        )

    # ------------------------------------------------------------ live events

    async def _on_new_message(self, event) -> None:
        ref = self._by_peer.get(event.chat_id)
        if ref is None:
            return
        msg = event.message
        if not isinstance(msg, Message):
            return
        await self._accept(ref, msg, kind="new", source="live")

    async def _on_edit_message(self, event) -> None:
        ref = self._by_peer.get(event.chat_id)
        if ref is None:
            return
        msg = event.message
        if not isinstance(msg, Message) or isinstance(msg, MessageService):
            return
        await self._accept(ref, msg, kind="edit", source="live")

    async def _on_delete_messages(self, event) -> None:
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return
        ref = self._by_peer.get(chat_id)
        if ref is None:
            return
        for msg_id in event.deleted_ids:
            await self._accept_delete(ref, msg_id)

    # ----------------------------------------------------------------- intake

    async def _accept(
        self, ref: ChannelRef, msg: Message, kind: str = "new", source: str = "live"
    ) -> None:
        lock = self._locks[ref.username]
        async with lock:
            state = self.store.get_state(ref.username)

            if kind == "new" and msg.id <= state.last_pushed_id:
                return

            key = (ref.username, msg.id, kind)
            if key in self._inflight:
                return

            if kind == "new":
                if msg.id > state.last_seen_id:
                    self.store.advance_seen(ref.username, msg.id)
                    self.store.save()
                    self._archive_safely(self._record(ref, msg, kind="new"))
                    if self.simulator is not None and source != "backfill":
                        try:
                            date = msg.date.isoformat() if msg.date else ""
                            self.simulator.on_message(
                                ref.username, msg.id, date, msg.message or ""
                            )
                        except Exception:
                            log.exception("实时模拟接收消息失败（不影响监听/推送）")
                elif source != "poll":
                    log.debug(
                        "%s #%d 已归档但尚未推送，重新入队", ref.username, msg.id
                    )
            else:
                self._archive_safely(self._record(ref, msg, kind=kind))

            self._inflight.add(key)
            view = self._view(ref, msg, kind)
            await self.dispatcher.enqueue(
                view,
                ref.username,
                on_done=lambda k=key: self._inflight.discard(k),
            )

    async def _accept_delete(self, ref: ChannelRef, msg_id: int) -> None:
        key = (ref.username, msg_id, "delete")
        async with self._locks[ref.username]:
            if key in self._inflight:
                return
            self._inflight.add(key)
            now = int(time.time())
            self._archive_safely(
                {
                    "channel": ref.username,
                    "channel_id": ref.entity.id,
                    "msg_id": msg_id,
                    "date": now,
                    "text": "",
                    "media": "",
                    "link": self._link(ref, msg_id),
                    "kind": "delete",
                    "received_at": datetime.now().isoformat(timespec="seconds"),
                }
            )
            view = MessageView(
                channel=ref.username,
                title=ref.title,
                msg_id=msg_id,
                date_ts=now,
                text="",
                link=self._link(ref, msg_id),
                kind="delete",
            )
            await self.dispatcher.enqueue(
                view,
                ref.username,
                on_done=lambda k=key: self._inflight.discard(k),
            )

    # ---------------------------------------------------------------- catch-up

    async def run_forever(self) -> None:
        """Poll loop; also covers messages missed while offline."""
        await self._catch_up_all()
        while True:
            await asyncio.sleep(self.cfg.poll_interval_sec)
            await self._catch_up_all()

    async def _catch_up_all(self) -> None:
        for ref in self.refs:
            try:
                await self._catch_up(ref)
            except FloodWaitError as e:
                seconds = int(getattr(e, "seconds", 30)) + 1
                log.warning(
                    "拉取 %s 历史触发 FLOOD_WAIT，等待 %d 秒", ref.username, seconds
                )
                await asyncio.sleep(seconds)
            except Exception:
                log.exception("拉取 %s 历史失败（下轮重试）", ref.username)

    async def _catch_up(self, ref: ChannelRef) -> None:
        state = self.store.get_state(ref.username)
        fetched = 0
        async for msg in self.client.iter_messages(
            ref.entity,
            limit=CATCH_UP_BATCH,
            min_id=state.last_pushed_id,
            reverse=True,
        ):
            if not isinstance(msg, Message):
                continue
            if isinstance(msg, MessageService):
                continue
            await self._accept(ref, msg, kind="new", source="poll")
            fetched += 1
        if fetched:
            log.info("补漏 %s: %d 条消息", ref.username, fetched)

    # ------------------------------------------------------------------ views

    def _archive_safely(self, record: dict) -> None:
        try:
            self.archive.append(record)
        except OSError:
            log.exception("写入消息归档失败（不影响推送）")

    def _link(self, ref: ChannelRef, msg_id: int) -> str:
        return f"https://t.me/{ref.username}/{msg_id}"

    def _view(self, ref: ChannelRef, msg: Message, kind: str) -> MessageView:
        date_ts = int(msg.date.timestamp()) if msg.date else int(time.time())
        return MessageView(
            channel=ref.username,
            title=ref.title,
            msg_id=msg.id,
            date_ts=date_ts,
            text=msg.message or "",
            link=self._link(ref, msg.id),
            media_label=media_label(msg),
            kind=kind,
        )

    def _record(self, ref: ChannelRef, msg: Message, kind: str) -> dict:
        date_ts = int(msg.date.timestamp()) if msg.date else int(time.time())
        return {
            "channel": ref.username,
            "channel_id": ref.entity.id,
            "msg_id": msg.id,
            "date": date_ts,
            "text": msg.message or "",
            "media": media_label(msg),
            "link": self._link(ref, msg.id),
            "kind": kind,
            "received_at": datetime.now().isoformat(timespec="seconds"),
        }


# --------------------------------------------------------------------------
# Commands


async def check(cfg: Config) -> None:
    """Connect, verify the session and resolve the channels (no join)."""
    client = create_client(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("Telegram: 未登录（请先运行 python main.py login）")
            return
        me = await client.get_me()
        print(
            f"Telegram: 已登录 {me.first_name or ''} "
            f"id={me.id} @{me.username or ''}"
        )
        refs = await resolve_channels(client, cfg.channels, join=False)
        for ref in refs:
            left = getattr(ref.entity, "left", None)
            state = "未加入（运行 login 时会自动加入）" if left else "已加入或公开可读"
            print(f"频道: {ref.title} (@{ref.username}) id={ref.entity.id} {state}")
    finally:
        await client.disconnect()


async def run(cfg: Config, dry_run: bool = False, simulate: bool = True) -> None:
    """Long-running watch + push + real-time paper trading loop."""
    client = create_client(cfg)
    try:
        await client.connect()
    except Exception as e:
        raise RuntimeError(
            f"连接 Telegram 失败，请检查代理配置（{cfg.proxy or '未配置'}）：{e}"
        ) from e

    simulator = None
    try:
        if not await client.is_user_authorized():
            raise RuntimeError(
                "Telegram 会话未登录。请先运行: python main.py login"
            )
        me = await client.get_me()
        log.info(
            "已登录: %s (id=%s)",
            me.first_name or me.username or "user",
            me.id,
        )

        store = StateStore(cfg.state_path)
        archive = MessageArchive(cfg.messages_dir)
        dispatcher = Dispatcher(store, [], dry_run=dry_run)
        if not dry_run:
            from notify import build_notifiers

            dispatcher.notifiers = build_notifiers(cfg)
            if not dispatcher.notifiers:
                raise RuntimeError("没有可用的推送渠道，请检查 config.json。")

        if simulate and cfg.simulation.enabled:
            try:
                from sim.live import LiveSimulator

                simulator = LiveSimulator(cfg)
            except Exception:
                log.exception("实时模拟初始化失败，继续只做消息监听/推送")

        watcher = ChannelWatcher(
            client, cfg, store, archive, dispatcher, simulator=simulator
        )
        await watcher.start()
        if simulator is not None:
            await simulator.start()

        log.info(
            "开始监听 %d 个频道，轮询间隔 %d 秒%s%s。按 Ctrl+C 停止。",
            len(watcher.refs),
            cfg.poll_interval_sec,
            "（dry-run，不推送）" if dry_run else "",
            "，实时模拟已开启" if simulator is not None else "",
        )
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(dispatcher.run())
                tg.create_task(watcher.run_forever())
        finally:
            if simulator is not None:
                await simulator.close()
    finally:
        await client.disconnect()
