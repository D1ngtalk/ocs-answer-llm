# -*- coding: utf-8 -*-
"""按来源 IP 统计调用量、token 与花费。

每次答题请求开始时建一个 :class:`RequestUsage` 放进 contextvar，
模型客户端与题库在同一个线程里累加，请求结束时一次性并入
:class:`UsageStore` 并写入 JSON 文件（默认 ``data/stats/ip_usage.json``）。

花费按每次 API 调用发生的时刻计价（DeepSeek 高峰/空闲价不同），
单价表来自 ``config.toml`` 的 ``[pricing]``，见 :mod:`ocs_answerer.pricing`。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .pricing import BEIJING, PriceTable, from_config as pricing_from_config

log = logging.getLogger("ocs.usage")

STATS_VERSION = 2


@dataclass
class TokenCall:
    """一次真实的模型调用（重试也算一次）。"""

    at: datetime
    model: str = ""
    hit_tokens: int = 0
    miss_tokens: int = 0
    output_tokens: int = 0


@dataclass
class RequestUsage:
    """一次请求内的累加器，只在处理该请求的线程里可见。"""

    ip: str
    cache_hits: int = 0
    model_calls: int = 0
    prompt_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    answered: bool = False
    calls: list[TokenCall] = field(default_factory=list)


_CURRENT: ContextVar[RequestUsage | None] = ContextVar("ocs_request_usage", default=None)


def begin_request(ip: str) -> RequestUsage:
    usage = RequestUsage(ip=(ip or "").strip() or "unknown")
    _CURRENT.set(usage)
    return usage


def end_request() -> None:
    _CURRENT.set(None)


def current() -> RequestUsage | None:
    return _CURRENT.get()


def record_cache_hit() -> None:
    usage = _CURRENT.get()
    if usage is not None:
        usage.cache_hits += 1


def record_model_call() -> None:
    usage = _CURRENT.get()
    if usage is not None:
        usage.model_calls += 1


def record_token_usage(raw: dict[str, Any] | None, *, model: str = "") -> None:
    """累加一次模型调用返回的 usage（重试的每一次都算，和账单一致）。"""
    usage = _CURRENT.get()
    if usage is None or not isinstance(raw, dict):
        return

    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    total = _as_int(raw.get("total_tokens")) or (prompt + completion)

    # DeepSeek 用 prompt_cache_hit_tokens / prompt_cache_miss_tokens，
    # OpenAI 兼容写法是 prompt_tokens_details.cached_tokens；都没有时按全未命中算。
    details = raw.get("prompt_tokens_details")
    hit: int | None = None
    if "prompt_cache_hit_tokens" in raw:
        hit = _as_int(raw.get("prompt_cache_hit_tokens"))
    elif isinstance(details, dict) and "cached_tokens" in details:
        hit = _as_int(details.get("cached_tokens"))
    if hit is None:
        hit = 0
    if prompt:
        hit = min(hit, prompt)

    miss = _as_int(raw.get("prompt_cache_miss_tokens"))
    if not miss:
        miss = max(prompt - hit, 0)

    usage.prompt_tokens += prompt
    usage.cache_hit_tokens += hit
    usage.cache_miss_tokens += miss
    usage.completion_tokens += completion
    usage.total_tokens += total
    usage.calls.append(
        TokenCall(
            at=datetime.now(BEIJING),
            model=(model or "").strip(),
            hit_tokens=hit,
            miss_tokens=miss,
            output_tokens=completion,
        )
    )


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class UsageStore:
    """把每个 IP 的累计量落到一个 JSON 文件里，进程重启后继续累加。"""

    def __init__(self, path: str | Path, prices: PriceTable | None = None) -> None:
        self.path = Path(path)
        self.prices = prices
        self._lock = threading.Lock()
        self._ips: dict[str, dict[str, Any]] = {}
        self._aliases: dict[str, str] = {}
        self._load()

    # -- 读写 ---------------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.warning("统计文件读取失败（将重新累计）：%s", exc)
            return
        aliases = data.get("aliases")
        if isinstance(aliases, dict):
            self._aliases = {
                str(k): str(v).strip() for k, v in aliases.items() if str(v).strip()
            }
        ips = data.get("ips")
        if not isinstance(ips, dict):
            return
        self._ips = {}
        for ip, record in ips.items():
            if not isinstance(record, dict):
                continue
            item = dict(record)
            # 1.9 之前只记了总输入 token，没拆缓存命中：按全未命中回填，
            # 至少让 token 列不为 0（花费仍按 0 显示为「-」，避免给出假金额）。
            if "cache_hit_tokens" not in item and "cache_miss_tokens" not in item:
                prompt = _as_int(item.get("prompt_tokens"))
                if prompt:
                    item["cache_hit_tokens"] = 0
                    item["cache_miss_tokens"] = prompt
            if "cost" not in item:
                item["cost"] = 0.0
                item["legacy"] = True
            self._ips[str(ip)] = item

    def cost_of(self, usage: RequestUsage) -> float:
        """按每次调用的发生时刻与所用模型计价。"""
        if self.prices is None:
            return 0.0
        total = 0.0
        for call in usage.calls:
            total += self.prices.cost(
                hit_tokens=call.hit_tokens,
                miss_tokens=call.miss_tokens,
                output_tokens=call.output_tokens,
                model=call.model,
                moment=call.at,
            )
        return total

    def commit(self, usage: RequestUsage) -> None:
        """并入一次请求的统计并立即落盘。"""
        if usage is None:
            return
        cost = self.cost_of(usage)
        with self._lock:
            record = self._ips.setdefault(
                usage.ip,
                {
                    "requests": 0,
                    "answered": 0,
                    "cache_hits": 0,
                    "model_calls": 0,
                    "prompt_tokens": 0,
                    "cache_hit_tokens": 0,
                    "cache_miss_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost": 0.0,
                    "first_seen": _now(),
                    "last_seen": "",
                },
            )
            record["requests"] = _as_int(record.get("requests")) + 1
            record["answered"] = _as_int(record.get("answered")) + (1 if usage.answered else 0)
            record["cache_hits"] = _as_int(record.get("cache_hits")) + usage.cache_hits
            record["model_calls"] = _as_int(record.get("model_calls")) + usage.model_calls
            record["prompt_tokens"] = _as_int(record.get("prompt_tokens")) + usage.prompt_tokens
            record["cache_hit_tokens"] = (
                _as_int(record.get("cache_hit_tokens")) + usage.cache_hit_tokens
            )
            record["cache_miss_tokens"] = (
                _as_int(record.get("cache_miss_tokens")) + usage.cache_miss_tokens
            )
            record["completion_tokens"] = (
                _as_int(record.get("completion_tokens")) + usage.completion_tokens
            )
            record["total_tokens"] = _as_int(record.get("total_tokens")) + usage.total_tokens
            record["cost"] = round(_as_float(record.get("cost")) + cost, 8)
            record["last_seen"] = _now()
            if not record.get("first_seen"):
                record["first_seen"] = record["last_seen"]
            try:
                self._save_locked()
            except OSError as exc:  # 统计写不了不能影响答题
                log.warning("统计文件写入失败：%s", exc)

    def _save_locked(self) -> None:
        payload = {
            "version": STATS_VERSION,
            "updated": _now(),
            "pricing": self._pricing_info(),
            "aliases": self._aliases,
            "ips": self._ips,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _pricing_info(self) -> dict[str, Any]:
        if self.prices is None:
            return {"enabled": False}
        default = self.prices.default
        return {
            "enabled": True,
            "currency": "CNY",
            "unit": "per_million_tokens",
            "off_peak_ratio": self.prices.off_peak_ratio,
            "default": {
                "input_cache_hit": default.input_cache_hit,
                "input_cache_miss": default.input_cache_miss,
                "output": default.output,
            },
            "models": {
                name: {
                    "input_cache_hit": prices.input_cache_hit,
                    "input_cache_miss": prices.input_cache_miss,
                    "output": prices.output,
                }
                for name, prices in self.prices.models.items()
            },
        }

    # -- 查询 ---------------------------------------------------------------

    @staticmethod
    def _rates(record: dict[str, Any]) -> dict[str, float]:
        """两个命中率：题库缓存命中率、LLM 上下文缓存命中率。"""
        requests = _as_int(record.get("requests"))
        prompt = _as_int(record.get("prompt_tokens"))
        hit_tokens = _as_int(record.get("cache_hit_tokens"))
        miss_tokens = _as_int(record.get("cache_miss_tokens"))
        if not prompt:
            prompt = hit_tokens + miss_tokens
        return {
            # 这部分请求根本没调用模型，直接由本地题库作答
            "bank_hit_rate": round(min(_as_int(record.get("cache_hits")) / requests, 1.0), 4)
            if requests
            else 0.0,
            # 调用模型时，prompt token 里命中服务端上下文缓存的比例
            "api_cache_hit_rate": round(min(hit_tokens / prompt, 1.0), 4) if prompt else 0.0,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            ips = {
                ip: {**record, **self._rates(record), "alias": self._aliases.get(ip, "")}
                for ip, record in self._ips.items()
            }
            aliases = dict(self._aliases)
        totals = {
            key: sum(_as_int(record.get(key)) for record in ips.values())
            for key in (
                "requests",
                "answered",
                "cache_hits",
                "model_calls",
                "prompt_tokens",
                "cache_hit_tokens",
                "cache_miss_tokens",
                "completion_tokens",
                "total_tokens",
            )
        }
        totals["cost"] = round(sum(_as_float(record.get("cost")) for record in ips.values()), 8)
        totals.update(self._rates(totals))
        return {
            "enabled": True,
            "path": str(self.path),
            "pricing": self._pricing_info(),
            "aliases": aliases,
            "totals": totals,
            "ips": dict(
                sorted(
                    ips.items(),
                    key=lambda item: (_as_float(item[1].get("cost")), item[0]),
                    reverse=True,
                )
            ),
        }

    # -- 别名 ---------------------------------------------------------------

    def aliases(self) -> dict[str, str]:
        with self._lock:
            return dict(self._aliases)

    def set_alias(self, ip: str, name: str) -> str:
        """给 IP 起别名；返回空字符串表示成功，否则是错误原因。"""
        ip = (ip or "").strip()
        name = (name or "").strip()
        if not ip:
            return "IP 不能为空"
        if not name:
            return "别名不能为空"
        if len(name) > 32:
            return "别名太长（最多 32 个字符）"
        with self._lock:
            self._aliases[ip] = name
            self._save_locked()
        return ""

    def remove_alias(self, ip: str) -> bool:
        ip = (ip or "").strip()
        with self._lock:
            if ip not in self._aliases:
                return False
            self._aliases.pop(ip)
            self._save_locked()
            return True

    def reset(self, *, keep_aliases: bool = True) -> None:
        """清空计数。别名属于身份信息，默认保留。"""
        with self._lock:
            self._ips = {}
            if not keep_aliases:
                self._aliases = {}
            self._save_locked()


def from_config(cfg: Any) -> UsageStore | None:
    """按 ``server.ip_stats_file`` 创建存储；留空表示不统计。"""
    raw = str(cfg.get("server.ip_stats_file", "") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(cfg.base_dir) / path
    return UsageStore(path, prices=pricing_from_config(cfg))
