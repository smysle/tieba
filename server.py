#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧工具箱统一启动入口（查档 / 工坊 / 抽奖公证 / 瓜田雷达 / 提醒监控）。

自动识别开发仓库目录结构（含 吃瓜雷达/ 子目录）与扁平部署目录（如 /opt/guatan/），
并完整委托给 app.main() 统一管理鉴权、非回环监听保护、信号处理与服务生命周期。
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional, Sequence, Tuple

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
RADAR_DIR = os.path.join(REPO_ROOT, "吃瓜雷达")
IS_DEV_CHECKOUT = os.path.isdir(RADAR_DIR)

for _sys_path in (RADAR_DIR if IS_DEV_CHECKOUT else "", REPO_ROOT):
    if _sys_path and _sys_path not in sys.path:
        sys.path.insert(0, _sys_path)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788


def resolve_defaults(
    repo_root: Optional[str] = None,
    db_override: Optional[str] = None,
    results_dir_override: Optional[str] = None,
) -> Tuple[str, str, bool]:
    """计算默认数据库与抽奖结果目录路径，返回 (db_path, results_dir, is_dev_checkout)。"""
    root = os.path.abspath(repo_root or REPO_ROOT)
    radar_dir = os.path.join(root, "吃瓜雷达")
    is_dev = os.path.isdir(radar_dir)

    if db_override:
        db_path = os.path.abspath(db_override)
    elif is_dev:
        db_path = os.path.join(radar_dir, "data", "guatan.db")
    else:
        db_path = os.path.join(root, "data", "guatan.db")

    if results_dir_override:
        results_dir = os.path.abspath(results_dir_override)
    elif is_dev:
        results_dir = os.path.join(root, "results")
    else:
        db_dir = os.path.dirname(db_path) or root
        results_dir = os.path.join(db_dir, "results")

    return db_path, results_dir, is_dev


def build_parser() -> argparse.ArgumentParser:
    default_db, default_results, _ = resolve_defaults()
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="贴吧工具箱统一启动入口（查档 / 工坊 / 抽奖公证 / 瓜田雷达 / 提醒监控）",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 %s）" % DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 %d）" % DEFAULT_PORT)
    # argparse 会再对帮助文本做一次百分号格式化，实际路径参数应保留原值。
    parser.add_argument("--db", default=None,
                        help="SQLite 数据库路径（默认 %s）" % default_db.replace("%", "%%"))
    parser.add_argument("--results-dir", default=None,
                        help="抽奖结果目录（默认 %s）" % default_results.replace("%", "%%"))
    parser.add_argument("--no-monitor", action="store_true", help="只开网页，不自动轮询")
    parser.add_argument("--seed", action="store_true", help="写入演示源")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("--token", default=None, help="访问令牌（也可用 GUATAN_TOKEN 环境变量）")
    parser.add_argument(
        "--insecure-no-auth",
        action="store_true",
        help="允许在非回环地址无令牌启动（不推荐）",
    )
    return parser


def build_forwarded_argv(args: argparse.Namespace, repo_root: Optional[str] = None) -> List[str]:
    """将统一入口参数转换为 app.main() 的参数列表。"""
    db_path, results_dir, _ = resolve_defaults(
        repo_root=repo_root,
        db_override=args.db,
        results_dir_override=args.results_dir,
    )
    forwarded: List[str] = [
        "--host=%s" % args.host,
        "--port=%d" % int(args.port),
        "--db=%s" % db_path,
        "--results-dir=%s" % results_dir,
    ]
    if args.no_monitor:
        forwarded.append("--no-monitor")
    if args.seed:
        forwarded.append("--seed")
    if args.verbose:
        forwarded.append("--verbose")
    if args.token is not None:
        forwarded.append("--token=%s" % args.token)
    if args.insecure_no_auth:
        forwarded.append("--insecure-no-auth")
    return forwarded


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.port < 1 or args.port > 65535:
        sys.stderr.write("错误：--port 必须在 1 到 65535 之间（收到 %d）\n" % args.port)
        return 2
    forwarded = build_forwarded_argv(args)

    import app as radar_app  # noqa: E402

    return int(radar_app.main(forwarded) or 0)


if __name__ == "__main__":
    sys.exit(main())
