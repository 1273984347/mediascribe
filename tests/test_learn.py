"""Tests for mediascribe.learn v2 — ASR auto-learning module."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediascribe.learn import (
    PROMPT_TERM_BUDGET_MAX_CHARS,
    Correction,
    LearnedTermsDB,
    _load_db,
    _save_db,
    clear_learned_terms,
    compare,
    confirm_term,
    export_terms,
    get_learned_terms,
    get_prompt_terms,
    import_terms,
    learn,
    learn_from_edit,
    remove_term,
)


# ---------------------------------------------------------------------------
# Correction dataclass
# ---------------------------------------------------------------------------
class TestCorrection:
    def test_should_apply_confirmed(self):
        c = Correction(wrong="获取病", right="霍去病", confirmed=True)
        assert c.should_apply() is True
        assert c.confidence == 1.0

    def test_should_apply_below_threshold(self):
        c = Correction(wrong="获取病", right="霍去病", count=1)
        assert c.should_apply() is False
        assert c.confidence < 1.0

    def test_should_apply_at_threshold(self):
        c = Correction(wrong="获取病", right="霍去病", count=2)
        assert c.should_apply() is True

    def test_contexts_limited(self):
        c = Correction(wrong="a", right="b")
        for i in range(10):
            c.contexts.append(f"ctx{i}")
        assert len(c.contexts) == 10  # dataclass doesn't enforce limit


# ---------------------------------------------------------------------------
# LearnedTermsDB
# ---------------------------------------------------------------------------
class TestLearnedTermsDB:
    def test_add_new(self):
        db = LearnedTermsDB()
        c = db.add("获取病", "霍去病", context="霍去病是名将")
        assert c.wrong == "获取病"
        assert c.count == 1
        assert c.confirmed is False

    def test_add_increments_count(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")
        c = db.add("获取病", "霍去病")
        assert c.count == 2
        assert c.confirmed is True  # AUTO_CONFIRM_THRESHOLD=2

    def test_confirm(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")
        assert db.confirm("获取病", "霍去病") is True
        assert db.terms[db._key("获取病", "霍去病")].confirmed is True

    def test_confirm_nonexistent(self):
        db = LearnedTermsDB()
        assert db.confirm("nope", "nope") is False

    def test_remove(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")
        assert db.remove("获取病", "霍去病") is True
        assert len(db.terms) == 0

    def test_get_active_terms(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")  # count=1, not active
        db.add("下水温", "下水文", context="x")
        db.add("下水温", "下水文", context="y")  # count=2, auto-confirmed
        active = db.get_active_terms()
        assert "下水温" in active
        assert "获取病" not in active

    def test_get_unconfirmed(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")
        db.add("下水温", "下水文")
        db.add("下水温", "下水文")  # auto-confirmed
        unconfirmed = db.get_unconfirmed()
        assert len(unconfirmed) == 1

    def test_stats(self):
        db = LearnedTermsDB()
        db.add("获取病", "霍去病")
        db.add("下水温", "下水文")
        db.add("下水温", "下水文")
        stats = db.stats()
        assert stats["total"] == 2
        assert stats["confirmed"] == 1
        assert stats["pending"] == 1
        assert stats["active"] == 1


# ---------------------------------------------------------------------------
# compare() — with pinyin filter
# ---------------------------------------------------------------------------
class TestCompare:
    def test_phonetically_similar_detected(self):
        """获取病 vs 霍去病: pinyin similar → detected."""
        corrections = compare("霍去病是汉代名将", "获取病是汉代名将")
        assert len(corrections) >= 1
        wrongs = [w for w, _r, _ctx in corrections]
        assert any("获取" in w for w in wrongs)

    def test_semantic_diff_filtered(self):
        """鲁迅 vs 周树人: pinyin very different → filtered out."""
        corrections = compare("鲁迅是伟大的作家", "周树人是伟大的作家")
        # "鲁迅" vs "周树人" — pinyin totally different, should be filtered
        for wrong, right, _ctx in corrections:
            assert wrong != "周树人" or right != "鲁迅"

    def test_identical_texts(self):
        assert compare("鲁迅是伟大的作家", "鲁迅是伟大的作家") == []

    def test_empty_strings(self):
        assert compare("", "") == []
        assert compare("hello", "") == []


# ---------------------------------------------------------------------------
# learn_from_edit()
# ---------------------------------------------------------------------------
class TestLearnFromEdit:
    def test_basic_edit(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        db = learn_from_edit(
            "获取病是汉代名将",
            "霍去病是汉代名将",
            path=store,
        )
        assert db.stats()["total"] >= 1

    def test_semantic_edit_filtered(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        db = learn_from_edit(
            "鲁迅是伟大的作家",
            "周树人是伟大的作家",
            path=store,
        )
        # pinyin too different → filtered
        assert db.stats()["total"] == 0

    def test_auto_confirm_on_repeat(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn_from_edit("获取病是名将", "霍去病是名将", path=store)
        learn_from_edit("获取病用兵如神", "霍去病用兵如神", path=store)
        terms = get_learned_terms(path=store)
        assert "获取病" in terms or any("获取" in k for k in terms)


# ---------------------------------------------------------------------------
# learn() / get_learned_terms() / clear_learned_terms()
# ---------------------------------------------------------------------------
class TestLearn:
    def test_save_and_read(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        db = learn([("获取病", "霍去病")], path=store)
        # count=1, below threshold → not active
        terms = get_learned_terms(path=store)
        assert "获取病" not in terms

    def test_auto_confirm_at_threshold(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病")], path=store)
        learn([("获取病", "霍去病")], path=store)
        terms = get_learned_terms(path=store)
        assert "获取病" in terms

    def test_3_tuple_input(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病", "霍去病是名将")], path=store)
        learn([("获取病", "霍去病", "霍去病用兵")], path=store)
        terms = get_learned_terms(path=store)
        assert "获取病" in terms

    def test_self_mapping_skipped(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        db = learn([("鲁迅", "鲁迅")], path=store)
        assert db.stats()["total"] == 0

    def test_clear(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病")], path=store)
        assert store.exists()
        clear_learned_terms(path=store)
        assert not store.exists()


# ---------------------------------------------------------------------------
# confirm_term / remove_term
# ---------------------------------------------------------------------------
class TestConfirmRemove:
    def test_confirm(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病")], path=store)
        # Before confirm: not active
        assert "获取病" not in get_learned_terms(path=store)
        confirm_term("获取病", "霍去病", path=store)
        # After confirm: active
        assert "获取病" in get_learned_terms(path=store)

    def test_remove(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病")], path=store)
        remove_term("获取病", "霍去病", path=store)
        db = learn([], path=store)  # reload
        assert db.stats()["total"] == 0


# ---------------------------------------------------------------------------
# get_prompt_terms()
# ---------------------------------------------------------------------------
class TestPromptTerms:
    def test_empty(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        assert get_prompt_terms(path=store) == ""

    def test_with_active_terms(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        learn([("获取病", "霍去病")], path=store)
        learn([("获取病", "霍去病")], path=store)
        prompt = get_prompt_terms(path=store)
        assert "霍去病" in prompt
        assert "专有名词" in prompt

    def test_recently_added_terms_rank_first(self, tmp_path: Path):
        # 2026-10-02 批四: 注入改 recency 优先 — 旧 count 降序会被 seed --force
        # 重灌膨胀(count 每次 +1), 新回填批次永远挤不进上限(实锤"卦象"集
        # 21 对注入为零)。现按插入序倒取: 高频老词也让位给最新批次
        store = tmp_path / "learned_terms.json"
        for _ in range(5):
            learn([("老错词", "老对词")], path=store)  # count=5, 先插入
        learn([("新错词", "新对词")], path=store)  # count=1, 后插入
        confirm_term("新错词", "新对词", path=store)  # 手动确认后才 active
        prompt = get_prompt_terms(path=store)
        # 2026-12-07 预算管理: recency 高优先(最新批次)排术语串末尾
        assert prompt.index("老对词") < prompt.index("新对词")

    def test_contextual_terms_do_not_leak_into_prompt(self, tmp_path: Path):
        # 2026-12-07 黄袍怪场回填时实锤: should_apply() 不感知题材, contextual
        # 条目(U2 题材内替换)漏进所有题材的 prompt 注入——"巡山/八极"挤占
        # 其他题材预算且可能反向注入错误偏置。contextual 只走 post_process
        # 替换, 不进 prompt; prompt_only 仍按题材门控注入。
        store = tmp_path / "learned_terms.json"
        db = _load_db(store)
        c = db.add("寻山", "巡山")  # xiyou contextual(题材内替换)
        c.theme = "xiyou"
        c.confirmed = True
        p = db.add("李根", "李艮")  # fengshen prompt_only 题材专名
        p.theme = "fengshen"
        p.prompt_only = True
        p.confirmed = True
        g = db.add("错词甲", "对词甲")  # 全局 SAFE 词(themeless)
        g.confirmed = True
        _save_db(db, store)

        no_theme = get_prompt_terms(path=store)
        assert "巡山" not in no_theme  # contextual 不进无题材 prompt
        assert "对词甲" in no_theme  # 全局词正常注入

        fengshen = get_prompt_terms(path=store, theme="fengshen")
        assert "巡山" not in fengshen  # xiyou contextual 不漏进其他题材
        assert "李艮" in fengshen  # prompt_only 题材词正常注入

        xiyou = get_prompt_terms(path=store, theme="xiyou")
        assert "巡山" not in xiyou  # 命中题材也不进 prompt(只走替换)
        assert "对词甲" in xiyou

    def test_multi_theme_rotation_unequal_queues(self, tmp_path: Path):
        # 2026-12-08 U4 轮转实锤: 题材队列耗尽后剩空 deque, `is not None`
        # 判断挡不住 → popleft() IndexError。任意两题材 prompt 词条数不等
        # 即崩(如 xiyou 基础表 + baoxiang 弧表, 短队列耗尽的下一轮崩)。
        store = tmp_path / "learned_terms.json"
        db = _load_db(store)
        for i in range(3):
            c = db.add(f"甲错词{i}", f"甲对词{i}")
            c.theme = "ta"
            c.prompt_only = True
            c.confirmed = True
        c = db.add("乙错词", "乙对词")
        c.theme = "tb"
        c.prompt_only = True
        c.confirmed = True
        g = db.add("错词乙", "对词乙")
        g.confirmed = True  # 全局词
        _save_db(db, store)

        prompt = get_prompt_terms(path=store, themes=["ta", "tb"])  # 不应抛 IndexError
        assert "乙对词" in prompt
        assert "对词乙" in prompt
        for i in range(3):
            assert f"甲对词{i}" in prompt

    def test_has_does_not_duplicate(self, tmp_path: Path):
        # seed 幂等 upsert 依赖: has() 判重, 确认已有条目时 count 不膨胀
        store = tmp_path / "learned_terms.json"
        learn([("错词", "对词")], path=store)
        learn([("错词", "对词")], path=store)
        db = _load_db(store)
        assert db.has("错词", "对词")
        assert not db.has("错词", "别的对")

    def test_prompt_cap_at_40(self, tmp_path: Path):
        # v3.4.3: 上限 30→40(Whisper prompt ~224 tokens 安全内);
        # 2026-10-02 批四起按 recency 排序, cap 语义不变;
        # 2026-12-07 预算管理: 默认预算成为更紧的实际上限——45 对普通词
        # (每对 5 字)按 recency 贪心填到预算即止, 高优先(最新 recency)
        # 保留在末尾;
        # 2026-12-08 U4: 预算 90→150、硬顶 100→180 (弧词表分层注入)。
        store = tmp_path / "learned_terms.json"
        pairs = [(f"错词{i:03d}", f"对词{i:03d}") for i in range(45)]
        learn(pairs, path=store)
        learn(pairs, path=store)
        prompt = get_prompt_terms(path=store)
        body = prompt.replace("视频中可能涉及以下专有名词：", "")
        rights = body.split("、")
        assert len(rights) < 40  # 预算截断
        assert rights[-1] == "对词044"  # recency 最高的保留在末尾
        # 放宽预算(300)被硬顶钳制——条数从常数推导: 首词 4 字符 + 每词 5 字符
        wide = get_prompt_terms(path=store, budget_chars=300)
        expected = 1 + (PROMPT_TERM_BUDGET_MAX_CHARS - len("对词000")) // (len("对词001") + 1)
        assert len(wide.replace("视频中可能涉及以下专有名词：", "").split("、")) == expected


# ---------------------------------------------------------------------------
# export / import
# ---------------------------------------------------------------------------
class TestExportImport:
    def test_export_import_roundtrip(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        export_file = tmp_path / "export.json"

        learn([("获取病", "霍去病")], path=store)
        learn([("获取病", "霍去病")], path=store)
        export_terms(export_file, db_path=store)

        # Verify export file is valid JSON
        data = json.loads(export_file.read_text(encoding="utf-8"))
        assert data["version"] == 2

        # Import into new store
        store2 = tmp_path / "learned_terms2.json"
        db = import_terms(export_file, db_path=store2)
        assert db.stats()["total"] >= 1

    def test_import_overwrite(self, tmp_path: Path):
        store = tmp_path / "learned_terms.json"
        export_file = tmp_path / "export.json"

        learn([("获取病", "霍去病")], path=store)
        export_terms(export_file, db_path=store)

        # Import with no-merge (overwrite)
        store2 = tmp_path / "learned_terms2.json"
        learn([("下水温", "下水文")], path=store2)
        db = import_terms(export_file, merge=False, db_path=store2)
        # Only imported terms, not the old "下水温"
        wrongs = [c.wrong for c in db.terms.values()]
        assert "下水温" not in wrongs


# ---------------------------------------------------------------------------
# Integration: learn → post_process
# ---------------------------------------------------------------------------
class TestLearnIntegration:
    def test_confirmed_terms_used_in_post_process(self, tmp_path: Path):
        """post_process_transcript applies confirmed learned terms."""
        store = tmp_path / "learned_terms.json"
        learn([("长心的", "常为新的")], path=store)
        learn([("长心的", "常为新的")], path=store)  # auto-confirm

        from importlib import import_module
        from unittest.mock import patch

        from mediascribe.post_process import post_process_transcript

        # 包属性 ``mediascribe.learn`` 同时被 __init__ 重绑定为函数，
        # 字符串 patch 目标可能解析到函数而非子模块 — 用 import_module
        # 拿到确定的子模块对象再 patch。
        learn_mod = import_module("mediascribe.learn")
        with patch.object(learn_mod, "learned_terms_path", return_value=store):
            result = post_process_transcript("青年人是长心的", merge_learned=True)
            assert "常为新的" in result
            assert "长心的" not in result

    def test_unconfirmed_terms_not_applied(self, tmp_path: Path):
        """Unconfirmed terms (count < threshold) are NOT applied."""
        store = tmp_path / "learned_terms.json"
        learn([("长心的", "常为新的")], path=store)  # count=1, not active

        from importlib import import_module
        from unittest.mock import patch

        from mediascribe.post_process import post_process_transcript

        learn_mod = import_module("mediascribe.learn")
        with patch.object(learn_mod, "learned_terms_path", return_value=store):
            result = post_process_transcript("青年人是长心的", merge_learned=True)
            # Should NOT be replaced (count=1, below threshold)
            assert "长心的" in result


# ---------------------------------------------------------------------------
# U3 (2026-12-06): learn edit 保守闸 — 仅 right 命中库内已知正确词的
# 候选自动入库, 其余进待审清单。防「语境级修正被语义脑补入库」的
# 10-08 类事故, 同时让单集审校顺手完成回填。
# ---------------------------------------------------------------------------
class TestLearnFromEditTriaged:
    def test_known_right_accepted_unknown_right_pending(self, tmp_path: Path):
        from mediascribe.learn import learn_from_edit_triaged

        store = tmp_path / "terms.json"
        learn([("马元", "马原")], path=store)  # 库内已知 right: 马原
        confirm_term("马元", "马原", path=store)  # 人工核定, 进 active 表

        original = "马元是必修课,获取病是汉代名将"
        corrected = "马原是必修课,霍去病是汉代名将"
        db, report = learn_from_edit_triaged(original, corrected, source="test", path=store)
        # n-gram 分词会把同一处修正拆成重叠复合对; 只要 right 命中
        # 已知词(子串级)即收
        assert any("马原" in r for _, r, _ in report.accepted)
        assert any("霍去病" in r for _, r, _ in report.pending)
        assert any("获取" in w for w, _, _ in report.pending)
        # 只有 accepted 进库(含其 n-gram 复合对); pending 不写库
        active = db.get_active_terms()
        assert "马元" in active
        assert not any("霍去" in w or "获取" in w for w in active)
        assert ("获取病", "霍去病") not in [(c.wrong, c.right) for c in db.terms.values()]

    def test_accepted_count_increases_confirmed_by_known_pair(self, tmp_path: Path):
        from mediascribe.learn import learn_from_edit_triaged

        store = tmp_path / "terms.json"
        original = "马元和马元重复出现"
        corrected = "马原和马原重复出现"
        db, report = learn_from_edit_triaged(original, corrected, path=store)
        assert len(report.accepted) == 0  # 库为空 → 全部 pending
        assert db.stats()["total"] == 0

    def test_write_pending_review_md(self, tmp_path: Path):
        from mediascribe.learn import write_pending_review_md

        out = tmp_path / "pending.md"
        write_pending_review_md(
            [("获取病", "霍去病", "霍去病是汉代名将"), ("获取病", "霍去病", "霍去病北击匈奴")],
            out,
            source="douyin_123",
        )
        text = out.read_text(encoding="utf-8")
        assert "获取病" in text and "霍去病" in text
        assert "douyin_123" in text
        # 同对重复出现合并为一行并标注次数
        assert text.count("霍去病是汉代名将") == 1
        assert "×2" in text
