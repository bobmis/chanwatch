#!/usr/bin/env python3
"""Download a Telegram channel's recent history to a JSONL sample file.

This is the data source for ``sim_replay.py``.  Run it after ``main.py login``:

    python -m sim.fetch_history --limit 2000

The output format matches what the watcher archives, so the replay parser can
consume it directly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config import ConfigError, load_config  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="导出 Telegram 频道历史消息为 JSONL（供 sim_replay.py 使用）"
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=BASE_DIR / "config.json",
        help="配置文件路径",
    )
    parser.add_argument(
        "--channel",
        default="",
        help="频道用户名；默认取 config.json 的 channels[0]",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=2000,
        help="最多导出最近 N 条消息，默认 2000",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出文件；默认 data/samples/<channel>.jsonl",
    )
    return parser


async def fetch(cfg, channel: str, limit: int, out: Path) -> int:
    from tgwatch import create_client, media_label, resolve_channels
    from telethon.tl.types import Message, MessageService

    client = create_client(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("Telegram 会话未登录。请先运行: python main.py login")
            return 2
        refs = await resolve_channels(client, [channel], join=False)
        ref = refs[0]
        print(f"频道: {ref.title} (@{ref.username}) id={ref.entity.id}")
        print(f"正在拉取最近 {limit} 条消息...")

        messages = []
        async for msg in client.iter_messages(ref.entity, limit=limit, wait_time=2):
            if not isinstance(msg, Message) or isinstance(msg, MessageService):
                continue
            messages.append(msg)
        messages.sort(key=lambda m: m.id)

        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            for msg in messages:
                record = {
                    "id": msg.id,
                    "date": msg.date.isoformat() if msg.date else "",
                    "text": msg.message or "",
                    "media": media_label(msg),
                    "has_photo": bool(getattr(msg, "photo", None)),
                    "grouped_id": getattr(msg, "grouped_id", None),
                    "link": f"https://t.me/{ref.username}/{msg.id}",
                }
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"已写入 {len(messages)} 条消息: {out}")
        return 0
    finally:
        await client.disconnect()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"配置错误: {e}")
        return 2
    channel = (args.channel or (cfg.channels[0] if cfg.channels else "")).strip()
    if not channel:
        print("没有指定频道，且 config.json 的 channels 为空。")
        return 2
    channel = channel.lstrip("@").rstrip("/").split("/")[-1]
    out = args.out or (cfg.data_dir / "samples" / f"{channel}.jsonl")
    try:
        return asyncio.run(fetch(cfg, channel, max(1, args.limit), out))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except Exception as e:
        print(f"拉取失败: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
