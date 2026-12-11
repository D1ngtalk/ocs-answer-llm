# -*- coding: utf-8 -*-
"""统计表格渲染：控制台面板与 stats 命令共用。"""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Any


def pad(text: str, width: int, right: bool = False) -> str:
    """按终端显示宽度补空格：中文占两列，直接用 len() 会错位。"""
    shown = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))
    space = " " * max(width - shown, 0)
    return space + str(text) if right else str(text) + space


def short_time(value: str) -> str:
    """最后调用时间：今年省略年份（12-11 20:27），跨年才显示完整日期。"""
    text = str(value or "")
    if len(text) >= 16 and text.startswith(str(datetime.now().year)):
        return text[5:16]
    return text[:16]


def display_width(text: str) -> int:
    """终端显示宽度：中文占两列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))


def clip(text: str, width: int) -> str:
    """按终端显示宽度截断，超出部分用省略号；放得下就原样返回。"""
    text = str(text or "")
    if not text or display_width(text) <= width:
        return text
    shown = 0
    out: list[str] = []
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if shown + step > width - 1:
            break
        shown += step
        out.append(ch)
    return "".join(out) + "…"


def pack_segments(segments: list[str], width: int, indent: str = "  ") -> list[str]:
    """把若干「标签 值」片段按宽度贪心折行。"""
    lines: list[str] = []
    current = ""
    limit = max(width - display_width(indent), 20)
    for segment in segments:
        candidate = f"{current}   {segment}" if current else segment
        if display_width(candidate) <= limit:
            current = candidate
            continue
        if current:
            lines.append(indent + current)
        current = segment
    if current:
        lines.append(indent + current)
    return lines or [indent]


def render_card(ips: dict[str, dict], totals: dict, *, pricing: dict, width: int) -> str:
    """窄屏用：每个 IP 占一块，指标折行，保证一行不超过终端宽度。"""
    def block(title: str, record: dict) -> list[str]:
        cost = float(record.get("cost") or 0)
        cost_text = "-" if record.get("legacy") and not cost else f"{cost:.4f}"
        segments = [
            f"请求 {record.get('requests', 0)}",
            f"题库 {float(record.get('bank_hit_rate') or 0) * 100:.1f}%",
            f"API {float(record.get('api_cache_hit_rate') or 0) * 100:.1f}%",
            f"花费 {cost_text}",
            f"模型 {record.get('model_calls', 0)}",
            f"命中 {record.get('cache_hits', 0)}",
            f"输入 {record.get('cache_hit_tokens', 0):,}/{record.get('cache_miss_tokens', 0):,}",
            f"输出 {record.get('completion_tokens', 0):,}",
            f"合计 {record.get('total_tokens', 0):,}",
            f"最后 {record.get('last_seen', '') or '-'}",
        ]
        return [clip(title, width), *pack_segments(segments, width)]

    lines: list[str] = []
    for ip, record in ips.items():
        alias = record.get("alias", "")
        title = f"{ip}  {alias}".rstrip()
        lines.extend(block(title, record))
        lines.append("")
    lines.extend(block("合计", totals))
    if not pricing.get("enabled"):
        lines.extend(["", "[提示] 未配置价格表，花费列不计算。"])
    if any(record.get("legacy") and not float(record.get("cost") or 0) for record in ips.values()):
        lines.extend(["", "[说明] 花费为「-」的是 1.9 之前的历史请求，未计价。"])
    return "\n".join(lines)


def render_stats(
    ips: dict[str, dict],
    totals: dict,
    *,
    full: bool,
    pricing: dict,
    width: int | None = None,
) -> str:
    """把统计渲染成表格文本；列宽固定，分隔线按整表宽度生成。

    传了 ``width`` 且表格放不下时，自动切换成逐 IP 分行的窄屏布局。
    """

    def cost_text(record: dict) -> str:
        cost = float(record.get("cost") or 0)
        # 历史数据（1.9 之前）没有计价依据，显示「-」而不是 0，免得误以为免费
        return "-" if record.get("legacy") and not cost else f"{cost:.4f}"

    # 列宽按「表头 + 实际数据」取最小值，避免固定宽度造成大片空白
    specs: list[tuple[str, int, int, bool, Any]] = [
        ("IP", 4, 24, False, lambda ip, r: ip),
        ("别名", 4, 12, False, lambda ip, r: str(r.get("alias", ""))),
        ("请求", 4, 8, True, lambda ip, r: f"{r.get('requests', 0)}"),
    ]
    if full:
        specs += [
            ("缓存", 4, 8, True, lambda ip, r: f"{r.get('cache_hits', 0)}"),
            ("模型", 4, 8, True, lambda ip, r: f"{r.get('model_calls', 0)}"),
            ("命中输入", 6, 12, True, lambda ip, r: f"{r.get('cache_hit_tokens', 0):,}"),
            ("未命中输入", 9, 14, True, lambda ip, r: f"{r.get('cache_miss_tokens', 0):,}"),
            ("输出", 4, 10, True, lambda ip, r: f"{r.get('completion_tokens', 0):,}"),
            ("总Token", 6, 12, True, lambda ip, r: f"{r.get('total_tokens', 0):,}"),
        ]
    specs += [
        ("题库命中率", 6, 10, True, lambda ip, r: f"{float(r.get('bank_hit_rate') or 0) * 100:.1f}%"),
        ("API缓存率", 6, 9, True, lambda ip, r: f"{float(r.get('api_cache_hit_rate') or 0) * 100:.1f}%"),
        ("花费(元)", 8, 11, True, lambda ip, r: cost_text(r)),
        # 精确到分钟就够了；今年省略年份，跨年才显示完整日期
        ("最后调用", 8, 16, False, lambda ip, r: short_time(r.get("last_seen", ""))),
    ]

    # 表头放不下时的缩写版（只缩表头，不动数据）
    short_names = {
        "题库命中率": "题库%",
        "API缓存率": "API%",
    }

    def build(short: bool) -> tuple[list[tuple[str, int, bool, Any]], int]:
        def column_width(name: str, low: int, high: int, value_fn: Any) -> int:
            values = [value_fn(ip, record) for ip, record in ips.items()]
            values.append(value_fn("合计", totals))
            widest = max([display_width(name), *(display_width(item) for item in values)])
            return max(low, min(widest, high))

        cols = [
            (short_names.get(name, name) if short else name,
             column_width(short_names.get(name, name) if short else name, low, high, fn),
             right, fn)
            for name, low, high, right, fn in specs
        ]
        gaps_ = [" "] * (len(cols) - 1)
        if gaps_:
            gaps_[-1] = "  "  # 花费和最后调用之间留点空隙
        total = sum(width for _name, width, _right, _fn in cols) + sum(
            len(gap) for gap in gaps_
        )
        return cols, total

    columns, table_width = build(short=False)
    if width is not None and table_width > width:
        short_columns, short_width = build(short=True)
        if short_width <= width:
            columns, table_width = short_columns, short_width
        else:
            return render_card(ips, totals, pricing=pricing, width=width)

    gaps = [" "] * (len(columns) - 1)
    if gaps:
        gaps[-1] = "  "

    def line(record_or_ip: str, record: dict) -> str:
        parts: list[str] = []
        for index, (_name, col_width, right, value_fn) in enumerate(columns):
            value = value_fn(record_or_ip, record)
            if not right:
                value = clip(value, col_width)
            parts.append(pad(value, col_width, right))
            if index < len(gaps):
                parts.append(gaps[index])
        return "".join(parts).rstrip()

    header = "".join(
        pad(name, col_width, right) + (gaps[index] if index < len(gaps) else "")
        for index, (name, col_width, right, _fn) in enumerate(columns)
    ).rstrip()

    lines = [header, "-" * table_width]
    for ip, record in ips.items():
        lines.append(line(ip, record))
    lines.append("-" * table_width)
    lines.append(line("合计", totals))

    if not pricing.get("enabled"):
        lines.append("")
        lines.append("[提示] 未配置价格表（[pricing] enabled = false），花费列不计算。")
    if any(
        record.get("legacy") and not float(record.get("cost") or 0)
        for record in ips.values()
    ):
        lines.append("")
        lines.append(
            "[说明] 花费为「-」的是 1.9 之前的历史请求：当时没拆缓存命中、也没有单价，"
            "只补回了总输入 token。"
        )
    return "\n".join(lines)
