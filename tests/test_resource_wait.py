"""Tests for U1 资源水位门控 — model RAM floor + --wait-resources wait loop.

2026-12-08 黄袍怪场复盘 (output/reports/2026-12-08-huangpaoguai-retro.md):
run1/run2 连续熔断 (基线可用 3.5GB, large-v3 装载峰值 ~4GB 穿 512MiB 熔断线)
—— 启动预检只看「当前 ≥512MiB」不预估装载峰值, 烧完下载+模型准备才死。
本组测试钉住: ①按模型档位的启动 RAM 地板 ②wait 循环 (注入 probe/sleep 可测)
③stage 集成 (settings.wait_resources 分支)。
"""

from __future__ import annotations

from typing import Optional

import pytest

import mediascribe.pipeline_stages as ps_mod
import mediascribe.runtime_guard as rg
from mediascribe.config import Settings
from mediascribe.pipeline_stages import PipelineContext, TranscribeStage
from mediascribe.runtime_guard import (
    RamWaitOutcome,
    ResourcePressureError,
    model_ram_floor_mb,
    wait_for_ram,
)


# ---------------------------------------------------------------------------
# model_ram_floor_mb — 按模型档位的启动 RAM 地板
# ---------------------------------------------------------------------------
class TestModelRamFloor:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("large-v3", 6000),
            ("large-v2", 6000),
            ("large", 6000),
            ("medium", 3000),
            ("medium.en", 3000),
            ("small", 1600),
            ("small.en", 1600),
            ("distil-small.en", 1600),
            ("base", 900),
            ("tiny", 700),
            ("tiny.en", 700),
        ],
    )
    def test_known_models(self, model: str, expected: int) -> None:
        assert model_ram_floor_mb(model) == expected

    def test_unknown_model_falls_back_to_abort_line(self) -> None:
        assert model_ram_floor_mb("some-future-model") == rg.RAM_ABORT_MB

    def test_empty_model_falls_back_to_abort_line(self) -> None:
        assert model_ram_floor_mb("") == rg.RAM_ABORT_MB

    def test_floor_matches_manual_gate_evidence(self) -> None:
        # 12-07 实证: 基线可用 ~3.5GB 时 large-v3 装载即塌 (run1/run2),
        # 8.5GB 时一次成功 (run3) — 地板取 6000MiB 与人工门控一致
        assert model_ram_floor_mb("large-v3") >= 6000


# ---------------------------------------------------------------------------
# wait_for_ram — 等待循环 (注入 probe/sleep, 不真 sleep)
# ---------------------------------------------------------------------------
class TestWaitForRam:
    def test_satisfied_immediately_no_sleep(self) -> None:
        sleeps: list[float] = []

        def probe() -> Optional[int]:
            return 7000

        outcome = wait_for_ram(6000, probe=probe, sleep=sleeps.append, poll_s=5.0)
        assert outcome == RamWaitOutcome(satisfied=True, available_mb=7000)
        assert sleeps == []  # 首探即达标, 不 sleep

    def test_waits_until_probe_rises(self) -> None:
        sleeps: list[float] = []
        readings = iter([3000, 4500, 7000])

        def probe() -> Optional[int]:
            return next(readings)

        outcome = wait_for_ram(6000, probe=probe, sleep=sleeps.append, poll_s=5.0)
        assert outcome.satisfied is True
        assert outcome.available_mb == 7000
        assert sleeps == [5.0, 5.0]  # 达标前的两次探测各 sleep 一次

    def test_timeout_returns_unsatisfied_with_last_reading(self) -> None:
        sleeps: list[float] = []

        def probe() -> Optional[int]:
            return 3000

        outcome = wait_for_ram(6000, timeout_s=10.0, poll_s=4.0, probe=probe, sleep=sleeps.append)
        assert outcome.satisfied is False
        assert outcome.available_mb == 3000
        assert outcome.cancelled is False
        # timeout 10 / poll 4 → 3 次探测 (0s/4s/8s), 第 12s 超出
        assert len(sleeps) == 3

    def test_probe_none_is_tolerated(self) -> None:
        # psutil 不可用 (None) 不打断等待, 继续轮询; 全程 None → 超时
        readings = iter([None, None, None])

        def probe() -> Optional[int]:
            return next(readings, None)

        outcome = wait_for_ram(6000, timeout_s=6.0, poll_s=2.0, probe=probe, sleep=lambda s: None)
        assert outcome.satisfied is False
        assert outcome.available_mb is None

    def test_cancel_event_stops_waiting(self) -> None:
        class FakeEvent:
            def __init__(self) -> None:
                self.set_after = 1
                self.calls = 0

            def is_set(self) -> bool:
                self.calls += 1
                return self.calls > self.set_after

        outcome = wait_for_ram(
            6000,
            timeout_s=60.0,
            poll_s=1.0,
            probe=lambda: 100,
            sleep=lambda s: None,
            cancel_event=FakeEvent(),
        )
        assert outcome.cancelled is True
        assert outcome.satisfied is False

    def test_wait_logs_periodic_progress(self, caplog) -> None:
        # P2 (12-17 命案场): 门内静默 20 分钟, 用户视角=卡死。
        # 等待期每 log_every_s 输出一次进度 WARN(读数/地板/已等/超时)。
        import logging

        def probe() -> Optional[int]:
            return 3000

        with caplog.at_level(logging.WARNING, logger="mediascribe.runtime_guard"):
            outcome = wait_for_ram(
                6000,
                timeout_s=60.0,
                poll_s=15.0,
                probe=probe,
                sleep=lambda s: None,
                log_every_s=30.0,
            )
        assert outcome.satisfied is False
        # poll 15s × timeout 60s → 30s/60s 两个日志点(数字锚点, 不用语言关键词)
        progress = [
            r for r in caplog.records if "3000" in r.getMessage() and "6000" in r.getMessage()
        ]
        assert len(progress) == 2

    def test_satisfied_immediately_no_progress_log(self, caplog) -> None:
        # 首探达标 → 无任何进度日志
        import logging

        with caplog.at_level(logging.WARNING, logger="mediascribe.runtime_guard"):
            outcome = wait_for_ram(
                6000,
                probe=lambda: 7000,
                sleep=lambda s: None,
                log_every_s=30.0,
            )
        assert outcome.satisfied is True
        assert [r for r in caplog.records if "6000" in r.getMessage()] == []


