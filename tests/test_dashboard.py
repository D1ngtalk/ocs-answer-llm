# -*- coding: utf-8 -*-
"""启动面板与日志命名测试。"""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocs_answerer.dashboard import LOGO, format_uptime, render_frame  # noqa: E402
from ocs_answerer.log import timestamped_log_path  # noqa: E402
from ocs_answerer.report import display_width  # noqa: E402


def snapshot() -> dict:
    return {
        "pricing": {"enabled": True, "currency": "CNY"},
        "totals": {
            "requests": 3, "cache_hits": 1, "model_calls": 2,
            "cache_hit_tokens": 60, "cache_miss_tokens": 40,
            "completion_tokens": 10, "total_tokens": 110, "cost": 0.0012,
            "bank_hit_rate": 0.3333, "api_cache_hit_rate": 0.6,
        },
        "ips": {
            "192.168.1.5": {
                "requests": 3, "cache_hits": 1, "model_calls": 2,
                "cache_hit_tokens": 60, "cache_miss_tokens": 40,
                "completion_tokens": 10, "total_tokens": 110, "cost": 0.0012,
                "bank_hit_rate": 0.3333, "api_cache_hit_rate": 0.6,
                "alias": "客厅电脑", "last_seen": "2026-12-11 20:30:12", "legacy": False,
            }
        },
    }


URLS = {"状态页": "http://127.0.0.1:8000/", "题库配置": "http://127.0.0.1:8000/api/ocs-config"}


class DashboardTest(unittest.TestCase):
    def test_frame_has_logo_links_and_stats(self):
        frame = render_frame(
            snapshot(), urls=URLS, log_file="data/logs/ocs-20261211-211239.log",
            uptime="00:01:23", width=120, bank_entries=1936,
        )
        self.assertTrue(frame.startswith(LOGO.splitlines()[0]), "顶部应是艺术字标识")
        for text in ("状态页", "题库配置", "日志文件", "ocs-20261211-211239.log",
                     "题库命中率", "API缓存率", "已运行 00:01:23", "题库 1936 条", "客厅电脑"):
            self.assertIn(text, frame)

    def test_every_line_fits_width(self):
        for width in (40, 60, 80, 120):
            frame = render_frame(
                snapshot(), urls=URLS, log_file="data/logs/ocs-20261211-211239.log",
                uptime="00:00:05", width=width,
            )
            for line in frame.splitlines():
                self.assertLessEqual(
                    display_width(line), width, f"width={width} 超宽：{line!r}"
                )

    def test_narrow_uses_short_logo(self):
        frame = render_frame(
            snapshot(), urls=URLS, log_file="", uptime="00:00:01", width=60
        )
        self.assertTrue(frame.startswith("OCS ANSWER"))
        self.assertNotIn(LOGO.splitlines()[1], frame)

    def test_height_is_capped(self):
        """窗口太矮时不能把整屏刷出滚动区，超出部分裁掉并提示。"""
        frame = render_frame(
            snapshot(), urls=URLS, log_file="data/logs/x.log",
            uptime="00:00:22", width=120, height=12, bank_entries=1936,
        )
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 12)
        self.assertTrue(lines[0].startswith("OCS ANSWER"), "矮窗口用单行标识")
        self.assertIn("超出窗口高度", frame)

    def test_height_keeps_full_logo_when_roomy(self):
        frame = render_frame(
            snapshot(), urls=URLS, log_file="data/logs/x.log",
            uptime="00:00:22", width=120, height=40, bank_entries=3,
        )
        self.assertTrue(frame.startswith(LOGO.splitlines()[0]))
        self.assertIn("题库 3 条", frame)

    def test_no_stats_message(self):
        frame = render_frame(
            None, urls=URLS, log_file="", uptime="00:00:01", width=100
        )
        self.assertIn("统计未开启", frame)

    def test_empty_stats_message(self):
        frame = render_frame(
            {"pricing": {"enabled": True}, "ips": {}, "totals": {}},
            urls=URLS, log_file="", uptime="00:00:01", width=100,
        )
        self.assertIn("暂无数据", frame)

    def test_uptime_format(self):
        self.assertEqual(format_uptime(0), "00:00:00")
        self.assertEqual(format_uptime(3723), "01:02:03")


class LogPathTest(unittest.TestCase):
    def test_timestamped_name_and_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "ocs.log"
            when = datetime(2026, 12, 11, 21, 12, 39)
            first = timestamped_log_path(base, when)
            self.assertEqual(first.name, "ocs-20261211-211239.log")
            first.write_text("x", encoding="utf-8")
            second = timestamped_log_path(base, when)
            self.assertEqual(second.name, "ocs-20261211-211239-2.log")

    def test_setup_logging_without_console(self):
        with tempfile.TemporaryDirectory() as tmp:
            logfile = Path(tmp) / "ocs-test.log"
            code = (
                "import logging;"
                "from ocs_answerer.log import setup_logging;"
                f"setup_logging('INFO', r'{logfile}', console=False);"
                "print([type(h).__name__ for h in logging.getLogger('ocs').handlers])"
            )
            out = subprocess.run(
                [sys.executable, "-c", code], capture_output=True, text=True,
                encoding="utf-8", cwd=str(Path(__file__).resolve().parent.parent),
            ).stdout.strip()
            self.assertIn("FileHandler", out)
            self.assertNotIn("StreamHandler", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
