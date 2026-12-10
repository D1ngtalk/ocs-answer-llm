# -*- coding: utf-8 -*-
"""Markdown 题库：读写、检索（精确 + 模糊）、增量更新。

文件格式（人类可读、可手工编辑）::

    ## 中国梦是什么？

    - 类型: single
    - 选项:
      - A. 实现中华民族伟大复兴
      - B. 实现世界和平
    - 答案: A
    - 解析: 十九大的表述。
    - 来源: llm+web
    - 更新时间: 2026-11-08 11:02:13

只要 `## ` 标题是题干、`- 答案: A` 是答案，就能被正确加载。
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from .normalize import (
    clean_text,
    normalize_option,
    normalize_question,
    parse_options,
)

_ONE_LINE_RE = re.compile(r"\s+")
_PLACEHOLDER_RE = re.compile(r"\[\s*图片\s*\d+\s*\]")
_FIELD_RE = re.compile(r"^-\s*([^:：]{1,12})[:：]\s*(.*)$")

_FIELD_ALIASES = {
    "类型": "type",
    "题型": "type",
    "type": "type",
    "答案": "answer",
    "answer": "answer",
    "答案内容": "answer_text",
    "答案文本": "answer_text",
    "answer_text": "answer_text",
    "解析": "explain",
    "解释": "explain",
    "说明": "explain",
    "explain": "explain",
    "来源": "source",
    "source": "source",
    "更新时间": "updated",
    "时间": "updated",
    "updated": "updated",
    "图片指纹": "image_hash",
    "图片哈希": "image_hash",
    "image_hash": "image_hash",
    "图片地址": "image_url_hash",
    "图片地址指纹": "image_url_hash",
    "图片链接": "image_url_hash",
    "image_url_hash": "image_url_hash",
}

HASH_LEN = 16


def make_key(question: str, image_hash: str = "") -> str:
    """题库主键。题目内容全在图片里时，必须把图片指纹算进去，否则同一套话会共用一个键。"""
    key = normalize_question(question)
    if image_hash:
        return f"{key}#img{image_hash[:HASH_LEN]}"
    return key


def url_key_base(question: str) -> str:
    """URL 键使用的题干基名。

    纯图片题的展示名是 ``[图片题] <字节指纹>``，指纹每台电脑都不同；
    直接拿来拼键会让 URL 键也随机器变化，跨设备共享就失效了。
    """
    raw = (question or "").strip()
    if raw.startswith("[图片题]"):
        return "图片题"
    return normalize_question(question)


def make_url_key(question: str, url_hash: str = "") -> str:
    """URL 版图片键：同一张图在不同电脑上字节不同，但 URL 相同。"""
    if not url_hash:
        return ""
    base = url_key_base(question)
    if not base:
        return ""
    return f"{base}#url{url_hash[:HASH_LEN]}"

HEADER = """# OCS 本地题库

> 由本地题库程序自动维护，也可以手工编辑。
> 每条记录以 `## 题干` 开头，字段写成 `- 名称: 值`，`- 选项:` 下面用 `  - A. xxx` 逐行列出。

