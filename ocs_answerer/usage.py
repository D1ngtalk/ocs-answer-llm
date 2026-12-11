# -*- coding: utf-8 -*-
"""按来源 IP 统计调用量与 token 消耗。

每次答题请求开始时建一个 :class:`RequestUsage` 放进 contextvar，
模型客户端与题库在同一个线程里累加，请求结束时一次性并入
:class:`UsageStore` 并写入 JSON 文件（默认 ``data/stats/ip_usage.json``）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("ocs.usage")

STATS_VERSION = 1


@dataclass
class RequestUsage:
    """一次请求内的累加器，只在处理该请求的线程里可见。"""

    ip: str
    cache_hits: int = 0
    model_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    answered: bool = False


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


def record_token_usage(raw: dict[str, Any] | None) -> None:
    """累加一次模型调用返回的 usage（重试的每一次都算，和账单一致）。"""
    usage = _CURRENT.get()
    if usage is None or not isinstance(raw, dict):
        return
    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    total = _as_int(raw.get("total_tokens")) or (prompt + completion)
    usage.prompt_tokens += prompt
    usage.completion_tokens += completion
    usage.total_tokens += total


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class UsageStore:
    """把每个 IP 的累计量落到一个 JSON 文件里，进程重启后继续累加。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ips: dict[str, dict[str, Any]] = {}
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
        ips = data.get("ips")
        if isinstance(ips, dict):
            self._ips = {str(k): dict(v) for k, v in ips.items() if isinstance(v, dict)}

    def commit(self, usage: RequestUsage) -> None:
        """并入一次请求的统计并立即落盘。"""
        if usage is None:
            return
        with self._lock:
            record = self._ips.setdefault(
                usage.ip,
                {
                    "requests": 0,
                    "answered": 0,
                    "cache_hits": 0,
                    "model_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "first_seen": _now(),
                    "last_seen": "",
                },
            )
            record["requests"] = _as_int(record.get("requests")) + 1
            record["answered"] = _as_int(record.get("answered")) + (1 if usage.answered else 0)
            record["cache_hits"] = _as_int(record.get("cache_hits")) + usage.cache_hits
            record["model_calls"] = _as_int(record.get("model_calls")) + usage.model_calls
            record["prompt_tokens"] = _as_int(record.get("prompt_tokens")) + usage.prompt_tokens
            record["completion_tokens"] = (
                _as_int(record.get("completion_tokens")) + usage.completion_tokens
            )
            record["total_tokens"] = _as_int(record.get("total_tokens")) + usage.total_tokens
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
            "ips": self._ips,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- 查询 ---------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            ips = {ip: dict(record) for ip, record in self._ips.items()}
        totals = {
            key: sum(_as_int(record.get(key)) for record in ips.values())
            for key in (
                "requests",
                "answered",
                "cache_hits",
                "model_calls",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            )
        }
        return {
            "enabled": True,
            "path": str(self.path),
            "totals": totals,
            "ips": dict(
                sorted(
                    ips.items(),
                    key=lambda item: (_as_int(item[1].get("total_tokens")), item[0]),
                    reverse=True,
                )
            ),
        }

    def reset(self) -> None:
        with self._lock:
            self._ips = {}
            self._save_locked()


def from_config(cfg: Any) -> UsageStore | None:
    """按 ``server.ip_stats_file`` 创建存储；留空表示不统计。"""
    raw = str(cfg.get("server.ip_stats_file", "") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(cfg.base_dir) / path
    return UsageStore(path)
