# -*- coding: utf-8 -*-
"""命令行入口。

    python main.py                 启动服务（首次运行会引导初始化）
    python main.py setup           重新选择服务商、填写 api_key
    python main.py ask "题目"       本地测一道题
    python main.py config          打印 OCS 题库配置
    python main.py check           自检（配置、模型连通性、题库目录）
    python main.py bank            查看题库
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

# tomllib 是 3.11 才有的标准库，版本不够时给一句人话，而不是一串 ImportError
if sys.version_info < (3, 11):
    sys.stderr.write(
        "需要 Python 3.11 或更高版本，当前是 %s。\n"
        "请从 https://www.python.org/downloads/ 安装新版本后重试。\n" % sys.version.split()[0]
    )
    raise SystemExit(1)

from ocs_answerer.bank import Bank  # noqa: E402
from ocs_answerer.config import Config, ConfigError
from ocs_answerer.llm import LLMClient
from ocs_answerer.log import setup_logging
from ocs_answerer.pricing import describe as describe_pricing
from ocs_answerer.pricing import from_config as pricing_from_config
from ocs_answerer.server import build_ocs_config, serve_forever
from ocs_answerer.setup_wizard import run_wizard
from ocs_answerer.solver import SearchRequest, Solver
from ocs_answerer.usage import UsageStore, from_config as usage_from_config


def _bootstrap(args) -> tuple[Config, Bank, Solver]:
    cfg = Config.load(args.config)
    log_file = str(cfg.get("server.log_file", "") or "")
    if log_file and not Path(log_file).is_absolute():
        log_file = str(cfg.base_dir / log_file)
    setup_logging(str(cfg.get("server.log_level", "INFO")), log_file or None)
    bank = Bank(
        cfg.bank_dir,
        cfg.bank_file,
        fuzzy=bool(cfg.get("bank.fuzzy", True)),
        fuzzy_threshold=float(cfg.get("bank.fuzzy_threshold", 0.92)),
        fuzzy_max_chars=int(cfg.get("bank.fuzzy_max_chars", 800)),
        verify_options=bool(cfg.get("bank.verify_options", True)),
        option_threshold=float(cfg.get("bank.option_threshold", 0.72)),
        update_existing=bool(cfg.get("bank.update_existing", True)),
    )
    count = bank.load()
    solver = Solver(cfg, bank)
    return cfg, bank, solver


def _apply_overrides(cfg: Config, args) -> None:
    if getattr(args, "host", ""):
        cfg.data["server"]["host"] = args.host
    if getattr(args, "port", 0):
        cfg.data["server"]["port"] = args.port


def _needs_api_key(cfg: Config) -> bool:
    """主模型是远程服务、但 api_key 还没填。"""
    try:
        provider = cfg.provider()
    except ConfigError:
        return False
    if provider.api_key:
        return False
    return "127.0.0.1" not in provider.base_url and "localhost" not in provider.base_url


def cmd_serve(args) -> int:
    cfg, bank, solver = _bootstrap(args)
    _apply_overrides(cfg, args)
    problems = cfg.check_ready()
    if problems and _needs_api_key(cfg):
        print("\n检测到 api_key 还没有填写，进入初始化向导…")
        if run_wizard(Path(args.config), force=True):
            cfg, bank, solver = _bootstrap(args)
            _apply_overrides(cfg, args)
            problems = cfg.check_ready()
    if problems:
        print("配置有问题：")
        for item in problems:
            print(f"  - {item}")
        return 1
    serve_forever(cfg, bank, solver)
    return 0


def cmd_ask(args) -> int:
    cfg, bank, solver = _bootstrap(args)
    request = SearchRequest(
        title=args.title,
        options=args.options or "",
        qtype=args.type or "",
        images=[img for img in (args.image or [])],
    )
    answer = solver.solve(request, use_cache=not args.no_cache)
    data = answer.to_dict()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if answer.code == 1 else 1
    print("-" * 56)
    print(f"题目：{request.title[:200] or '（图片题）'}")
    if request.options:
        print(f"选项：\n{request.options}")
    print("-" * 56)
    if answer.code != 1:
        print(f"失败：{answer.msg or '未知原因'}")
        return 1
    print(f"答案：{answer.answer}")
    print(f"字母：{answer.labels}")
    print(f"来源：{answer.source}{'（题库缓存）' if answer.cached else ''}"
          f"{'（已联网）' if answer.search_used else ''}")
    print(f"耗时：{answer.elapsed_ms / 1000:.1f}s")
    if answer.explain:
        print(f"理由：{answer.explain}")
    return 0


def cmd_setup(args) -> int:
    """重新运行初始化向导：选服务商、改模型、换 api_key。"""
    path = Path(args.config)
    ready = run_wizard(path, force=True, verify=not args.skip_test)
    if not ready:
        print("\n配置还不完整，补齐后运行 python main.py 启动服务。")
        return 1
    print("\n下一步：运行 python main.py 启动服务。")
    return 0


def cmd_config(args) -> int:
    cfg = Config.load(args.config)
    data = build_ocs_config(cfg.public_url)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"已写入 {args.output}")
    print(text)
    return 0


def cmd_check(args) -> int:
    cfg, bank, solver = _bootstrap(args)
    ok = True
    print("=" * 56)
    print(f"配置文件：{cfg.path}")
    problems = cfg.check_ready()
    if problems:
        ok = False
        for item in problems:
            print(f"[配置] [!!] {item}")
    else:
        provider = cfg.provider()
        print(f"[配置] [OK] 服务商 {provider.name}，模型 {provider.model}，密钥 {'已填写' if provider.api_key else '未填写'}")
        print(f"[配置] [OK] 思考模式：{LLMClient(provider).thinking_summary()}")
        vision = cfg.vision_provider()
        if vision:
            print(f"[配置] [OK] 识图模型 {vision.name} / {vision.model}")
        else:
            print("[配置] [--] 未配置识图模型，图片题会退化为纯文本作答")

    print(f"[题库] [OK] {bank.stats()['entries']} 条，目录 {cfg.bank_dir}")
    try:
        cfg.bank_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.bank_dir / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print("[题库] [OK] 目录可写")
    except OSError as exc:
        ok = False
        print(f"[题库] [!!] 目录不可写：{exc}")

    print(f"[搜索] {'[OK] 已开启：' + '、'.join(solver.search.providers) if solver.search.available() else '[--] 未开启'}")

    prices = pricing_from_config(cfg)
    if prices is None:
        print("[计价] [--] 未启用（[pricing] enabled = false）")
    else:
        print(f"[计价] [OK] {describe_pricing(prices)}")

    try:
        reply = solver.llm.ping(timeout=30)
        print(f"[模型] [OK] 连通，回复：{reply[:30]}")
    except Exception as exc:
        ok = False
        print(f"[模型] [!!] 调用失败：{exc}")

    print(f"[服务] 监听 {cfg.public_url}")
    print("=" * 56)
    return 0 if ok else 1


def cmd_bank(args) -> int:
    cfg, bank, _ = _bootstrap(args)

    if args.forget:
        found = bank.forget(args.forget, dry_run=True)
        if not found:
            print(f"没有匹配「{args.forget}」的条目。")
            return 0
        print(f"匹配到 {len(found)} 条：")
        for entry in found[:50]:
            print(f"  - {entry.question[:60]}  →  {entry.answer_labels or entry.answer_text}  ({entry.updated or '未知时间'})")
        if len(found) > 50:
            print(f"  ... 另有 {len(found) - 50} 条")
        if not args.yes:
            print("\n以上仅为预览。删除后这些题会重新问模型。")
            print("确认删除请加 --yes（自动备份 .bak）。")
            return 0
        bank.forget(args.forget, dry_run=False)
        print(f"\n已删除 {len(found)} 条，原文件已备份为同目录下的 .bak 文件。")
        return 0

    if args.merge_image_entries:
        found = bank.merge_image_entries(dry_run=True)
        if not found:
            print(f"题库共 {bank.stats()['entries']} 条，没有可合并的重复图片条目。")
            return 0
        print(f"找到 {len(found)} 条可合并的重复图片条目（同题干 + 同题型 + 同图片 URL）：")
        for entry in found[:50]:
            print(f"  - {entry.question[:60]}  ({entry.updated or '未知时间'})")
        if len(found) > 50:
            print(f"  ... 另有 {len(found) - 50} 条")
        if not args.yes:
            print("\n以上仅为预览。合并后每题只保留一条，原文件会自动备份为 .bak。")
            print("确认合并请加 --yes。")
            return 0
        bank.merge_image_entries(dry_run=False)
        print(f"\n已合并 {len(found)} 条，原文件已备份为同目录下的 .bak 文件。")
        return 0

    if args.purge_stale:
        found = bank.purge_stale(dry_run=True)
        if not found:
            print(f"题库共 {bank.stats()['entries']} 条，没有需要清理的无效条目。")
            return 0
        print(f"题库共 {bank.stats()['entries']} 条，其中 {len(found)} 条是旧版本留下的无效条目：")
        for entry in found[:50]:
            reason = bank.stale_reason(entry) or "未知"
            print(f"  - [{reason}] {entry.question[:60]}  ({entry.updated or '未知时间'})")
        if len(found) > 50:
            print(f"  ... 另有 {len(found) - 50} 条")
        if not args.yes:
            print("\n以上仅为预览。这些条目的缓存键或字母答案不可靠，命中会答错。")
            print("确认删除请加 --yes（删除前会自动在同目录生成 .bak 备份）。")
            return 0
        bank.purge_stale(dry_run=False)
        print(f"\n已删除 {len(found)} 条，原文件已备份为同目录下的 .bak 文件。")
        return 0

    entries = bank.search(args.query or "", limit=args.limit)
    print(f"题库共 {bank.stats()['entries']} 条，显示 {len(entries)} 条：")
    for entry in entries:
        print("-" * 56)
        print(f"题目：{entry.question[:120]}")
        print(f"答案：{entry.answer_labels}  →  {entry.answer_text[:100]}")
        print(f"来源：{entry.source}  更新：{entry.updated}")
    return 0


def _pad(text: str, width: int, right: bool = False) -> str:
    """按终端显示宽度补空格：中文占两列，直接用 len() 会错位。"""
    shown = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))
    space = " " * max(width - shown, 0)
    return space + str(text) if right else str(text) + space


def _short_time(value: str) -> str:
    """最后调用时间：今年省略年份（12-11 20:27），跨年才显示完整日期。"""
    text = str(value or "")
    if len(text) >= 16 and text.startswith(str(datetime.now().year)):
        return text[5:16]
    return text[:16]


def _display_width(text: str) -> int:
    """终端显示宽度：中文占两列。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))


