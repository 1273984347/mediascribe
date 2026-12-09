"""FasterWhisperTranscriber 批量推理（batched）路径测试

冲刺 A1（2026-12-09）：``batched=True`` 走 ``BatchedInferencePipeline``
同权重分批解码；checkpoint 会话 / resume 切片 / verify 温度采样三条
路径**必须**自动回退单遍（行为保守优先于速度）。
"""

import unittest
from unittest import mock

from mediascribe.transcribers import faster_whisper as fw
from mediascribe.transcribers.faster_whisper import FasterWhisperTranscriber


class _FakeSeg:
    def __init__(self, text, start, end):
        self.text = text
        self.start = start
        self.end = end


class _FakeInfo:
    language = "zh"


class _FakeModel:
    """单遍路径的假 WhisperModel"""

    def __init__(self):
        self.kwargs_log = []

    def transcribe(self, path, **kwargs):
        self.kwargs_log.append(kwargs)
        return iter([_FakeSeg("单遍", 0.0, 1.0)]), _FakeInfo()


class _FakeBatchedPipeline:
    """批量路径的假 BatchedInferencePipeline"""

    def __init__(self, model):
        self.wrapped_model = model
        self.kwargs_log = []

    def transcribe(self, path, **kwargs):
        self.kwargs_log.append(kwargs)
        return iter([_FakeSeg("批量", 0.0, 1.0)]), _FakeInfo()


class _FakeSession:
    """checkpoint 会话桩：只实现 accept()"""

    def __init__(self):
        self.segments = []

    def accept(self, seg):
        self.segments.append(seg)
        return seg


def _make(model, *, batched=False):
    tr = FasterWhisperTranscriber("small", device="cpu", batched=batched)
    tr._model = model
    return tr


class TestBatchedPath(unittest.TestCase):
    def setUp(self):
        self.factory_calls = []
        self.pipeline = None

        def _factory(model):
            self.factory_calls.append(model)
            self.pipeline = _FakeBatchedPipeline(model)
            return self.pipeline

        self._patcher = mock.patch.object(fw, "_new_batched_pipeline", side_effect=_factory)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_default_uses_sequential_model(self):
        """默认（batched=False）行为不变：直调 model.transcribe。"""
        model = _FakeModel()
        tr = _make(model)
        result = tr.transcribe("fake.wav", language="zh")
        self.assertEqual(len(model.kwargs_log), 1)
        self.assertEqual(self.factory_calls, [])
        self.assertEqual(result["text"], "单遍")

    def test_batched_uses_pipeline_with_batch_size(self):
        model = _FakeModel()
        tr = _make(model, batched=True)
        result = tr.transcribe("fake.wav", language="zh")
        self.assertEqual(len(self.pipeline.kwargs_log), 1)
        self.assertEqual(self.pipeline.kwargs_log[0]["batch_size"], fw._BATCHED_SIZE)
        self.assertEqual(model.kwargs_log, [])
        self.assertEqual(result["text"], "批量")
        self.assertEqual(result["segments"][0]["text"], "批量")

    def test_batched_pipeline_reused_across_calls(self):
        tr = _make(_FakeModel(), batched=True)
        tr.transcribe("a.wav", language="zh")
        tr.transcribe("b.wav", language="zh")
        self.assertEqual(len(self.factory_calls), 1)

    def test_fallback_on_temperature(self):
        """verify 多档温度采样必须走单遍（与主稿解码级独立）。"""
        model = _FakeModel()
        tr = _make(model, batched=True)
        tr.transcribe("fake.wav", language="zh", temperature=[0.0, 0.4])
        self.assertEqual(len(model.kwargs_log), 1)
        self.assertEqual(self.factory_calls, [])

    def test_fallback_on_resume(self):
        """resume 切片（clip_timestamps）路径走单遍。"""
        model = _FakeModel()
        tr = _make(model, batched=True)
        with mock.patch.object(fw, "_probe_duration_seconds", return_value=100.0):
            tr.transcribe("fake.wav", language="zh", resume_start=10.0)
        self.assertEqual(len(model.kwargs_log), 1)
        self.assertEqual(self.factory_calls, [])
        self.assertEqual(model.kwargs_log[0]["clip_timestamps"], [10.0, 100.0])

    def test_fallback_on_checkpoint_session(self):
        """checkpoint 会话（词级合并）路径走单遍。"""
        model = _FakeModel()
        tr = _make(model, batched=True)
        session = _FakeSession()
        tr.transcribe("fake.wav", language="zh", checkpoint_session=session)
        self.assertEqual(len(model.kwargs_log), 1)
        self.assertIs(model.kwargs_log[0]["word_timestamps"], True)
        self.assertEqual(self.factory_calls, [])

    def test_batched_carries_prompt_and_vad(self):
        """批量路径必须携带与单遍相同的语言/prompt/VAD 语义。"""
        tr = _make(_FakeModel(), batched=True)
        tr.transcribe("fake.wav", language="zh", prompt="测试prompt")
        kwargs = self.pipeline.kwargs_log[0]
        self.assertEqual(kwargs["language"], "zh")
        self.assertIsNotNone(kwargs["initial_prompt"])
        self.assertIs(kwargs["vad_filter"], True)
        self.assertEqual(kwargs["vad_parameters"], {"min_silence_duration_ms": 500})


class TestBatchedDecodeParams(unittest.TestCase):
    def test_effective_decode_params_reports_batched_off_by_default(self):
        tr = FasterWhisperTranscriber("small", device="cpu")
        self.assertIs(
            tr.effective_decode_params(language=None, initial_prompt=None)["batched"], False
        )

    def test_effective_decode_params_reports_batched_on(self):
        tr = FasterWhisperTranscriber("small", device="cpu", batched=True)
        self.assertIs(
            tr.effective_decode_params(language=None, initial_prompt=None)["batched"], True
        )


if __name__ == "__main__":
    unittest.main()
