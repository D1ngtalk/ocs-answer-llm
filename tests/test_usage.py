# -*- coding: utf-8 -*-
"""按 IP 统计调用量与 token 的单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocs_answerer.usage import (  # noqa: E402
    RequestUsage,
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
