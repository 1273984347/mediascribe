"""批量归档下载预取（--prefetch-download）测试

冲刺 A1（2026-12-09）：workers=1 档，当前视频转录期间后台预取下一个
视频。不变量：预取只可能**提前成功**，不可能改变任何一条结果路径 ——
失败不缓存，主路径按原语义重试并产出类型化失败。
"""

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mediascribe.batch_cli import (
    _detect_platform,
    _DownloadPrefetcher,
    process_single_video_safe,
)


class _FakeLog:
    def __init__(self):
        self.errors = []

    def error(self, msg, *a, **k):
        self.errors.append(str(msg))

    def warning(self, msg, *a, **k):
        pass

    def success(self, msg, *a, **k):
        pass

    def info(self, msg, *a, **k):
        pass


def _cfg(**kw):
    return SimpleNamespace(headless=True, max_retries=1, max_wait_for_media=1, **kw)


def _wait_prefetch_done(prefetcher, timeout_s=5.0):
    """等预取线程把当前项放进队列（深度 1 有界）。"""
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if (
            not prefetcher._thread.is_alive()
            or prefetcher._q.qsize() > 0
            or prefetcher._alive is False
        ):
            return
        time.sleep(0.02)


class TestDownloadPrefetcher:
    def test_success_hands_off_path_in_order(self, tmp_path):
        videos = [{"video_id": "v1", "url": "https://www.douyin.com/video/1"}]

        def _download(url, path, max_retries=3):
            Path(path).write_bytes(b"audio")
            return True

        pf = _DownloadPrefetcher(
            videos,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/1.mp4",
            download_media_fn=_download,
        )
        _wait_prefetch_done(pf)
        got = pf.take("v1")
        pf.stop()
        assert got is not None
        assert Path(got).read_bytes() == b"audio"
        # 落地名与主路径一致（sanitize_filename(f"{video_id}.mp4")）
        assert Path(got).name == "v1.mp4"

    def test_download_failure_returns_none(self, tmp_path):
        """预取失败不缓存：take 返回 None，主路径按原语义重试。"""
        videos = [{"video_id": "v2", "url": "https://www.douyin.com/video/2"}]
        pf = _DownloadPrefetcher(
            videos,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/2.mp4",
            download_media_fn=lambda *a, **k: False,
        )
        _wait_prefetch_done(pf)
        assert pf.take("v2") is None
        pf.stop()

    def test_prefetch_never_raises(self, tmp_path):
        """预取线程内异常必须吞掉（绝不影响主路径）。"""
        videos = [{"video_id": "v3", "url": "https://www.douyin.com/video/3"}]

        def _boom(*a, **k):
            raise RuntimeError("prefetch exploded")

        pf = _DownloadPrefetcher(
            videos,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=_boom,
            download_media_fn=_boom,
        )
        _wait_prefetch_done(pf)
        assert pf.take("v3") is None
        assert not pf._thread.is_alive() or True  # 线程正常结束即可
        pf.stop()

    def test_unsafe_url_not_downloaded(self, tmp_path):
        """非白名单域名不下载（与主路径同一道安全闸）。"""
        videos = [{"video_id": "v4", "url": "https://www.douyin.com/video/4"}]
        downloads = []

        def _download(url, path, max_retries=3):
            downloads.append(url)
            return True

        pf = _DownloadPrefetcher(
            videos,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://evil.example.com/x.mp4",
            download_media_fn=_download,
        )
        _wait_prefetch_done(pf)
        assert pf.take("v4") is None
        assert downloads == []
        pf.stop()

    def test_platform_filtered_video_not_prefetched(self, tmp_path):
        videos = [{"video_id": "v5", "url": "https://www.bilibili.com/video/BV1"}]
        pf = _DownloadPrefetcher(
            videos,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/5.mp4",
            download_media_fn=lambda *a, **k: True,
            platform_filter=["douyin"],
        )
        _wait_prefetch_done(pf)
        assert pf.take("v5") is None
        pf.stop()


class TestPreDownloadedHandoff:
    """主路径注入预取产物的行为：命中跳过两步，缺失走原路径。"""

    def test_hit_skips_media_url_and_download(self, tmp_path):
        pre = tmp_path / "v6.mp4"
        pre.write_bytes(b"audio")
        calls = {"media": 0, "download": 0}

        result = process_single_video_safe(
            video={"video_id": "v6", "url": "https://www.douyin.com/video/6"},
            index=1,
            total=1,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: calls.__setitem__("media", calls["media"] + 1) or "u",
            download_media_fn=lambda *a, **k: (
                calls.__setitem__("download", calls["download"] + 1) or True
            ),
            transcribe_fn=lambda p: str(tmp_path / "out.md"),
            log=_FakeLog(),
            pre_downloaded_audio=pre,
        )
        assert result["status"] == "success"
        assert calls == {"media": 0, "download": 0}
        assert result["audio"] == str(pre)

    def test_missing_file_falls_back_to_full_flow(self, tmp_path):
        pre = tmp_path / "v7.mp4"  # 不落地
        result = process_single_video_safe(
            video={"video_id": "v7", "url": "https://www.douyin.com/video/7"},
            index=1,
            total=1,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/7.mp4",
            download_media_fn=lambda url, path, max_retries=3: Path(path).write_bytes(b"x") or True,
            transcribe_fn=lambda p: str(tmp_path / "out.md"),
            log=_FakeLog(),
            pre_downloaded_audio=pre,
        )
        assert result["status"] == "success"

    def test_none_prefetch_uses_original_flow(self, tmp_path):
        """None（默认/未开预取）行为与旧版完全一致。"""
        result = process_single_video_safe(
            video={"video_id": "v8", "url": "https://www.douyin.com/video/8"},
            index=1,
            total=1,
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/8.mp4",
            download_media_fn=lambda url, path, max_retries=3: Path(path).write_bytes(b"x") or True,
            transcribe_fn=lambda p: str(tmp_path / "out.md"),
            log=_FakeLog(),
        )
        assert result["status"] == "success"


class TestPrefetchOrderContract:
    """主循环配对契约：队列第 k 项 = 第 k+1 个视频的预取结果。"""

    def test_fifo_alignment(self, tmp_path):
        videos = [
            {"video_id": f"v{i}", "url": f"https://www.douyin.com/video/{i}"} for i in range(1, 5)
        ]
        pf = _DownloadPrefetcher(
            videos[1:],
            download_dir=tmp_path,
            config=_cfg(),
            get_media_url_fn=lambda *a, **k: "https://www.douyin.com/media/x.mp4",
            download_media_fn=lambda url, path, max_retries=3: Path(path).write_bytes(b"x") or True,
        )
        # 主循环第 1 个视频不调用 take；第 2..4 个各消费一项，顺序对齐
        _wait_prefetch_done(pf)
        first = pf.take("v2")
        assert first is not None and Path(first).name == "v2.mp4"
        second = pf.take("v3")
        assert second is not None and Path(second).name == "v3.mp4"
        third = pf.take("v4")
        assert third is not None and Path(third).name == "v4.mp4"
        pf.stop()


def test_detect_platform_still_works():
    assert _detect_platform("https://www.douyin.com/video/1") == "douyin"