# ---------------------------------------------------------------------------
# stage 集成 — settings.wait_resources 分支
# ---------------------------------------------------------------------------
def _settings_for(tmp_path, **kw) -> Settings:
    return Settings(workspace_root=tmp_path, **kw)


def _make_ctx(tmp_path, settings: Settings) -> PipelineContext:
    ctx = PipelineContext(settings=settings, source_input="x")
    ctx.audio_path = tmp_path / "a.wav"
    ctx.raise_if_cancelled = lambda: None
    ctx.language = None
    return ctx


class TestStageStartupGate:
    def test_flat_low_ram_rejects_with_floor_message(self, monkeypatch, tmp_path) -> None:
        # 默认 (无 --wait-resources): 可用 16MiB < large-v3 地板 6000 → 拒绝,
        # 文案带地板数字与模型名
        monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: 16)
        settings = _settings_for(tmp_path, model="large-v3")
        ctx = _make_ctx(tmp_path, settings)
        with pytest.raises(ResourcePressureError) as exc:
            TranscribeStage(transcriber=None).run(ctx)
        assert "6000" in str(exc.value)
        assert "large-v3" in str(exc.value)

    def test_wait_resources_satisfied_proceeds(self, monkeypatch, tmp_path) -> None:
        # --wait-resources: 预检不达标 → 进等待循环; 等到达标 → 放行
        monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: 16)
        monkeypatch.setattr(
            ps_mod,
            "wait_for_ram",
            lambda *a, **k: RamWaitOutcome(satisfied=True, available_mb=7000),
        )
        settings = _settings_for(tmp_path, model="large-v3", wait_resources=True)
        ctx = _make_ctx(tmp_path, settings)
        # 放行后走到 transcriber 调用处才需要真实现 — None transcriber 触发
        # 的异常不是 ResourcePressureError 即证明未被拦
        with pytest.raises(Exception) as exc:
            TranscribeStage(transcriber=None).run(ctx)
        assert not isinstance(exc.value, ResourcePressureError)
        # 等待进出场写进 resource_notices (落 metadata 可查)。
        # 断言用数字锚点(地板/读数), 不用英文关键词 — i18n 语言是全局
        # 状态, 套件里其他测试可能切到 zh
        assert any("6000" in n and "16" in n for n in ctx.resource_notices)  # 进场
        assert any("7000" in n for n in ctx.resource_notices)  # 出场

    def test_wait_resources_timeout_rejects_with_advice(self, monkeypatch, tmp_path) -> None:
        # --wait-resources: 等到超时仍不达标 → 结构化拒绝 (含超时秒数/地板/建议)
        monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: 16)
        monkeypatch.setattr(
            ps_mod,
            "wait_for_ram",
            lambda *a, **k: RamWaitOutcome(satisfied=False, available_mb=3000),
        )
        settings = _settings_for(tmp_path, model="large-v3", wait_resources=True)
        ctx = _make_ctx(tmp_path, settings)
        with pytest.raises(ResourcePressureError) as exc:
            TranscribeStage(transcriber=None).run(ctx)
        msg = str(exc.value)
        assert "6000" in msg and "3000" in msg and "1800" in msg

    def test_wait_cancelled_surfaces_as_pipeline_cancelled(self, monkeypatch, tmp_path) -> None:
        from mediascribe.pipeline_stages import PipelineCancelled

        monkeypatch.setattr(ps_mod, "check_startup_ram", lambda *a, **k: 16)
        monkeypatch.setattr(
            ps_mod,
            "wait_for_ram",
            lambda *a, **k: RamWaitOutcome(satisfied=False, available_mb=3000, cancelled=True),
        )
        settings = _settings_for(tmp_path, model="large-v3", wait_resources=True)
        ctx = _make_ctx(tmp_path, settings)
        with pytest.raises(PipelineCancelled):
            TranscribeStage(transcriber=None).run(ctx)
