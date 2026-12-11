# -*- coding: utf-8 -*-
"""端到端测试：用假的 OpenAI 兼容服务替代真实模型，验证完整链路。"""

from __future__ import annotations

import http.client
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocs_answerer.bank import Bank, options_similarity  # noqa: E402
from ocs_answerer.config import Config  # noqa: E402
from ocs_answerer.normalize import normalize_question, parse_options  # noqa: E402
from ocs_answerer.server import create_server  # noqa: E402
from ocs_answerer.solver import SearchRequest, Solver  # noqa: E402


class MockLLM(BaseHTTPRequestHandler):
    """根据题干关键词返回预设答案，用来模拟真实大模型。"""

    protocol_version = "HTTP/1.1"
    calls: list[dict] = []

    def log_message(self, *args):  # 静音
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        MockLLM.calls.append(payload)
        # 只看最后一条用户消息里的「题目：」段落，避免被 prompt 里的说明文字误导
        content = payload["messages"][-1]["content"]
        if isinstance(content, list):
            text = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        else:
            text = str(content)
        matched = re.search(r"题目：\n(.*?)(?:\n\n|\Z)", text, re.S)
        question = matched.group(1) if matched else text
        user_turns = sum(1 for message in payload["messages"] if message.get("role") == "user")

        if "长思考" in question:
            # 模拟 DeepSeek：max_tokens 包含 reasoning_tokens，思考太长时正文为空
            if (payload.get("thinking") or {}).get("type") != "disabled":
                body = json.dumps(
                    {
                        "id": "mock",
                        "model": payload.get("model", "mock"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "reasoning_content": "We need answer. " + "先想一想这个问题。" * 200,
                                },
                                "finish_reason": "length",
                            }
                        ],
                        "usage": {"completion_tokens_details": {"reasoning_tokens": 1600}},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                return self._send(body)
            answer = {"checks": {"A": False, "B": True}, "answer": ["B"], "answers": [],
                      "confidence": 0.9, "need_search": False}
            return self._send(self._reply(payload, content=json.dumps(answer, ensure_ascii=False)))

        if "纯推理" in question:
            # 第一次只吐思考链，被要求「修复」后才给 JSON
            if user_turns <= 1:
                body = self._reply(payload, content="We need answer single choice. Let me think about the options...")
                return self._send(body)
            answer = {"answer": ["B"], "answers": [], "confidence": 0.9, "need_search": False}
            return self._send(self._reply(payload, content=json.dumps(answer, ensure_ascii=False)))
        if "推理链含JSON" in question:
            # content 为空，JSON 藏在 reasoning_content 里
            body = self._reply(
                payload,
                content="",
                reasoning_content='{"answer": ["B"], "answers": [], "confidence": 0.88, "need_search": false}',
            )
            return self._send(body)

        if "选项很像" in question:
            # 两个正确答案文本高度相似（会被 OCS 的领先度消歧误删一个）
            answer = {"checks": {"A": False, "B": True, "C": True, "D": False},
                      "answer": ["B", "C"], "answers": [], "confidence": 0.9, "need_search": False}
            return self._send(self._reply(payload, content=json.dumps(answer, ensure_ascii=False)))

        if "选词填空" in question:
            # 词库是图片、答题处要求填字母：answers 是每个空的字母
            answer = {"answer": [], "answers": ["A", "C", "B"], "answer_form": "letters",
                      "confidence": 0.85, "need_search": False, "reason": "1-B 2-A 3-J"}
            return self._send(self._reply(payload, content=json.dumps(answer, ensure_ascii=False)))

        if "多选" in question:
            answer = {"answer": ["A", "C"], "answers": [], "confidence": 0.9, "need_search": False, "reason": "多选"}
        elif "判断" in question:
            answer = {"answer": ["A"], "answers": [], "confidence": 0.9, "need_search": False, "reason": "判断"}
        elif "程序输出" in question:
            answer = {"answer": [], "answers": ["2#3#5#7#"], "confidence": 0.9, "need_search": False}
        elif "填空" in question:
            answer = {"answer": [], "answers": ["北京", "上海"], "confidence": 0.9, "need_search": False}
        elif "无选项" in question:
            answer = {"answer": [], "answers": ["答案文本"], "confidence": 0.9, "need_search": False}
        elif "逐项核对" in question:
            # 模拟模型 answer 只写一个、但 checks 逐项判了多个的情况
            answer = {"checks": {"A": True, "B": False, "C": True, "D": True},
                      "answer": ["C"], "answers": [], "confidence": 0.7, "need_search": False}
        elif "不在选项" in question:
            answer = {"answer": ["Z"], "answers": [], "confidence": 0.9, "need_search": False}
        else:
            answer = {"answer": ["B"], "answers": [], "confidence": 0.95, "need_search": False, "reason": "世界和平"}

        self._send(self._reply(payload, content=json.dumps(answer, ensure_ascii=False)))

    @staticmethod
    def _reply(payload: dict, *, content: str, reasoning_content: str = "") -> bytes:
        message = {"role": "assistant", "content": content}
        if reasoning_content:
            message["reasoning_content"] = reasoning_content
        return json.dumps(
            {
                "id": "mock",
                "model": payload.get("model", "mock"),
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "total_tokens": 150,
                    "prompt_cache_hit_tokens": 20,
                    "prompt_cache_miss_tokens": 100,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

    def _send(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_mock() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockLLM)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    start_mock.server = server  # type: ignore[attr-defined]
    return server.server_address[1]


CONFIG_TEMPLATE = """
[server]
host = "127.0.0.1"
port = {port}
public_url = "http://127.0.0.1:{port}"

[llm]
provider = "mock"
timeout = 10

[llm.providers.mock]
base_url = "http://127.0.0.1:{llm_port}/v1"
api_key = "test"
model = "mock-model"
thinking = "on"
thinking_effort = "low"

[search]
enabled = false
providers = []

[bank]
dir = "{bank_dir}"
file = "default.md"
"""


class EndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.llm_port = start_mock()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.bank_dir = cls.root / "bank"
        cls.bank_dir.mkdir()
        cls.config_path = cls.root / "config.toml"
        cls.config_path.write_text(
            CONFIG_TEMPLATE.format(port=0, llm_port=cls.llm_port, bank_dir=str(cls.bank_dir).replace("\\", "/")),
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls):
        start_mock.server.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        for path in self.bank_dir.glob("*.md"):
            path.unlink()
        MockLLM.calls = []
        self.cfg = Config.load(self.config_path)
        self.bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        self.bank.load()
        self.solver = Solver(self.cfg, self.bank)

    def ask(self, title, options="", qtype="", images=None, image_urls=None, **kwargs):
        request = SearchRequest(
            title=title,
            options=options,
            qtype=qtype,
            images=list(images or []),
            image_urls=list(image_urls or []),
        )
        return self.solver.solve(request, **kwargs)

    @staticmethod
    def png_data_url(seed: int) -> str:
        import base64
        import struct
        import zlib

        def chunk(tag: bytes, data: bytes) -> bytes:
            body = struct.pack(">I", len(data)) + tag + data
            return body + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        raw = b"".join(b"\x00" + bytes([seed, 0, 0]) * 2 for _ in range(2))
        png = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b"")
        )
        return "data:image/png;base64," + base64.b64encode(png).decode()

    # -- 用例 ---------------------------------------------------------------

    def test_single_choice(self):
        answer = self.ask("中国梦是什么？", "A. 实现中华民族伟大复兴\nB. 世界和平\nC. 人民幸福", "single")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "B. 世界和平")
        self.assertEqual(answer.labels, "B")
        self.assertFalse(answer.cached)

    def test_cache_hit_and_markdown(self):
        options = "A. 甲\nB. 乙\nC. 丙"
        first = self.ask("测试题目一", options, "single")
        self.assertEqual(first.code, 1)
        self.assertEqual(first.source, "llm")

        second = self.ask("【单选题】测试题目一", options, "single")
        self.assertTrue(second.cached, "加题型标记后仍应命中缓存")
        self.assertEqual(second.answer, first.answer)

        text = (self.bank_dir / "default.md").read_text(encoding="utf-8")
        self.assertIn("## 测试题目一", text)
        self.assertIn("- 答案: B", text)

        # 重新加载后依然命中
        bank2 = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        self.assertEqual(bank2.load(), 1)
        solver2 = Solver(self.cfg, bank2)
        third = solver2.solve(SearchRequest(title="测试题目一", options=options, qtype="single"))
        self.assertTrue(third.cached)

    def test_multiple_choice(self):
        answer = self.ask("这是一道多选", "A. 甲\nB. 乙\nC. 丙\nD. 丁", "multiple")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.labels, "A#C")
        self.assertEqual(answer.answer, "A. 甲#C. 丙")

    def test_judgement(self):
        answer = self.ask("这是判断题", "A. 正确\nB. 错误", "judgement")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "A. 正确")

    def test_answer_token_forms(self):
        """模型可能给 A#C、AC、A,C、[A,C]，也可能直接给英文选项内容。"""
        multi = parse_options("A. 甲\nB. 乙\nC. 丙\nD. 丁")
        for answer in (["A#C"], ["A,C"], ["AC"], ["A", "C"], ["A、C"]):
            self.assertEqual(
                self.solver._resolve({"answer": answer}, multi, "multiple"),
                ("A#C", "A. 甲#C. 丙"),
                f"答案形态 {answer} 解析错误",
            )

        single = parse_options("void\n\ndouble\nint\nchar")
        self.assertEqual(self.solver._resolve({"answer": ["int"]}, single, "single"), ("C", "int"))
        self.assertEqual(self.solver._resolve({"answer": ["INT"]}, single, "single"), ("C", "int"))
        self.assertEqual(self.solver._resolve({"answer": ["C"]}, single, "single"), ("C", "int"))

    def test_judgement_word_answer(self):
        """模型直接回「对/错」而不是字母时也要能匹配。"""
        options = parse_options("A. 对\nB. 错")
        self.assertEqual(self.solver._resolve({"answer": ["正确"]}, options, "judgement")[0], "A")
        self.assertEqual(self.solver._resolve({"answer": ["错误"]}, options, "judgement")[0], "B")
        self.assertEqual(self.solver._resolve({"answer": ["不对"]}, options, "judgement")[0], "B")
        options2 = parse_options("A. 错误\nB. 正确")
        self.assertEqual(self.solver._resolve({"answer": ["√"]}, options2, "judgement")[0], "B")

    def test_completion(self):
        answer = self.ask("这是填空题", "", "completion")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "北京#上海")

    def test_no_options(self):
        answer = self.ask("无选项的简答题", "", "")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "答案文本")

    def test_option_change_invalidates_cache(self):
        first = self.ask("相同的题干", "A. 甲\nB. 乙", "single")
        self.assertEqual(first.code, 1)
        # 同一题干但选项完全不同，应重新问模型而不是复用
        second = self.ask("相同的题干", "A. 天\nB. 地\nC. 人\nD. 和", "single")
        self.assertFalse(second.cached)
        self.assertEqual(len(MockLLM.calls), 2)  # 每题各调用一次

    def test_fuzzy_match(self):
        first = self.ask("计算机网络体系结构中，OSI参考模型共有几层？", "A. 4\nB. 5\nC. 6\nD. 7", "single")
        self.assertEqual(first.code, 1)
        near = self.ask("计算机网络体系结构中 OSI 参考模型共有几层", "A. 4\nB. 5\nC. 6\nD. 7", "single")
        self.assertTrue(near.cached)

    def test_long_question_skips_fuzzy_match(self):
        """长题干（阅读理解）只做精确匹配，避免同篇文章的不同小题串答案。"""
        passage = "研究人员发现人们在了解陌生人之后会产生错觉，" * 80
        path = self.bank_dir / "long.md"
        path.write_text(
            f"## {passage}\n\n- 类型: single\n- 答案: A\n", encoding="utf-8"
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()

        entry, _ = bank.lookup(passage + "问题一", [], qtype="single")
        self.assertIsNone(entry, "长题干只差结尾时不能用模糊匹配")
        exact, _ = bank.lookup(passage, [], qtype="single")
        self.assertIsNotNone(exact, "完全相同的长题干仍要命中")

    def test_invalid_letter_retry(self):
        before = len(MockLLM.calls)
        answer = self.ask("不在选项里的题", "A. 甲\nB. 乙", "single")
        self.assertGreaterEqual(len(MockLLM.calls) - before, 2, "答案不在选项内时应重试一次")
        self.assertEqual(answer.code, 0)

    def test_manual_markdown(self):
        """手工写的题库文件也要能直接读。"""
        path = self.bank_dir / "手动.md"
        path.write_text(
            "# 我的题库\n\n"
            "## 【单选题】1+1=？\n"
            "- 答案：B\n"
            "- 选项：\n"
            "  - A. 1\n"
            "  - B. 2\n"
            "  - C. 3\n\n"
            "## 地球是圆的\n"
            "- 类型: judgement\n"
            "- 选项:\n"
            "  - A. 对\n"
            "  - B. 错\n"
            "- 答案: A\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        self.assertEqual(bank.load(), 2)

        entry, score = bank.lookup("1+1=?", ["A. 1", "B. 2", "C. 3"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry.answer_labels, "B")
        self.assertEqual(entry.answer_text, "B. 2")

        entry2, _ = bank.lookup("地球是圆的", ["A. 对", "B. 错"])
        self.assertIsNotNone(entry2)
        self.assertEqual(entry2.answer_text, "A. 对")

    def test_type_isolation(self):
        """同一题干、同一选项，多选题不能命中单选的缓存。"""
        options = "A. 甲\nB. 乙\nC. 丙"
        first = self.ask("这道多选和单选共用题干", options, "single")
        self.assertEqual(first.code, 1, first.msg)
        self.assertEqual(first.labels, "A")

        multi = self.ask("这道多选和单选共用题干", options, "multiple")
        self.assertFalse(multi.cached, "多选题必须重新作答，不能复用单选缓存")
        self.assertEqual(multi.labels, "A#C")

        again = self.ask("这道多选和单选共用题干", options, "single")
        self.assertTrue(again.cached)
        self.assertEqual(again.labels, "A")

        text = (self.bank_dir / "default.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("## 这道多选和单选共用题干"), 2)
        self.assertIn("- 类型: single", text)
        self.assertIn("- 类型: multiple", text)

    def test_image_only_question_key(self):
        """纯图片题的占位符标题不能变成通用缓存键。"""
        solver = self.solver
        self.assertEqual(solver._prepare_question(SearchRequest(title=" [图片1] ")), "")
        self.assertEqual(solver._prepare_question(SearchRequest(title="[图片1][图片2]")), "")
        self.assertEqual(
            solver._prepare_question(SearchRequest(title="如图[图片1]所示，选择正确答案")),
            "如图[图片1]所示，选择正确答案",
        )

    def test_reasoning_only_then_repair(self):
        """模型把思考链当正文输出时，应自动修复一轮。"""
        answer = self.ask("这道纯推理题", "A. 甲\nB. 乙\nC. 丙", "single")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "B. 乙")
        self.assertGreaterEqual(len(MockLLM.calls), 2, "应触发 JSON 修复轮")
        self.assertEqual(
            (MockLLM.calls[-1].get("thinking") or {}).get("type"),
            "disabled",
            "修复轮不该再浪费 token 思考",
        )

    def test_truncated_thinking_retries_without_thinking(self):
        """思考吃满 max_tokens、正文为空时，自动关闭思考重试一次。"""
        answer = self.ask("这道长思考的题", "A. 甲\nB. 乙", "single")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "B. 乙")

        self.assertEqual(len(MockLLM.calls), 2, "第一次截断后应只补一次")
        types = [(call.get("thinking") or {}).get("type") for call in MockLLM.calls]
        self.assertEqual(types, ["enabled", "disabled"])
        self.assertNotIn("reasoning_effort", MockLLM.calls[1], "关闭思考后不再发强度")
        self.assertIn("temperature", MockLLM.calls[1], "关闭思考后要补回 temperature")

    def test_json_inside_reasoning_content(self):
        """content 为空、JSON 藏在 reasoning_content 里时也要能取到。"""
        answer = self.ask("这道推理链含JSON的题", "A. 甲\nB. 乙\nC. 丙", "single")
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "B. 乙")
        self.assertEqual(len(MockLLM.calls), 1, "JSON 就在推理内容里，无需再修复")

    def test_multiple_uses_checks(self):
        """多选以 checks 的逐项判断为准，answer 只写一个也不会漏选。"""
        answer = self.ask("这道逐项核对的题", "A. 甲\nB. 乙\nC. 丙\nD. 丁", "multiple")
        self.assertEqual(answer.labels, "A#C#D")

    def test_single_prefers_explicit_answer(self):
        """单选时模型若在 checks 里判了多个 true，仍以它显式给的 answer 为准。"""
        from ocs_answerer.solver import Solver as SolverCls

        options = parse_options("A. 甲\nB. 乙\nC. 丙")
        result = {"checks": {"A": True, "B": True}, "answer": ["B"]}
        self.assertEqual(SolverCls._resolve(self.solver, result, options, "single"), ("B", "B. 乙"))

    def test_image_options_use_letters(self):
        """选项是图片时回传字母，否则 OCS 侧（选项文本是图片 URL）匹配不上。"""
        single = self.ask("图片选项题", "A. 甲\nB. [图片2]\nC. 丙", "single")
        self.assertEqual(single.answer, "B")
        self.assertEqual(single.labels, "B")

        multi = self.ask("图片选项多选", "A. [图片1]\nB. 乙\nC. [图片3]", "multiple")
        self.assertEqual(multi.answer, "A#C")

    def test_blank_option_lines_are_dropped(self):
        """某个选项末尾带换行时，OCS 拼出来的选项串里会多一个空行，不能当成第 5 个选项。"""
        options = parse_options("void\n\ndouble\nint\nchar")
        self.assertEqual([o.raw for o in options], ["void", "double", "int", "char"])
        self.assertEqual([o.label for o in options], ["A", "B", "C", "D"])
        self.assertEqual(options[2].text, "int")

    def test_empty_option_is_not_image_mode(self):
        """空选项是解析噪音，不能因此把整题当成图片题回传字母。"""
        from ocs_answerer.solver import Solver

        options = parse_options("void\n\ndouble\nint\nchar")
        self.assertFalse(Solver._has_image_options(options))

    def test_stale_entry_with_empty_option_ignored(self):
        """选项有空项的旧条目会答错（字母错位），必须跳过。"""
        path = self.bank_dir / "broken.md"
        path.write_text(
            "## 在C语言程序中，若对函数类型未加显式说明，则函数的隐含类型为\n\n"
            "- 类型: single\n"
            "- 选项:\n"
            "  - void\n"
            "  - \n"
            "  - double\n"
            "  - int\n"
            "  - char\n"
            "- 答案: D\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()
        entry, _ = bank.lookup(
            "在C语言程序中，若对函数类型未加显式说明，则函数的隐含类型为",
            ["void", "double", "int", "char"],
            qtype="single",
        )
        self.assertIsNone(entry, "有空选项的旧条目不能命中")
        stale = bank.stale_entries()
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0].options[1] == "")

    def test_image_questions_do_not_collide(self):
        """题干是「方程 [图片1] 确定的隐函数 [图片2]」这类套话时，图片不同就是不同的题。"""
        title = "方程 [图片1] 确定的隐函数 [图片2]"
        options = "A. [图片3]\nB. [图片4]\nC. [图片5]\nD. [图片6]"

        first = self.ask(title, options, "single", images=[self.png_data_url(1)])
        self.assertEqual(first.code, 1, first.msg)
        self.assertFalse(first.cached)

        other = self.ask(title, options, "single", images=[self.png_data_url(2)])
        self.assertFalse(other.cached, "换了图片必须当成新题")
        self.assertEqual(len(MockLLM.calls), 2)

        again = self.ask(title, options, "single", images=[self.png_data_url(1)])
        self.assertTrue(again.cached, "同一组图片应命中")

        text = (self.bank_dir / "default.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("- 图片指纹:"), 2)

    def test_image_only_question_cached(self):
        options = "A. [图片2]\nB. [图片3]"
        question = " [图片1] "
        first = self.ask(question, options, "single", images=[self.png_data_url(7)])
        self.assertFalse(first.cached)
        second = self.ask(question, options, "single", images=[self.png_data_url(7)])
        self.assertTrue(second.cached)
        self.assertEqual(first.answer, second.answer)

    def test_cache_hit_log_shows_image_placeholder(self):
        """纯图片题的命中日志要打出占位名，否则只剩「题库命中（1.00）：」。"""
        options = "A. [图片2]\nB. [图片3]"
        self.ask(" [图片1] ", options, "single", images=[self.png_data_url(8)])
        with self.assertLogs("ocs.solver", level="INFO") as captured:
            self.ask(" [图片1] ", options, "single", images=[self.png_data_url(8)])
        hits = [line for line in captured.output if "题库命中" in line]
        self.assertTrue(hits, "第二次应命中缓存")
        self.assertIn("[图片题]", hits[0])

    def test_legacy_image_entry_ignored(self):
        """没有图片指纹的旧图片题条目不能被命中（否则会串题）。"""
        path = self.bank_dir / "legacy.md"
        path.write_text(
            "## 方程 [图片1] 确定的隐函数 [图片2]\n\n"
            "- 类型: single\n"
            "- 选项:\n"
            "  - [图片3]\n"
            "  - [图片4]\n"
            "- 答案: A\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()
        entry, _ = bank.lookup(
            "方程 [图片1] 确定的隐函数 [图片2]", ["[图片3]", "[图片4]"], qtype="single"
        )
        self.assertIsNone(entry, "无指纹的旧条目应被忽略")

        # 补上指纹后就能命中
        path.write_text(
            "## 方程 [图片1] 确定的隐函数 [图片2]\n\n"
            "- 类型: single\n"
            "- 选项:\n"
            "  - [图片3]\n"
            "  - [图片4]\n"
            "- 答案: A\n"
            "- 图片指纹: abc123abc123abc1\n",
            encoding="utf-8",
        )
        bank.load()
        entry2, score = bank.lookup(
            "方程 [图片1] 确定的隐函数 [图片2]",
            ["[图片3]", "[图片4]"],
            qtype="single",
            image_hash="abc123abc123abc1deadbeef",
        )
        self.assertIsNotNone(entry2)
        self.assertEqual(entry2.answer_text, "[图片3]")

    def test_thinking_params_sent(self):
        """思考模式参数要按配置发出去，并且思考模式下不再发 temperature。"""
        self.ask("思考参数测试", "A. 甲\nB. 乙", "single")
        payload = MockLLM.calls[-1]
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertNotIn("temperature", payload, "思考模式不支持 temperature，不应发送")

    def test_ocs_config_uses_request_host(self):
        """题库配置里的地址要跟着浏览器访问的地址走，换设备访问不用手改 IP。"""
        server = create_server(self.cfg, self.bank, self.solver, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

        def fetch(path: str, host: str) -> str:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", path, headers={"Host": host})
            body = conn.getresponse().read().decode("utf-8")
            conn.close()
            return body

        try:
            lan = f"192.168.1.50:{port}"
            data = json.loads(fetch("/api/ocs-config", lan))
            self.assertEqual(data[0]["url"], f"http://{lan}/api/search")
            self.assertEqual(data[0]["homepage"], f"http://{lan}")

            html = fetch("/", lan)
            self.assertIn(lan, html)
            self.assertNotIn(f"127.0.0.1:{port}", html, "页面里不应再写死回环地址")

            # Host 头被塞了奇怪内容时退回配置里的地址，不原样回显
            weird = json.loads(fetch("/api/ocs-config", 'evil.example"><script>'))
            self.assertNotIn("evil.example", weird[0]["url"])
        finally:
            server.shutdown()
            server.server_close()

    def test_completion_answer_with_separator(self):
        """填空答案本身含 # 时改发 JSON 数组，OCS 才不会把它切成空格分隔。"""
        first = self.ask("这道程序输出题", "", "completion")
        self.assertEqual(first.code, 1, first.msg)
        self.assertEqual(first.answer, '["2#3#5#7#"]')
        self.assertEqual(first.labels, "2#3#5#7#")

        # 重启后仍要命中，而且返回同样的形式
        bank2 = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank2.load()
        again = Solver(self.cfg, bank2).solve(
            SearchRequest(title="这道程序输出题", options="", qtype="completion")
        )
        self.assertTrue(again.cached)
        self.assertEqual(again.answer, '["2#3#5#7#"]')

    def test_similar_multiple_options_use_letters(self):
        """两个正确选项文本太像时，OCS 5.x 会消歧掉一个，必须改回传字母。"""
        options = (
            "低层次的信念决定高层次的信念\n"
            "低层次的信念服从高层次的信念\n"
            "高层次的信念决定低层次的信念\n"
            "高层次的信念服从低层次的信念"
        )
        first = self.ask("这道题的选项很像", options, "multiple")
        self.assertEqual(first.code, 1, first.msg)
        self.assertEqual(first.labels, "B#C")
        self.assertEqual(first.answer, "B#C", "文字答案会被 OCS 去重，应改用字母")

        # 题库里仍然保存可读的文字答案，下次命中时再换算成字母
        entry, _ = self.bank.lookup("这道题的选项很像", options.split("\n"), qtype="multiple")
        self.assertIsNotNone(entry)
        self.assertIn("#", entry.answer_text)
        self.assertNotEqual(entry.answer_text, "B#C")

        # 重启后命中缓存，依然返回字母
        bank2 = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank2.load()
        again = Solver(self.cfg, bank2).solve(
            SearchRequest(title="这道题的选项很像", options=options, qtype="multiple")
        )
        self.assertTrue(again.cached)
        self.assertEqual(again.answer, "B#C")

        # 选项顺序变了（B/C 互换），字母要跟着当前顺序重新映射
        shuffled = options.split("\n")
        shuffled[1], shuffled[2] = shuffled[2], shuffled[1]
        third = Solver(self.cfg, bank2).solve(
            SearchRequest(title="这道题的选项很像", options="\n".join(shuffled), qtype="multiple")
        )
        self.assertTrue(third.cached)
        self.assertEqual(third.answer, "B#C", "字母要按 A→Z 递增，OCS 才认")

    def test_letters_sorted_for_ocs(self):
        """选项乱序后映射出的字母必须重排成 A→Z，否则 OCS 的 isPlainAnswer 会拒绝整串答案。"""
        from ocs_answerer.bank import BankEntry

        stored = [
            "具有唯心主义世界观,人生观不一定就完全不正确",
            "人生观决定世界观",
            "世界观包含人生观",
            "世界观决定人生观",
            "具有唯物主义世界观,人生观不一定就是正确的",
        ]
        entry = BankEntry(
            key="k",
            question="人生观与世界观的关系是( )",
            qtype="multiple",
            options=stored,
            answer_labels="A#C#D#E",
            answer_text="#".join([stored[0], stored[2], stored[3], stored[4]]),
        )
        # 当页顺序打乱后，四个正确项会映射成 E / C / B / A
        current = parse_options("\n".join([stored[4], stored[3], stored[2], stored[1], stored[0]]))
        wire = self.solver._wire_answer(
            entry.answer_labels,
            entry.answer_text,
            current_options=current,
            qtype="multiple",
            source_options=entry.option_objects(),
        )
        self.assertEqual(wire, "A#B#C#E")

        # 用 OCS 的匹配算法确认这 4 个字母确实能选中
        from test_ocs_compat import resolve_multiple

        picked = resolve_multiple([wire], [o.raw for o in current])
        self.assertEqual(picked, [current[0].raw, current[1].raw, current[2].raw, current[4].raw])

    def test_dissimilar_multiple_options_keep_text(self):
        """普通多选仍回传选项原文（可读、且不受选项顺序影响）。"""
        answer = self.ask("这是一道多选", "A. 甲\nB. 乙\nC. 丙\nD. 丁", "multiple")
        self.assertEqual(answer.labels, "A#C")
        self.assertEqual(answer.answer, "A. 甲#C. 丙")

    def test_resolve_completion_letter_form(self):
        """answer_form=letters 时把 answers 规整成逐个字母。"""
        result = {"answers": ["A#C", "B"], "answer_form": "letters"}
        self.assertEqual(self.solver._resolve(result, [], "completion"), ("A#C#B", "A#C#B"))

        # 模型把字母放进了 answer 也要认
        result2 = {"answer": ["AC"], "answers": [], "answer_form": "letters"}
        self.assertEqual(self.solver._resolve(result2, [], "completion"), ("A#C", "A#C"))

        # 模型返回「A. management」这种带单词的形态，只取字母
        result3 = {"answers": ["A. management", "C. ability"], "answer_form": "letters"}
        self.assertEqual(self.solver._resolve(result3, [], "completion"), ("A#C", "A#C"))

        # 纯单词不能被拆成字母，退回文本模式
        result4 = {"answers": ["management"], "answer_form": "letters"}
        self.assertEqual(self.solver._resolve(result4, [], "completion"), ("management", "management"))

        # 没有 answer_form 或为 text 时保持原样
        self.assertEqual(
            self.solver._resolve({"answers": ["北京", "上海"]}, [], "completion"),
            ("北京#上海", "北京#上海"),
        )
        self.assertEqual(
            self.solver._resolve({"answers": ["北京"], "answer_form": "text"}, [], "completion"),
            ("北京", "北京"),
        )

    def test_word_bank_letters_for_completion(self):
        """选词填空：词库是图片、空里要字母时，不能返回单词本身。"""
        answer = self.ask(
            "选词填空：请将正确答案的字母填在横线上",
            "",
            "completion",
            images=[self.png_data_url(11)],
        )
        self.assertEqual(answer.code, 1, answer.msg)
        self.assertEqual(answer.answer, "A#C#B")
        self.assertEqual(answer.labels, "A#C#B")

        # 题库里存的就是字母串，重启后命中缓存仍然一致
        bank2 = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank2.load()
        again = Solver(self.cfg, bank2).solve(
            SearchRequest(
                title="选词填空：请将正确答案的字母填在横线上",
                options="",
                qtype="completion",
                images=[self.png_data_url(11)],
            )
        )
        self.assertTrue(again.cached)
        self.assertEqual(again.answer, "A#C#B")

    def test_completion_keeps_text_when_form_is_text(self):
        """普通填空题仍然回填文本，不能因为新增 letters 分支而改变。"""
        answer = self.ask("这道填空题为文字", "", "completion")
        self.assertEqual(answer.answer, "北京#上海")

    def test_word_bank_image_changes_key(self):
        """同一题干但词库图片不同，字母答案会错位，必须当成两道题。"""
        title = "选词填空：请将正确答案的字母填在横线上"
        first = self.ask(title, "", "completion", images=[self.png_data_url(21)])
        self.assertEqual(first.answer, "A#C#B")
        other = self.ask(title, "", "completion", images=[self.png_data_url(22)])
        self.assertFalse(other.cached, "换了词库图片必须重新作答")
        again = self.ask(title, "", "completion", images=[self.png_data_url(21)])
        self.assertTrue(again.cached, "同一张词库图应命中")

    def test_long_reading_passage_keeps_question(self):
        """阅读理解是大段文章 + 末尾问题，截断时必须保住结尾。"""
        passage = "This is a long reading passage. " * 250
        question = "\n1. What is the main idea? A. one B. two C. three D. four"
        prepared = self.solver._prepare_question(SearchRequest(title=passage + question))
        self.assertLessEqual(len(prepared), 6000)
        self.assertIn("……（中间内容过长，已省略）……", prepared)
        self.assertIn("What is the main idea?", prepared, "末尾的问题不能被截掉")
        self.assertTrue(prepared.startswith("This is a long reading passage."))

    def test_reading_subquestions_have_distinct_keys(self):
        """同一篇文章下的不同小题，缓存键必须不同，否则会互相串答案。"""
        passage = "Passage sentence. " * 400
        first = self.solver._prepare_question(
            SearchRequest(title=passage + "\n1. Question one? A. x B. y")
        )
        second = self.solver._prepare_question(
            SearchRequest(title=passage + "\n2. Question two? A. m B. n")
        )
        self.assertNotEqual(normalize_question(first), normalize_question(second))

    def test_inline_options_hint_in_prompt(self):
        """题干自带选项时，提示词要求模型回选项原文，而不是自己概括。"""
        prompt = Solver._build_user_prompt(
            "Passage...\n1. What is it? A. foo B. bar C. baz", [], "single", "", ""
        )
        self.assertIn("已经给出了选项", prompt)
        plain = Solver._build_user_prompt("普通填空题，没有选项", [], "single", "", "")
        self.assertNotIn("已经给出了选项", plain)

    def test_image_url_key_shared_across_machines(self):
        """URL 键让「字节不同、URL 相同」的同一张图命中缓存（模拟两台电脑）。"""
        title = "方程 [图片1] 确定的隐函数 [图片2]"
        options = "A. [图片3]\nB. [图片4]"
        url = "https://cdn.example.com/q/123.png"

        first = self.ask(title, options, "single", images=[self.png_data_url(31)], image_urls=[url])
        self.assertFalse(first.cached, first.msg)
        calls = len(MockLLM.calls)

        # 另一台电脑：同一个 URL，但浏览器重新编码后的字节不同
        second = self.ask(title, options, "single", images=[self.png_data_url(32)], image_urls=[url])
        self.assertTrue(second.cached, "同一 URL 应命中缓存")
        self.assertEqual(len(MockLLM.calls), calls, "不应再次调用模型")

        text = (self.bank_dir / "default.md").read_text(encoding="utf-8")
        self.assertIn("- 图片地址:", text)
        self.assertIn("- 图片指纹:", text)

    def test_image_only_question_url_key_cross_machine(self):
        """纯图片题的展示名带字节指纹，URL 键必须忽略它，否则换台电脑就命中不了。"""
        title = " [图片1] "
        options = "A. [图片2]\nB. [图片3]"
        url = "https://cdn.example.com/q/only-image.png"

        first = self.ask(title, options, "single", images=[self.png_data_url(51)], image_urls=[url])
        self.assertFalse(first.cached, first.msg)
        second = self.ask(title, options, "single", images=[self.png_data_url(52)], image_urls=[url])
        self.assertTrue(second.cached, "同一 URL、不同字节应命中缓存")

        from ocs_answerer.bank import make_url_key

        self.assertEqual(
            make_url_key("[图片题] 111111111111", "abc"),
            make_url_key("[图片题] 222222222222", "abc"),
            "URL 键不能包含字节指纹",
        )

    def test_merge_image_only_entries_with_different_bytes(self):
        """纯图片题的重复条目字节指纹不同，也要能按 URL 键合并。"""
        path = self.bank_dir / "dupes.md"
        path.write_text(
            "## [图片题] aaaaaaaaaaaa\n\n- 类型: single\n- 选项:\n  - [图片2]\n  - [图片3]\n"
            "- 答案: A\n- 图片指纹: aaaaaaaaaaaaaaaa\n- 图片地址: 1111111111111111\n"
            "\n## [图片题] bbbbbbbbbbbb\n\n- 类型: single\n- 选项:\n  - [图片2]\n  - [图片3]\n"
            "- 答案: A\n- 图片指纹: bbbbbbbbbbbbbbbb\n- 图片地址: 1111111111111111\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()
        preview = bank.merge_image_entries(dry_run=True)
        self.assertEqual(len(preview), 1, "同 URL 的纯图片题应可合并")
        bank.merge_image_entries(dry_run=False)
        self.assertEqual(bank.stats()["entries"], 1)

    def test_legacy_entry_heals_url_key(self):
        """只有字节指纹的旧条目，命中后自动补 URL 键，之后其它电脑也能命中。"""
        from ocs_answerer.vision import collect_images, images_fingerprint

        title = "方程 [图片1] 确定的隐函数 [图片2]"
        options = "A. [图片3]\nB. [图片4]"
        data = self.png_data_url(41)
        byte_hash = images_fingerprint(collect_images([data]))
        url = "https://cdn.example.com/q/legacy.png"

        legacy = self.bank_dir / "legacy.md"
        legacy.write_text(
            f"## {title}\n\n- 类型: single\n- 选项:\n  - [图片3]\n  - [图片4]\n"
            f"- 答案: A\n- 图片指纹: {byte_hash[:16]}\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()
        solver = Solver(self.cfg, bank)
        first = solver.solve(
            SearchRequest(title=title, options=options, qtype="single", images=[data], image_urls=[url])
        )
        self.assertTrue(first.cached)
        self.assertIn("- 图片地址:", legacy.read_text(encoding="utf-8"), "命中后应补写 URL 键")

        # 换一台电脑：字节不同、URL 相同
        other = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        other.load()
        second = Solver(self.cfg, other).solve(
            SearchRequest(
                title=title,
                options=options,
                qtype="single",
                images=[self.png_data_url(42)],
                image_urls=[url],
            )
        )
        self.assertTrue(second.cached, "补写 URL 键后其它电脑也应命中")

    def test_merge_duplicate_image_entries(self):
        """双方都有相同 URL 键的重复条目可以合并。"""
        title = "方程 [图片1] 确定的隐函数 [图片2]"
        path = self.bank_dir / "dupes.md"
        path.write_text(
            f"## {title}\n\n- 类型: single\n- 选项:\n  - [图片3]\n  - [图片4]\n"
            "- 答案: A\n- 图片指纹: aaaaaaaaaaaaaaaa\n- 图片地址: bbbbbbbbbbbbbbbb\n"
            f"\n## {title}\n\n- 类型: single\n- 选项:\n  - [图片3]\n  - [图片4]\n"
            "- 答案: A\n- 图片指纹: cccccccccccccccc\n- 图片地址: bbbbbbbbbbbbbbbb\n",
            encoding="utf-8",
        )
        bank = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        bank.load()
        self.assertEqual(bank.stats()["entries"], 2)
        preview = bank.merge_image_entries(dry_run=True)
        self.assertEqual(len(preview), 1)
        bank.merge_image_entries(dry_run=False)
        self.assertEqual(bank.stats()["entries"], 1)

        reloaded = Bank(self.cfg.bank_dir, self.cfg.bank_file)
        reloaded.load()
        self.assertEqual(reloaded.stats()["entries"], 1)

    def test_request_ip_in_logs(self):
        """HTTP 请求处理期间，日志行前面要带来源 IP；请求结束后恢复。"""
        import logging

        from ocs_answerer.log import ClientIpFormatter

        lines: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                lines.append(ClientIpFormatter("%(client_ip)s%(message)s").format(record))

        solver_logger = logging.getLogger("ocs.solver")
        handler = Capture()
        old_level, old_propagate = solver_logger.level, solver_logger.propagate
        solver_logger.addHandler(handler)
        solver_logger.setLevel(logging.INFO)
        solver_logger.propagate = False

        server = create_server(self.cfg, self.bank, self.solver, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            payload = json.dumps({"title": "日志带 IP 的题", "type": "single", "options": "A. 甲\nB. 乙"}).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/search",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                self.assertEqual(json.loads(response.read())["code"], 1)
        finally:
            server.shutdown()
            server.server_close()
            solver_logger.removeHandler(handler)
            solver_logger.setLevel(old_level)
            solver_logger.propagate = old_propagate

        prefixed = [line for line in lines if line.startswith("[127.0.0.1] ")]
        self.assertTrue(prefixed, f"日志里应带来源 IP，实际：{lines}")

    def test_server_bind_skips_getfqdn(self):
        """绑定端口时不能调 socket.getfqdn：Windows 上反向解析 0.0.0.0 会多花 1 秒。"""
        from unittest import mock

        with mock.patch("socket.getfqdn", side_effect=AssertionError("不应调用 getfqdn")):
            server = create_server(self.cfg, self.bank, self.solver, "0.0.0.0", 0)
        try:
            self.assertEqual(server.server_name, "0.0.0.0")
        finally:
            server.server_close()

    def test_usage_stats_per_ip(self):
        """每个 IP 的调用量、缓存命中与 token 要写入统计文件，并能通过接口读取。"""
        from ocs_answerer.usage import UsageStore

        from ocs_answerer.pricing import PriceTable, Prices

        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "ip_usage.json"
            store = UsageStore(store_path, prices=PriceTable(default=Prices()))
            server = create_server(
                self.cfg, self.bank, self.solver, "127.0.0.1", 0, usage_store=store
            )
            port = server.server_address[1]
            threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
            ).start()

            def post():
                payload = json.dumps(
                    {"title": "统计口径测试题", "type": "single", "options": "A. 甲\nB. 乙"}
                ).encode()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/search",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    return json.loads(response.read())

            try:
                first = post()
                second = post()
                self.assertEqual(first["code"], 1)
                self.assertTrue(second["cached"])

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/usage", timeout=10) as response:
                    snapshot = json.loads(response.read())
            finally:
                server.shutdown()
                server.server_close()

            record = snapshot["ips"]["127.0.0.1"]
            self.assertEqual(record["requests"], 2)
            self.assertEqual(record["cache_hits"], 1, "第二次应记为缓存命中")
            self.assertGreaterEqual(record["model_calls"], 1)
            self.assertGreaterEqual(record["total_tokens"], 150)
            self.assertEqual(
                record["total_tokens"],
                record["prompt_tokens"] + record["completion_tokens"],
            )
            self.assertEqual(record["cache_hit_tokens"], 20)
            self.assertEqual(record["cache_miss_tokens"], 100)
            # 120 输入里 20 命中，30 输出；高峰 0.0004408 元，空闲减半
            self.assertIn(
                round(float(record["cost"]), 8),
                (0.0004408, 0.0002204),
                f"花费应按峰谷价计算，实际 {record['cost']}",
            )
            self.assertAlmostEqual(record["bank_hit_rate"], 0.5, msg="2 次请求命中 1 次题库")
            self.assertAlmostEqual(record["api_cache_hit_rate"], round(20 / 120, 4))
            self.assertAlmostEqual(snapshot["totals"]["bank_hit_rate"], 0.5)

            on_disk = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["ips"]["127.0.0.1"]["requests"], 2)
            self.assertEqual(snapshot["totals"]["requests"], 2)

    def test_status_page_has_live_usage(self):
        """状态页要带用量统计区块，并由前端每秒拉 /api/usage。"""
        server = create_server(self.cfg, self.bank, self.solver, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        ).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as response:
                html = response.read().decode("utf-8")
        finally:
            server.shutdown()
            server.server_close()

        for text in ("用量统计", "usageBody", "累计花费", "题库命中率", "API缓存率", "/api/usage"):
            self.assertIn(text, html)
        self.assertIn("setInterval(refresh, 1000)", html)

    def test_http_server(self):
        server = create_server(self.cfg, self.bank, self.solver, "127.0.0.1", 0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            payload = json.dumps(
                {"title": "服务测试题", "type": "single", "options": "A. 甲\nB. 乙\nC. 丙"}
            ).encode("utf-8")
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/search",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read())
            self.assertEqual(data["code"], 1, data)
            self.assertEqual(data["answer"], "B. 乙")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ocs-config", timeout=10) as response:
                configs = json.loads(response.read())
            self.assertEqual(configs[0]["method"], "post")
            self.assertIn("handler", configs[0])
            self.assertEqual(configs[0]["type"], "GM_xmlhttpRequest")
            data = configs[0]["data"]
            # 必须引用图片题优化的字段，否则 OCS 会提示「暂不支持图片、公式」
            self.assertIn("suggestion_title", data["title"]["handler"])
            self.assertIn("suggestion_options", data["options"]["handler"])
            self.assertIn("env.images", data["images"]["handler"])
        finally:
            server.shutdown()
            server.server_close()


class ClientIpLogTest(unittest.TestCase):
    def test_formatter_prefix(self):
        import logging

        from ocs_answerer.log import ClientIpFormatter, reset_client_ip, set_client_ip

        formatter = ClientIpFormatter("%(client_ip)s%(message)s")
        record = logging.LogRecord("ocs.solver", logging.INFO, "x.py", 1, "done", None, None)

        self.assertEqual(formatter.format(record), "done", "非请求上下文不加前缀")
        token = set_client_ip("192.168.1.88")
        try:
            self.assertEqual(formatter.format(record), "[192.168.1.88] done")
        finally:
            reset_client_ip(token)
        self.assertEqual(formatter.format(record), "done", "请求结束后必须复位")

    def test_normalize_client_ip(self):
        from ocs_answerer.server import normalize_client_ip

        self.assertEqual(normalize_client_ip("192.168.1.5"), "192.168.1.5")
        self.assertEqual(normalize_client_ip("::ffff:192.168.1.5"), "192.168.1.5")
        self.assertEqual(normalize_client_ip(" 10.0.0.2 "), "10.0.0.2")
        self.assertEqual(normalize_client_ip(""), "")
        self.assertEqual(normalize_client_ip("::1"), "::1")


class ImageUrlKeyTest(unittest.TestCase):
    def test_urls_fingerprint(self):
        from ocs_answerer.vision import urls_fingerprint

        base = ["https://cdn.x/a.png", "https://cdn.x/b.jpg#frag"]
        self.assertEqual(
            urls_fingerprint(base),
            urls_fingerprint(["https://cdn.x/a.png", "//cdn.x/b.jpg"]),
            "fragment 与协议相对地址应归一化",
        )
        self.assertNotEqual(urls_fingerprint(base), urls_fingerprint(base[::-1]), "顺序敏感")
        self.assertEqual(urls_fingerprint(base + [base[0]]), urls_fingerprint(base), "重复 URL 去重")
        self.assertEqual(urls_fingerprint([]), "")
        self.assertEqual(urls_fingerprint(["undefined", ""]), "")


class ThinkingConfigTest(unittest.TestCase):
    """思考模式开关与强度（DeepSeek 文档 https://api-docs.deepseek.com/zh-cn/guides/thinking_mode）。"""

    @staticmethod
    def provider(**kwargs):
        from ocs_answerer.config import Provider

        base = dict(name="x", base_url="https://api.deepseek.com", api_key="k", model="deepseek-flash")
        base.update(kwargs)
        return Provider(**base)

    def test_auto_deepseek_defaults_to_low(self):
        from ocs_answerer.llm import LLMClient

        body = LLMClient(self.provider(thinking="auto", thinking_effort="low")).thinking_payload()
        self.assertEqual(body, {"thinking": {"type": "enabled"}, "reasoning_effort": "low"})

    def test_auto_leaves_other_providers_alone(self):
        from ocs_answerer.llm import LLMClient

        body = LLMClient(self.provider(base_url="https://api.openai.com/v1")).thinking_payload()
        self.assertEqual(body, {}, "非 DeepSeek 服务商不能收到 thinking 字段")

    def test_force_on_for_relay(self):
        from ocs_answerer.llm import LLMClient

        body = LLMClient(
            self.provider(base_url="https://relay.example.com/v1", thinking="on", thinking_effort="max")
        ).thinking_payload()
        self.assertEqual(body, {"thinking": {"type": "enabled"}, "reasoning_effort": "max"})

    def test_off(self):
        from ocs_answerer.llm import LLMClient

        body = LLMClient(self.provider(thinking="off", thinking_effort="low")).thinking_payload()
        self.assertEqual(body, {"thinking": {"type": "disabled"}})

    def test_ping_disables_thinking(self):
        from ocs_answerer.llm import LLMClient

        body = LLMClient(self.provider(thinking="auto")).thinking_payload(False)
        self.assertEqual(body, {"thinking": {"type": "disabled"}})

    def test_bool_and_alias_values(self):
        from ocs_answerer.config import _thinking_mode

        self.assertEqual(_thinking_mode(True), "on")
        self.assertEqual(_thinking_mode(False), "off")
        self.assertEqual(_thinking_mode("ENABLED"), "on")
        self.assertEqual(_thinking_mode("disabled"), "off")
        self.assertEqual(_thinking_mode("", "auto"), "auto")
        self.assertEqual(_thinking_mode(None), "auto")


class JsonExtractTest(unittest.TestCase):
    """模型输出千奇百怪，JSON 提取要尽量宽容。"""

    def test_variants(self):
        from ocs_answerer.llm import extract_json

        self.assertEqual(extract_json('{"answer":["A"]}')["answer"], ["A"])
        self.assertEqual(extract_json('```json\n{"answer":["B"]}\n```')["answer"], ["B"])
        self.assertEqual(extract_json('说明文字\n<json>{"answer":["C"]}</json>')["answer"], ["C"])
        self.assertEqual(extract_json("我觉得是 {'answer': ['D'], 'confidence': 0.8}")["answer"], ["D"])
        self.assertEqual(extract_json('{"answer": ["A"],}')["answer"], ["A"])
        self.assertEqual(
            extract_json('先分析一下。\n最终结果：\n{"answer": ["B"], "answers": []}\n以上。')["answer"], ["B"]
        )

    def test_reject_plain_text(self):
        from ocs_answerer.llm import LLMError, extract_json

        with self.assertRaises(LLMError):
            extract_json("We need answer single choice. Need parse images.")


class NormalizeTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_question("【单选题】1. 中国梦是什么？"), "中国梦是什么")
        self.assertEqual(normalize_question("第 3 题  关于 TCP/IP 的说法"), "关于tcp/ip的说法")
        self.assertEqual(
            normalize_question("<p>下列哪个是<strong>正确</strong>的？</p>"), "下列哪个是正确的"
        )

    def test_parse_options(self):
        options = parse_options("A. 甲\nB、乙\nC) 丙\nD．丁")
        self.assertEqual([o.label for o in options], ["A", "B", "C", "D"])
        self.assertEqual([o.text for o in options], ["甲", "乙", "丙", "丁"])

    def test_parse_inline_options(self):
        options = parse_options("A. 甲 B. 乙 C. 丙")
        self.assertEqual(len(options), 3)

    def test_parse_without_labels(self):
        options = parse_options("对\n错")
        self.assertEqual([o.label for o in options], ["A", "B"])
        self.assertEqual(options[0].raw, "对")

    def test_option_similarity(self):
        self.assertGreater(options_similarity(["A. 甲", "B. 乙"], ["A. 甲", "B. 乙"]), 0.99)
        self.assertLess(options_similarity(["A. 甲", "B. 乙"], ["A. 天", "B. 地"]), 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
