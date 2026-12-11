# -*- coding: utf-8 -*-
"""启动后的控制台面板：品牌标识 + 链接 + 实时统计。

日志只写文件，终端交给这个面板；Ctrl+C 退出。
"""

from __future__ import annotations

import shutil
import sys
import time
from typing import Any, Callable

ALT_SCREEN_ON = "\033[?1049h\033[?25l\033[H\033[2J"
ALT_SCREEN_OFF = "\033[?25h\033[?1049l"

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


def enter_fullscreen() -> None:
    """进入备用屏幕并隐藏光标：滚动条不再影响面板，退出时恢复原终端内容。"""
    if sys.stdout.isatty():
        sys.stdout.write(ALT_SCREEN_ON)
        sys.stdout.flush()


def leave_fullscreen() -> None:
    if sys.stdout.isatty():
        sys.stdout.write(ALT_SCREEN_OFF)
        sys.stdout.flush()


def render_frame(
    snapshot: dict[str, Any] | None,
    *,
    urls: dict[str, str],
    log_file: str,
    uptime: str,
    width: int,
    bank_entries: int = 0,
    height: int | None = None,
    version: str = __version__,
) -> str:
    """把一帧面板渲染成文本，每一行都不超过 width。"""
    lines: list[str] = []
    logo_lines = LOGO.splitlines()
    # 窗口太矮时艺术字会挤掉统计，改用单行标识
    logo_fits = all(display_width(line) <= width for line in logo_lines)
    if logo_fits and (height is None or height >= 22):
        lines.extend(logo_lines)
    else:
        lines.append("OCS ANSWER")

    lines.append("")
    lines.append(
        clip(
            f"  本地 AI 题库  v{version}      已运行 {uptime}      题库 {bank_entries} 条",
            width,
        )
    )
    lines.append("")

    show_log = bool(log_file) and (height is None or height >= 16)
    labels = list(urls) + (["日志文件"] if show_log else [])
    label_width = max((display_width(label) for label in labels), default=0)
    for label, url in urls.items():
        lines.append(clip(f"  {pad(label, label_width)}   {url}", width))
    if show_log:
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

    if height and len(lines) > height:
        # 窗口太矮时宁可裁掉底部，也不让整屏滚动（滚动会破坏刷新观感）
        keep = max(height - 1, 1)
        lines = lines[:keep]
        lines.append(clip("  … 内容超出窗口高度，请放大窗口或减少 IP 数量", width))
    return "\n".join(lines)


def run_dashboard(
    store: UsageStore | None,
    *,
    urls: dict[str, str],
    log_file: str,
    bank_entries: Callable[[], int] | None = None,
    interval: float = 1.0,
) -> None:
    """每秒重读统计文件并整屏重绘；KeyboardInterrupt 由调用方处理。"""
    started = time.monotonic()
    is_tty = sys.stdout.isatty()
    enter_fullscreen()
    try:
        while True:
            size = shutil.get_terminal_size(fallback=(120, 30))
            snapshot = None
            if store is not None:
                snapshot = UsageStore(store.path, prices=store.prices).snapshot()
            frame = render_frame(
                snapshot,
                urls=urls,
                log_file=log_file,
                uptime=format_uptime(time.monotonic() - started),
                width=size.columns,
                height=size.lines,
                bank_entries=bank_entries() if bank_entries else 0,
            )
            if is_tty:
                sys.stdout.write("\033[H\033[2J")
            print(frame)
            sys.stdout.flush()
            time.sleep(interval)
    finally:
        leave_fullscreen()
