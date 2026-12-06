"""语音键门控纠错器测试（路径二, 2026-12-07）。

四道门行为钉死: G1 拼音相等 / G2 字形重叠≥1（过滤"国服 vs 郭芙"同音
异字真实词）/ G3 词目≥2 字 / G4 正确词目固定点+不连锁。默认不启用,
接线走 opt-in（--phonetic-correct / 配置键 phonetic_correct）。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediascribe.config import Settings
from mediascribe.phonetic_correct import phonetic_correct


class TestFourGates:
    def test_g1_g2_pinyin_equal_with_char_overlap_replaced(self):
        # 郭福: 音同(guofu) + 与"郭芙"共享"郭" → 纠
        fixed, fixes = phonetic_correct("郭福昨天很生气", ["郭芙"])
        assert fixed == "郭芙昨天很生气"
        assert len(fixes) == 1 and fixes[0].old == "郭福" and fixes[0].new == "郭芙"

    def test_g2_rejects_zero_char_overlap_homophone(self):
        # 国服: 音近但与"郭芙"零字符重叠 → 拒绝（真实词保护, U-WER 红线）
        text = "这是国服最强的"
        fixed, fixes = phonetic_correct(text, ["郭芙"])
        assert fixed == text and fixes == []

    def test_g3_rejects_single_char_term(self):
        fixed, fixes = phonetic_correct("这是个错字", ["字"])
        assert fixes == []

    def test_g4_correct_term_occurrences_are_fixed_points(self):
        # 文本中已正确的"郭芙"不动; 只纠"郭福"
        text = "郭芙和郭福都来了"
        fixed, fixes = phonetic_correct(text, ["郭芙"])
        assert fixed == "郭芙和郭芙都来了"
        assert len(fixes) == 1

    def test_no_chained_replacement(self):
        # 替换结果不被再次扫描（一次从左到右, 不连锁）
        fixed, fixes = phonetic_correct("甲乙甲乙", ["甲乙"])
        assert fixed == "甲乙甲乙"  # 已正确的都是固定点
        assert fixes == []

    def test_len_plus_minus_one_window(self):
        # 多字/少字误听窗口（风陵渡口 4 字 vs 风陵渡 3 字误听）
        fixed, fixes = phonetic_correct("在风林渡口遇到", ["风陵渡口"])
        assert fixed == "在风陵渡口遇到"

    def test_empty_vocab_or_text_noop(self):
        assert phonetic_correct("", ["郭芙"]) == ("", [])
        assert phonetic_correct("正常文本", []) == ("正常文本", [])

    @pytest.mark.parametrize(
        "text,term,expected",
        [
            ("福妹来了", "芙妹", "芙妹来了"),  # 福/芙 异字同音+共享"妹"
            ("耶律琦来了", "耶律齐", "耶律齐来了"),  # 琦/齐 音同+共享"耶律"
        ],
    )
    def test_field_regression(self, text, term, expected):
        fixed, _ = phonetic_correct(text, [term])
        assert fixed == expected


# ---------------------------------------------------------------------------
# 接线: AssembleStage._post_process 在题材命中作用域内默认启用语音纠错,
# 提议随 metadata 落盘（审计轨迹）。红线: 无题材=无词表=零操作。
# ---------------------------------------------------------------------------


def test_assemble_post_process_applies_phonetic_fixes(monkeypatch, tmp_path):
    import mediascribe.learn as learn_mod2
    import mediascribe.pipeline_stages as ps_mod

    learn2 = sys.modules.get("mediascribe.learn") or learn_mod2
    ctx = SimpleNamespace(
        settings=Settings(workspace_root=tmp_path),
        prompt_themes=["shendiao"],
        prompt_theme="shendiao",
        text=None,
    )
    # 密封: patch 掉学习词替换（真实本机库已有 (郭福,郭芙) contextual 对,
    # 枚举层会先行替换——此处专测语音泛化层）
    monkeypatch.setattr(learn2, "get_learned_terms", lambda path=None, theme=None, themes=None: {})
    monkeypatch.setattr(learn2, "theme_vocab_nouns", lambda themes, path=None: ["郭芙"])
    text = ps_mod.AssembleStage._post_process("郭福很生气", ctx)
    assert text == "郭芙很生气"
    assert ctx.phonetic_fixes == [[0, "郭福", "郭芙", "郭芙"]]


def test_assemble_post_process_noop_without_theme(monkeypatch, tmp_path):
    import mediascribe.learn as learn_mod2
    import mediascribe.pipeline_stages as ps_mod

    learn2 = sys.modules.get("mediascribe.learn") or learn_mod2
    called = []
    monkeypatch.setattr(learn2, "get_learned_terms", lambda path=None, theme=None, themes=None: {})
    monkeypatch.setattr(
        learn2,
        "theme_vocab_nouns",
        lambda themes, path=None: called.append(themes) or ["郭芙"],
    )
    ctx = SimpleNamespace(
        settings=Settings(workspace_root=tmp_path),
        prompt_themes=[],
        prompt_theme=None,
        text=None,
    )
    text = ps_mod.AssembleStage._post_process("郭福很生气", ctx)
    # 无题材 → 无词表 → 零操作（U-WER 红线结构性成立）
    assert text == "郭福很生气"
    assert called == []
