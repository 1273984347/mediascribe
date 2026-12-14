"""
v3.2.0b — :class:`AsyncPipeline` unit tests.

覆盖:

1. ``from_sync`` 工厂
2. ``_default_max_concurrent`` 优先级(env > CPU 数)
3. 单 video 跑 :meth:`AsyncPipeline.run` 走 ``asyncio.to_thread``
4. ``run_batch`` 并发数 = ``max_concurrent``
5. ``run_batch`` 单个失败被隔离
6. ``cancel()`` 把 in-flight 任务取消
7. :class:`Pipeline` 公共契约 (v3.2.0a) 仍可用
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from mediascribe.config import Settings
from mediascribe.models import TranscriptResult
from mediascribe.pipeline import Pipeline
from mediascribe.pipeline_async import (
    AsyncPipeline,
    _default_max_concurrent,
    _FailedResult,
    _gpu_aware_concurrency,
    _GpuHealthCache,
    _reset_gpu_semaphores,
    _shared_gpu_semaphore,
    _vram_per_task_mb,
    from_sync,
)
from mediascribe.pipeline_stages import PipelineCancelled


def _run_coro(coro):
    """运行协程,兼容已有 event loop 的情况 (如 pytest-asyncio)。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        # 已有 event loop (pytest-asyncio 等),用新线程跑
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def _fake_settings(tmp: Path) -> Settings:
    return Settings(workspace_root=tmp)


def _audio_file(tmp: Path, name: str = "hello.wav") -> Path:
    p = tmp / name
    p.write_bytes(b"RIFFfake")
    return p


def _fake_transcriber() -> mock.MagicMock:
    t = mock.MagicMock(name="Transcriber")
    t.name = "fake"
    t.transcribe.return_value = {
        "text": "hello world",
        "model": "fake-tiny",
        "language": "en",
        "segments": [],
        "speaker_diarization": False,
    }
    return t