"""


@dataclass
class BankEntry:
    key: str
    question: str
    qtype: str = ""
    options: list[str] = field(default_factory=list)
    answer_labels: str = ""
    answer_text: str = ""
    explain: str = ""
    source: str = "llm"
    updated: str = ""
    file: str = ""
    # 题干只有 [图片N] 占位符时，把图片指纹并入缓存键
    image_hash: str = ""
    # 图片 URL 的指纹（跨设备稳定），用于多台电脑共享缓存；老条目可能为空
    image_url_hash: str = ""
    # md 里是否显式写了「答案内容」（填空题必须写，否则重载后无法区分答案里是不是含分隔符）
    answer_text_set: bool = False

    def option_objects(self):
        return parse_options("\n".join(self.options))

    def to_markdown(self) -> str:
        lines: list[str] = [f"## {_one_line(self.question)}", ""]
        if self.qtype:
            lines.append(f"- 类型: {self.qtype}")
        if self.options:
            lines.append("- 选项:")
            for opt in self.options:
                lines.append(f"  - {_one_line(opt)}")
        lines.append(f"- 答案: {self.answer_labels or self.answer_text}")
        derived = self.derive_answer_text()
        # 填空题没有选项可还原，必须把答案原文写进 md；其它题型只在无法还原时才写
        if self.answer_text and (self.qtype == "completion" or self.answer_text != derived):
            lines.append(f"- 答案内容: {_one_line(self.answer_text)}")
        if self.explain:
            lines.append(f"- 解析: {_one_line(self.explain)}")
        lines.append(f"- 来源: {self.source}")
        if self.image_hash:
            lines.append(f"- 图片指纹: {self.image_hash[:HASH_LEN]}")
        if self.image_url_hash:
            lines.append(f"- 图片地址: {self.image_url_hash[:HASH_LEN]}")
        lines.append(f"- 更新时间: {self.updated or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        return "\n".join(lines) + "\n"

    def derive_answer_text(self) -> str:
        """根据字母答案和选项还原出「回传 OCS 的答案字符串」。"""
        if not self.answer_labels:
            return self.answer_text
        options = self.option_objects()
        if not options:
            # 填空题没有选项，答案本身就是文本（`- 答案: xxx`）
            return self.answer_labels
        if not re.fullmatch(r"[A-Za-z#\s]+", self.answer_labels):
            # 不是字母答案（例如填空题文本），直接返回
            return self.answer_labels
        by_label = {opt.label: opt.raw for opt in options}
        parts: list[str] = []
        for label in re.split(r"[#\s,，]+", self.answer_labels.strip()):
            if not label:
                continue
            parts.append(by_label.get(label.upper(), label))
        return "#".join(parts) if parts else self.answer_text


def _one_line(text: str) -> str:
    # 展示用文本保留原始全角标点，只把换行压成空格
    text = _ONE_LINE_RE.sub(" ", clean_text(text or "", nfkc=False)).strip()
    return text


def options_similarity(left: list[str], right: list[str]) -> float:
    """比较两组选项的相似度（与顺序无关），取值 0~1。"""
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    a = "|".join(sorted(normalize_option(x) for x in left if normalize_option(x)))
    b = "|".join(sorted(normalize_option(x) for x in right if normalize_option(x)))
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def strip_letters(answer: str) -> str:
    return re.sub(r"[\s,，.。．、#|;;]+", "", answer or "").upper()


class Bank:
    """题库集合。所有 .md 文件共用一个索引。"""

    def __init__(
        self,
        directory: str | Path,
        default_file: str | Path,
        *,
        fuzzy: bool = True,
        fuzzy_threshold: float = 0.92,
        fuzzy_max_chars: int = 800,
        verify_options: bool = True,
        option_threshold: float = 0.72,
        update_existing: bool = True,
    ) -> None:
        self.directory = Path(directory)
        self.default_file = Path(default_file)
        self.fuzzy = fuzzy
        self.fuzzy_threshold = fuzzy_threshold
        # 超长题干（阅读理解）不做模糊匹配：同一篇文章的不同小题相似度极高，
        # 模糊命中会串答案；而旧版被截断的题干也会因为前缀相同被误命中。
        self.fuzzy_max_chars = fuzzy_max_chars
        self.verify_options = verify_options
        self.option_threshold = option_threshold
        self.update_existing = update_existing

        self._lock = threading.RLock()
        self._entries: list[BankEntry] = []
        self._index: dict[str, list[BankEntry]] = {}
        self._by_file: dict[Path, list[BankEntry]] = {}

    # -- 加载 ---------------------------------------------------------------

    def load(self) -> int:
        with self._lock:
            self._entries = []
            self._index = {}
            self._by_file = {}
            if not self.directory.exists():
                self.directory.mkdir(parents=True, exist_ok=True)
            for path in sorted(self.directory.glob("*.md")):
                entries = self._parse_file(path)
                if not entries:
                    continue
                self._by_file[path] = entries
                for entry in entries:
                    self._entries.append(entry)
                    self._index.setdefault(entry.key, []).append(entry)
                    url_key = make_url_key(entry.question, entry.image_url_hash)
                    if url_key and url_key != entry.key:
                        self._index.setdefault(url_key, []).append(entry)
            return len(self._entries)

    def _parse_file(self, path: Path) -> list[BankEntry]:
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        entries: list[BankEntry] = []
        blocks: list[list[str]] = []
        current: list[str] = []
        for line in content.splitlines():
            if line.startswith("## "):
                if current:
                    blocks.append(current)
                current = [line]
            elif current:
                current.append(line)
        if current:
            blocks.append(current)

        for block in blocks:
            entry = self._parse_block(block, path)
            if entry:
                entries.append(entry)
        return entries

    def _parse_block(self, block: list[str], path: Path) -> BankEntry | None:
        question = block[0][3:].strip()
        if not question:
            return None
        fields: dict[str, str] = {}
        options: list[str] = []
        section = ""
        for raw_line in block[1:]:
            line = raw_line.strip()
            if not line:
                continue
            if line == "-":
                # 旧版本写出的空选项行（`  - `），还原成空字符串，便于识别为脏数据
                if section == "options":
                    options.append("")
                continue
            if line.startswith("- "):
                match = _FIELD_RE.match(line)
                if match:
                    raw_name = match.group(1).strip()
                    name = _FIELD_ALIASES.get(raw_name.lower(), "")
                    value = match.group(2).strip()
                    if name == "type":
                        section = ""
                        fields["type"] = value
                    elif name == "answer":
                        section = ""
                        fields["answer"] = value
                    elif name == "answer_text":
                        section = ""
                        fields["answer_text"] = value
                    elif name == "explain":
                        section = ""
                        fields["explain"] = value
                    elif name == "source":
                        section = ""
                        fields["source"] = value
                    elif name == "updated":
                        section = ""
                        fields["updated"] = value
                    elif name == "image_hash":
                        section = ""
                        fields["image_hash"] = value
                    elif name == "image_url_hash":
                        section = ""
                        fields["image_url_hash"] = value
                    elif raw_name in ("选项", "options", "Options"):
                        section = "options"
                        if value:
                            options.append(value)
                    elif section == "options":
                        # "A. 甲的答案: xxx" 这种选项内容也带冒号，按选项处理
                        options.append(line[2:].strip())
                    else:
                        section = ""
                    continue
                if section == "options":
                    options.append(line[2:].strip())
                continue
            if section == "options":
                # 兼容没有 "- " 的缩进选项
                options.append(line)

        entry = BankEntry(
            key=make_key(question, fields.get("image_hash", "")),
            question=question,
            qtype=fields.get("type", ""),
            options=options,
            answer_labels=fields.get("answer", ""),
            answer_text=fields.get("answer_text", ""),
            explain=fields.get("explain", ""),
            source=fields.get("source", "bank"),
            updated=fields.get("updated", ""),
            file=str(path),
            image_hash=fields.get("image_hash", ""),
            image_url_hash=fields.get("image_url_hash", ""),
            answer_text_set="answer_text" in fields,
        )
        if not entry.answer_labels and entry.answer_text:
            entry.answer_labels = entry.answer_text
        if not entry.key:
            return None
        if not entry.answer_text:
            entry.answer_text = entry.derive_answer_text()
        return entry

    # -- 查询 ---------------------------------------------------------------

    def lookup(
        self,
        question: str,
        options: list[str] | str,
        *,
        image_hash: str = "",
        url_hash: str = "",
        qtype: str = "",
    ) -> tuple[BankEntry | None, float]:
        """返回 (命中的条目, 匹配分)。未命中时返回 (None, 0)。

        ``qtype`` 会参与过滤：同一道题在不同平台/题型下答案可能不同，
        多选绝不能复用单选的缓存。

        图片题有两条键：URL 键（跨设备稳定）优先，其次字节指纹键（同一台机器）。
        旧条目只有字节键，命中后再由 :meth:`attach_image_url` 补上 URL 键。
        """
        keys = [key for key in (make_url_key(question, url_hash), make_key(question, image_hash)) if key]
        if not keys:
            return None, 0.0
        key = keys[-1]

        option_list = options if isinstance(options, list) else _split_options(options)
        with self._lock:
            best: BankEntry | None = None
            best_score = 0.0
            for lookup_key in keys:
                for entry in reversed(self._index.get(lookup_key, [])):
                    if not self._type_ok(entry, qtype) or self._is_stale(entry):
                        continue
                    score = self._score(entry, option_list)
                    if score > best_score:
                        best, best_score = entry, score
                if best is not None and best_score >= self.option_threshold:
                    return best, best_score

            # 带图片键的条目、以及超长题干（阅读理解）都只做精确匹配
            if (
                not self.fuzzy
                or image_hash
                or url_hash
                or len(key) < 6
                or len(key) > self.fuzzy_max_chars
            ):
                return None, 0.0

            for entry in reversed(self._entries):
                if entry.key == key:
                    continue
                if not self._type_ok(entry, qtype) or self._is_stale(entry):
                    continue
                if not self._length_ok(entry.key, key):
                    continue
                matcher = SequenceMatcher(None, key, entry.key)
                if matcher.quick_ratio() < self.fuzzy_threshold:
                    continue
                ratio = matcher.ratio()
                if ratio < self.fuzzy_threshold:
                    continue
                score = self._score(entry, option_list) * ratio
                if score > best_score:
                    best, best_score = entry, score
            if best is not None and best_score >= self.option_threshold:
                return best, best_score
        return None, 0.0

    @staticmethod
    def stale_reason(entry: BankEntry) -> str:
        """判断条目是否不可靠，返回原因（空字符串表示正常）。"""
        if (
            _PLACEHOLDER_RE.search(entry.question)
            and not entry.image_hash
            and not entry.image_url_hash
        ):
            return "图片题无指纹"
        if any(not (option or "").strip() for option in entry.options):
            return "选项有空项"
        # 旧版填空题没存「答案内容」，答案里带 # / | / ; 时无法判断是几个空，
        # 直接放过会填错（# 被当分隔符），这里让它重新作答并存成可解析的形式
        if entry.qtype == "completion" and not entry.answer_text_set:
            text = entry.answer_labels or ""
            if any(token in text for token in ("#", "|", ";", "；")):
                return "填空题答案含分隔符"
        return ""

    @classmethod
    def _is_stale(cls, entry: BankEntry) -> bool:
        return bool(cls.stale_reason(entry))

    @staticmethod
    def _type_ok(entry: BankEntry, qtype: str) -> bool:
        """题型一致才允许命中；任一方未知（手工添加的旧条目）时放行。"""
        if not qtype or not entry.qtype:
            return True
        return entry.qtype == qtype

    def _score(self, entry: BankEntry, option_list: list[str]) -> float:
        if not self.verify_options:
            return 1.0
        return options_similarity(entry.options, option_list)

    @staticmethod
    def _length_ok(a: str, b: str) -> bool:
        longer = max(len(a), len(b))
        if longer == 0:
            return False
        return abs(len(a) - len(b)) / longer <= 0.3

    # -- 写入 ---------------------------------------------------------------

    def save(self, entry: BankEntry) -> str:
        """写入题库，返回 'created' / 'updated' / 'skipped'。"""
        if not entry.key:
            entry.key = normalize_question(entry.question)
        if not entry.key:
            return "skipped"
        entry.updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with self._lock:
            # 同一道题可能通过字节键或 URL 键找到（另一台电脑上字节不同、URL 相同）
            candidates: list[BankEntry] = []
            seen_ids: set[int] = set()
            for key in (entry.key, make_url_key(entry.question, entry.image_url_hash)):
                if not key:
                    continue
                for existing in self._index.get(key, []):
                    if id(existing) in seen_ids:
                        continue
                    seen_ids.add(id(existing))
                    candidates.append(existing)

            target: BankEntry | None = None
            for existing in candidates:
                if not self._type_ok(existing, entry.qtype):
                    continue
                if options_similarity(existing.options, entry.options) >= 0.9:
                    target = existing
                    break

            if target is not None and self.update_existing:
                target.qtype = entry.qtype
                target.options = entry.options or target.options
                target.answer_labels = entry.answer_labels
                target.answer_text = entry.answer_text
                target.answer_text_set = True
                target.explain = entry.explain or target.explain
                target.source = entry.source
                target.updated = entry.updated
                if entry.image_hash and not target.image_hash:
                    target.image_hash = entry.image_hash
                    self._index.setdefault(make_key(target.question, entry.image_hash), []).append(target)
                if entry.image_url_hash and not target.image_url_hash:
                    target.image_url_hash = entry.image_url_hash
                    url_key = make_url_key(target.question, entry.image_url_hash)
                    self._index.setdefault(url_key, []).append(target)
                self._rewrite_file(Path(target.file or self.default_file))
                return "updated"

            entry.file = str(self.default_file)
            # 新写入的条目一定会在 md 里写「答案内容」，同步标记，
            # 否则同进程内它会被 _is_stale 当成「旧版填空题」而无法命中。
            entry.answer_text_set = bool(entry.answer_text)
            self.directory.mkdir(parents=True, exist_ok=True)
            new_file = not self.default_file.exists()
            with self.default_file.open("a", encoding="utf-8", newline="\n") as fh:
                if new_file:
                    fh.write(HEADER)
                else:
                    fh.write("\n")
                fh.write(entry.to_markdown())
            self._entries.append(entry)
            self._index.setdefault(entry.key, []).append(entry)
            url_key = make_url_key(entry.question, entry.image_url_hash)
            if url_key and url_key != entry.key:
                self._index.setdefault(url_key, []).append(entry)
            self._by_file.setdefault(self.default_file, []).append(entry)
            return "created"

    def _rewrite_file(self, path: Path) -> None:
        entries = self._by_file.get(path)
        if entries is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        body = HEADER + "\n".join(entry.to_markdown() for entry in entries)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(body, encoding="utf-8", newline="\n")
        os.replace(tmp, path)

    # -- 统计 ---------------------------------------------------------------

    def stats(self) -> dict[str, object]:
        with self._lock:
            files = sorted(self._by_file)
            return {
                "entries": len(self._entries),
                "files": [
                    {"path": str(p), "entries": len(self._by_file[p])} for p in files
                ],
                "directory": str(self.directory),
            }

    def search(self, keyword: str, limit: int = 20) -> list[BankEntry]:
        keyword = normalize_question(keyword)
        with self._lock:
            if not keyword:
                return list(reversed(self._entries))[:limit]
            hits = [e for e in self._entries if keyword in e.key]
            return list(reversed(hits))[:limit]

    # -- 维护 ---------------------------------------------------------------

    def stale_entries(self) -> list[BankEntry]:
        """旧版本留下的不可靠条目（图片题无指纹 / 选项有空项）。"""
        with self._lock:
            return [e for e in self._entries if self._is_stale(e)]

    def attach_image_url(self, entry: BankEntry, url_hash: str) -> bool:
        """给旧条目补上 URL 键（自愈），让它能被其它电脑共享。返回是否写入了文件。"""
        if not url_hash:
            return False
        with self._lock:
            if entry.image_url_hash:
                return False
            entry.image_url_hash = url_hash
            key = make_url_key(entry.question, url_hash)
            if key and entry not in self._index.get(key, []):
                self._index.setdefault(key, []).append(entry)
            self._rewrite_file(Path(entry.file or self.default_file))
            return True

    def merge_image_entries(self, *, dry_run: bool = True) -> list[BankEntry]:
        """合并「同题干 + 同题型 + 同 URL 键 + 选项相似」的重复条目。

        只处理双方都有 URL 键的条目——字节指纹不同但 URL 相同，才能确定是同一张图。
        """
        with self._lock:
            groups: dict[tuple[str, str, str], list[BankEntry]] = {}
            for entry in self._entries:
                if not entry.image_url_hash:
                    continue
                group_key = (
                    url_key_base(entry.question),
                    entry.qtype,
                    entry.image_url_hash[:HASH_LEN],
                )
                groups.setdefault(group_key, []).append(entry)

            removed: list[BankEntry] = []
            for entries in groups.values():
                if len(entries) < 2:
                    continue
                keep = max(entries, key=lambda item: (bool(item.answer_text), item.updated))
                for other in entries:
                    if other is keep:
                        continue
                    if options_similarity(other.options, keep.options) < 0.9:
                        continue
                    keep.explain = keep.explain or other.explain
                    keep.source = keep.source or other.source
                    if not keep.image_hash and other.image_hash:
                        keep.image_hash = other.image_hash
                    removed.append(other)
            if dry_run or not removed:
                return removed
            self._remove_entries(removed)
            return removed

    def purge_stale(self, *, dry_run: bool = True) -> list[BankEntry]:
        """删掉不可靠条目，返回被删（或将被删）的列表。"""
        with self._lock:
            removed = [e for e in self._entries if self._is_stale(e)]
            if dry_run or not removed:
                return removed
            self._remove_entries(removed)
            return removed

    def forget(self, keyword: str, *, dry_run: bool = True) -> list[BankEntry]:
        """按题干关键词删除条目（答错了想重新问一遍时用）。"""
        needle = normalize_question(keyword)
        with self._lock:
            if not needle:
                return []
            removed = [e for e in self._entries if needle in e.key]
            if dry_run or not removed:
                return removed
            self._remove_entries(removed)
            return removed

    def _remove_entries(self, removed: list[BankEntry]) -> None:
        removed_ids = {id(e) for e in removed}
        self._entries = [e for e in self._entries if id(e) not in removed_ids]
        for key, entries in list(self._index.items()):
            kept = [e for e in entries if id(e) not in removed_ids]
            if kept:
                self._index[key] = kept
            else:
                self._index.pop(key, None)
        for path, entries in self._by_file.items():
            self._by_file[path] = [e for e in entries if id(e) not in removed_ids]
        for path in list(self._by_file):
            self._backup(path)
            self._rewrite_file(path)

    @staticmethod
    def _backup(path: Path) -> Path | None:
        if not path.exists():
            return None
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = path.with_name(f"{path.stem}.{stamp}.bak")
        try:
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            return backup
        except OSError:
            return None


def _split_options(options: str | list[str]) -> list[str]:
    if isinstance(options, list):
        return options
    return [line for line in str(options or "").splitlines() if line.strip()]
