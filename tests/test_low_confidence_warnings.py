"""O5 (2026-12-06 复盘): 低置信段告警回归测试。

抖音实录暴露的破碎输出(「深识到饮食」「公牌也没飙销」)在 faster-whisper
侧伴随低 avg_logprob / 高 compression_ratio, 但管线此前把这两个信号直接
丢弃, 破碎串无任何告警, 全靠人工通读撞见。本组测试钉住三件事:
1. faster-whisper 转录器不再丢弃 avg_logprob / compression_ratio;
2. 纯函数 ``flag_low_confidence_segments`` 按保守阈值分级;
3. markdown 成稿对低置信段给出可见告警行(只告警, 不改稿)。
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediascribe.markdown_builder import build_markdown
from mediascribe.models import flag_low_confidence_segments
from mediascribe.transcribers import faster_whisper as fw
from mediascribe.transcribers.faster_whisper import FasterWhisperTranscriber


class TestFlagLowConfidenceSegments(unittest.TestCase):
    def test_flags_low_logprob_and_high_ratio(self):
        segs = [
            {"text": "今天我们讲马原", "start": 0.0, "avg_logprob": -0.2, "compression_ratio": 1.2},
            {
                "text": "深识到饮食",
                "start": 66.0,
                "avg_logprob": -0.95,
                "compression_ratio": 1.1,
            },
            {
                "text": "啊啊啊啊啊",
                "start": 120.0,
                "avg_logprob": -0.3,
                "compression_ratio": 2.8,
            },
        ]
        flags = flag_low_confidence_segments(segs)
        self.assertEqual(len(flags), 2)
        self.assertEqual(flags[0]["start"], 66.0)
        self.assertTrue(any("avg_logprob" in r for r in flags[0]["reasons"]))
        self.assertEqual(flags[1]["start"], 120.0)
        self.assertTrue(any("compression_ratio" in r for r in flags[1]["reasons"]))

    def test_normal_segments_not_flagged(self):
        segs = [
            {"text": "正常输出", "start": 0.0, "avg_logprob": -0.3, "compression_ratio": 1.5},
            {"text": "边界值", "start": 1.0, "avg_logprob": -0.8, "compression_ratio": 2.4},
        ]
        self.assertEqual(flag_low_confidence_segments(segs), [])

    def test_missing_or_non_numeric_confidence_ignored(self):
        segs = [
            {"text": "无置信字段", "start": 0.0},
            {"text": "脏值", "start": 1.0, "avg_logprob": "bad", "compression_ratio": None},
        ]
        self.assertEqual(flag_low_confidence_segments(segs), [])
        self.assertEqual(flag_low_confidence_segments(None), [])


class _FakeSeg:
    def __init__(self, text, start, end, avg_logprob=None, compression_ratio=None):
        self.text = text
        self.start = start
        self.end = end
        self.avg_logprob = avg_logprob
        self.compression_ratio = compression_ratio


class _FakeInfo:
    language = "zh"


class _FakeModel:
    def __init__(self, segs):
        self._segs = segs

    def transcribe(self, path, **kwargs):
        return iter(self._segs), _FakeInfo()


class TestTranscriberCapturesConfidence(unittest.TestCase):
    def test_transcribe_keeps_confidence_fields(self):
        tr = FasterWhisperTranscriber("small", device="cpu")
        tr._model = _FakeModel(
            [
                _FakeSeg("破碎串", 0.0, 2.0, avg_logprob=-0.95, compression_ratio=1.1),
                _FakeSeg("无字段段", 2.0, 4.0),
            ]
        )
        with mock.patch.object(fw, "_probe_duration_seconds", return_value=None):
            result = tr.transcribe("fake.wav", language="zh")
        segs = result["segments"]
        self.assertEqual(segs[0]["avg_logprob"], -0.95)
        self.assertEqual(segs[0]["compression_ratio"], 1.1)
        # 引擎没给置信度的段(其他引擎/桩)不添假字段
        self.assertNotIn("avg_logprob", segs[1])

    def test_transcribe_without_confidence_fields_omits_keys(self):
        tr = FasterWhisperTranscriber("small", device="cpu")
        tr._model = _FakeModel([_FakeSeg("普通", 0.0, 1.0)])
        with mock.patch.object(fw, "_probe_duration_seconds", return_value=None):
            result = tr.transcribe("fake.wav", language="zh")
        self.assertNotIn("avg_logprob", result["segments"][0])


class TestMarkdownWarning(unittest.TestCase):
    def _transcription(self, segs):
        return {"text": "全文", "segments": segs, "model": "large-v3", "language": "zh"}

    def test_warning_line_present_when_low_confidence(self):
        segs = [
            {"text": "正常", "start": 0.0, "end": 5.0, "avg_logprob": -0.2},
            {
                "text": "深识到饮食",
                "start": 66.0,
                "end": 68.0,
                "avg_logprob": -0.95,
                "compression_ratio": 1.1,
            },
        ]
        md = build_markdown("t", "全文", self._transcription(segs), None)
        self.assertIn("低置信告警", md)
        self.assertIn("01:06", md)  # 66s → [01:06]
        self.assertIn("avg_logprob<-0.8", md)

    def test_no_warning_line_when_all_confident(self):
        segs = [{"text": "正常", "start": 0.0, "end": 5.0, "avg_logprob": -0.2}]
        md = build_markdown("t", "全文", self._transcription(segs), None)
        self.assertNotIn("低置信告警", md)

    def test_no_warning_without_segments(self):
        md = build_markdown("t", "全文", {"text": "全文", "model": "m"}, None)
        self.assertNotIn("低置信告警", md)


if __name__ == "__main__":
    unittest.main()
