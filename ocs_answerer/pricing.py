# -*- coding: utf-8 -*-
"""DeepSeek 峰谷计费。

官方价目（元 / 百万 token，均为**高峰时段**价）：

* 输入（缓存命中）  0.04
* 输入（缓存未命中）  2.00
* 输出              8.00

空闲时段按高峰价的一半。高峰时段为北京时间周一至周五（不含法定节假日）
9:00-12:00、14:00-18:00，其余时间（含周末、节假日全天）为空闲时段。

价格表在 ``config.toml`` 的 ``[pricing]`` 里维护，可给单个模型加覆盖
（换用通义/智谱等其它服务商时，把对应模型写进 ``models`` 即可）：

.. code-block:: toml

    [pricing]
    input_cache_hit = 0.04
    input_cache_miss = 2.0
    output = 8.0

    [pricing.models."deepseek-v4-pro"]
    input_cache_miss = 4.0
    output = 16.0
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any

BEIJING = timezone(timedelta(hours=8))
PEAK_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(9, 0), time(12, 0)),
    (time(14, 0), time(18, 0)),
)


@dataclass(frozen=True)
class Prices:
    """一个模型的高峰单价（元/百万 token）。"""

    input_cache_hit: float = 0.04
    input_cache_miss: float = 2.0
    output: float = 8.0


@dataclass(frozen=True)
class PriceTable:
    """默认价 + 按模型覆盖 + 峰谷规则。"""

    default: Prices = field(default_factory=Prices)
    models: dict[str, Prices] = field(default_factory=dict)
    off_peak_ratio: float = 0.5
    holidays: frozenset[str] = frozenset()
    windows: tuple[tuple[time, time], ...] = PEAK_WINDOWS

    def prices_for(self, model: str = "") -> Prices:
        model = (model or "").strip()
        return self.models.get(model, self.default)

    def is_peak(self, moment: datetime | None = None) -> bool:
        current = (moment or datetime.now(BEIJING)).astimezone(BEIJING)
        if current.weekday() >= 5:  # 周六、周日全天空闲
            return False
        if current.strftime("%Y-%m-%d") in self.holidays:
            return False
        clock = current.time().replace(tzinfo=None)
        return any(start <= clock < end for start, end in self.windows)

    def cost(
        self,
        *,
        hit_tokens: int = 0,
        miss_tokens: int = 0,
        output_tokens: int = 0,
        model: str = "",
        moment: datetime | None = None,
    ) -> float:
        """按调用发生时刻计价（跨峰谷边界的请求也能算准）。"""
        prices = self.prices_for(model)
        ratio = 1.0 if self.is_peak(moment) else self.off_peak_ratio
        return (
            hit_tokens * prices.input_cache_hit
            + miss_tokens * prices.input_cache_miss
            + output_tokens * prices.output
        ) * ratio / 1_000_000


def parse_holidays(raw: str | list[str] | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    items = raw if isinstance(raw, list) else str(raw).replace("，", ",").split(",")
    return frozenset(str(item).strip() for item in items if str(item).strip())


def parse_windows(raw: str | None) -> tuple[tuple[time, time], ...]:
    """解析 ``"09:00-12:00, 14:00-18:00"``；空值或无有效区间时退回 DeepSeek 默认。"""
    if not raw:
        return PEAK_WINDOWS
    windows: list[tuple[time, time]] = []
    for piece in str(raw).replace("，", ",").split(","):
        part = piece.strip()
        if not part or "-" not in part:
            continue
        left, _, right = part.partition("-")
        try:
            start = time.fromisoformat(left.strip())
            end = time.fromisoformat(right.strip())
        except ValueError:
            continue
        if start < end:
            windows.append((start, end))
    return tuple(windows) or PEAK_WINDOWS


def _prices_from(raw: dict[str, Any], fallback: Prices | None = None) -> Prices:
    base = fallback or Prices()
    return Prices(
        input_cache_hit=float(raw.get("input_cache_hit", base.input_cache_hit)),
        input_cache_miss=float(raw.get("input_cache_miss", base.input_cache_miss)),
        output=float(raw.get("output", base.output)),
    )


def from_config(cfg: Any) -> PriceTable | None:
    """读取 ``[pricing]``；``enabled = false`` 时返回 None。"""
    if not bool(cfg.get("pricing.enabled", True)):
        return None

    default = _prices_from(cfg.get("pricing") or {})
    models: dict[str, Prices] = {}
    overrides = cfg.get("pricing.models") or {}
    if isinstance(overrides, dict):
        for name, values in overrides.items():
            if isinstance(values, dict):
                models[str(name)] = _prices_from(values, default)

    return PriceTable(
        default=default,
        models=models,
        off_peak_ratio=float(cfg.get("pricing.off_peak_ratio", 0.5)),
        holidays=parse_holidays(cfg.get("pricing.holidays", "")),
        windows=parse_windows(cfg.get("pricing.peak_windows", "")),
    )


def describe(table: PriceTable) -> str:
    """给自检/状态页用的一句话说明。"""
    prices = table.default
    text = (
        f"命中 {prices.input_cache_hit:g} / 未命中 {prices.input_cache_miss:g} / "
        f"输出 {prices.output:g} 元每百万 token，空闲时段 ×{table.off_peak_ratio:g}"
    )
    if table.models:
        text += f"，另有 {len(table.models)} 个模型单独定价"
    if table.off_peak_ratio == 1:
        text += "（已按平价计价）"
    return text
