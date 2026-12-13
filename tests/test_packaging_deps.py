"""P2-4(2026-11-20 架构评审)— 引擎栈转 optional extra 的打包契约。

基础依赖不再含 openai-whisper / torch / torchaudio;
``whisper`` extra 收纳引擎栈;``all`` 必须包含 whisper(安装行为与
瘦身前一致);torch 不在包导入路径上(瘦身后可纯编排层安装)。

2026-12-13 第一性原理清理追加: 基础依赖剔除 ffmpeg-python(全仓零
import, ffmpeg 只作为系统二进制使用)/tqdm/pyyaml(测试专用, 随 dev);
whisper extra 剔除 torchaudio(全仓零 import); [mcp]/[test] extras 整体
删除(mcp_server 是标准库实现, SDK 从未被 import; [test] 是孤儿)。
"""

from __future__ import annotations

import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from packaging.requirements import Requirement

ROOT = Path(__file__).parent.parent

_PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _base_dep_names():
    return [d.split(">")[0].split("<")[0].strip() for d in _PYPROJECT["project"]["dependencies"]]


def test_whisperx_floor_is_official_388():
    extras = _PYPROJECT["project"]["optional-dependencies"]
    whisperx_specs = [spec for spec in extras["whisperx"] if spec.startswith("whisperx")]
    assert whisperx_specs == ["whisperx>=3.8.6,<4"]


def test_whisperx_extra_accepts_pyannote_4_required_by_whisperx_388():
    extras = _PYPROJECT["project"]["optional-dependencies"]
    pyannote_spec = next(
        Requirement(spec) for spec in extras["whisperx"] if spec.startswith("pyannote.audio")
    )
    assert pyannote_spec.specifier.contains("4.0.0")


def test_opentelemetry_is_bounded_below_the_get_logger_removal():
    """2026-12-05 CI: opentelemetry-api 1.46.0 removed the ``_logs.get_logger``
    implementation, while fastapi's native telemetry (a direct dep with no
    constraint of its own) calls it with (name, version, provider,
    schema_url=...). Every TestClient-based test died at app shutdown on the
    runners; 1.45.3 is verified green locally. The web extra re-bounds the
    transitive dependency; the fastapi floor itself stays unbounded (the
    earlier fastapi<0.160 pin was a misdiagnosis)."""
    extras = _PYPROJECT["project"]["optional-dependencies"]
    fastapi_spec = next(Requirement(spec) for spec in extras["web"] if spec.startswith("fastapi"))
    assert "==" not in str(fastapi_spec.specifier) or fastapi_spec.specifier.contains("0.165.1")
    otel_spec = next(
        Requirement(spec) for spec in extras["web"] if spec.startswith("opentelemetry-api")
    )
    assert otel_spec.specifier.contains("1.45.3")
    assert not otel_spec.specifier.contains("1.46.0")


class TestEngineStackIsOptional(unittest.TestCase):
    def test_base_deps_have_no_engine_stack(self):
        names = _base_dep_names()
        for banned in ("openai-whisper", "torch", "torchaudio"):
            self.assertNotIn(banned, names, f"{banned} 仍在基础依赖里(P2-4 契约被破坏)")

    def test_whisper_extra_carries_engine_stack(self):
        extras = _PYPROJECT["project"]["optional-dependencies"]
        names = [d.split(">")[0].strip() for d in extras["whisper"]]
        self.assertIn("openai-whisper", names)
        self.assertIn("torch", names)
        self.assertNotIn("torchaudio", names, "torchaudio 全仓零 import(2026-12-13 清理)")

    def test_all_extra_includes_whisper(self):
        extras = _PYPROJECT["project"]["optional-dependencies"]
        all_spec = extras["all"][0]
        self.assertIn("whisper", all_spec, "all 必须拉 whisper(保持瘦身前安装行为)")
        self.assertNotIn("mcp", all_spec, "[mcp] extra 已删(SDK 从未被 import)")

    def test_base_deps_still_have_downloader_stack(self):
        names = _base_dep_names()
        for required in ("yt-dlp", "playwright", "requests"):
            self.assertIn(required, names)
        for removed in ("ffmpeg-python", "tqdm", "pyyaml"):
            self.assertNotIn(removed, names, f"{removed} 已于 2026-12-13 清理剔除")

    def test_removed_extras_stay_gone(self):
        extras = _PYPROJECT["project"]["optional-dependencies"]
        self.assertNotIn("mcp", extras, "[mcp] 已删(mcp_server 是标准库实现)")
        self.assertNotIn("test", extras, "[test] 孤儿 extra 已删(与 dev 重复)")


class TestWhisperMissingFriendlyError(unittest.TestCase):
    """裸编排层安装(无 whisper)时,选 whisper 引擎给出带安装指引的错误。"""

    def test_missing_whisper_gives_install_hint(self):
        from mediascribe.transcribers.whisper import WhisperTranscriber

        transcriber = WhisperTranscriber(model="tiny", device="cpu")
        with tempfile.TemporaryDirectory() as td:
            audio = Path(td) / "a.wav"
            audio.write_bytes(b"RIFFfake")
            # 模拟 whisper 未安装:sys.modules 塞 None → import 即 ImportError
            with mock.patch.dict(sys.modules, {"whisper": None, "torch": None}):
                with self.assertRaises(RuntimeError) as ctx:
                    transcriber.transcribe(audio)
            self.assertIn("mediascribe[whisper]", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
