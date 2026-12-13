"""
Unit tests for the performance utilities.
"""

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))


class TestProfileStep(unittest.TestCase):
    def test_records_duration(self):
        from mediascribe.performance import STEP_TIMES, clear_step_times, profile_step

        clear_step_times()

        @profile_step("test_sleep")
        def slow():
            time.sleep(0.01)
            return "ok"

        result = slow()
        self.assertEqual(result, "ok")
        self.assertIn("test_sleep", STEP_TIMES)
        # 0.01s 真睡在任何平台只会睡更久(计时器粒度), 记录值必为正。
        # 这里只锁「装饰器真的记录了时长」这个行为, 免受 runner 速度影响。
        self.assertGreater(STEP_TIMES["test_sleep"][-1], 0.0)

    def test_records_on_exception(self):
        from mediascribe.performance import STEP_TIMES, clear_step_times, profile_step

        clear_step_times()

        @profile_step("test_boom")
        def bad():
            raise RuntimeError("kaboom")

        with self.assertRaises(RuntimeError):
            bad()
        self.assertEqual(len(STEP_TIMES["test_boom"]), 1)


class TestRunScopedTimings(unittest.TestCase):
    """P2-7: per-run 计时注册表 — 并发 run 经由 contextvars 隔离,
    全局 ``STEP_TIMES`` 与无 run 上下文的调用方行为保持不变。"""

    def setUp(self):
        from mediascribe.performance import clear_step_times

        clear_step_times()

    def tearDown(self):
        from mediascribe.performance import clear_step_times

        clear_step_times()

    def test_run_registry_isolated_from_global(self):
        from mediascribe.performance import (
            STEP_TIMES,
            begin_run_registry,
            clear_step_times,
            get_step_times,
            profile_step,
        )

        @profile_step("iso")
        def f():
            return "ok"

        reg = begin_run_registry()
        self.assertEqual(f(), "ok")
        # 记录进 run 注册表,不污染全局
        self.assertIn("iso", reg)
        self.assertNotIn("iso", STEP_TIMES)
        self.assertIn("iso", get_step_times())
        # 脱离 run 上下文(clear 也把全局清空)后,run 计时不再可见
        clear_step_times()
        self.assertNotIn("iso", get_step_times())

    def test_second_run_gets_fresh_registry(self):
        """连续两次 profile run,第二次的计数不叠加第一次。"""
        from mediascribe.performance import begin_run_registry, get_step_times, profile_step

        @profile_step("iso2")
        def f():
            time.sleep(0.001)

        begin_run_registry()
        f()
        f()
        first = get_step_times()
        self.assertEqual(len(first["iso2"]), 2)

        begin_run_registry()  # 第二个 run 直接接管上下文
        second = get_step_times()
        self.assertEqual(second, {})

    def test_clear_step_times_detaches_run_registry(self):
        from mediascribe.performance import (
            STEP_TIMES,
            begin_run_registry,
            clear_step_times,
            get_step_times,
            profile_step,
        )

        @profile_step("iso3")
        def f():
            pass

        begin_run_registry()
        clear_step_times()  # 回到全局模式
        f()
        self.assertIn("iso3", STEP_TIMES)
        self.assertIn("iso3", get_step_times())


class TestDownloadCache(unittest.TestCase):
    def test_put_and_get(self):
        from mediascribe.performance import DownloadCache

        with __import__("tempfile").TemporaryDirectory() as td:
            src = Path(td) / "source.txt"
            src.write_text("hi", encoding="utf-8")
            cache = DownloadCache()
            try:
                # First call: miss
                self.assertIsNone(cache.get("https://example.com/a"))
                cached = cache.put("https://example.com/a", src)
                self.assertTrue(cached.exists())
                # Second put on same URL returns the same cached path
                cached2 = cache.put("https://example.com/a", src)
                self.assertEqual(cached, cached2)
                # Subsequent get: hit
                self.assertEqual(cache.get("https://example.com/a"), cached)
                self.assertEqual(cache.stats()["hits"], 1)
                self.assertEqual(cache.stats()["misses"], 1)
            finally:
                cache.clear()

    def test_download_cache_round_trip(self):
        import tempfile

        from mediascribe.performance import DownloadCache

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "src.txt"
            src.write_text("hi", encoding="utf-8")
            cache_dir = tmp / "cache"
            cache_dir.mkdir()
            cache = DownloadCache(base=cache_dir)
            assert cache.get("http://x/a") is None  # miss
            dst = cache.put("http://x/a", src)
            assert dst.exists()
            assert cache.get("http://x/a") == dst  # hit
            stats = cache.stats()
            assert stats["hits"] >= 1 and stats["misses"] >= 1
            cache.clear()


class TestStepTimesBounded(unittest.TestCase):
    """R-14: 无 per-run 上下文时全局 STEP_TIMES 单步封顶 500 条。"""

    def test_global_registry_capped_at_500(self):
        from mediascribe.performance import clear_step_times, get_step_times, profile_step

        clear_step_times()

        @profile_step("bounded_step")
        def _f():
            return 1

        for _ in range(600):
            _f()

        times = get_step_times()["bounded_step"]
        self.assertEqual(len(times), 500)
        clear_step_times()


if __name__ == "__main__":
    unittest.main()


class TestDownloadCacheKeying(unittest.TestCase):
    """R-11(2026-11-21 架构评审): 缓存键 = sha256(url) —— 长 URL 不再截断撞名串台。"""

    def test_long_urls_do_not_collide(self):
        import tempfile as _tmp

        from mediascribe.performance import DownloadCache

        with _tmp.TemporaryDirectory() as td:
            srcA = Path(td) / "a.txt"
            srcB = Path(td) / "b.txt"
            srcA.write_text("A", encoding="utf-8")
            srcB.write_text("B", encoding="utf-8")
            cache = DownloadCache()
            try:
                urlA = "https://example.com/video/" + "a" * 260 + "?p=1"
                urlB = "https://example.com/video/" + "b" * 260 + "?p=1"
                dstA = cache.put(urlA, srcA)
                dstB = cache.put(urlB, srcB)
                self.assertNotEqual(dstA, dstB, "清洗后同名的长 URL 不得共享缓存文件")
                self.assertIn("A", dstA.read_text(encoding="utf-8"))
                self.assertIn("B", dstB.read_text(encoding="utf-8"))
                self.assertEqual(cache.get(urlA), dstA)
                self.assertEqual(cache.get(urlB), dstB)
            finally:
                cache.clear()

    def test_same_url_is_stable(self):
        import tempfile as _tmp

        from mediascribe.performance import DownloadCache

        with _tmp.TemporaryDirectory() as td:
            src = Path(td) / "s.txt"
            src.write_text("S", encoding="utf-8")
            cache = DownloadCache()
            try:
                dst1 = cache.put("https://example.com/v", src)
                dst2 = cache.put("https://example.com/v", src)
                self.assertEqual(dst1, dst2)
            finally:
                cache.clear()
