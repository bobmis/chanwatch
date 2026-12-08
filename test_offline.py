"""Offline unit tests; no Telegram login or real network is needed."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from config import Config, ConfigError, load_config, normalize_phone, parse_proxy
from notify import (
    Dispatcher,
    PermanentNotifyError,
    RetryableNotifyError,
    ServerChanNotifier,
    WxPusherNotifier,
)
from store import MessageArchive, StateStore
from textfmt import MessageView, build_notification, test_notification


class FakeResponse:
    def __init__(self, status_code: int = 200, data: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text or json.dumps(self._data, ensure_ascii=False)

    def json(self) -> dict:
        return self._data


class FakeSession:
    def __init__(self, response: FakeResponse):
        self.response = response
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self.response


class ConfigTest(unittest.TestCase):
    def test_normalize_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "api_id": 123,
                        "api_hash": "a" * 32,
                        "phone": "+8613800000000",
                        "channels": [
                            "https://t.me/ChinapumpWXC011",
                            "@hffnjh674",
                            "t.me/hffnjh674",
                        ],
                        "proxy": "socks5://127.0.0.1:7897",
                        "poll_interval_sec": 30,
                        "wxpusher": {
                            "enabled": True,
                            "app_token": "AT_test",
                            "uids": ["UID_test"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(path)
            self.assertEqual(cfg.api_id, 123)
            self.assertEqual(cfg.channels, ["ChinapumpWXC011", "hffnjh674"])
            self.assertEqual(cfg.data_dir, Path(tmp) / "data")
            self.assertEqual(cfg.enabled_notifiers(), ["wxpusher"])
            cfg.validate(require_push=True)

    def test_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"channels": ["a"]}), encoding="utf-8")
            env = {
                "TG_API_ID": "999",
                "TG_API_HASH": "b" * 32,
                "TG_PHONE": "+15550000000",
                "TG_PROXY": "socks5h://127.0.0.1:7897",
                "WXPUSHER_TOKEN": "AT_env",
                "WXPUSHER_UIDS": "UID_1, UID_2",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = load_config(path)
            self.assertEqual(cfg.api_id, 999)
            self.assertEqual(cfg.api_hash, "b" * 32)
            self.assertEqual(cfg.phone, "+15550000000")
            self.assertTrue(cfg.wxpusher.enabled)
            self.assertEqual(cfg.wxpusher.uids, ["UID_1", "UID_2"])
            self.assertEqual(parse_proxy(cfg.proxy)["proxy_type"], "socks5")

    def test_validation_errors(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            Config().validate(require_push=False)
        self.assertIn("api_id", str(ctx.exception))

    def test_parse_proxy(self) -> None:
        http = parse_proxy("http://user:pass@127.0.0.1:7897")
        self.assertEqual(http["proxy_type"], "http")
        self.assertEqual(http["port"], 7897)
        self.assertEqual(http["username"], "user")
        self.assertFalse(http["rdns"])
        self.assertIsNone(parse_proxy(""))
        with self.assertRaises(ConfigError):
            parse_proxy("ftp://127.0.0.1:21")

    def test_normalize_phone(self) -> None:
        self.assertEqual(normalize_phone("13800000000"), "+8613800000000")
        self.assertEqual(normalize_phone("+86 138-0000-0000"), "+8613800000000")
        self.assertEqual(normalize_phone("008613800000000"), "+8613800000000")
        self.assertEqual(normalize_phone("+14155552671"), "+14155552671")
        with self.assertRaises(ConfigError):
            # +86 with too many digits (example value, not a real number).
            normalize_phone("+8612345678901234")
        with self.assertRaises(ConfigError):
            normalize_phone("")


class TextFormatTest(unittest.TestCase):
    def _view(self, **kwargs) -> MessageView:
        base = dict(
            channel="ChinapumpWXC011",
            title="测试频道",
            msg_id=42,
            date_ts=1700000000,
            text="BTC 多单 入场 43000",
            link="https://t.me/ChinapumpWXC011/42",
        )
        base.update(kwargs)
        return MessageView(**base)

    def test_basic(self) -> None:
        note = build_notification(self._view())
        self.assertIn("【测试频道】", note.content)
        self.assertIn("BTC 多单 入场 43000", note.content)
        self.assertIn("https://t.me/ChinapumpWXC011/42", note.content)
        self.assertTrue(note.title)
        self.assertLessEqual(len(note.summary), len("测试频道: ") + 20)

    def test_media_only(self) -> None:
        note = build_notification(self._view(text="", media_label="[图片]"))
        self.assertIn("[图片]", note.content)

    def test_edit_and_delete(self) -> None:
        edit = build_notification(self._view(kind="edit", text="改价 43100"))
        self.assertIn("编辑", edit.content)
        delete = build_notification(self._view(kind="delete", text=""))
        self.assertIn("已被删除", delete.content)

    def test_truncate(self) -> None:
        note = build_notification(self._view(text="x" * 5000))
        self.assertIn("…", note.content)
        self.assertLess(len(note.content), 5000)

    def test_test_notification(self) -> None:
        note = test_notification()
        self.assertIn("测试", note.content)


class StoreTest(unittest.TestCase):
    def test_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            store.set_meta("ch", 123, "频道")
            self.assertTrue(store.advance_seen("ch", 10))
            self.assertFalse(store.advance_seen("ch", 9))
            self.assertTrue(store.advance_pushed("ch", 7))
            store.save()

            loaded = StateStore(path)
            state = loaded.get_state("ch")
            self.assertEqual(state.channel_id, 123)
            self.assertEqual(state.title, "频道")
            self.assertEqual(state.last_seen_id, 10)
            self.assertEqual(state.last_pushed_id, 7)

    def test_corrupt_state_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            store = StateStore(path)
            self.assertEqual(store.get_state("ch").last_seen_id, 0)

    def test_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = MessageArchive(Path(tmp) / "messages")
            archive.append({"date": 1700000000, "msg_id": 1, "text": "a"})
            archive.append({"date": 1700086400, "msg_id": 2, "text": "b"})
            files = sorted((Path(tmp) / "messages").glob("*.jsonl"))
            self.assertEqual(len(files), 2)
            for file in files:
                lines = file.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn("msg_id", json.loads(lines[0]))


class WxPusherTest(unittest.TestCase):
    def test_success_payload(self) -> None:
        session = FakeSession(FakeResponse(data={"code": 1000, "success": True}))
        notifier = WxPusherNotifier(
            "AT_test", ["UID_1"], [123], session=session
        )
        notifier.send(test_notification())
        call = session.calls[0]
        self.assertEqual(call["url"], WxPusherNotifier.URL)
        payload = call["json"]
        self.assertEqual(payload["appToken"], "AT_test")
        self.assertEqual(payload["contentType"], 3)
        self.assertEqual(payload["uids"], ["UID_1"])
        self.assertEqual(payload["topicIds"], [123])

    def test_retryable_code(self) -> None:
        session = FakeSession(FakeResponse(data={"code": 1005, "msg": "server"}))
        notifier = WxPusherNotifier("AT_test", ["UID_1"], session=session)
        with self.assertRaises(RetryableNotifyError):
            notifier.send(test_notification())

    def test_permanent_code(self) -> None:
        session = FakeSession(FakeResponse(data={"code": 1002, "msg": "unauth"}))
        notifier = WxPusherNotifier("AT_test", ["UID_1"], session=session)
        with self.assertRaises(PermanentNotifyError):
            notifier.send(test_notification())

    def test_network_error_is_retryable(self) -> None:
        import requests

        class BrokenSession:
            def post(self, *args, **kwargs):
                raise requests.ConnectionError("boom")

        notifier = WxPusherNotifier("AT_test", ["UID_1"], session=BrokenSession())
        with self.assertRaises(RetryableNotifyError):
            notifier.send(test_notification())


class ServerChanTest(unittest.TestCase):
    def test_success_payload(self) -> None:
        session = FakeSession(FakeResponse(data={"code": 0, "message": ""}))
        notifier = ServerChanNotifier("SCT_test", session=session)
        notifier.send(test_notification())
        call = session.calls[0]
        self.assertTrue(call["url"].endswith("/SCT_test.send"))
        self.assertIn("title", call["data"])
        self.assertIn("desp", call["data"])

    def test_failure_is_permanent(self) -> None:
        session = FakeSession(FakeResponse(data={"code": 40001, "message": "quota"}))
        notifier = ServerChanNotifier("SCT_test", session=session)
        with self.assertRaises(PermanentNotifyError):
            notifier.send(test_notification())


class RecordingNotifier:
    name = "recording"

    def __init__(self) -> None:
        self.sent = []

    def send(self, note) -> None:
        self.sent.append(note)


class DeadNotifier:
    name = "dead"

    def send(self, note) -> None:
        raise PermanentNotifyError("bad token")


def _view(msg_id: int = 7) -> MessageView:
    return MessageView(
        channel="ch",
        title="频道",
        msg_id=msg_id,
        date_ts=1700000000,
        text="hello",
        link=f"https://t.me/ch/{msg_id}",
    )


class DispatcherTest(unittest.TestCase):
    def test_delivery_advances_pushed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                store = StateStore(Path(tmp) / "state.json")
                store.advance_seen("ch", 7)
                rec = RecordingNotifier()
                dispatcher = Dispatcher(store, [rec])
                dispatcher.start()
                done = []
                await dispatcher.enqueue(_view(), "ch", on_done=lambda: done.append(1))
                await dispatcher.wait_idle()
                await dispatcher.stop()
                return store, rec, done

            store, rec, done = asyncio.run(scenario())
            self.assertEqual(len(rec.sent), 1)
            self.assertEqual(store.get_state("ch").last_pushed_id, 7)
            self.assertEqual(done, [1])

    def test_dry_run_does_not_use_notifiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                store = StateStore(Path(tmp) / "state.json")
                store.advance_seen("ch", 9)
                dispatcher = Dispatcher(store, [], dry_run=True)
                await dispatcher.enqueue(_view(9), "ch")
                return store

            store = asyncio.run(scenario())
            self.assertEqual(store.get_state("ch").last_pushed_id, 9)

    def test_all_notifiers_dead_stops_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            async def scenario():
                store = StateStore(Path(tmp) / "state.json")
                dispatcher = Dispatcher(store, [DeadNotifier()])
                dispatcher.start()
                await dispatcher.enqueue(_view(), "ch")
                with self.assertRaises(RuntimeError):
                    await dispatcher._task

            asyncio.run(scenario())


class WatcherTest(unittest.TestCase):
    """Exercise dedup/state logic with duck-typed Telegram objects."""

    class HoldingDispatcher:
        def __init__(self) -> None:
            self.views = []
            self.dones = []

        async def enqueue(self, view, username, on_done=None) -> None:
            self.views.append(view)
            self.dones.append(on_done)

    def test_accept_dedup_and_pushed_advance(self) -> None:
        from datetime import datetime
        from types import SimpleNamespace

        import tgwatch

        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = StateStore(Path(tmp) / "state.json")
                archive = MessageArchive(Path(tmp) / "messages")
                dispatcher = WatcherTest.HoldingDispatcher()
                watcher = tgwatch.ChannelWatcher(
                    None, Config(channels=["ch"]), store, archive, dispatcher
                )
                ref = tgwatch.ChannelRef(
                    username="ch",
                    entity=SimpleNamespace(id=123, title="频道"),
                )
                watcher._locks["ch"] = asyncio.Lock()

                now = datetime.now()
                msg1 = SimpleNamespace(id=1, date=now, message="hello")
                msg2 = SimpleNamespace(id=2, date=now, message="world")

                await watcher._accept(ref, msg1)
                await watcher._accept(ref, msg1)  # still inflight: no duplicate
                self.assertEqual(len(dispatcher.views), 1)
                self.assertEqual(store.get_state("ch").last_seen_id, 1)

                store.advance_pushed("ch", 1)
                dispatcher.dones[0]()
                await watcher._accept(ref, msg1)  # already pushed: skip
                self.assertEqual(len(dispatcher.views), 1)

                await watcher._accept(ref, msg2)
                self.assertEqual(len(dispatcher.views), 2)
                self.assertEqual(store.get_state("ch").last_seen_id, 2)

                files = list((Path(tmp) / "messages").glob("*.jsonl"))
                self.assertEqual(len(files), 1)
                self.assertEqual(len(files[0].read_text(encoding="utf-8").splitlines()), 2)

        asyncio.run(scenario())

    def test_baseline_sets_state_without_pushing(self) -> None:
        from datetime import datetime
        from types import SimpleNamespace

        from telethon.tl.types import Message, PeerChannel

        import tgwatch

        class FakeClient:
            async def get_messages(self, entity, limit=1):
                return [
                    Message(
                        id=100,
                        peer_id=PeerChannel(123),
                        date=datetime.now(),
                        message="old",
                    )
                ]

        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = StateStore(Path(tmp) / "state.json")
                archive = MessageArchive(Path(tmp) / "messages")
                dispatcher = WatcherTest.HoldingDispatcher()
                cfg = Config(channels=["ch"], initial_backfill=0)
                watcher = tgwatch.ChannelWatcher(
                    FakeClient(), cfg, store, archive, dispatcher
                )
                ref = tgwatch.ChannelRef(
                    username="ch", entity=SimpleNamespace(id=123, title="频道")
                )
                await watcher._init_baseline(ref)
                state = store.get_state("ch")
                self.assertEqual(state.last_seen_id, 100)
                self.assertEqual(state.last_pushed_id, 100)
                self.assertEqual(dispatcher.views, [])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)
