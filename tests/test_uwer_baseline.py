"""U-WER baseline harness — reference-extraction contracts."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "scripts" / "bench" / "uwer_baseline.py"


def _load():
    spec = importlib.util.spec_from_file_location("mediascribe_uwer_baseline", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# Mirrors the delivered five-section review format: the body between
# 「## 转录内容（审校版）」 and 「### 审校说明」 is subdivided into h3
# scene headings (real 郭芙 episode doc has eight of them).
REVIEW_DOC = """# 转录稿（人工审校版）

## 基本信息

- 来源：抖音 7712442033104801087
- 时长：8:31

## 核心内容蒸馏（精华版）

- 蒸馏要点一行。

## 转录内容（审校版）

### 冷开场

**六神磊磊**：郭芙真的爱杨过吗？

### 风陵渡口的怒火

**六神磊磊**：风陵渡口初相遇，一见杨过误终身。

### 审校说明（修正要点与存疑项）

- 白骨经→白骨精 等 19 组修正。
- 存疑保留 4 处。
"""


class TestLoadReference:
    @pytest.fixture()
    def review(self, tmp_path: Path) -> Path:
        doc = tmp_path / "review.md"
        doc.write_text(REVIEW_DOC, encoding="utf-8")
        return doc

    def test_review_body_not_truncated_at_h3_sections(self, review: Path) -> None:
        """Body between 转录内容 and 审校说明 keeps text from all h3 sections.

        Regression: the bare-string fallback stop ``"## "`` also matched
        inside ``"### "`` headings, truncating the body at the first h3
        heading (real-run reference collapsed to 3 chars, CER garbage).
        """
        harness = _load()
        ref = harness.load_reference(review)
        assert "郭芙真的爱杨过吗" in ref
        assert "风陵渡口初相遇" in ref
        assert "一见杨过误终身" in ref

    def test_stops_before_review_notes_section(self, review: Path) -> None:
        harness = _load()
        ref = harness.load_reference(review)
        assert "白骨经" not in ref
        assert "存疑保留" not in ref

    def test_split_heading_line_itself_excluded(self, review: Path) -> None:
        """The 「（审校版）」 remnant of the split heading must not leak in."""
        harness = _load()
        ref = harness.load_reference(review)
        assert "审校版" not in ref

    def test_front_matter_excluded(self, review: Path) -> None:
        harness = _load()
        ref = harness.load_reference(review)
        assert "蒸馏要点" not in ref
        assert "831" not in ref and "来源" not in ref

    def test_truncates_at_later_h2_section(self, tmp_path: Path) -> None:
        """Without 审校说明, the body still ends at the next real h2 line."""
        harness = _load()
        doc = tmp_path / "review.md"
        doc.write_text(
            "## 转录内容（审校版）\n\n### 冷开场\n\n郭芙内容正文。\n\n## 花絮\n\n幕后花絮正文。\n",
            encoding="utf-8",
        )
        ref = harness.load_reference(doc)
        assert "郭芙内容正文" in ref
        assert "幕后花絮" not in ref

    def test_plain_text_passthrough(self, tmp_path: Path) -> None:
        harness = _load()
        doc = tmp_path / "plain.txt"
        doc.write_text("只是纯文本，没有标题结构。", encoding="utf-8")
        assert harness.load_reference(doc) == "只是纯文本没有标题结构"


class TestBuildPrompt:
    """Prompt configs must mirror the product's reachable states.

    Regression (2026-12-08 郭芙集): the first ``none`` draft used a bare
    template-only prompt — a state the product can never reach (theme=None
    still injects global unthemed terms), and it collapsed large-v3 into
    the「明镜与点点」hallucination loop on AIGC audio (5/5 runs).
    """

    @pytest.fixture()
    def harness(self, monkeypatch):
        module = _load()
        calls: list = []

        def fake_get_prompt_terms(*, themes=None, **_kw):
            calls.append(themes)
            key = tuple(themes) if themes else None
            return {
                None: "全局词条甲、全局词条乙",
                ("shendiao",): "神雕专名甲、神雕专名乙",
                ("xiyou",): "西游专名甲、西游专名乙",
            }.get(key, "题材词条占位")

        monkeypatch.setattr(module, "get_prompt_terms", fake_get_prompt_terms)
        monkeypatch.setattr(module, "get_prompt_template", None)
        return module, calls

    def test_none_uses_unthemed_global_terms(self, harness) -> None:
        module, calls = harness
        prompt = module.build_prompt("none", "shendiao", "xiyou")
        assert "全局词条甲、全局词条乙" in prompt
        assert calls == [None]

    def test_correct_passes_single_theme(self, harness) -> None:
        module, calls = harness
        prompt = module.build_prompt("correct", "shendiao", "xiyou")
        assert "神雕专名甲、神雕专名乙" in prompt
        assert calls == [["shendiao"]]

    def test_mismatch_passes_single_theme(self, harness) -> None:
        module, calls = harness
        prompt = module.build_prompt("mismatch", "shendiao", "xiyou")
        assert "西游专名甲、西游专名乙" in prompt
        assert calls == [["xiyou"]]

    def test_all_passes_all_known_themes(self, harness) -> None:
        module, calls = harness
        module.build_prompt("all", "shendiao", "xiyou")
        assert calls == [sorted(module.THEME_KEYWORDS)]