def _clip(text: str, width: int) -> str:
    """按终端显示宽度截断，超出部分用省略号；放得下就原样返回。"""
    text = str(text or "")
    if not text or _display_width(text) <= width:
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


def _pack_segments(segments: list[str], width: int, indent: str = "  ") -> list[str]:
    """把若干「标签 值」片段按宽度贪心折行。"""
    lines: list[str] = []
    current = ""
    limit = max(width - _display_width(indent), 20)
    for segment in segments:
        candidate = f"{current}   {segment}" if current else segment
        if _display_width(candidate) <= limit:
            current = candidate
            continue
        if current:
            lines.append(indent + current)
        current = segment
    if current:
        lines.append(indent + current)
    return lines or [indent]


def _render_card(ips: dict[str, dict], totals: dict, *, pricing: dict, width: int) -> str:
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
        return [_clip(title, width), *_pack_segments(segments, width)]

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


def _render_stats(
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
        ("最后调用", 8, 16, False, lambda ip, r: _short_time(r.get("last_seen", ""))),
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
            widest = max([_display_width(name), *(_display_width(item) for item in values)])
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
            return _render_card(ips, totals, pricing=pricing, width=width)

    gaps = [" "] * (len(columns) - 1)
    if gaps:
        gaps[-1] = "  "

    def line(record_or_ip: str, record: dict) -> str:
        parts: list[str] = []
        for index, (_name, col_width, right, value_fn) in enumerate(columns):
            value = value_fn(record_or_ip, record)
            if not right:
                value = _clip(value, col_width)
            parts.append(_pad(value, col_width, right))
            if index < len(gaps):
                parts.append(gaps[index])
        return "".join(parts).rstrip()

    header = "".join(
        _pad(name, col_width, right) + (gaps[index] if index < len(gaps) else "")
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


def _watch_stats(store: UsageStore, interval: float = 1.0) -> None:
    """每秒重读统计文件并整屏重绘，Ctrl+C 退出。"""
    try:
        while True:
            snapshot = UsageStore(store.path, prices=store.prices).snapshot()
            ips = snapshot["ips"]
            is_tty = sys.stdout.isatty()
            columns = shutil.get_terminal_size(fallback=(120, 30)).columns
            if is_tty:
                sys.stdout.write("\033[2J\033[H")
            title = f"实时统计（每 {interval:g} 秒刷新，Ctrl+C 退出）"
            print(_clip(title, columns) if columns else title)
            if ips:
                print(_render_stats(ips, snapshot["totals"], full=True,
                                    pricing=snapshot.get("pricing") or {}, width=columns))
            else:
                print("暂无数据")
            print(f"\n统计文件：{store.path}")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止刷新")


def cmd_stats(args) -> int:
    """按来源 IP 查看调用量、缓存命中与 token 消耗。"""
    cfg = Config.load(args.config)
    store = usage_from_config(cfg)
    if store is None:
        print("[统计] 未开启：在 config.toml 的 [server] 里填写 ip_stats_file 即可")
        return 0
    if args.reset:
        store.reset()
        print(f"[统计] 已清空，文件：{store.path}")
        return 0

    if getattr(args, "rt", False):
        _watch_stats(store)
        return 0

    snapshot = store.snapshot()
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0

    ips = snapshot["ips"]
    if not ips:
        print(f"[统计] 暂无数据（{store.path}）")
        return 0

    text = _render_stats(ips, snapshot["totals"], full=args.full, pricing=snapshot.get("pricing") or {})
    print(text)
    if not args.full:
        print("\n[提示] 加 --full 可查看缓存命中、模型调用次数与 token 明细。")
    print(f"\n统计文件：{store.path}")
    return 0


def cmd_alias(args) -> int:
    """为来源 IP 设置/查看/删除别名（存在 ip_usage.json 里）。"""
    cfg = Config.load(args.config)
    store = usage_from_config(cfg)
    if store is None:
        print("[别名] 未开启统计：需要在 [server] 里设置 ip_stats_file")
        return 0

    ip = (args.ip or "").strip()
    name = (args.name or "").strip()
    aliases = store.aliases()

    if not ip:
        if not aliases:
            print("[别名] 还没有别名。用法：python main.py alias 192.168.1.5 客厅电脑")
            return 0
        width = max(len(item) for item in aliases)
        for key in sorted(aliases):
            print(f"{key:<{width}}  {aliases[key]}")
        return 0

    if args.remove:
        print(f"[别名] 已删除 {ip} 的别名" if store.remove_alias(ip) else f"[别名] {ip} 没有别名")
        return 0

    if not name:
        if ip in aliases:
            print(f"{ip}  {aliases[ip]}")
        else:
            print(f"[别名] {ip} 还没有别名")
        return 0

    error = store.set_alias(ip, name)
    if error:
        print(f"[别名] {error}")
        return 1
    print(f"[别名] {ip}  {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ocs-answer-llm",
        description="本地运行的 OCS AI 题库（大模型 + 识图 + 联网 + Markdown 缓存）",
    )
    parser.add_argument("-c", "--config", default="config.toml", help="配置文件路径（默认 config.toml）")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="启动 HTTP 服务（默认命令）")
    serve.add_argument("--host", default="", help="监听地址")
    serve.add_argument("--port", type=int, default=0, help="监听端口")
    serve.set_defaults(func=cmd_serve)

    ask = sub.add_parser("ask", help="命令行直接问一道题")
    ask.add_argument("title", help="题干")
    ask.add_argument("-o", "--options", default="", help="选项，多行用 \\n 分隔")
    ask.add_argument("-t", "--type", default="", help="题目类型：single/multiple/judgement/completion")
    ask.add_argument("-i", "--image", action="append", default=[], help="图片地址或本地路径，可重复")
    ask.add_argument("--no-cache", action="store_true", help="忽略题库缓存，强制问模型")
    ask.add_argument("--json", action="store_true", help="以 JSON 输出")
    ask.set_defaults(func=cmd_ask)

    config = sub.add_parser("config", help="输出 OCS 题库配置 JSON")
    config.add_argument("-O", "--output", default="", help="同时写入文件")
    config.set_defaults(func=cmd_config)

    setup = sub.add_parser("setup", help="重新选择服务商、填写 api_key（首次运行会自动调用）")
    setup.add_argument("--skip-test", action="store_true", help="跳过连通性测试")
    setup.set_defaults(func=cmd_setup)

    check = sub.add_parser("check", help="自检配置与连通性")
    check.set_defaults(func=cmd_check)

    alias = sub.add_parser("alias", help="给来源 IP 起别名（写入统计文件）")
    alias.add_argument("ip", nargs="?", default="", help="IP 地址；省略则列出全部别名")
    alias.add_argument("name", nargs="?", default="", help="别名，如「客厅电脑」")
    alias.add_argument("--remove", action="store_true", help="删除该 IP 的别名")
    alias.set_defaults(func=cmd_alias)

    stats = sub.add_parser("stats", help="按来源 IP 查看调用量与 token 消耗")
    stats.add_argument("--json", action="store_true", help="以 JSON 输出")
    stats.add_argument("--reset", action="store_true", help="清空统计")
    stats.add_argument("--full", action="store_true", help="显示完整数据（缓存命中、模型调用与 token 明细）")
    stats.add_argument(
        "--rt",
        dest="rt",
        action="store_true",
        help="持续刷新（每秒重绘完整统计，按终端宽度自适应，Ctrl+C 退出）",
    )
    stats.set_defaults(func=cmd_stats)

    bank = sub.add_parser("bank", help="查看题库")
    bank.add_argument("-q", "--query", default="", help="按关键词过滤")
    bank.add_argument("-n", "--limit", type=int, default=20, help="显示条数")
    bank.add_argument(
        "--purge-stale",
        "--purge-images",
        dest="purge_stale",
        action="store_true",
        help="清理旧版本留下的无效条目（图片题无指纹、选项有空项；先预览，加 --yes 才删除）",
    )
    bank.add_argument(
        "--merge-image-entries",
        action="store_true",
        help="合并同题干、同图片 URL 的重复图片条目（先预览，加 --yes 才执行）",
    )
    bank.add_argument(
        "--forget",
        default="",
        metavar="关键词",
        help="按题干关键词删除条目（先预览，加 --yes 才删除）",
    )
    bank.add_argument(
        "--yes",
        action="store_true",
        help="配合 --purge-stale / --forget / --merge-image-entries 真正执行",
    )
    bank.set_defaults(func=cmd_bank)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover - 某些环境不支持
        pass

    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # 直接 `python main.py` 时按 serve 处理，同时保留 -c 等全局参数
        args.command = "serve"
        args.func = cmd_serve
        args.host = ""
        args.port = 0
    try:
        # 首次运行：没有 config.toml 就先走一遍初始化向导，做完继续执行原命令
        if args.command != "setup" and not Path(args.config).exists():
            ready = run_wizard(Path(args.config))
            if not ready and args.command == "serve":
                print("\n配置还没完成：补上 api_key 后再运行 python main.py。")
                return 1
        return int(args.func(args))
    except ConfigError as exc:
        print(f"配置错误：{exc}")
        return 1
    except KeyboardInterrupt:
        print("\n已退出")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
