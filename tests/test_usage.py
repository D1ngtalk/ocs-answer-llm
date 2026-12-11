# -*- coding: utf-8 -*-
"""按 IP 统计调用量与 token 的单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocs_answerer.pricing import BEIJING, PriceTable, Prices  # noqa: E402
from ocs_answerer.usage import (  # noqa: E402
    RequestUsage,
    TokenCall,
    UsageStore,
    begin_request,
    current,
    end_request,
    record_cache_hit,
    record_model_call,
    record_token_usage,
)


class UsageStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "stats" / "ip_usage.json"

    def test_accumulate_persist_and_reload(self):
        store = UsageStore(self.path)
        usage = RequestUsage(ip="192.168.1.5", answered=True)
        usage.cache_hits = 1
        usage.model_calls = 1
        usage.prompt_tokens = 100
        usage.completion_tokens = 20
        usage.total_tokens = 120
        store.commit(usage)

        data = json.loads(self.path.read_text(encoding="utf-8"))
        record = data["ips"]["192.168.1.5"]
        self.assertEqual(record["requests"], 1)
        self.assertEqual(record["answered"], 1)
        self.assertEqual(record["cache_hits"], 1)
        self.assertEqual(record["total_tokens"], 120)

        # 重启后继续累加
        store2 = UsageStore(self.path)
        second = RequestUsage(ip="192.168.1.5", answered=True)
        second.prompt_tokens = 50
        second.completion_tokens = 10
        second.total_tokens = 60
        store2.commit(second)

        snapshot = UsageStore(self.path).snapshot()
        self.assertEqual(snapshot["ips"]["192.168.1.5"]["requests"], 2)
        self.assertEqual(snapshot["ips"]["192.168.1.5"]["total_tokens"], 180)
        self.assertEqual(snapshot["totals"]["total_tokens"], 180)

    def test_separate_ips_and_totals(self):
        store = UsageStore(self.path)
        for ip, tokens in (("10.0.0.1", 100), ("10.0.0.2", 300), ("10.0.0.1", 50)):
            usage = RequestUsage(ip=ip, answered=True)
            usage.total_tokens = tokens
            usage.prompt_tokens = tokens
            store.commit(usage)

        snapshot = store.snapshot()
        self.assertEqual(snapshot["ips"]["10.0.0.1"]["requests"], 2)
        self.assertEqual(snapshot["ips"]["10.0.0.1"]["total_tokens"], 150)
        self.assertEqual(snapshot["ips"]["10.0.0.2"]["total_tokens"], 300)
        self.assertEqual(snapshot["totals"]["requests"], 3)
        self.assertEqual(snapshot["totals"]["total_tokens"], 450)

    def test_reset_and_corrupt_file(self):
        store = UsageStore(self.path)
        usage = RequestUsage(ip="1.2.3.4", answered=True)
        usage.total_tokens = 10
        store.commit(usage)
        store.reset()
        self.assertEqual(store.snapshot()["ips"], {})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["ips"], {})

        self.path.write_text("{ 坏掉的 JSON", encoding="utf-8")
        recovered = UsageStore(self.path)  # 不能抛异常
        self.assertEqual(recovered.snapshot()["ips"], {})


class AliasTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ip_usage.json"

    def test_set_persist_and_remove(self):
        store = UsageStore(self.path)
        self.assertEqual(store.set_alias("192.168.50.77", "客厅电脑"), "")
        self.assertEqual(store.aliases(), {"192.168.50.77": "客厅电脑"})

        reloaded = UsageStore(self.path)
        self.assertEqual(reloaded.aliases()["192.168.50.77"], "客厅电脑")
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8"))["aliases"]["192.168.50.77"],
            "客厅电脑",
            "别名要写在 ip_usage.json 里",
        )

        self.assertTrue(reloaded.remove_alias("192.168.50.77"))
        self.assertFalse(reloaded.remove_alias("192.168.50.77"))
        self.assertEqual(UsageStore(self.path).aliases(), {})

    def test_alias_in_snapshot(self):
        store = UsageStore(self.path)
        store.set_alias("10.0.0.9", "书房")
        store.commit(RequestUsage(ip="10.0.0.9", answered=True))
        snapshot = store.snapshot()
        self.assertEqual(snapshot["ips"]["10.0.0.9"]["alias"], "书房")
        self.assertEqual(snapshot["aliases"], {"10.0.0.9": "书房"})
        store.commit(RequestUsage(ip="10.0.0.10", answered=True))
        self.assertEqual(store.snapshot()["ips"]["10.0.0.10"]["alias"], "")

    def test_reset_keeps_aliases_by_default(self):
        store = UsageStore(self.path)
        store.set_alias("1.2.3.4", "旧手机")
        store.commit(RequestUsage(ip="1.2.3.4", answered=True))
        store.reset()
        self.assertEqual(store.snapshot()["ips"], {})
        self.assertEqual(store.aliases(), {"1.2.3.4": "旧手机"})
        store.reset(keep_aliases=False)
        self.assertEqual(store.aliases(), {})

    def test_validation(self):
        store = UsageStore(self.path)
        self.assertTrue(store.set_alias("", "x"))
        self.assertTrue(store.set_alias("1.2.3.4", "   "))
        self.assertTrue(store.set_alias("1.2.3.4", "x" * 33))
        self.assertEqual(store.set_alias("1.2.3.4", " 正常 "), "")
        self.assertEqual(store.aliases()["1.2.3.4"], "正常")


class StatsCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stats_path = self.root / "ip_usage.json"
        self.config = self.root / "config.toml"
        self.config.write_text(
            f"""
