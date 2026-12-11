# -*- coding: utf-8 -*-
"""启动后的控制台面板：品牌标识 + 链接 + 实时统计。

日志只写文件，终端交给这个面板；Ctrl+C 退出。
"""

from __future__ import annotations

import shutil
import sys
import time
from typing import Any

from . import __version__
from .report import clip, display_width, pad, render_stats
from .usage import UsageStore

LOGO = """ ██████╗  ██████╗███████╗     █████╗ ██╗     █████╗ ███╗   ██╗███████╗██╗    ██╗███████╗██████╗
██╔═══██╗██╔════╝██╔════╝    ██╔══██╗██║    ██╔══██╗████╗  ██║██╔════╝██║    ██║██╔════╝██╔══██╗
██║   ██║██║     ███████╗    ███████║██║    ███████║██╔██╗ ██║███████╗██║ █╗ ██║█████╗  ██████╔╝
██║   ██║██║     ╚════██║    ██╔══██║██║    ██╔══██║██║╚██╗██║╚════██║██║███╗██║██╔══╝  ██╔══██╗
╚██████╔╝╚██████╗███████║    ██║  ██║██║    ██║  ██║██║ ╚████║███████║╚███╔███╔╝███████╗██║  ██║
╚═════╝  ╚═════╝╚══════╝    ╚═╝  ╚═╝╚═╝    ╚═╝  ╚═╝╚═╝  ╚═══╝╚══════╝ ╚══╝╚══╝ ╚══════╝╚═╝  ╚═╝"""


def format_uptime(seconds: float) -> str:
    total = max(int(seconds), 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def render_frame(
    snapshot: dict[str, Any] | None,
    *,
    urls: dict[str, str],
    log_file: str,
    uptime: str,
    width: int,
    version: str = __version__,
) -> str:
    """把一帧面板渲染成文本，每一行都不超过 width。"""
    lines: list[str] = []
    logo_lines = LOGO.splitlines()
    if all(display_width(line) <= width for line in logo_lines):
        lines.extend(logo_lines)
    else:
        lines.append("OCS ANSWER")

    lines.append("")
    lines.append(clip(f"  本地 AI 题库  v{version}      已运行 {uptime}", width))
    lines.append("")

    labels = list(urls) + (["日志文件"] if log_file else [])
    label_width = max((display_width(label) for label in labels), default=0)
    for label, url in urls.items():
        lines.append(clip(f"  {pad(label, label_width)}   {url}", width))
    if log_file:
        lines.append(clip(f"  {pad('日志文件', label_width)}   {log_file}", width))

    lines.append("")
    lines.append(clip("  " + "─" * max(width - 4, 10), width))
    if snapshot is None:
        lines.append("  统计未开启（server.ip_stats_file 为空）")
    else:
        ips = snapshot.get("ips") or {}
        if ips:
            table = render_stats(
                ips,
                snapshot.get("totals") or {},
                full=True,
                pricing=snapshot.get("pricing") or {},
                width=max(width - 2, 40),
            )
            lines.extend("  " + line for line in table.splitlines())
        else:
            lines.append("  暂无数据（等待答题）")
    lines.append("")
    lines.append(clip("  Ctrl+C 退出", width))
    return "\n".join(lines)


def run_dashboard(
    store: UsageStore | None,
    *,
    urls: dict[str, str],
    log_file: str,
    interval: float = 1.0,
) -> None:
    """每秒重读统计文件并整屏重绘；KeyboardInterrupt 由调用方处理。"""
    started = time.monotonic()
    is_tty = sys.stdout.isatty()
    while True:
        width = shutil.get_terminal_size(fallback=(120, 30)).columns
        snapshot = None
        if store is not None:
            snapshot = UsageStore(store.path, prices=store.prices).snapshot()
        frame = render_frame(
            snapshot,
            urls=urls,
            log_file=log_file,
            uptime=format_uptime(time.monotonic() - started),
            width=width,
        )
        if is_tty:
            sys.stdout.write("\033[2J\033[H")
        print(frame)
        sys.stdout.flush()
        time.sleep(interval)
