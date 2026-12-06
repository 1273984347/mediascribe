"""Regression tests for Douyin DASH audio/video separation + merge.

Covers the v3.2.0f fix for silent downloads: Douyin serves video and
audio as separate CDN streams, so the downloader must merge them.
"""

import subprocess
from pathlib import Path
from unittest import mock

from mediascribe.downloaders.douyin import DouyinDownloader


def test_separate_streams_splits_video_and_audio():
    urls = [
        "https://v3-dy.douyinvod.com/x/video/v.mp4?a=1",
        "https://v3-dy.douyinvod.com/x/media-audio/a.m4a?a=1",
        "https://v3-dy.douyinvod.com/x/audio/y.m4a",
    ]
    videos, audios = DouyinDownloader._separate_streams(urls)
    assert len(videos) == 1
    assert len(audios) == 2


def test_pick_best_urls_returns_video_and_audio():
    urls = [
        "https://x.douyinvod.com/v.mp4",
        "https://x.douyinvod.com/media-audio/a.m4a",
    ]
    video, audio = DouyinDownloader._pick_best_urls(urls)
    assert video.endswith(".mp4")
    assert audio is not None and "media-audio" in audio


def test_pick_best_urls_no_audio_returns_none():
    urls = ["https://x.douyinvod.com/v.mp4"]
    video, audio = DouyinDownloader._pick_best_urls(urls)
    assert video.endswith(".mp4")
    assert audio is None


def test_derive_title_prefers_video_id_from_url():
    # 回归(2026-10-01): 旧实现 title=f"douyin_{stem}" 在下载文件名已带
    # 前缀时产出 douyin_douyin_<hash>_merged; 现优先取 URL 数字 ID。
    title = DouyinDownloader._derive_title(
        "https://www.douyin.com/video/7691255314397646080?previous_page=web_code_link",
        Path("downloads/douyin_90635b90_merged.mp4"),
    )
    assert title == "douyin_7691255314397646080"


def test_derive_title_falls_back_to_download_stem():
    # 无 ID 的直链: 复用已带前缀的文件名, 不再叠加 douyin_
    assert (
        DouyinDownloader._derive_title(
            "https://v3-dy.douyinvod.com/x/v.mp4?a=1", Path("downloads/douyin_90635b90_merged.mp4")
        )
        == "douyin_90635b90_merged"
    )
    assert (
        DouyinDownloader._derive_title(
            "https://x.douyinvod.com/v.mp4", Path("downloads/raw_media.mp4")
        )
        == "douyin_raw_media"
    )


class _StubDownloader(DouyinDownloader):
    """Avoid real network: drop a fake audio file on disk."""

    def _download_media(self, media_url, save_dir, suffix=".mp4"):
        path = Path(save_dir) / f"stub_audio{suffix}"
        path.write_bytes(b"\x00\x00")
        return path


def test_merge_av_success(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"VID")
    out = tmp_path / "merged.mp4"
    dl = _StubDownloader()

    def _fake_run(cmd, *a, **k):
        # ffmpeg 合并成功 → 写出合并文件（真实 ffmpeg 的行为）。
        Path(cmd[-1]).write_bytes(b"MERGED")
        return subprocess.CompletedProcess(cmd, 0)

    with (
        mock.patch("subprocess.run", side_effect=_fake_run),
        mock.patch("shutil.which", return_value="ffmpeg"),
    ):
        ok = dl._merge_av(video, "http://audio", out, tmp_path)
    assert ok is True
    assert out.exists()


def test_merge_av_ffmpeg_failure_returns_false(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"VID")
    out = tmp_path / "merged.mp4"
    dl = _StubDownloader()
    with (
        mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "ffmpeg")),
        mock.patch("shutil.which", return_value="ffmpeg"),
    ):
        ok = dl._merge_av(video, "http://audio", out, tmp_path)
    assert ok is False


# ---------------------------------------------------------------------------
# O1 (2026-12-06 复盘): audio_only 模式 — 抓到独立音频流时跳过视频流
# 下载与 DASH 合成, 直接交付音轨(实测省 ~75% 下载体积)。
# ---------------------------------------------------------------------------

