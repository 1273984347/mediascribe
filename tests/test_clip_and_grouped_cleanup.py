"""V1 回听裁剪工具 + V2 中间媒体按源归组清理（2026-12-07 郭芙场复盘）。

V1: `python -m mediascribe clip <音频> --at mm:ss --sec 10` — W3 回听窗口
纪律的工具化：从 verify 报告时间戳一键切 10 秒 wav 供人工回听。
V2: 同一源视频多轮重跑会遗留多份中间媒体（各轮文件名指纹不同）——
清理时按 metadata 目录里同 source.url 的历史记录归组清扫。
"""

import json
import sys
import unittest.mock as mock
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediascribe.audio_utils import extract_clip, parse_timestamp_arg


class TestParseTimestampArg:
    def test_plain_seconds(self):
        assert parse_timestamp_arg("155") == 155.0

    def test_mm_ss(self):
        assert parse_timestamp_arg("02:35") == 155.0

    def test_hh_mm_ss(self):
        assert parse_timestamp_arg("1:02:03") == 3723.0

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            parse_timestamp_arg("abc")


class TestExtractClip:
    def test_ffmpeg_command_and_return(self, tmp_path):
        import subprocess

        audio = tmp_path / "a.wav"
        audio.write_bytes(b"x")
        out = tmp_path / "clip.wav"

        def _fake_run(cmd, *a, **k):
            Path(cmd[-1]).write_bytes(b"CLIP")
            return subprocess.CompletedProcess(cmd, 0)

        with (
            mock.patch("shutil.which", return_value="ffmpeg"),
            mock.patch("subprocess.run", side_effect=_fake_run) as run,
        ):
            result = extract_clip(audio, 155.0, 10, out)
        assert result == out
        cmd = run.call_args[0][0]
        assert "-ss" in cmd and "155.000" in cmd
        assert "-t" in cmd and "10.000" in cmd
        assert str(out) == cmd[-1]

    def test_missing_ffmpeg_raises(self, tmp_path):
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"x")
        with mock.patch("shutil.which", return_value=None):
            with pytest.raises(RuntimeError):
                extract_clip(audio, 0, 10, tmp_path / "c.wav")


class TestClipCli:
    def test_parse_args(self):
        from mediascribe.__main__ import _run_clip  # noqa: F401 — 接线存在性

    def test_main_cuts_clip(self, tmp_path, capsys):
        import subprocess

        from mediascribe.__main__ import _run_clip

        audio = tmp_path / "a.wav"
        audio.write_bytes(b"x")
        out = tmp_path / "clip.wav"

        def _fake_run(cmd, *a, **k):
            Path(cmd[-1]).write_bytes(b"CLIP")
            return subprocess.CompletedProcess(cmd, 0)

        with (
            mock.patch("shutil.which", return_value="ffmpeg"),
            mock.patch("subprocess.run", side_effect=_fake_run),
        ):
            rc = _run_clip([str(audio), "--at", "02:35", "--sec", "10", "--out", str(out)])
        assert rc == 0
        assert out.exists()


class TestGroupedCleanup:
    def _settings(self, tmp_path):
        from mediascribe.config import Settings

        return Settings(workspace_root=tmp_path, cleanup_media=True)

    def test_cleanup_groups_history_by_source_url(self, tmp_path):
        """V2: 同一 source.url 的历史运行产物一并清扫（含 metadata 归组）。"""
        from mediascribe.pipeline_stages import cleanup_intermediate_media

        settings = self._settings(tmp_path)
        url = "https://www.douyin.com/video/7712442033104801087"
        settings.audio_dir.mkdir(parents=True, exist_ok=True)
        settings.downloads_dir.mkdir(parents=True, exist_ok=True)
        meta_dir = settings.workspace_root / "metadata"
        meta_dir.mkdir(parents=True, exist_ok=True)

        current_audio = settings.audio_dir / "douyin_123_aaaa1111.wav"
        current_audio.write_bytes(b"x")
        old_audio = settings.audio_dir / "douyin_123_bbbb2222.wav"
        old_audio.write_bytes(b"x")
        old_dl = settings.downloads_dir / "douyin_0f24cb0c.m4a"
        old_dl.write_bytes(b"x")
        other_audio = settings.audio_dir / "douyin_999_cccc3333.wav"
        other_audio.write_bytes(b"x")

        # 历史 metadata: 同 url 记录了 old_audio/old_dl; 另一条记录 unrelated
        (meta_dir / "douyin_123_run1.json").write_text(
            json.dumps(
                {
                    "source": {"url": url, "kind": "douyin"},
                    "audio_path": str(old_audio),
                    "video_path": str(old_dl),
                }
            ),
            encoding="utf-8",
        )
        (meta_dir / "douyin_999_run1.json").write_text(
            json.dumps(
                {
                    "source": {"url": "https://www.douyin.com/video/999"},
                    "audio_path": str(other_audio),
                }
            ),
            encoding="utf-8",
        )

        current_video = settings.downloads_dir / "douyin_123_merged.mp4"
        current_video.write_bytes(b"x")
        with mock.patch("mediascribe.pipeline_stages._probe_source_alive", return_value=True):
            deleted = cleanup_intermediate_media(
                settings,
                current_audio,
                current_video,
                source_url=url,
                group_by_source=True,
            )
        names = {p.name for p in deleted}
        assert names == {
            current_audio.name,
            current_video.name,
            old_audio.name,
            old_dl.name,
        }
        assert other_audio.exists()  # 不同源不受影响

    def test_cleanup_group_off_by_default(self, tmp_path):
        from mediascribe.pipeline_stages import cleanup_intermediate_media

        settings = self._settings(tmp_path)
        url = "https://www.douyin.com/video/7712442033104801087"
        settings.audio_dir.mkdir(parents=True, exist_ok=True)
        meta_dir = settings.workspace_root / "metadata"
        meta_dir.mkdir(parents=True, exist_ok=True)
        current_audio = settings.audio_dir / "douyin_123_aaaa1111.wav"
        current_audio.write_bytes(b"x")
        old_audio = settings.audio_dir / "douyin_123_bbbb2222.wav"
        old_audio.write_bytes(b"x")
        (meta_dir / "douyin_123_run1.json").write_text(
            json.dumps(
                {
                    "source": {"url": url},
                    "audio_path": str(old_audio),
                }
            ),
            encoding="utf-8",
        )
        with mock.patch("mediascribe.pipeline_stages._probe_source_alive", return_value=True):
            deleted = cleanup_intermediate_media(settings, current_audio, source_url=url)
        assert {p.name for p in deleted} == {current_audio.name}
        assert old_audio.exists()  # 默认不归组（兼容旧行为）


class TestClipCliWiring:
    def test_clip_subcommand_dispatched(self):
        from mediascribe.__main__ import main

        # 不存在的文件 → 报错退出码 1（证明 clip 命令已接线）
        rc = main(["clip", "/nonexistent/audio.wav", "--at", "0:10"])
        assert rc == 1
