"""Tests for P1 对白轨恢复 — 插段定位/切窗/渲染/编排(注入 fake, 无模型/ffmpeg)。

实弹背景(《命案》第一集, output/reports/2026-12-18-mingan-retro.md):
解说音轨=普通话, 粤语对白在电影原声插段; 主转写 vad on + zh 在插段产出
空段或幻觉串。本模块产品化: 时间戳空洞定位→切窗→强制 yue+vad off→
DSP 预处理→繁转简→分轨 markdown。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import pytest

import mediascribe.dialogue_track as dt
from mediascribe.dialogue_track import (
    DialogueBlock,
    build_dsp_filter,
    build_windows,
    detect_insert_zones,
    render_dialogue_markdown,
)


def _seg(start: float, end: float) -> dict:
    return {"start": start, "end": end, "text": "x"}


# ---------------------------------------------------------------------------
# detect_insert_zones — 插段定位
# ---------------------------------------------------------------------------
class TestDetectInsertZones:
    def test_mid_gap_detected(self) -> None:
        segs = [_seg(0, 10), _seg(30, 40)]  # 20s 空洞
        assert detect_insert_zones(segs, min_gap_s=6.0) == [(10.0, 30.0)]

    def test_small_gap_ignored(self) -> None:
        segs = [_seg(0, 10), _seg(13, 40)]  # 3s < 6s 阈值
        assert detect_insert_zones(segs, min_gap_s=6.0) == []

    def test_leading_gap_detected(self) -> None:
        # 《命案》片头冷开场: 解说从 00:31 才开始
        segs = [_seg(31, 60)]
        assert detect_insert_zones(segs, min_gap_s=6.0) == [(0.0, 31.0)]

    def test_trailing_gap_with_duration(self) -> None:
        segs = [_seg(0, 30)]
        zones = detect_insert_zones(segs, min_gap_s=6.0, audio_duration=48.0)
        assert zones == [(30.0, 48.0)]

    def test_leading_gap_requires_min_gap(self) -> None:
        segs = [_seg(3, 60)]  # 头部 3s < 阈值
        assert detect_insert_zones(segs, min_gap_s=6.0) == []

    def test_empty_segments_with_duration(self) -> None:
        assert detect_insert_zones([], min_gap_s=6.0, audio_duration=30.0) == [(0.0, 30.0)]

    def test_invalid_segments_skipped(self) -> None:
        segs = [{"start": 10, "end": 5}, {"start": "x", "end": "y"}, _seg(0, 8)]
        assert detect_insert_zones(segs, min_gap_s=6.0) == []

    def test_adjacent_segments_no_zone(self) -> None:
        segs = [_seg(0, 10), _seg(10, 20), _seg(20, 30)]
        assert detect_insert_zones(segs, min_gap_s=6.0) == []


# ---------------------------------------------------------------------------
# build_windows — 边距/合并/最短
# ---------------------------------------------------------------------------
class TestBuildWindows:
    def test_margin_applied_and_clamped(self) -> None:
        windows = build_windows([(2.0, 30.0)], margin_s=2.0)
        assert windows == [(0.0, 32.0)]  # 负起点钳到 0

    def test_overlapping_windows_merged(self) -> None:
        # 《命案》实测: 05:22-05:32 与 05:32-06:01 相邻 → 合并为一窗
        windows = build_windows([(322.0, 332.0), (332.0, 361.0)], margin_s=2.0)
        assert windows == [(320.0, 363.0)]

    def test_short_window_dropped(self) -> None:
        # 1s 插段 + 2s 边距 = 5s 窗; min_len 6s → 弃
        assert build_windows([(10.0, 11.0)], margin_s=2.0, min_len_s=6.0) == []

    def test_gap_between_zones_stays_separate(self) -> None:
        windows = build_windows([(10.0, 20.0), (40.0, 50.0)], margin_s=2.0)
        assert windows == [(8.0, 22.0), (38.0, 52.0)]


# ---------------------------------------------------------------------------
# build_dsp_filter — 中置提取/语音频段/降噪
# ---------------------------------------------------------------------------
class TestBuildDspFilter:
    def test_stereo_includes_center_extraction(self) -> None:
        f = build_dsp_filter(stereo=True)
        assert "stereotools" in f and "slev" in f
        assert "highpass" in f and "lowpass" in f and "afftdn" in f
        assert "aresample=16000" in f

    def test_mono_skips_center_extraction(self) -> None:
        f = build_dsp_filter(stereo=False)
        assert "stereotools" not in f
        assert "aresample=16000" in f


# ---------------------------------------------------------------------------
# render_dialogue_markdown — 分轨模板
# ---------------------------------------------------------------------------
class TestRenderDialogueMarkdown:
    def test_recovered_block_with_lines(self) -> None:
        block = DialogueBlock(
            start=0.0,
            end=29.0,
            lines=[
                {"start": 0.0, "end": 5.0, "text": "我計準曬佢流年不利", "avg_logprob": -0.3},
                {"start": 5.0, "end": 10.0, "text": "今日出事仲有死劫", "avg_logprob": -0.9},
            ],
        )
        md = render_dialogue_markdown([block], title="对白轨", source_url=None)
        assert "# " in md
        assert "[00:00-00:05]" in md
        # 文本透传断言用繁简共享字(流年不利/出事/死劫)——繁转简是
        # Windows-only 兜底(to_simplified), Linux CI 原样保留, 断言
        # 简体字形会在 CI 误红(12-18 实锤)
        assert "流年不利" in md
        assert "死劫" in md
        assert "⚠" in md  # 低置信(-0.9)标记
        assert "【电影原声对白" not in md  # 有内容不占位

    def test_empty_block_gets_placeholder(self) -> None:
        block = DialogueBlock(start=131.0, end=170.0, lines=[])
        md = render_dialogue_markdown([block], title="对白轨")
        assert "[02:11-02:50]" in md
        # 语言中立锚点: 空块没有任何识别行(i18n 全局语言不定, 不 assert 文案)
        assert "- [02:" not in md
        assert "- [03:" not in md

    def test_mixed_blocks(self) -> None:
        blocks = [
            DialogueBlock(
                start=0.0,
                end=10.0,
                lines=[{"start": 0, "end": 5, "text": "你好嗎", "avg_logprob": -0.2}],
            ),
            DialogueBlock(start=20.0, end=30.0, lines=[]),
        ]
        md = render_dialogue_markdown(blocks, title="t")
        assert "你好" in md  # 繁简共享前缀(嗎/吗 平台相关)
        assert md.count("## [") == 2


# ---------------------------------------------------------------------------
# recover_dialogue_track — 编排(cut/transcribe 注入 fake)
# ---------------------------------------------------------------------------
class TestRecoverDialogueTrack:
    def _fake_cut(self, cuts: list[tuple[float, float]]) -> Callable:
        def fake_cut(src, start, end, dst, stereo=True, timeout_s=120):
            cuts.append((start, end))
            Path(dst).write_bytes(b"")
            return Path(dst)

        return fake_cut

    def test_orchestration_writes_markdown(self, tmp_path) -> None:
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"")
        out = tmp_path / "ep1-dialogue.md"
        cuts: list[tuple[float, float]] = []

        def fake_speak(model, clip, initial_prompt=None):
            # 模型按 clip 名返回固定行(验证偏移换算)
            return [{"start": 0.0, "end": 5.0, "text": "測試句", "avg_logprob": -0.2}]

        segs = [_seg(0, 10), _seg(30, 40)]
        result = dt.recover_dialogue_track(
            audio,
            segs,
            out,
            model=object(),
            model_name="large-v3",
            cut_fn=self._fake_cut(cuts),
            transcribe_fn=fake_speak,
            source_url="https://example.com/v",
        )
        assert result == out
        assert cuts == [(8.0, 32.0)]  # 边距后切窗
        md = out.read_text(encoding="utf-8")
        assert "[00:08-00:13]" in md  # 相对→绝对时间戳换算
        assert "https://example.com/v" in md
        # 切窗中间产物保留(回听用)
        assert (tmp_path / "ep1-dialogue_clips").exists()

    def test_no_windows_returns_none(self, tmp_path) -> None:
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"")
        out = tmp_path / "ep1-dialogue.md"
        result = dt.recover_dialogue_track(
            audio,
            [_seg(0, 40)],
            out,
            model=object(),
            cut_fn=self._fake_cut([]),
            transcribe_fn=lambda *a, **k: [],
        )
        assert result is None
        assert not out.exists()

    def test_vocal_separate_flag_routes_to_separator(self, tmp_path, monkeypatch) -> None:
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"")
        out = tmp_path / "ep1-dialogue.md"
        calls: list[Path] = []

        def fake_sep(clip, work_dir):
            calls.append(clip)
            return clip, False  # 不可用降级

        monkeypatch.setattr(dt, "separate_vocals", fake_sep)
        segs = [_seg(0, 10), _seg(30, 40)]
        dt.recover_dialogue_track(
            audio,
            segs,
            out,
            model=object(),
            cut_fn=self._fake_cut([]),
            transcribe_fn=lambda *a, **k: [],
            vocal_separate=True,
        )
        assert len(calls) == 1  # 走了分离入口(降级不阻断)

    def test_offsets_accumulate_across_windows(self, tmp_path) -> None:
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"")
        out = tmp_path / "ep1-dialogue.md"
        segs = [_seg(0, 10), _seg(30, 40), _seg(60, 70)]
        seen: list[tuple[float, float]] = []

        def fake_speak(model, clip, initial_prompt=None):
            # 用 clip 路径名反推窗口序号: win_0008→窗1, win_0028→窗2 ...
            return [{"start": 0.0, "end": 2.0, "text": "x", "avg_logprob": -0.2}]

        # 捕获每个窗口的绝对换算: 直接检查输出 md 的时间戳前缀
        result = dt.recover_dialogue_track(
            audio,
            segs,
            out,
            model=object(),
            cut_fn=self._fake_cut(seen),
            transcribe_fn=fake_speak,
        )
        md = out.read_text(encoding="utf-8")
        assert "[00:08-00:10]" in md  # 窗1(8s 起)
        assert "[00:38-00:40]" in md  # 窗2(38s 起)
        assert result == out
