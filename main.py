"""chanwatch -- track Telegram channels and push new messages to WeChat.

Usage:
    python main.py check
    python main.py login
    python main.py test-push
    python main.py run [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import Config, ConfigError, load_config, mask_secret
from notify import PermanentNotifyError, RetryableNotifyError, build_notifiers
from textfmt import test_notification

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"

log = logging.getLogger("chanwatch")


def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("chanwatch")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        data_dir / "chanwatch.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    logging.getLogger("telethon").setLevel(logging.WARNING)


def print_config_summary(cfg: Config) -> None:
    print(f"数据目录: {cfg.data_dir}")
    print(f"api_id: {cfg.api_id or '(未配置)'}")
    print(f"api_hash: {mask_secret(cfg.api_hash)}")
    print(f"手机号: {cfg.phone or '(未配置)'}")
    print(f"代理: {cfg.proxy or '(直连)'}")
    print(f"频道: {', '.join(cfg.channels) if cfg.channels else '(未配置)'}")
    print(
        f"轮询间隔: {cfg.poll_interval_sec}s，"
        f"首跑补发: {cfg.initial_backfill} 条，"
        f"推送编辑/删除: {cfg.push_edits}/{cfg.push_deletes}"
    )
    enabled = cfg.enabled_notifiers()
    print(f"推送渠道: {', '.join(enabled) if enabled else '(未启用)'}")
    if cfg.simulation.enabled:
        print(
            "实时模拟: 开启，"
            f"{cfg.simulation.margin:g}U/单，杠杆 {cfg.simulation.leverage}x"
            f"（上限 {cfg.simulation.max_leverage or '无'}），"
            f"模式 {','.join(cfg.simulation.modes)}"
        )
    else:
        print("实时模拟: 关闭")
    print(f"会话文件: {cfg.session_path} ({'存在' if cfg.session_path.exists() else '不存在'})")


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg.data_dir)
    print_config_summary(cfg)

    problems: list[str] = []
    try:
        cfg.validate(require_push=False)
    except ConfigError as e:
        problems.append(str(e))
    if problems:
        print("\n配置问题:")
        for item in problems:
            print(item)

    if not cfg.enabled_notifiers():
        print("\n提示: 尚未启用推送渠道。正式 run 之前请配置 WxPusher 或 Server酱。")

    if problems:
        return 2

    try:
        import tgwatch
    except ImportError as e:
        print(f"\n无法导入 Telethon: {e}")
        print("请先运行: python -m pip install -r requirements.txt")
        return 2

    print("\n正在连接 Telegram 检查会话与频道（不会发送消息）...")
    try:
        asyncio.run(tgwatch.check(cfg))
    except Exception as e:
        print(f"\n检查失败: {describe_exception(e)}")
        return 1
    print("\n检查完成。")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg.data_dir)
    try:
        cfg.validate(require_push=False)
    except ConfigError as e:
        print("配置不完整，无法登录：")
        print(e)
        print("\n请先在 https://my.telegram.org 申请 api_id/api_hash 并填入 config.json。")
        return 2

    import tgwatch

    try:
        asyncio.run(tgwatch.login(cfg))
    except ConfigError as e:
        print(f"\n配置错误: {e}")
        return 2
    except Exception as e:
        print(f"\n登录失败: {describe_exception(e)}")
        return 1
    print("\n登录完成，会话已保存。接下来可以运行: python main.py test-push")
    return 0


def cmd_test_push(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg.data_dir)
    try:
        cfg.validate(require_push=True)
    except ConfigError as e:
        print("推送配置不完整：")
        print(e)
        return 2

    notifiers = build_notifiers(cfg)
    if not notifiers:
        print("没有启用的推送渠道。")
        return 2

    note = test_notification()
    failed = 0
    for notifier in notifiers:
        try:
            notifier.send(note)
        except (PermanentNotifyError, RetryableNotifyError) as e:
            failed += 1
            print(f"[失败] {notifier.name}: {e}")
        except Exception as e:  # pragma: no cover - defensive
            failed += 1
            print(f"[失败] {notifier.name}: {type(e).__name__}: {e}")
        else:
            print(f"[成功] {notifier.name}: 测试消息已发送，请查看微信。")

    return 1 if failed else 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    setup_logging(cfg.data_dir)
    try:
        cfg.validate(require_push=not args.dry_run)
    except ConfigError as e:
        print("配置不完整，无法启动：")
        print(e)
        return 2

    import tgwatch

    try:
        asyncio.run(
            tgwatch.run(
                cfg,
                dry_run=args.dry_run,
                simulate=not args.no_sim,
            )
        )
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0
    except Exception as e:
        print(f"\n运行失败: {describe_exception(e)}")
        return 1
    return 0


def describe_exception(exc: BaseException) -> str:
    """Flatten ExceptionGroup raised by asyncio.TaskGroup."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(describe_exception(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chanwatch",
        description="监听 Telegram 频道新消息并实时推送到微信（WxPusher / Server酱）。",
    )
    config_help = f"配置文件路径（默认: {DEFAULT_CONFIG}）"
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=config_help,
    )
    # Also accept -c after the subcommand, e.g. `main.py check -c x.json`.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help=config_help,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "check", parents=[common], help="检查配置、代理、Telegram 会话与频道解析"
    )
    sub.add_parser(
        "login", parents=[common], help="首次登录 Telegram 并加入频道（保存会话）"
    )
    sub.add_parser(
        "test-push", parents=[common], help="向已启用的推送渠道发送测试消息"
    )
    run = sub.add_parser(
        "run", parents=[common], help="常驻监听并推送新消息"
    )
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印到终端/日志，不推送、不推进 last_pushed",
    )
    run.add_argument(
        "--no-sim",
        action="store_true",
        help="关闭实时模拟（只监听/推送消息）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "check": cmd_check,
        "login": cmd_login,
        "test-push": cmd_test_push,
        "run": cmd_run,
    }
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
