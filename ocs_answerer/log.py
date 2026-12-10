# -*- coding: utf-8 -*-
"""日志初始化：控制台 + 可选文件。"""

from __future__ import annotations

import contextvars
import logging
import sys
from pathlib import Path

_CONFIGURED = False

# 当前正在处理的请求来自哪台机器。ThreadingHTTPServer 每个请求一个线程，
# 用 contextvar 记录，日志格式里统一带上，不必改每个 log 调用。
_CLIENT_IP: contextvars.ContextVar[str] = contextvars.ContextVar("ocs_client_ip", default="")


def set_client_ip(ip: str):
    """标记当前上下文的请求来源 IP，返回可用于恢复的 token。"""
    return _CLIENT_IP.set((ip or "").strip())


def reset_client_ip(token) -> None:
    try:
        _CLIENT_IP.reset(token)
    except (ValueError, LookupError):  # 跨线程/未设置时忽略，不能影响请求
        pass


class ClientIpFormatter(logging.Formatter):
    """把请求来源 IP 插在日志行最前面；非请求上下文则保持原样。"""

    def format(self, record: logging.LogRecord) -> str:
        ip = _CLIENT_IP.get()
        record.client_ip = f"[{ip}] " if ip else ""
        return super().format(record)


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    logger = logging.getLogger("ocs")
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.propagate = False

    formatter = ClientIpFormatter("%(asctime)s %(levelname)-5s %(client_ip)s%(message)s", "%H:%M:%S")

    console = logging.StreamHandler(stream=sys.stdout)
    console.setFormatter(formatter)
    logger.addHandler(console)

    if log_file:
        try:
            path = Path(log_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(path, encoding="utf-8")
            handler.setFormatter(
                ClientIpFormatter("%(asctime)s %(levelname)-5s %(client_ip)s%(name)s %(message)s")
            )
            logger.addHandler(handler)
        except OSError as exc:  # 日志文件写不了不影响主流程
            logger.warning("无法写入日志文件 %s：%s", log_file, exc)

    # 第三方库降噪
    logging.getLogger("urllib3").setLevel(logging.WARNING)
