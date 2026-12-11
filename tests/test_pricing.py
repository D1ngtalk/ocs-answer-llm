# -*- coding: utf-8 -*-
"""价格表与峰谷规则测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocs_answerer.config import Config  # noqa: E402
from ocs_answerer.pricing import (  # noqa: E402
    BEIJING,
    PriceTable,
    Prices,
    from_config,
    parse_windows,
)


def bj(*args) -> datetime:
    return datetime(*args, tzinfo=BEIJING)


class PeakRuleTest(unittest.TestCase):
    def tearDown(self):
        pass

    def test_weekday_windows(self):
        table = PriceTable()  # 2026-12-11 是周五
        self.assertTrue(table.is_peak(bj(2026, 12, 11, 9, 0)))
        self.assertTrue(table.is_peak(bj(2026, 12, 11, 11, 59)))
        self.assertFalse(table.is_peak(bj(2026, 12, 11, 12, 0)), "12:00 起算空闲")
        self.assertFalse(table.is_peak(bj(2026, 12, 11, 13, 30)))
        self.assertTrue(table.is_peak(bj(2026, 12, 11, 14, 0)))
        self.assertTrue(table.is_peak(bj(2026, 12, 11, 17, 59)))
        self.assertFalse(table.is_peak(bj(2026, 12, 11, 18, 0)), "18:00 起算空闲")

    def test_weekend_and_holiday(self):
        table = PriceTable()
        self.assertFalse(table.is_peak(bj(2026, 12, 12, 10, 0)), "周六全天空闲")
        self.assertFalse(table.is_peak(bj(2026, 12, 13, 15, 0)), "周日全天空闲")

        holiday = PriceTable(holidays=frozenset({"2026-12-11"}))
        self.assertFalse(holiday.is_peak(bj(2026, 12, 11, 10, 0)), "法定节假日全天空闲")

    def test_custom_windows_and_flat_pricing(self):
        flat = PriceTable(off_peak_ratio=1.0)
        self.assertAlmostEqual(
            flat.cost(miss_tokens=1_000_000, moment=bj(2026, 12, 11, 23, 0)), 2.0
        )
        table = PriceTable(windows=parse_windows("00:00-23:59"), off_peak_ratio=1.0)
        self.assertTrue(table.is_peak(bj(2026, 12, 14, 3, 0)), "自定义窗口应覆盖默认（周一 3:00）")


class CostTest(unittest.TestCase):
    def test_official_prices(self):
        table = PriceTable()
        peak = bj(2026, 12, 11, 10, 0)
        off = bj(2026, 12, 11, 22, 0)

        self.assertAlmostEqual(table.cost(hit_tokens=1_000_000, moment=peak), 0.04)
        self.assertAlmostEqual(table.cost(hit_tokens=1_000_000, moment=off), 0.02)
        self.assertAlmostEqual(table.cost(miss_tokens=1_000_000, moment=peak), 2.0)
        self.assertAlmostEqual(table.cost(miss_tokens=1_000_000, moment=off), 1.0)
        self.assertAlmostEqual(table.cost(output_tokens=1_000_000, moment=peak), 8.0)
        self.assertAlmostEqual(table.cost(output_tokens=1_000_000, moment=off), 4.0)

    def test_mixed_call(self):
        table = PriceTable()
        cost = table.cost(
            hit_tokens=20, miss_tokens=100, output_tokens=30, moment=bj(2026, 12, 11, 10, 0)
        )
        self.assertAlmostEqual(cost, (20 * 0.04 + 100 * 2 + 30 * 8) / 1_000_000)

    def test_per_model_override(self):
        table = PriceTable(
            default=Prices(),
            models={"qwen-plus": Prices(input_cache_hit=0, input_cache_miss=0.8, output=2.0)},
        )
        peak = bj(2026, 12, 11, 10, 0)
        self.assertAlmostEqual(table.cost(miss_tokens=1_000_000, model="qwen-plus", moment=peak), 0.8)
        self.assertAlmostEqual(table.cost(miss_tokens=1_000_000, model="deepseek-flash", moment=peak), 2.0)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.toml"

    def write(self, extra: str) -> None:
        self.path.write_text(
            """
[llm]
provider = "mock"

[llm.providers.mock]
base_url = "http://127.0.0.1:1/v1"
api_key = "k"
model = "mock-model"
"""
            + extra,
            encoding="utf-8",
        )

    def test_defaults_and_override(self):
        self.write(
            """
[pricing]
input_cache_hit = 0.1
input_cache_miss = 3
output = 9
off_peak_ratio = 1.0

[pricing.models."mock-model"]
input_cache_miss = 5
"""
        )
        table = from_config(Config.load(self.path))
        self.assertIsNotNone(table)
        self.assertEqual(table.default.input_cache_hit, 0.1)
        self.assertEqual(table.default.input_cache_miss, 3)
        self.assertEqual(table.off_peak_ratio, 1.0)
        prices = table.prices_for("mock-model")
        self.assertEqual(prices.input_cache_miss, 5)
        self.assertEqual(prices.output, 9, "未写的字段沿用默认价")

    def test_disabled(self):
        self.write("\n[pricing]\nenabled = false\n")
        self.assertIsNone(from_config(Config.load(self.path)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
