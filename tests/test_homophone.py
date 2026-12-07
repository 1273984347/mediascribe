"""Tests for U5 同音候选辅助裁决 — mediascribe.homophone + verify 集成.

黄袍怪场 19 组实锤修正绝大多数是三采样同音一致误识 (二十八秀→二十八宿 /
碧月屋→毕月乌 / 五月四→五岳四渎 …)。本组测试钉住: ①tone-less 全拼 key
折叠声调差异 ②词表索引与候选生成 (含前缀兜底) ③verify 报告集成。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediascribe.homophone import build_index, pinyin_key, suggest_homophones
from mediascribe.verify import DivergenceEvidence, build_verify_report


# ---------------------------------------------------------------------------
# pinyin_key — tone-less 全拼, 声调差异折叠
# ---------------------------------------------------------------------------
class TestPinyinKey:
    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ("二十八秀", "二十八宿"),  # xiù 同音
            ("碧月屋", "毕月乌"),  # bì yuè wū
            ("四玉", "四御"),  # sì yù
            ("九药", "九曜"),  # jiǔ yào
            ("石都", "十都"),  # shí dū
            ("丸子山", "碗子山"),  # wán/wǎn 声调差
        ],
    )
    def test_tone_differences_collapse(self, a: str, b: str) -> None:
        assert pinyin_key(a) == pinyin_key(b)

    def test_non_cjk_returns_none(self) -> None:
        assert pinyin_key("abcd123") is None
        assert pinyin_key("") is None


# ---------------------------------------------------------------------------
# suggest_homophones — 精确同音 + 前缀兜底
# ---------------------------------------------------------------------------
INDEX = build_index(
    [
        "二十八宿",
        "四御",
        "九曜",
        "十都",
        "五炁真君",
        "左辅右弼",
        "亢金龙",
        "毕月乌",
        "碗子山",
        "五岳四渎",
        "三清四御",
        "要蒸要煮",
        "巡山",
    ]
)


class TestSuggestHomophones:
    def test_exact_homophone_suggested(self) -> None:
        assert "二十八宿" in suggest_homophones("二十八秀", INDEX)
        assert "毕月乌" in suggest_homophones("碧月屋", INDEX)
        assert "亢金龙" in suggest_homophones("抗金龙", INDEX)
        assert "要蒸要煮" in suggest_homophones("要争要主", INDEX)
        assert "巡山" in suggest_homophones("寻山", INDEX)

    def test_prefix_fallback_for_length_mismatch(self) -> None:
        # 五月四 → 五岳四渎 (词长不一致的同根串)
        assert "五岳四渎" in suggest_homophones("五月四", INDEX)

    def test_exact_form_is_not_suggested(self) -> None:
        # 词目自身不算候选 — 它就是自己, 不是建议
        assert "二十八宿" not in suggest_homophones("二十八宿", INDEX)

    def test_unrelated_word_no_suggestion(self) -> None:
        assert suggest_homophones("孙悟空", INDEX) == []

    def test_max_n_caps_results(self) -> None:
        assert len(suggest_homophones("四玉", INDEX, max_n=1)) == 1

    def test_unavailable_pinyin_degrades_to_empty(self, monkeypatch) -> None:
        # pypinyin 不可用 → key None → 恒空 (fail-open, 审校流程不阻塞)
        monkeypatch.setattr("mediascribe.homophone.pinyin_key", lambda w: None)
        assert suggest_homophones("二十八秀", INDEX) == []


# ---------------------------------------------------------------------------
# verify 报告集成
# ---------------------------------------------------------------------------
class TestVerifyReportIntegration:
    def _evidence(self, main: str, cross: str | None) -> DivergenceEvidence:
        return DivergenceEvidence(
            index=1,
            main=main,
            cross=cross,
            context="…二十八秀很风光的…",
            verdict="第三读",
            window="…二十八秀…",
            timestamp="[00:29]",
        )

    def _report(self, evidences, index) -> str:
        return build_verify_report(
            evidences,
            transcript_path=Path("t.md"),
            sample_path=Path("s.md"),
            audio_path=Path("a.wav"),
            audio_reused=True,
            model="large-v3",
            main_model="large-v3",
            cross_model="small",
            homophone_index=index,
        )

    def test_homophone_hint_rendered(self) -> None:
        report = self._report(
            [self._evidence("二十八秀", "二十八宿")],
            INDEX,
        )
        assert "二十八宿" in report
        # 主稿词与对照稿词的候选合并去重 — 一条 hint 足够
        assert report.count("同音候选") == 1 or "homophone candidates" in report

    def test_no_catalog_no_hint(self) -> None:
        report = self._report(
            [self._evidence("二十八秀", "二十八宿")],
            None,
        )
        assert "同音候选" not in report
        assert "homophone candidates" not in report

    def test_settled_items_get_no_hint(self) -> None:
        ev = self._evidence("二十八秀", "二十八宿")
        ev.verdict = "同主稿"  # 收敛分歧折叠区 — 不加 hint (控噪)
        report = self._report([ev], INDEX)
        assert "同音候选" not in report
