"""Tests for U2 孤儿媒体清扫 + 失败运行媒体即弃.

2026-12-08 黄袍怪场复盘 (output/reports/2026-12-08-huangpaoguai-retro.md):
两次资源熔断各留一组同字节 wav+m4a, 与「成功运行须留到审校完」的媒体
混放, 清理阶段要按字节数+时长逐个甄别。本组测试钉住:

1. sweep_orphan_media — 无 metadata 引用且超年限窗的托管媒体被清,
   被引用/新鲜/损坏 json/缺失目录均正确处理;
2. cleanup_failed_run_media — 失败(ctx.result None)即弃, 成功不动,
   托管目录外不动;
3. Pipeline.transcribe 失败路径接线 — stage 链抛异常时运行媒体被清。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import mediascribe.pipeline as pl
import mediascribe.pipeline_stages as ps
from mediascribe.config import Settings
from mediascribe.pipeline import cleanup_failed_run_media
from mediascribe.pipeline_stages import PipelineContext, sweep_orphan_media


def _workspace(tmp_path: Path) -> Settings:
    return Settings(workspace_root=tmp_path)


def _age(path: Path, seconds: float = 9000.0) -> None:
    st = path.stat()
    os.utime(path, (st.st_atime - seconds, st.st_mtime - seconds))


# ---------------------------------------------------------------------------
# sweep_orphan_media
# ---------------------------------------------------------------------------
class TestSweepOrphanMedia:
    def test_deletes_unreferenced_old_file_keeps_referenced_and_fresh(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        referenced = settings.audio_dir / "douyin_1_keep.wav"
        orphan = settings.audio_dir / "douyin_2_orphan.wav"
        fresh = settings.downloads_dir / "douyin_3_fresh.m4a"
        for p in (referenced, orphan, fresh):
            p.write_bytes(b"\x00")
            _age(p)
        # fresh 恢复为"现在"的 mtime (模拟并行在跑任务的新鲜文件)
        now = time.time()
        os.utime(fresh, (now, now))
        meta = settings.metadata_dir / "douyin_1_keep-x.json"
        meta.write_text(
            json.dumps({"audio_path": str(referenced), "video_path": None}),
            encoding="utf-8",
        )

        deleted = sweep_orphan_media(settings, now=time.time())

        assert deleted == [orphan]
        assert referenced.exists()
        assert fresh.exists()  # 年限窗保护
        assert not orphan.exists()

    def test_video_path_reference_also_protects(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        dl = settings.downloads_dir / "douyin_keep.m4a"
        dl.write_bytes(b"\x00")
        _age(dl)
        meta = settings.metadata_dir / "m.json"
        meta.write_text(json.dumps({"audio_path": None, "video_path": str(dl)}), encoding="utf-8")

        assert sweep_orphan_media(settings, now=time.time()) == []
        assert dl.exists()

    def test_corrupt_metadata_tolerated(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        (settings.metadata_dir / "broken.json").write_text("{not json", encoding="utf-8")
        orphan = settings.downloads_dir / "douyin_orphan.m4a"
        orphan.write_bytes(b"\x00")
        _age(orphan)

        deleted = sweep_orphan_media(settings, now=time.time())
        assert deleted == [orphan]

    def test_missing_dirs_tolerated(self, tmp_path) -> None:
        settings = _workspace(tmp_path)  # ensure_directories 未调用
        assert sweep_orphan_media(settings, now=time.time()) == []

    def test_non_file_entries_skipped(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        (settings.audio_dir / "subdir").mkdir()
        deleted = sweep_orphan_media(settings, now=time.time())
        assert deleted == []
        assert (settings.audio_dir / "subdir").exists()


# ---------------------------------------------------------------------------
# cleanup_failed_run_media
# ---------------------------------------------------------------------------
class TestCleanupFailedRunMedia:
    def _ctx(self, tmp_path: Path, *, with_result: bool) -> PipelineContext:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        audio = settings.audio_dir / "douyin_f.wav"
        audio.write_bytes(b"\x00")
        video = settings.downloads_dir / "douyin_f.m4a"
        video.write_bytes(b"\x00")
        ctx = PipelineContext(settings=settings, source_input="x")
        ctx.audio_path = audio
        ctx.video_path = video
        if with_result:
            ctx.result = object()  # 任何非 None 即视为已交付
        return ctx

    def test_failed_run_deletes_managed_media(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        ctx = self._ctx(tmp_path, with_result=False)
        audio, video = ctx.audio_path, ctx.video_path

        deleted = cleanup_failed_run_media(settings, ctx)

        assert not audio.exists() and not video.exists()
        assert len(deleted) == 2

    def test_successful_run_media_untouched(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        ctx = self._ctx(tmp_path, with_result=True)
        audio, video = ctx.audio_path, ctx.video_path

        assert cleanup_failed_run_media(settings, ctx) == []
        assert audio.exists() and video.exists()

    def test_unmanaged_paths_untouched(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        outside = tmp_path / "user_own.mp4"
        outside.write_bytes(b"\x00")
        ctx = PipelineContext(settings=settings, source_input="x")
        ctx.audio_path = outside
        ctx.video_path = None

        assert cleanup_failed_run_media(settings, ctx) == []
        assert outside.exists()  # 用户自备文件永不删

    def test_none_paths_tolerated(self, tmp_path) -> None:
        settings = _workspace(tmp_path)
        ctx = PipelineContext(settings=settings, source_input="x")
        assert cleanup_failed_run_media(settings, ctx) == []


# ---------------------------------------------------------------------------
# Pipeline.transcribe 失败路径接线
# ---------------------------------------------------------------------------
class TestTranscribeFailureWiring:
    def test_stage_chain_failure_cleans_run_media(self, tmp_path, monkeypatch) -> None:
        settings = _workspace(tmp_path)
        settings.ensure_directories()
        audio = settings.audio_dir / "douyin_run.wav"
        audio.write_bytes(b"\x00")
        video = settings.downloads_dir / "douyin_run.m4a"
        video.write_bytes(b"\x00")
        in_file = tmp_path / "in.wav"
        in_file.write_bytes(b"\x00")

        class FailingStage(ps.Stage):
            name = "download"

            def should_run(self, ctx: PipelineContext) -> bool:
                return True

            def run(self, ctx: PipelineContext) -> PipelineContext:
                ctx.audio_path = audio
                ctx.video_path = video
                raise RuntimeError("boom")

        monkeypatch.setattr(pl, "default_chain", lambda **kw: [FailingStage()])
        monkeypatch.setattr(pl, "ensure_model_ready", lambda *a, **k: type("S", (), {"ok": True})())
        pipe = pl.Pipeline(settings=settings)
        with pytest.raises(RuntimeError, match="boom"):
            pipe.transcribe(str(in_file))

        assert not audio.exists()
        assert not video.exists()