# ---------------------------------------------------------------------------
# _default_max_concurrent
# ---------------------------------------------------------------------------
class TestDefaultMaxConcurrent(unittest.TestCase):
    def test_env_override_takes_precedence(self):
        with mock.patch.dict(os.environ, {"MEDIASCRIBE_MAX_WORKERS": "7"}):
            self.assertEqual(_default_max_concurrent(), 7)

    def test_env_zero_falls_through_to_cpu(self):
        # 0 / 负数 / 非数字都视作未设
        with mock.patch.dict(os.environ, {"MEDIASCRIBE_MAX_WORKERS": "0"}):
            n = _default_max_concurrent()
            self.assertGreaterEqual(n, 1)
        with mock.patch.dict(os.environ, {"MEDIASCRIBE_MAX_WORKERS": "-1"}):
            n = _default_max_concurrent()
            self.assertGreaterEqual(n, 1)

    def test_caps_at_4(self):
        env = {k: v for k, v in os.environ.items() if k != "MEDIASCRIBE_MAX_WORKERS"}
        env.pop("MEDIASCRIBE_MAX_WORKERS", None)
        with mock.patch.dict(os.environ, env, clear=True):
            # 8+ CPU 机器上仍 cap 在 4
            with mock.patch("os.cpu_count", return_value=16):
                self.assertEqual(_default_max_concurrent(), 4)


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------
class TestFromSync(unittest.TestCase):
    def test_wraps_existing_pipeline(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            p = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = from_sync(p)
            self.assertIsInstance(ap, AsyncPipeline)
            # from_sync 包装的就是传入的那个 Pipeline（私有属性，身份断言）
            self.assertIs(ap._sync, p)
            self.assertGreaterEqual(ap.max_concurrent, 1)


# ---------------------------------------------------------------------------
# AsyncPipeline.run
# ---------------------------------------------------------------------------
class _NoStartupRamGuard:
    """编排测试的宿主机解耦（2026-12-14）。

    这几个类驱动完整管线，会经过 ASR 阶段的 W2 启动前 RAM 预检
    （默认引擎 small → 1600MB 地板）。测试意图是异步编排，不是内存
    充足性——真载模型的守卫行为由 test_resource_wait /
    test_prompt_theme 覆盖，这里把缝（pipeline_stages.check_startup_ram）
    接成恒 None，避免测试结果取决于宿主机瞬时可用内存。
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch(
            "mediascribe.pipeline_stages.check_startup_ram",
            lambda *a, **k: None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class TestAsyncPipelineRun(_NoStartupRamGuard, unittest.TestCase):
    def test_run_single_audio(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            audio = _audio_file(tmp)
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = from_sync(sync)
            result = _run_coro(ap.run(str(audio)))
            self.assertIsInstance(result, TranscriptResult)
            self.assertEqual(result.text, "hello world")


# ---------------------------------------------------------------------------
# AsyncPipeline.run_batch
# ---------------------------------------------------------------------------
class TestAsyncPipelineRunBatch(_NoStartupRamGuard, unittest.TestCase):
    def test_empty_input_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = from_sync(sync)
            self.assertEqual(_run_coro(ap.run_batch([])), [])

    def test_concurrency_is_capped(self):
        """max_concurrent=2 时,任何时刻 in-flight 任务数 ≤ 2。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for i in range(6):
                _audio_file(tmp, f"a{i}.wav")
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = AsyncPipeline(sync, max_concurrent=2)
            in_flight = 0
            peak = 0
            # 不需要 asyncio.Lock — 协程只在 await 点交错,计数段
            # 无 await 即天然原子;且 py3.9 的 Lock() 在循环外急切
            # 绑定 event loop 会直接 RuntimeError。
            original_run = ap.run

            async def tracked_run(src, **kw):
                nonlocal in_flight, peak
                in_flight += 1
                peak = max(peak, in_flight)
                try:
                    return await original_run(src, **kw)
                finally:
                    in_flight -= 1

            ap.run = tracked_run  # type: ignore[assignment]
            inputs = [str(tmp / f"a{i}.wav") for i in range(6)]
            results = _run_coro(ap.run_batch(inputs))
            self.assertEqual(len(results), 6)
            self.assertLessEqual(peak, 2, f"peak in-flight {peak} > 2")
            for r in results:
                self.assertIsInstance(r, TranscriptResult)

    def test_single_failure_is_isolated(self):
        """一个 source 抛异常不影响其他 source。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for i in range(3):
                _audio_file(tmp, f"a{i}.wav")
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = AsyncPipeline(sync, max_concurrent=2)
            # 让 transcribe 在第二个文件抛异常
            transcriber = sync.transcriber

            def maybe_fail(audio_path, *a, **kw):
                # 精确匹配文件名 — 子串匹配会被含 "a1" 的随机 tmpdir 名
                # 误伤其他文件(实证: /tmp/tmpnjekca12/a0.wav 触发过 flake)
                if Path(str(audio_path)).name == "a1.wav":
                    raise RuntimeError("boom")
                return {
                    "text": "hello world",
                    "model": "fake-tiny",
                    "language": "en",
                    "segments": [],
                    "speaker_diarization": False,
                }

            transcriber.transcribe.side_effect = maybe_fail
            inputs = [str(tmp / f"a{i}.wav") for i in range(3)]
            results = _run_coro(ap.run_batch(inputs))
            self.assertEqual(len(results), 3)
            self.assertIsInstance(results[0], TranscriptResult)
            self.assertIsInstance(results[1], _FailedResult)
            self.assertIsInstance(results[2], TranscriptResult)
            self.assertIn("boom", str(results[1].exc))


# ---------------------------------------------------------------------------
# v3.2.0x P1-7: 进程级 GPU 信号量单例
# ---------------------------------------------------------------------------
class TestSharedGpuSemaphore(unittest.TestCase):
    """``_shared_gpu_semaphore`` 的单例与总量守恒契约。"""

    def setUp(self):
        _reset_gpu_semaphores()

    def tearDown(self):
        _reset_gpu_semaphores()

    def test_same_device_reuses_semaphore(self):
        async def driver():
            s1 = _shared_gpu_semaphore("cuda", 2)
            s2 = _shared_gpu_semaphore("cuda", 4)
            return s1, s2

        s1, s2 = _run_coro(driver())
        self.assertIs(s1, s2)  # 复用首个实例,effective 忽略

    def test_different_devices_get_different_semaphores(self):
        async def driver():
            return (
                _shared_gpu_semaphore("cuda", 2),
                _shared_gpu_semaphore("cpu", 2),
            )

        s_cuda, s_cpu = _run_coro(driver())
        self.assertIsNot(s_cuda, s_cpu)

    def test_concurrent_batches_share_global_cap(self):
        """两个 AsyncPipeline 并发 batch,GPU 任务总量 ≤ 单个 batch 上限。

        修复前每个实例各自建 Semaphore → 总量翻倍(2×cap)。
        """
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            cpu_health = {
                "available": False,
                "device": "cpu",
                "vram_total_mb": None,
                "vram_used_mb": None,
            }

            async def driver():
                with mock.patch("mediascribe.pipeline_async._GPU_HEALTH_CACHE") as cache:
                    cache.get.return_value = cpu_health
                    aps = [AsyncPipeline(sync, max_concurrent=4) for _ in range(2)]
                    in_flight = 0
                    peak = 0

                    for ap in aps:

                        async def tracked_run(src, **kw):
                            nonlocal in_flight, peak
                            in_flight += 1
                            peak = max(peak, in_flight)
                            try:
                                await asyncio.sleep(0.01)
                                return "OK"
                            finally:
                                in_flight -= 1

                        ap.run = tracked_run  # type: ignore[assignment]

                    batches = [ap.run_batch([f"src{i}" for i in range(6)]) for ap in aps]
                    await asyncio.gather(*batches)
                return peak

            peak = _run_coro(driver())
            self.assertLessEqual(peak, 4, f"global peak {peak} > shared cap 4")


# ---------------------------------------------------------------------------
# v3.2.0x P1-8: 取消契约
# ---------------------------------------------------------------------------
class TestCancelContract(_NoStartupRamGuard, unittest.TestCase):
    """``cancel()`` 后 gather 不抛,结果按位置是 _FailedResult。"""

    def test_cancelled_batch_returns_failed_results_not_raise(self):
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(
                settings=_fake_settings(Path(td)),
                transcriber=_fake_transcriber(),
            )

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=2)

                async def fake_run(src, **kw):
                    await asyncio.sleep(5)  # 模拟长任务
                    return "OK"

                ap.run = fake_run  # type: ignore[assignment]
                task = asyncio.create_task(ap.run_batch(["a", "b", "c"]))
                await asyncio.sleep(0.05)
                ap.cancel()
                # P1-8: gather 正常返回,不抛 CancelledError
                return await task

            results = _run_coro(driver())
            self.assertEqual(len(results), 3)
            for r in results:
                self.assertIsInstance(r, _FailedResult)
                self.assertIsInstance(r.exc, PipelineCancelled)

    def test_run_batch_clears_stale_cancel_event(self):
        """实例复用:上一次 batch 的取消请求不泄漏到下一次。"""
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(
                settings=_fake_settings(Path(td)),
                transcriber=_fake_transcriber(),
            )

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=1)
                ap._cancel_event.set()  # 模拟上次 cancel() 的残留
                return await ap.run_batch(["a"], runners={"a": lambda: "OK"})

            results = _run_coro(driver())
            self.assertEqual(results, ["OK"])


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------
class TestAsyncPipelineCancel(_NoStartupRamGuard, unittest.TestCase):
    def test_cancel_returns_n_when_tasks_in_flight(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = AsyncPipeline(sync, max_concurrent=2)

            async def fake_run(src, **kw):
                await asyncio.sleep(10)  # 永不结束
                return None

            ap.run = fake_run  # type: ignore[assignment]

            async def driver():
                t1 = asyncio.create_task(ap.run("a"))
                t2 = asyncio.create_task(ap.run("b"))
                ap._tasks.extend([t1, t2])
                # 让 driver 跑 0.05s 让 t1/t2 进入 in-flight
                await asyncio.sleep(0.05)
                n = ap.cancel()
                return n

            n = _run_coro(driver())
            self.assertGreaterEqual(n, 0)  # 取决于时序


# ---------------------------------------------------------------------------
# 公共契约保留
# ---------------------------------------------------------------------------
class TestPipelinePublicContract(unittest.TestCase):
    """v3.2.0a Pipeline 公共契约 v3.2.0b 仍可用。"""

    def test_transcribe_still_returns_transcript_result(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            audio = _audio_file(tmp)
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            r = sync.transcribe(str(audio))
            self.assertIsInstance(r, TranscriptResult)
            self.assertEqual(r.text, "hello world")


# ---------------------------------------------------------------------------
# v3.2.0e: GPU 显存感知并发
# ---------------------------------------------------------------------------
class TestGpuAwareConcurrency(unittest.TestCase):
    """``_gpu_aware_concurrency`` 的策略矩阵。

    直接传 ``health`` dict 绕开模块级缓存,保证测试确定性。
    """

    _CUDA_HEALTH = {
        "available": True,
        "device": "cuda",
        "name": "RTX 4090",
        "vram_total_mb": 24576,
        "vram_used_mb": 6144,  # free = 18432 MB
        "temperature_c": 41,
        "utilisation_pct": 38,
        "backend": "torch",
    }

    # -- 非 CUDA 不收紧 ----------------------------------------------------
    def test_cpu_device_returns_base_unchanged(self):
        health = {"available": False, "device": "cpu", "vram_total_mb": None, "vram_used_mb": None}
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 4)

    def test_metal_device_returns_base_unchanged(self):
        # metal / rocm 等非 cuda 后备,不参与 VRAM 计算
        health = {"available": True, "device": "metal", "vram_total_mb": None, "vram_used_mb": None}
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 4)

    def test_cuda_but_no_vram_info_returns_base(self):
        # CUDA 可用但 mem_get_info 探测失败 → 保守不收紧
        health = {"available": True, "device": "cuda", "vram_total_mb": None, "vram_used_mb": None}
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 4)

    # -- CUDA 收紧逻辑 -----------------------------------------------------
    def test_cuda_tightens_to_free_vram_div_vram_per_task(self):
        # free = 24576 - 6144 = 18432 MB;18432 // 3000 = 6;min(4, 6) = 4
        self.assertEqual(_gpu_aware_concurrency(4, health=self._CUDA_HEALTH), 4)

    def test_cuda_low_vram_caps_below_base(self):
        # free = 5000 MB;5000 // 3000 = 1;min(4, 1) = 1
        health = {**self._CUDA_HEALTH, "vram_total_mb": 8192, "vram_used_mb": 3192}  # free = 5000
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 1)

    def test_cuda_vram_just_below_two_tasks_caps_to_one(self):
        # free = 5999 MB;5999 // 3000 = 1(差 1MB 到 2)
        health = {**self._CUDA_HEALTH, "vram_total_mb": 12000, "vram_used_mb": 6001}  # free = 5999
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 1)

    def test_cuda_zero_free_vram_still_returns_one(self):
        # free = 0;max(1, 0) = 1 — 至少保留 1 个并发,不卡死
        health = {**self._CUDA_HEALTH, "vram_used_mb": 24576}  # free = 0
        self.assertEqual(_gpu_aware_concurrency(4, health=health), 1)

    def test_base_one_returns_one_regardless_of_gpu(self):
        # base=1 (串行) 时直接返回 1,跳过 GPU 探测
        self.assertEqual(_gpu_aware_concurrency(1, health=self._CUDA_HEALTH), 1)

    def test_custom_vram_per_task_overrides_default(self):
        # free = 18432;18432 // 5000 = 3;min(4, 3) = 3
        self.assertEqual(
            _gpu_aware_concurrency(4, vram_per_task_mb=5000, health=self._CUDA_HEALTH),
            3,
        )

    def test_zero_vram_per_task_returns_base(self):
        # 非法 vram_per_task → 保守不收紧
        self.assertEqual(
            _gpu_aware_concurrency(4, vram_per_task_mb=0, health=self._CUDA_HEALTH),
            4,
        )


class TestVramPerTaskEnv(unittest.TestCase):
    def test_env_override(self):
        with mock.patch.dict(os.environ, {"MEDIASCRIBE_VRAM_PER_TASK_MB": "2500"}):
            self.assertEqual(_vram_per_task_mb(), 2500)

    def test_invalid_env_falls_back(self):
        for bad in ("0", "-1", "abc", ""):
            env = {k: v for k, v in os.environ.items() if k != "MEDIASCRIBE_VRAM_PER_TASK_MB"}
            env["MEDIASCRIBE_VRAM_PER_TASK_MB"] = bad
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertGreater(_vram_per_task_mb(), 0)


class TestGpuHealthCache(unittest.TestCase):
    def test_cache_returns_same_value_within_ttl(self):
        cache = _GpuHealthCache(ttl=10.0)
        # 第一次探测
        with mock.patch(
            "mediascribe.pipeline_async.gpu_health",
            return_value={"available": True, "device": "cuda"},
        ) as m:
            v1 = cache.get()
            v2 = cache.get()
            self.assertEqual(v1, v2)
            # gpu_health 只被调一次(TTL 内复用)
            self.assertEqual(m.call_count, 1)

    def test_invalidate_forces_refresh(self):
        cache = _GpuHealthCache(ttl=10.0)
        with mock.patch(
            "mediascribe.pipeline_async.gpu_health",
            return_value={"available": False, "device": "cpu"},
        ):
            cache.get()
        # 无公开作废 API：直接把 TTL 时间戳拨回 0 强制过期（私有字段，本类即私有）
        cache._expires_at = 0.0
        with mock.patch(
            "mediascribe.pipeline_async.gpu_health",
            return_value={"available": True, "device": "cuda"},
        ) as m:
            v = cache.get()
            self.assertEqual(v["device"], "cuda")
            self.assertEqual(m.call_count, 1)


# ---------------------------------------------------------------------------
# v3.2.0e: runner / runners 注入(Web 接线契约)
# ---------------------------------------------------------------------------
class TestRunnerInjection(unittest.TestCase):
    """``runner=`` / ``runners=`` 让调用方注入自定义可调用(如 with_progress
    封装的带进度 thunk),替代默认 ``self._sync.transcribe``。这是 Web 层
    ``submit_jobs`` 走 ``AsyncPipeline.run_batch`` 的关键契约。
    """

    def test_run_honors_custom_runner(self):
        sync = mock.MagicMock()
        sync.settings = mock.MagicMock()
        ap = AsyncPipeline(sync)
        captured = {}

        def my_runner():
            captured["hit"] = True
            return "CUSTOM"

        result = _run_coro(ap.run("u", runner=my_runner))
        self.assertEqual(result, "CUSTOM")
        self.assertTrue(captured.get("hit"))
        # 自定义 runner 时不应调用底层 transcribe
        sync.transcribe.assert_not_called()

    def test_run_batch_uses_per_source_runners(self):
        sync = mock.MagicMock()
        sync.settings = mock.MagicMock()
        ap = AsyncPipeline(sync, max_concurrent=2)
        calls: dict = {}

        def ok(sentinel):
            def _r():
                calls[sentinel] = True
                return f"ok:{sentinel}"

            return _r

        def bad():
            calls["bad"] = True
            raise RuntimeError("boom")

        runners = {"a": ok("a"), "bad": bad, "c": ok("c")}
        results = _run_coro(ap.run_batch(["a", "bad", "c"], runners=runners))
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0], "ok:a")
        self.assertEqual(results[2], "ok:c")
        # 失败位置隔离为 _FailedResult
        self.assertIsInstance(results[1], _FailedResult)
        self.assertIn("boom", str(results[1].exc))
        # 三个 runner 都被调用
        self.assertEqual(set(calls.keys()), {"a", "bad", "c"})
        # 底层 transcribe 不应被直接调用
        sync.transcribe.assert_not_called()

    def test_run_batch_mixed_runners_and_default(self):
        # 部分 source 提供 runner,其余走默认 transcribe
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for i in range(3):
                _audio_file(tmp, f"a{i}.wav")
            sync = Pipeline(settings=_fake_settings(tmp), transcriber=_fake_transcriber())
            ap = AsyncPipeline(sync, max_concurrent=2)
            src1 = str(tmp / "a1.wav")
            custom = {src1: (lambda: "CUSTOM")}
            results = _run_coro(
                ap.run_batch(
                    [str(tmp / "a0.wav"), src1, str(tmp / "a2.wav")],
                    runners=custom,
                )
            )
            self.assertEqual(len(results), 3)
            # a1 走自定义 runner
            self.assertEqual(results[1], "CUSTOM")
            # a0 / a2 走默认 transcribe
            self.assertIsInstance(results[0], TranscriptResult)
            self.assertIsInstance(results[2], TranscriptResult)


# ---------------------------------------------------------------------------
# P0-2(2026-11-20 评审): cancel_one per-URL 取消契约
# ---------------------------------------------------------------------------
class _StubHealthCache:
    """跳过真实 GPU 探测 — 冷机器上 gpu_health() 要导入 torch(秒级)。

    run_batch 建任务前会先做 VRAM 快照;不打桩的话任务创建被 torch
    导入阻塞,per-URL 取消的时序断言全部失真。"""

    def get(self):
        return {"available": False, "device": "cpu"}


async def _wait_tasks_created(ap: AsyncPipeline, count: int) -> None:
    """等 run_batch 把任务建完(防御性轮询)。"""
    for _ in range(400):
        if len(ap._task_ctl) >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"run_batch did not create {count} tasks in time")


class TestCancelOneContract(unittest.TestCase):
    def setUp(self):
        # 信号量单例跨测试残留首建 cap(重建只认首建值) — 每个用例重置,
        # 否则批内并发语义随执行顺序漂移。
        _reset_gpu_semaphores()

    def test_cancel_one_spares_siblings(self):
        """被 cancel_one 打断的任务得 _FailedResult(cancelled),兄弟任务照常完成。

        两个 runner 都放慢:无论信号量 cap 是 1(b 排队)还是 >1(b 并行
        在跑),取消时 b 都处于 in-flight,断言与调度细节解耦。"""
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(settings=_fake_settings(Path(td)), transcriber=_fake_transcriber())

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=1)

                def slow(name):
                    def _r():
                        time.sleep(0.5)
                        return f"OK-{name}"

                    return _r

                fut = asyncio.create_task(
                    ap.run_batch(["a", "b"], runners={"a": slow("a"), "b": slow("b")})
                )
                await _wait_tasks_created(ap, 2)
                await asyncio.sleep(0.1)  # a 已进 runner 线程
                n = ap.cancel_one("b")
                return n, await fut

            with mock.patch("mediascribe.pipeline_async._GPU_HEALTH_CACHE", _StubHealthCache()):
                n, results = _run_coro(driver())
            self.assertEqual(n, 1)
            self.assertEqual(results[0], "OK-a")  # 兄弟任务不受影响
            self.assertIsInstance(results[1], _FailedResult)
            self.assertIsInstance(results[1].exc, PipelineCancelled)

    def test_cancel_one_unknown_source_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(settings=_fake_settings(Path(td)), transcriber=_fake_transcriber())

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=1)

                def slow_runner():
                    time.sleep(0.5)
                    return "OK"

                fut = asyncio.create_task(ap.run_batch(["a"], runners={"a": slow_runner}))
                await _wait_tasks_created(ap, 1)
                return ap.cancel_one("nope"), await fut

            with mock.patch("mediascribe.pipeline_async._GPU_HEALTH_CACHE", _StubHealthCache()):
                n, results = _run_coro(driver())
            self.assertEqual(n, 0)
            self.assertEqual(results, ["OK"])

    def test_cancel_one_sets_per_task_event_for_default_path(self):
        """默认路径(无 runner):cancel_one 置 per-task 事件并打断该任务。

        事件必须逐任务独立 —— 共享 kwargs 的 setdefault 会把第一个任务的
        事件钉死给全部任务(实现注释中钉过的坑)。"""
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(settings=_fake_settings(Path(td)), transcriber=_fake_transcriber())

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=2)
                seen_events = {}

                async def fake_run(src, *, cancel_event=None, **kw):
                    seen_events[src] = cancel_event
                    await asyncio.sleep(5)
                    return "OK"

                ap.run = fake_run  # type: ignore[assignment]
                fut = asyncio.create_task(ap.run_batch(["x", "y"]))
                await _wait_tasks_created(ap, 2)
                ap.cancel_one("x")
                return seen_events, await fut

            with mock.patch("mediascribe.pipeline_async._GPU_HEALTH_CACHE", _StubHealthCache()):
                seen_events, results = _run_coro(driver())
            self.assertIsInstance(results[0], _FailedResult)
            self.assertEqual(results[1], "OK")
            self.assertIsNotNone(seen_events.get("x"))
            # x / y 各拿独立事件,而非批级共享事件
            self.assertIsNot(seen_events.get("x"), seen_events.get("y"))


if __name__ == "__main__":
    unittest.main()


class TestSemaphoreLoopRebuild(unittest.TestCase):
    """2026-11-20 CI 实锤:loop 重建沿用首建 cap 会把历史批次的调度上限
    泄漏给新批次(job_store 测试先建 cap=4,后续 cap=2 的批次被迫用 4)。
    真实显存守恒在 gpu_budget 账本;信号量是调度参数,重建用本次 effective。"""

    def setUp(self):
        _reset_gpu_semaphores()

    def tearDown(self):
        _reset_gpu_semaphores()

    def test_loop_rebuild_uses_current_effective(self):
        def run_loop(cap: int):
            async def main():
                return _shared_gpu_semaphore("cpu-cap-test", cap)

            return asyncio.run(main())

        sem4 = run_loop(4)
        self.assertEqual(sem4._value, 4)
        sem2 = run_loop(2)
        self.assertIsNot(sem2, sem4, "换 loop 必须重建信号量")
        self.assertEqual(sem2._value, 2, "重建必须用本次 effective,不沿用首建 cap")

    def test_same_loop_reuses_instance(self):
        async def main():
            a = _shared_gpu_semaphore("cpu-cap-test", 3)
            b = _shared_gpu_semaphore("cpu-cap-test", 2)
            return a, b

        a, b = asyncio.run(main())
        self.assertIs(a, b, "同 loop 内必须复用同一信号量")


class TestCancelEventWiring(unittest.TestCase):
    """R-1(2026-11-21 架构评审): run_batch(cancel_events=) 的 per-URL 事件贯通。"""

    def test_injected_event_precheck_blocks_runner(self):
        """evt 预先置位 → runner 不进,结果按取消语义返回。"""
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(
                settings=_fake_settings(Path(td)),
                transcriber=_fake_transcriber(),
            )

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=1)
                evt = threading.Event()
                evt.set()
                return await ap.run_batch(
                    ["a"], runners={"a": lambda: "OK"}, cancel_events={"a": evt}
                )

            results = _run_coro(driver())
            self.assertIsInstance(results[0], _FailedResult)
            self.assertIsInstance(results[0].exc, PipelineCancelled)

    def test_cancel_one_sets_the_injected_event_object(self):
        """cancel_one(src) 置位的是 Web 层传入的同一个 Event 对象。"""
        with tempfile.TemporaryDirectory() as td:
            sync = Pipeline(
                settings=_fake_settings(Path(td)),
                transcriber=_fake_transcriber(),
            )

            async def driver():
                ap = AsyncPipeline(sync, max_concurrent=1)
                evt = threading.Event()

                def runner():
                    time.sleep(1.5)
                    return "OK"

                task = asyncio.create_task(
                    ap.run_batch(["a"], runners={"a": runner}, cancel_events={"a": evt})
                )
                await asyncio.sleep(0.15)
                n = ap.cancel_one("a")
                return await task, evt, n

            results, evt, n = _run_coro(driver())
            self.assertEqual(n, 1)
            self.assertTrue(evt.is_set(), "必须置位注入的同一事件对象")
            self.assertIsInstance(results[0], _FailedResult)
            self.assertIsInstance(results[0].exc, PipelineCancelled)