_VIDEO_URL = "https://x.douyinvod.com/v.mp4?is_video=1"
_AUDIO_URL = "https://x.douyinvod.com/media-audio/a.m4a"


def _make_source():
    from mediascribe.models import SourceRef

    return SourceRef(
        raw_input="https://www.douyin.com/video/7703917349333732618",
        kind="douyin",
        url="https://www.douyin.com/video/7703917349333732618",
    )


class _AudioOnlyStubDownloader(DouyinDownloader):
    """记录下载目标; 合并被调用即失败(音频模式绝不应合成 mp4)。"""

    def __init__(self):
        super().__init__()
        self.downloaded_urls: list[str] = []

    def _extract_media_url_with_browser(self, url):
        return (_VIDEO_URL, _AUDIO_URL, "采访唐僧：赶走孙悟空内幕揭秘")

    def _download_media(self, media_url, save_dir, suffix=".mp4"):
        self.downloaded_urls.append(media_url)
        path = Path(save_dir) / f"stub_media{suffix}"
        path.write_bytes(b"\x00\x00")
        return path

    def _merge_av(self, *args, **kwargs):
        raise AssertionError("_merge_av must not be called in audio_only mode")


def _make_settings(tmp_path, audio_only):
    from mediascribe.config import Settings

    settings = Settings(workspace_root=tmp_path, audio_only=audio_only)
    return settings


def test_audio_only_downloads_audio_stream_and_skips_merge(tmp_path):
    dl = _AudioOnlyStubDownloader()
    result = dl.download(_make_source(), _make_settings(tmp_path, audio_only=True))
    assert dl.downloaded_urls == [_AUDIO_URL]
    assert result.video_path.name.endswith(".m4a")
    assert result.metadata.get("audio_only") is True
    # 标题推导仍可从 URL 提取视频 ID
    assert result.title == "douyin_7703917349333732618"


def test_audio_only_without_audio_stream_falls_back_to_video(tmp_path):
    class _NoAudioStub(_AudioOnlyStubDownloader):
        def _extract_media_url_with_browser(self, url):
            return (_VIDEO_URL, None, "网页标题")

    dl = _NoAudioStub()
    result = dl.download(_make_source(), _make_settings(tmp_path, audio_only=True))
    # 无独立音频流 → 回退下载原媒体(可能是合成流), 管线侧照常 ffmpeg 提音轨
    assert dl.downloaded_urls == [_VIDEO_URL]
    assert result.metadata.get("audio_only") is not True


def test_download_captures_web_title_into_metadata(tmp_path):
    """douyin 解析 (2026-12-06 修复): Playwright 页面真实标题随
    DownloadResult.metadata["web_title"] 落盘 — 供题材自动检测与
    成稿 display_title 使用(此前只有 URL 推导的数字 ID, 题材
    detect_theme 无字可命中)。文件命名 title 保持 ID 推导不变。"""
    dl = _AudioOnlyStubDownloader()
    result = dl.download(_make_source(), _make_settings(tmp_path, audio_only=True))
    assert result.metadata.get("web_title") == "采访唐僧：赶走孙悟空内幕揭秘"
    assert result.title == "douyin_7703917349333732618"  # 文件命名仍走 ID


def test_video_mode_still_downloads_and_merges(tmp_path):
    """audio_only=False 保持既有行为: 下视频流 + 合成 mp4。"""

    class _MergingStub(_AudioOnlyStubDownloader):
        def _merge_av(self, video_path, audio_url, merged_path, save_dir):
            merged_path.write_bytes(b"MERGED")
            return True

    dl = _MergingStub()
    result = dl.download(_make_source(), _make_settings(tmp_path, audio_only=False))
    # 视频流走 _download_media; 音频流由 _merge_av 内部(ffmpeg)拉取
    assert dl.downloaded_urls == [_VIDEO_URL]
    assert result.video_path.name.endswith("_merged.mp4")
    assert result.metadata.get("audio_only") is not True