[server]
ip_stats_file = "{self.stats_path.as_posix()}"

[llm]
provider = "mock"

[llm.providers.mock]
base_url = "http://127.0.0.1:1/v1"
api_key = "k"
model = "mock-model"
""",
            encoding="utf-8",
        )
        store = UsageStore(self.stats_path, prices=PriceTable(default=Prices()))
        store.set_alias("192.168.50.77", "客厅电脑")
        usage = RequestUsage(ip="192.168.50.77", answered=True)
        usage.cache_hits = 1
        usage.prompt_tokens = 1000
        usage.cache_hit_tokens = 800
        usage.cache_miss_tokens = 200
        usage.completion_tokens = 100
        usage.total_tokens = 1100
        usage.calls = [
            TokenCall(at=datetime(2026, 12, 11, 10, 0, tzinfo=BEIJING), miss_tokens=200,
                      output_tokens=100, hit_tokens=800)
        ]
        store.commit(usage)

    def run_stats(self, full: bool) -> str:
        import contextlib
        import io
        from types import SimpleNamespace

        import main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main.cmd_stats(
                SimpleNamespace(config=str(self.config), json=False, reset=False, full=full)
            )
        self.assertEqual(code, 0)
        return buf.getvalue()

    def test_default_is_compact(self):
        output = self.run_stats(False)
        for column in ("IP", "别名", "请求", "题库命中率", "API缓存率", "花费(元)"):
            self.assertIn(column, output)
        self.assertIn("客厅电脑", output)
        header = output.splitlines()[0]
        self.assertNotIn("模型调用", header)
        self.assertNotIn("合计Token", header)
        self.assertIn("--full", output, "应提示可以看完整数据")

    def test_full_shows_details(self):
        output = self.run_stats(True)
        for column in ("缓存", "模型", "命中输入", "未命中输入", "输出", "总Token"):
            self.assertIn(column, output)
        self.assertNotIn("--full 可查看", output)
        self.assertIn("1,100", output)
        import main

        header = output.splitlines()[0]
        self.assertLessEqual(main._display_width(header), 111, "完整表要压到常见终端宽度以内")

    def test_separator_matches_rows(self):
        """分隔线要和数据行等宽（中文字符按两列算）。"""
        import main

        output = self.run_stats(True)
        table = [
            line
            for line in output.splitlines()
            if line.startswith("IP ") or line.startswith("-") or "192.168.50.77" in line
        ]
        self.assertTrue(table)
        widths = {main._display_width(line) for line in table if line.startswith("-") or "192.168.50.77" in line}
        self.assertEqual(len(widths), 1, f"分隔线与数据行宽度不一致：{[main._display_width(x) for x in table]}")

    def test_cost_has_gap_before_last_seen(self):
        output = self.run_stats(False)
        self.assertRegex(output, r"\d\.\d{4} {2,}\d{2}-\d{2} \d{2}:\d{2}")

    def test_rt_flag(self):
        import main

        args = main.build_parser().parse_args(["stats", "--rt"])
        self.assertTrue(args.rt)
        self.assertFalse(main.build_parser().parse_args(["stats"]).rt)

    def test_narrow_layout_wraps_without_overflow(self):
        """窄终端下改成逐 IP 分行，任何一行都不能超过终端宽度。"""
        import main

        snapshot = UsageStore(self.stats_path, prices=PriceTable(default=Prices())).snapshot()
        for width in (40, 60, 80):
            text = main._render_stats(
                snapshot["ips"], snapshot["totals"], full=True,
                pricing=snapshot["pricing"], width=width,
            )
            for line in text.splitlines():
                self.assertLessEqual(
                    main._display_width(line), width, f"width={width} 超宽：{line!r}"
                )
            for label in ("请求", "题库", "API", "花费", "模型", "输入", "输出", "合计"):
                self.assertIn(label, text)

    def test_wide_layout_uses_table(self):
        import main

        snapshot = UsageStore(self.stats_path, prices=PriceTable(default=Prices())).snapshot()
        text = main._render_stats(
            snapshot["ips"], snapshot["totals"], full=True,
            pricing=snapshot["pricing"], width=200,
        )
        self.assertIn("最后调用", text)
        self.assertIn("IP ", text)

    def test_reset_keeps_aliases(self):
        import contextlib
        import io
        from types import SimpleNamespace

        import main

        with contextlib.redirect_stdout(io.StringIO()):
            main.cmd_stats(SimpleNamespace(config=str(self.config), json=False, reset=True, full=False))
        self.assertEqual(UsageStore(self.stats_path).aliases(), {"192.168.50.77": "客厅电脑"})


class UsageCostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ip_usage.json"

    def tearDown(self):
        end_request()

    def test_deepseek_cache_fields(self):
        begin_request("10.0.0.1")
        record_token_usage(
            {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
                "prompt_cache_hit_tokens": 80,
                "prompt_cache_miss_tokens": 20,
            },
            model="deepseek-flash",
        )
        usage = current()
        self.assertEqual(usage.cache_hit_tokens, 80)
        self.assertEqual(usage.cache_miss_tokens, 20)
        self.assertEqual(len(usage.calls), 1)
        self.assertEqual(usage.calls[0].model, "deepseek-flash")

    def test_openai_style_cache_field(self):
        begin_request("10.0.0.2")
        record_token_usage(
            {"prompt_tokens": 50, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 40}}
        )
        usage = current()
        self.assertEqual(usage.cache_hit_tokens, 40)
        self.assertEqual(usage.cache_miss_tokens, 10, "缺 miss 字段时按 prompt - hit 推算")

    def test_no_cache_fields_means_all_miss(self):
        begin_request("10.0.0.3")
        record_token_usage({"prompt_tokens": 30, "completion_tokens": 3})
        usage = current()
        self.assertEqual(usage.cache_hit_tokens, 0)
        self.assertEqual(usage.cache_miss_tokens, 30)

    def test_store_cost_by_call_time(self):
        store = UsageStore(self.path, prices=PriceTable(default=Prices()))
        usage = RequestUsage(ip="10.0.0.4", answered=True)
        usage.calls = [
            # 周五 10:00（高峰）
            TokenCall(at=datetime(2026, 12, 11, 10, 0, tzinfo=BEIJING), model="deepseek-flash",
                      miss_tokens=1_000_000),
            # 周五 22:00（空闲，半价）
            TokenCall(at=datetime(2026, 12, 11, 22, 0, tzinfo=BEIJING), model="deepseek-flash",
                      output_tokens=1_000_000),
        ]
        usage.cache_miss_tokens = 1_000_000
        usage.completion_tokens = 1_000_000
        usage.prompt_tokens = 1_000_000
        usage.total_tokens = 2_000_000
        store.commit(usage)

        record = store.snapshot()["ips"]["10.0.0.4"]
        self.assertAlmostEqual(record["cost"], 2.0 + 4.0)
        self.assertAlmostEqual(store.snapshot()["totals"]["cost"], 6.0)

    def test_hit_rates(self):
        store = UsageStore(self.path)
        for _ in range(4):
            store.commit(RequestUsage(ip="10.0.0.9", answered=True))
        # 两次由题库作答、两次调模型；模型的 prompt 里 800/1000 命中上下文缓存
        hit = RequestUsage(ip="10.0.0.9", answered=True)
        hit.cache_hits = 1
        store.commit(hit)
        again = RequestUsage(ip="10.0.0.9", answered=True)
        again.cache_hits = 1
        store.commit(again)
        model = RequestUsage(ip="10.0.0.9", answered=True)
        model.prompt_tokens = 1000
        model.cache_hit_tokens = 800
        model.cache_miss_tokens = 200
        store.commit(model)

        record = store.snapshot()["ips"]["10.0.0.9"]
        self.assertEqual(record["requests"], 7)
        self.assertAlmostEqual(record["bank_hit_rate"], round(2 / 7, 4))
        self.assertAlmostEqual(record["api_cache_hit_rate"], 0.8)

    def test_hit_rates_are_capped(self):
        store = UsageStore(self.path)
        usage = RequestUsage(ip="10.0.0.10", answered=True)
        usage.cache_hits = 5  # 异常数据也不能超过 100%
        usage.prompt_tokens = 100
        usage.cache_hit_tokens = 300
        store.commit(usage)
        record = store.snapshot()["ips"]["10.0.0.10"]
        self.assertEqual(record["bank_hit_rate"], 1.0)
        self.assertEqual(record["api_cache_hit_rate"], 1.0)

    def test_legacy_stats_are_backfilled(self):
        """1.9 之前的统计没有缓存拆分和花费，加载时补回输入 token 并标记 legacy。"""
        self.path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "ips": {
                        "192.168.1.77": {
                            "requests": 3,
                            "answered": 3,
                            "cache_hits": 1,
                            "model_calls": 2,
                            "prompt_tokens": 19774,
                            "completion_tokens": 4767,
                            "total_tokens": 24541,
                            "first_seen": "2026-12-11 19:31:01",
                            "last_seen": "2026-12-11 19:32:31",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        store = UsageStore(self.path, prices=PriceTable(default=Prices()))
        record = store.snapshot()["ips"]["192.168.1.77"]
        self.assertEqual(record["cache_hit_tokens"], 0)
        self.assertEqual(record["cache_miss_tokens"], 19774, "历史总输入按未命中回填")
        self.assertEqual(record["cost"], 0)
        self.assertTrue(record["legacy"])

        # 新请求照常计价，历史标记保留（提示花费不含历史部分）
        usage = RequestUsage(ip="192.168.1.77", answered=True)
        usage.calls = [
            TokenCall(at=datetime(2026, 12, 11, 10, 0, tzinfo=BEIJING), miss_tokens=1_000_000)
        ]
        store.commit(usage)
        record = store.snapshot()["ips"]["192.168.1.77"]
        self.assertAlmostEqual(record["cost"], 2.0)
        self.assertTrue(record["legacy"])

    def test_store_without_prices_has_zero_cost(self):
        store = UsageStore(self.path)
        usage = RequestUsage(ip="10.0.0.5", answered=True)
        usage.calls = [
            TokenCall(at=datetime(2026, 12, 11, 10, 0, tzinfo=BEIJING), miss_tokens=1_000_000)
        ]
        store.commit(usage)
        record = store.snapshot()["ips"]["10.0.0.5"]
        self.assertEqual(record["cost"], 0)
        self.assertEqual(store.snapshot()["pricing"], {"enabled": False})


class UsageContextTest(unittest.TestCase):
    def tearDown(self):
        end_request()

    def test_record_in_current_request(self):
        self.assertIsNone(current())
        usage = begin_request("192.168.1.9")
        record_cache_hit()
        record_model_call()
        record_token_usage({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        record_token_usage({"prompt_tokens": "7", "completion_tokens": None})  # 缺 total，按和算
        record_token_usage(None)
        self.assertEqual(usage.cache_hits, 1)
        self.assertEqual(usage.model_calls, 1)
        self.assertEqual(usage.prompt_tokens, 17)
        self.assertEqual(usage.completion_tokens, 5)
        self.assertEqual(usage.total_tokens, 22)
        end_request()
        self.assertIsNone(current())

    def test_record_without_request_is_noop(self):
        record_cache_hit()
        record_model_call()
        record_token_usage({"total_tokens": 100})
        self.assertIsNone(current())


if __name__ == "__main__":
    unittest.main(verbosity=2)
