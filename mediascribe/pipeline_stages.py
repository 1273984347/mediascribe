"""
Pipeline stage framework (v3.2.0b prep).

把原 ``Pipeline.transcribe()`` 中串行的 4 步拆成可独立编排的
``Stage`` 子类:

* :class:`ParseSourceStage`     — ``parse_source(source_input)``
* :class:`DownloadStage`        — smart-routed ``downloader.download(...)``
* :class:`ExtractAudioStage`    — ffmpeg-based audio extraction
* :class:`TranscribeStage`      — ``transcriber.transcribe(...)``
* :class:`AssembleStage`        — Markdown + metadata 落盘

调用方 (``Pipeline.transcribe``) 仍负责 ``wechat_mp`` 文本型文章
等特殊分支;stage 框架处理的是 URL / 本地视频 / 音频这一主流
路径,因此 stage 链不破坏 v3.1.0 / v3.2.0a 暴露给 MCP、Web、CLI
的任何公共契约。

设计要点
--------
1. **Context 而非 kwargs** — 用 :class:`PipelineContext` 累加中间
   结果,避免 5+ 个 ``run`` 调用塞十几个参数。
2. **should_run() 旁路** — 音频文件跳过 DownloadStage、本地文件
   跳过 DownloadStage,etc,各 stage 自治。
3. **同步 + thread-friendly** — ``Stage.run`` 是同步方法,
   ``asyncio.Pipeline`` (v3.2.0b Tier 1) 用 ``asyncio.to_thread``
   把它推到默认 executor。这避免在 v3.2.0b 阶段再改 stage 签名。
4. **可观测** — 每个 stage 暴露 :attr:`name` 与
   :meth:`run_with_progress` 包装器,被 :class:`Pipeline` 用来驱动
   v3.2.0a 的 ``ProgressRegistry`` 3-bar 进度条。
5. **可取消 (v3.2.0e)** — stage 在阻塞操作前后调
   :meth:`PipelineContext.check_cancel`,置位时抛
   :class:`PipelineCancelled` 让上层 ``AsyncPipeline`` 提早退出。

向后兼容
--------
v3.1.0 / v3.2.0a 的公共契约全部保持:

* ``Pipeline(settings, downloader, transcriber)`` 签名不变。
* ``Pipeline.transcribe(source_input, **kwargs)`` 签名不变。
* 任何调用方通过 ``Pipeline(...).transcribe(...)`` 拿到的
  :class:`TranscriptResult` 与 v3.2.0a 完全一致。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, List, Optional

from .audio_utils import extract_audio
from .cache import PersistentDownloadCache, persistent_cache_dir
from .checkpoint import CheckpointCapability, CheckpointCursor, CheckpointSession
from .config import Settings
from .downloaders import (
    DouyinDownloader,
    Downloader,
    WechatMpDownloader,
    XiaohongshuDownloader,
    YouTubeDownloader,
    YtDlpDownloader,
)
from .gpu_budget import get_vram_ledger
from .i18n import t
from .inputs import parse_source, safe_stem
from .models import (
    DownloadResult,
    SourceRef,
    TranscriptResult,
    flag_low_confidence_segments,
)
from .runtime_guard import (
    ResourcePressureError,
    RuntimeMonitor,
    check_startup_ram,
    model_ram_floor_mb,
    wait_for_ram,
)
from .transcribers import Transcriber
from .transcribers.base import SegmentCallback
from .zh_normalize import simplified_initial_prompt

logger = logging.getLogger(__name__)

# 来源类型白名单(URL 类,需要下载)
URL_KINDS = frozenset({"bilibili", "douyin", "tiktok", "youtube", "xiaohongshu"})
# 来源类型白名单(视频类,需要下载后提取音频)
VIDEO_KINDS = URL_KINDS | {"video"}


# ---------------------------------------------------------------------------
# v3.2.0x P2-5: 持久化下载缓存接线(默认关闭)
# ---------------------------------------------------------------------------
# 环境变量 ``MEDIASCRIBE_DOWNLOAD_CACHE=1`` 启用(读 os.environ,不改
# config.py)。启用后 DownloadStage 下载前先按 URL 查
# :class:`PersistentDownloadCache`,命中直接复用缓存文件,未命中下载
# 成功后回写缓存 — 同一 URL 跨 run 不再重复下载。
_DOWNLOAD_CACHE_ENV = "MEDIASCRIBE_DOWNLOAD_CACHE"

# 进程级单例(懒创建);测试用 :func:`_reset_download_cache` 重置。
_download_cache_singleton: Optional[PersistentDownloadCache] = None


def _download_cache_enabled() -> bool:
    raw = (os.environ.get(_DOWNLOAD_CACHE_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _get_download_cache(
    settings: Optional[Settings] = None,
) -> Optional[PersistentDownloadCache]:
    """返回进程级下载缓存单例;环境开关未启用时返回 ``None``。"""
    global _download_cache_singleton
    if not _download_cache_enabled():
        return None
    override = settings.cache_dir if settings is not None else None
    base = persistent_cache_dir(override=override)
    if (
        _download_cache_singleton is not None
        and _download_cache_singleton.base.resolve() != base.resolve()
    ):
        _download_cache_singleton.close()
        _download_cache_singleton = None
    if _download_cache_singleton is None:
        _download_cache_singleton = PersistentDownloadCache(base=base)
    return _download_cache_singleton


def _reset_download_cache() -> None:
    """丢弃进程级单例(测试钩子;关闭开关后也用它释放实例)。"""
    global _download_cache_singleton
    _download_cache_singleton = None


# ---------------------------------------------------------------------------
# v3.2.0e: 取消异常 — stage 内部检测到 cancel_event 时抛
# ---------------------------------------------------------------------------
class TranscriptionResultError(RuntimeError):
    """A transcription did not produce a valid, persistent result."""

    code = "RESULT_INVALID"


class TranscriptionEmptyError(TranscriptionResultError):
    code = "TRANSCRIPTION_EMPTY"


class NoSpeechError(TranscriptionResultError):
    code = "NO_SPEECH"


class ResultValidationError(TranscriptionResultError):
    code = "RESULT_INVALID"


class ResultWriteError(TranscriptionResultError):
    code = "RESULT_WRITE_FAILED"


class PipelineCancelled(Exception):
    """``PipelineContext.cancel_event`` 被置位时 stage 抛此异常。

    ``AsyncPipeline.run_batch`` 把它当作普通 ``Exception`` 包装进
    ``_FailedResult(src, exc)`` (不区分取消/失败)。调用方可用
    ``isinstance(r.exc, PipelineCancelled)`` 区分取消 vs 失败语义。
    """


def validate_transcript_result(result: TranscriptResult, markdown: str) -> None:
    """Reject empty artifacts and selection metadata that disagrees with the result."""
    body = markdown
    for heading in ("## 转录内容", "## Transcript"):
        if heading in markdown:
            body = markdown.split(heading, 1)[1]
            break
    if not body.strip():
        raise ResultValidationError(t("RESULT_INVALID", reason="empty transcript body"))
    metadata = result.metadata or {}
    if not result.engine or not result.model:
        raise ResultValidationError(t("RESULT_INVALID", reason="missing engine or model"))
    if metadata.get("engine") != result.engine:
        raise ResultValidationError(t("RESULT_INVALID", reason="engine metadata mismatch"))
    if metadata.get("model") != result.model:
        raise ResultValidationError(t("RESULT_INVALID", reason="model metadata mismatch"))


@dataclass
class PipelineContext:
    """
    在 stage 链上流动的不可变-ish 上下文。

    ``source_input`` 等 6 个字段由调用方 ``Pipeline.transcribe``
    在 chain 启动前填好;之后 stage 按 ``download → extract_audio →
    transcribe → assemble`` 顺序累加 ``downloaded`` / ``audio_path``
    / ``transcription`` / ``transcript_path`` 等字段,最终
    :class:`AssembleStage` 在 ``result`` 字段写入
    :class:`TranscriptResult` 实例。

    Attributes
    ----------
    progress_cb
        ``Callable[[stage_name, percent], None]``,v3.2.0a 的
        WebSocket 进度条用。``None`` 表示不报告。
    cancel_event
        ``threading.Event`` — 置位表示上层请求取消,各 stage 应在
        阻塞操作之间检查并提早退出(v3.2.0b 引入)。
    """

    settings: Settings
    source_input: str
    prompt: Optional[str] = None
    output: Optional[Path] = None
    language: Optional[str] = None
    ocr_engine: Optional[str] = None
    ocr_lang: Optional[str] = None
    save_images: bool = False
    bilingual: bool = False
    # v3.4.0: Markdown 正文段落是否带 [mm:ss] 时间戳前缀 (CLI --timestamps)
    timestamps: bool = False
    started_at: float = field(default_factory=time.monotonic)

    # 阶段累加
    source: Optional[SourceRef] = None
    downloaded: Optional[DownloadResult] = None
    video_path: Optional[Path] = None
    audio_path: Optional[Path] = None
    base_name: Optional[str] = None
    transcription: Optional[Dict[str, Any]] = None
    text: Optional[str] = None
    # v3.2.0x P2-12: TranscribeStage 写入的 transcriber.name 供
    # AssembleStage._transcriber_name 读取 — 显式声明,不再靠
    # getattr 兜底访问未声明字段。
    engine_name: Optional[str] = None
    transcript_path: Optional[Path] = None
    metadata_path: Optional[Path] = None
    metadata: Optional[Dict[str, Any]] = None
    result: Optional[TranscriptResult] = None
    # U1 (2026-12-06): DownloadStage 按标题自动命中(或 settings 手动指定)
    # 的题材; TranscribeStage 据此注入题材专名, metadata 落盘供
    # cross_check 同源复用。None = 无题材。
    prompt_theme: Optional[str] = None
    # ② L2 (2026-12-07): 解析后的**多题材**列表（L1 标题全部命中 / L2 内容
    # 匹配得分序 / 手动单题材列表）——注入与 metadata 均以此为准,
    # prompt_theme 为首题材的兼容别名。
    prompt_themes: List[str] = field(default_factory=list)
    # 路径一 (2026-12-07): L2 内容匹配出的**有内容证据词目**（top-k, 宁空勿塞）
    # ——注入以此为队首, 未命中词目不进 prompt。空表 = L1 纯标题路径（题材
    # 全表注入, 旧行为）。
    vocab_nouns: List[str] = field(default_factory=list)
    # 二轮评审 (2026-12-07): 中区近音词目（sim 0.65~0.85）与降级词表词目——
    # 只记录不注入，转语音纠错兜底（corrector 词源）。
    vocab_record: List[str] = field(default_factory=list)
    # 路径二 (2026-12-07): 语音键门控纠错的替换提议（审计轨迹, 随 metadata
    # 落盘）——[[start, old, new], ...]，题材命中作用域内默认启用。
    phonetic_fixes: List[List[object]] = field(default_factory=list)

    # 控制
    cancel_event: Optional[threading.Event] = field(default=None)
    progress_cb: Optional[Callable[[str, float], None]] = field(default=None)
    segment_cb: Optional[SegmentCallback] = field(default=None)
    resume_start: Optional[float] = field(default=None)
    resume_audio_path: Optional[Path] = field(default=None)
    audio_path_cb: Optional[Callable[[Path], None]] = field(default=None)
    decode_params_cb: Optional[Callable[[Dict[str, Any]], None]] = field(default=None)
    checkpoint_capability: Optional[CheckpointCapability] = field(default=None)
    checkpoint_cursor: Optional[CheckpointCursor] = field(default=None)
    prior_segments_cb: Optional[Callable[[], list[dict[str, Any]]]] = field(default=None)
    checkpoint_window_started_cb: Optional[Callable[[int, float, float], None]] = field(
        default=None
    )
    checkpoint_window_committed_cb: Optional[Callable[[int, float, float, str | None], None]] = (
        field(default=None)
    )
    # v3.2.0e+ 资源守卫：降档 / 过载的**人类可读**说明，随转写稿 metadata 落盘
    resource_notices: List[str] = field(default_factory=list)
    resource_degrade_reasons: List[str] = field(default_factory=list)

    def emit_progress(self, stage: str, percent: float) -> None:
        """调 ``progress_cb``,保护性捕获所有异常以避免污染 stage。"""
        if self.progress_cb is None:
            return
        try:
            self.progress_cb(stage, max(0.0, min(100.0, float(percent))))
        except Exception:
            # progress 上报失败不应中断 pipeline
            pass

    def check_cancel(self) -> bool:
        """v3.2.0b 占位: 取消事件置位时返回 True,stage 应尽快退出。"""
        return bool(self.cancel_event and self.cancel_event.is_set())

    def raise_if_cancelled(self) -> None:
        """v3.2.0e: 阻塞点检查 — 置位时抛 :class:`PipelineCancelled`。

        各 stage 在耗时操作(下载 / ffmpeg / ASR / 落盘)前后调用,
        让 ``AsyncPipeline.run_batch`` 能在取消时尽早退出而非等
        当前 stage 跑完。与 :meth:`check_cancel` 互补:后者返回 bool
        供调用方自行决定退出策略,本方法直接抛异常。
        """
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise PipelineCancelled()


# ---------------------------------------------------------------------------
# Stage 基类
# ---------------------------------------------------------------------------
class Stage(ABC):
    """单个 stage 的抽象基类。

    子类必须实现 :meth:`should_run` 和 :meth:`run`。
    :attr:`name` 既作为 :class:`PipelineContext` 进度上报里的
    ``stage`` 字段,也作为日志前缀。
    """

    name: ClassVar[str] = "stage"

    # v3.4.3: result 写入后仍应执行的收尾 stage(如 CleanupStage)置 True —
    # stage chain 循环遇到 result 非空即 break,但这类 stage 必须轮到。
    runs_after_result: ClassVar[bool] = False

    @abstractmethod
    def should_run(self, ctx: PipelineContext) -> bool:
        """是否在当前 ctx 上执行 :meth:`run`。

        默认实现: 不支持 should_run 的子类可返回 ``True``。常见的
        拒绝理由: ctx.source 还没解析、来源类型不需要该 stage 等。
        """
        raise NotImplementedError

    @abstractmethod
    def run(self, ctx: PipelineContext) -> PipelineContext:
        """执行 stage,返回更新后的 ctx(便于链式调用)。"""
        raise NotImplementedError

    def run_with_progress(self, ctx: PipelineContext) -> PipelineContext:
        """包一层进度上报,确保每个 stage 至少 emit 一次 100%。

        v3.2.0a 的 WebSocket 进度条依赖 ``stage`` 字段,这里保证
        ``download / transcribe / assemble`` 三个 stage 在完成后
        一定会上报 100%,避免前端进度条卡在 99%。

        v3.2.0e 取消语义:
        * 正常完成 → emit 100%
        * 普通 ``Exception`` (含 RuntimeError) → 仍 emit 100%
          (前端把"出错"也视作"该 stage 已结束",避免进度条卡死)
        * :class:`PipelineCancelled` → 跳过 100% emit,不 emit 任何完成信号
          (取消 = 显式"未完成";前端通过 ``JobProgress.cancelled`` 事件
          获知取消态并切到 cancelled CSS 类,不依赖 per-stage 进度值。
          注意:``emit_progress`` 会 clamp 到 [0,100],所以不能用 -1.0
          之类的负值作信号 — 那会被压成 0.0 与"开始"不可区分)
        """
        ctx.emit_progress(self.name, 0.0)
        cancelled = False
        try:
            return self.run(ctx)
        except PipelineCancelled:
            cancelled = True
            raise
        finally:
            if not cancelled:
                ctx.emit_progress(self.name, 100.0)


# ---------------------------------------------------------------------------
# 具体 stage
# ---------------------------------------------------------------------------
class ParseSourceStage(Stage):
    """``parse_source(source_input)`` — 把字符串解析成 :class:`SourceRef`。"""

    name = "parse"

    def should_run(self, ctx: PipelineContext) -> bool:
        return ctx.source is None

    def run(self, ctx: PipelineContext) -> PipelineContext:
        ctx.raise_if_cancelled()
        ctx.source = parse_source(ctx.source_input)
        return ctx


class DownloadStage(Stage):
    """根据 :attr:`SourceRef.kind` 选 downloader,下载视频到本地。

    智能路由策略与 v3.2.0a ``Pipeline._get_downloader`` 完全一致:

    * 小红书 → ``XiaohongshuDownloader`` (Playwright 必需)
    * 抖音   → ``DouyinDownloader``   (无需 cookies)
    * YouTube → ``YouTubeDownloader``  (player_client 调优)
    * 微信公众号 → ``WechatMpDownloader``
    * 其他   → ``YtDlpDownloader``    (兜底)

    ``downloader_getter`` 优先用 ``Pipeline.downloader``,否则按
    上述策略返回。失败的 downloader 初始化会回退 ``YtDlpDownloader``
    并写一行 warning,与旧行为一致。
    """

    name = "download"

    def __init__(
        self,
        downloader: Optional[Downloader],
        downloader_getter: Optional[Callable[[SourceRef], Downloader]] = None,
    ):
        # ``downloader`` 优先(Pipeline.__init__ 注入的固定下载器)
        # ``downloader_getter`` 退后(由 Pipeline 提供的智能路由)
        self._static_downloader = downloader
        self._getter = downloader_getter

    def should_run(self, ctx: PipelineContext) -> bool:
        if ctx.source is None:
            return False
        if ctx.source.kind in URL_KINDS:
            return True
        if ctx.source.kind == "video" and ctx.source.path is not None:
            return ctx.video_path is None
        if bool(ctx.source.url) and not ctx.source.path:
            return True
        return False

    def run(self, ctx: PipelineContext) -> PipelineContext:
        # P2-11: 跨 stage 边界校验改 RuntimeError(assert 会被 -O 剥掉)
        if ctx.source is None:
            raise RuntimeError("DownloadStage requires ctx.source (run ParseSourceStage first)")
        ctx.raise_if_cancelled()  # 网络下载前
        # 本地视频文件: 直接把 source.path 视作 video_path
        if ctx.source.kind == "video" and ctx.source.path is not None:
            ctx.video_path = ctx.source.path
            ctx.base_name = ctx.source.display_name
            self._apply_prompt_theme(ctx, title=ctx.source.display_name)
            return ctx

        cache = _get_download_cache(ctx.settings)
        url = ctx.source.url
        # P2-5: 持久化下载缓存 — 命中直接复用,跳过网络
        if cache is not None and url:
            cached = cache.get(url)
            if cached is not None:
                ctx.downloaded = DownloadResult(
                    source=ctx.source,
                    video_path=cached,
                    title=ctx.source.display_name,
                    metadata={"download_cache": "hit"},
                )
                ctx.video_path = cached
                ctx.base_name = ctx.source.display_name
                self._apply_prompt_theme(ctx, title=ctx.source.display_name)
                return ctx

        downloader = self._resolve_downloader(ctx.source)

        def _progress(downloaded: int, total: int) -> None:
            if total > 0:
                ctx.emit_progress("download", downloaded * 100.0 / total)

        downloaded = downloader.download(ctx.source, ctx.settings, progress=_progress)
        ctx.raise_if_cancelled()  # 下载完成后(可能耗时数十秒)
        # P2-5: 下载成功后回写缓存(失败不阻塞主流程)
        if cache is not None and url and downloaded.video_path is not None:
            try:
                cache.put(
                    url,
                    downloaded.video_path,
                    suffix=downloaded.video_path.suffix,
                )
            except Exception as exc:  # 缓存写失败不影响本次结果
                logger.warning("PersistentDownloadCache.put failed for %s: %r", url, exc)
        ctx.downloaded = downloaded
        ctx.video_path = downloaded.video_path
        ctx.base_name = downloaded.title or ctx.source.display_name
        self._apply_prompt_theme(ctx, title=downloaded.title)
        return ctx

    @staticmethod
    def _apply_prompt_theme(ctx: PipelineContext, *, title: Optional[str]) -> None:
        """U1 (2026-12-06): 解析题材 — settings.prompt_theme 手动值优先,
        否则按视频标题自动命中 :func:`mediascribe.learn.detect_theme`。

        结果写入 ``ctx.prompt_theme``(TranscribeStage 注入题材专名、
        metadata 落盘供 cross_check 同源复用)。任何失败不阻塞下载。

        (2026-12-06 修复) 真实页面标题从 ``metadata["web_title"]`` 取 —
        抖音路径 DownloadResult.title 是 URL 推导的数字 ID, 纯 ID 无字
        可命中题材; web_title 由 douyin Playwright 解析时抓取。
        """
        try:
            from .learn import detect_themes

            web_title = ""
            if ctx.downloaded is not None:
                web_title = str((ctx.downloaded.metadata or {}).get("web_title") or "")
            manual = getattr(ctx.settings, "prompt_theme", None)
            themes = [manual] if manual else detect_themes(title, web_title, ctx.source_input)
            if themes:
                ctx.prompt_themes = themes
                ctx.prompt_theme = themes[0]
                logger.info(
                    "术语 prompt 题材: %s(%s)",
                    ",".join(themes),
                    "手动" if manual else "按标题自动命中",
                )
        except Exception:  # noqa: BLE001 — 题材解析绝不阻塞下载
            logger.debug("prompt theme detection failed", exc_info=True)

    def _resolve_downloader(self, source: SourceRef) -> Downloader:
        if self._static_downloader is not None:
            return self._static_downloader
        if self._getter is not None:
            return self._getter(source)
        # 兜底:跟旧 _get_downloader 行为一致
        return _smart_pick_downloader(source)


# 平台 → (构造工厂, 日志中文名) 路由表 — 各平台初始化失败时记警告
# 并回退 yt-dlp, 与历史逐平台 if 分支行为一致。
#
# 工厂必须是 lambda 而非直接存类对象: 直接存类会在 import 时固化
# 引用, 之后 monkey-patch 本模块属性(如测试 patch
# ``pipeline_stages.XiaohongshuDownloader`` 模拟构造失败)不再可达;
# lambda 体内的名字在调用时才从模块全局解析, patch 照常生效。
_DOWNLOADER_ROUTES = (
    ("xiaohongshu", lambda: XiaohongshuDownloader(), "小红书下载器"),
    ("douyin", lambda: DouyinDownloader(), "抖音专用下载器"),
    ("youtube", lambda: YouTubeDownloader(), "YouTube 下载器"),
    ("wechat_mp", lambda: WechatMpDownloader(), "微信公众号下载器"),
)


def _smart_pick_downloader(source: SourceRef) -> Downloader:
    """与 v3.2.0a ``Pipeline._get_downloader`` 行为兼容的路由函数。

    v3.2.0x P2-14: 抽出为唯一实现 — ``Pipeline._get_downloader``
    直接委托到这里,删除旧副本;fallback 提示从 print 改 logger。

    抽出来便于 stage 测试中独立 mock 任一具体 downloader。
    路由本体表驱动(:data:`_DOWNLOADER_ROUTES`)。
    """
    for kind, make_downloader, label in _DOWNLOADER_ROUTES:
        if source.kind == kind:
            try:
                return make_downloader()
            except Exception as e:  # pragma: no cover - 真实 fallback
                logger.warning("%s初始化失败: %s — 将回退到 yt-dlp", label, e)
    return YtDlpDownloader()


class ExtractAudioStage(Stage):
    """ffmpeg 抽音频到 ``settings.audio_dir``。

    旁路条件
    --------
    * ``source.kind == "audio"`` 时 ``video_path`` 已经是
      音频文件,直接当 ``audio_path`` 用,跳过 ffmpeg。
    """

    name = "extract_audio"

    def should_run(self, ctx: PipelineContext) -> bool:
        if ctx.source is None:
            return False
        if ctx.source.kind == "audio":
            return ctx.audio_path is None and ctx.source.path is not None
        return ctx.source.kind in VIDEO_KINDS and ctx.video_path is not None

    def run(self, ctx: PipelineContext) -> PipelineContext:
        if ctx.source is None:  # P2-11: 边界校验,-O 下 assert 会被剥掉
            raise RuntimeError("ExtractAudioStage requires ctx.source (run ParseSourceStage first)")
        ctx.raise_if_cancelled()  # ffmpeg 前
        if ctx.source.kind == "audio":
            assert ctx.source.path is not None
            if ctx.base_name is None:
                ctx.base_name = ctx.source.display_name
            ctx.audio_path = ctx.source.path
            if ctx.audio_path_cb is not None:
                ctx.audio_path_cb(ctx.audio_path)
            return ctx
        if ctx.video_path is None:
            raise RuntimeError(
                "ExtractAudioStage requires ctx.video_path (run DownloadStage first)"
            )
        if ctx.base_name is None:
            ctx.base_name = ctx.source.display_name
        audio = extract_audio(ctx.video_path, ctx.settings.audio_dir, safe_stem(ctx.base_name))
        if audio is None:
            raise RuntimeError(t("STAGE_EXTRACT_FAILED"))
        ctx.raise_if_cancelled()  # ffmpeg 后
        ctx.audio_path = audio
        if ctx.audio_path_cb is not None:
            ctx.audio_path_cb(ctx.audio_path)
        return ctx


class VocabDetectStage(Stage):
    """② L2 (2026-12-07, 用户拍板): 内容匹配题材探测。

    L1 标题匹配（DownloadStage）未命中任何题材时，用 small 模型对音频
    做一次**便宜首转**，对全库 prompt_only 词表模糊打分（完全匹配 +
    拼音无调子串，容错首转误听如「郭福→郭芙」）；命中 ≥2 词的题材
    写入 ``ctx.prompt_themes``，正式转录即按命中词表联合注入专名。

    成本与触发：仅在 L1 未命中时多一轮 small 转录（GPU 约 30-60s /
    8min 音频）；任何失败 fail-open（无题材注入，等同旧行为），绝不
    阻塞主转录。prompt 构建、metadata 落盘、--cross-check 同源复用
    与 L1 完全同一条链路。
    """

    name = "vocab_detect"

    def __init__(self, transcriber_factory: Optional[Callable[[], Any]] = None):
        # 测试注入 fake 首转器；生产默认按 settings 设备解析 small 模型
        self._factory = transcriber_factory

    def should_run(self, ctx: PipelineContext) -> bool:
        # L1 已命中（手动或标题）→ 不需要内容匹配
        # (getattr 防御: 旧测试桩可能缺此字段)
        return ctx.audio_path is not None and not getattr(ctx, "prompt_themes", [])

    def run(self, ctx: PipelineContext) -> PipelineContext:
        try:
            self._detect(ctx)
        except Exception as exc:  # noqa: BLE001 — 内容匹配绝不阻塞主转录
            logger.warning("题材内容匹配失败(忽略, 按无题材注入): %r", exc)
        return ctx

    def _detect(self, ctx: PipelineContext) -> None:
        ctx.raise_if_cancelled()  # 首转前(延长总时长, 允许取消)
        transcriber = self._factory() if self._factory else self._build_transcriber(ctx)
        language = ctx.language or ctx.settings.language
        transcription = transcriber.transcribe(
            ctx.audio_path,
            prompt=None,  # 无注入, 保持对正式转录的独立性
            progress=True,
            language=language,
        )
        text = str((transcription or {}).get("text") or "").strip()
        if not text:
            return
        from .learn import adjudicate_vocab, match_vocab

        # 路径三门禁/裁决分离: match_vocab 收窄候选, adjudicate 消歧
        web_title = ""
        if ctx.downloaded is not None:
            web_title = str((ctx.downloaded.metadata or {}).get("web_title") or "")
        result = adjudicate_vocab(match_vocab(text), text=text, title=web_title or ctx.source_input)
        if result.themes:
            ctx.prompt_themes = result.themes
            ctx.prompt_theme = result.themes[0]
            ctx.vocab_nouns = result.inject_nouns
            ctx.vocab_record = result.record_nouns
            logger.info(
                "题材内容匹配(L2): %s（注入 %d 词目 / small 首转 %d 字）",
                ",".join(result.themes),
                len(result.inject_nouns),
                len(text),
            )

    @staticmethod
    def _build_transcriber(ctx: PipelineContext) -> Any:
        from .pipeline import resolve_device
        from .transcribers.faster_whisper import FasterWhisperTranscriber

        device = resolve_device(ctx.settings.device or "auto")
        return FasterWhisperTranscriber("small", device=device)


class TranscribeStage(Stage):
    """调 ``transcriber.transcribe`` 完成 ASR。

    v3.2.0b: 如果用户未指定 prompt,自动根据来源领域拼接
    :func:`mediascribe.post_process.get_prompt_template`。
    """

    name = "transcribe"

    def __init__(self, transcriber: Transcriber):
        self._transcriber = transcriber

    def should_run(self, ctx: PipelineContext) -> bool:
        return ctx.audio_path is not None

    def run(self, ctx: PipelineContext) -> PipelineContext:
        if ctx.audio_path is None:  # P2-11: 边界校验,-O 下 assert 会被剥掉
            raise RuntimeError(
                "TranscribeStage requires ctx.audio_path (run ExtractAudioStage first)"
            )
        ctx.raise_if_cancelled()  # ASR 前(最长阻塞,通常数分钟)
        lang = ctx.language or ctx.settings.language

        # 自动拼接领域 Prompt (用户未指定时); _auto_prompt 会把
        # DownloadStage 解析的题材(U1, ctx.prompt_theme)透传给术语 prompt。
        prompt = ctx.prompt
        if not prompt:
            prompt = self._auto_prompt(ctx)
        effective_prompt = simplified_initial_prompt(prompt, lang)

        # ---- GPU 显存预算闸门(P0-1,2026-11-20 评审修复) ----
        ctx.emit_progress("model_prepare", 0.0)
        # CLI / batch / Web(同步+批量)/ MCP 四条入口最终都走本 stage,
        # 在转录调用点统一过闸 ⇒ 资源守恒是进程级不变量,与入口无关。
        # threading 原语实现,与 event loop 无关(AsyncPipeline 的
        # asyncio.Semaphore 至此退化为纯调度参数)。等预算期间被取消
        # (cancel_event 置位)→ 协作式退出。
        # W2 (2026-12-06 复盘): ASR 启动前一次性 RAM 预检 — 唐僧场实录中
        # 守卫在 ASR 运行中才置位取消, 整轮加载+解码白算后在检查点被拒;
        # 启动前把拒绝提前到烧 GPU 之前 (fail-open: psutil 不可用不拦截)。
        # U1 (2026-12-08 黄袍怪场复盘): 预检线从平的 RAM_ABORT_MB 升级为
        # 按模型档位的装载峰值地板 (large-v3→6000MiB, 12-07 实证 3.5GB
        # 基线必塌/8.5GB 一次成功); --wait-resources 时先等内存恢复再启动,
        # 等待进出场写 resource_notices (落 metadata 可查)。
        model_name = getattr(ctx.settings, "model", "") or "auto"
        ram_floor = model_ram_floor_mb(model_name)
        low_ram = check_startup_ram(abort_mb=ram_floor)
        if low_ram is not None and getattr(ctx.settings, "wait_resources", False):
            wait_timeout = float(getattr(ctx.settings, "wait_timeout_s", 1800) or 1800)
            ctx.resource_notices.append(
                t(
                    "STAGE_STARTUP_RAM_WAITING",
                    available=low_ram,
                    floor=ram_floor,
                    timeout=int(wait_timeout),
                )
            )
            outcome = wait_for_ram(ram_floor, timeout_s=wait_timeout, cancel_event=ctx.cancel_event)
            if outcome.cancelled:
                ctx.raise_if_cancelled()
                raise PipelineCancelled()
            if not outcome.satisfied:
                raise ResourcePressureError(
                    t(
                        "STAGE_STARTUP_RAM_WAIT_TIMEOUT",
                        available=outcome.available_mb if outcome.available_mb is not None else 0,
                        floor=ram_floor,
                        model=model_name,
                        timeout=int(wait_timeout),
                    )
                )
            ctx.resource_notices.append(
                t(
                    "STAGE_STARTUP_RAM_WAIT_OK",
                    available=outcome.available_mb if outcome.available_mb is not None else 0,
                    floor=ram_floor,
                )
            )
            low_ram = None
        if low_ram is not None:
            raise ResourcePressureError(
                t(
                    "STAGE_STARTUP_RAM_LOW",
                    available=low_ram,
                    abort=ram_floor,
                    model=model_name,
                )
            )
        ledger = get_vram_ledger()
        slot_mb = ledger.slot_for(self._transcriber, ctx.settings)
        acquired = ledger.acquire(slot_mb, cancel_event=ctx.cancel_event) if slot_mb else True
        if not acquired:
            raise PipelineCancelled()
        # ---- 转录期间的资源守卫 ----
        # 后台线程持续采样内存/显存/温度；越过紧急线时通知 + 请求取消。
        # Python 无法安全打断正在跑的 C 扩展调用，所以真正的强制终止交给外部，
        # 这里负责的是「及时告知」+「结束后不交付可能不完整的结果」。
        try:
            with RuntimeMonitor(
                cancel_event=ctx.cancel_event,
                on_notice=ctx.resource_notices.append,
            ) as monitor:
                prepare = getattr(self._transcriber, "prepare", None)
                if callable(prepare):
                    prepare(language=lang, initial_prompt=effective_prompt)
                capability = ctx.checkpoint_capability
                if capability is None:
                    capability_hook = getattr(self._transcriber, "checkpoint_capability", None)
                    if callable(capability_hook):
                        capability = capability_hook()
                if ctx.decode_params_cb is not None:
                    decode_params = self._transcriber.effective_decode_params(
                        language=lang,
                        initial_prompt=effective_prompt,
                    )
                    if capability is not None and capability.mode == "segment":
                        # segment 模式(=faster-whisper)在持久会话路径解码时
                        # 开词级时间戳, payload 如实记录, 保证 resume 身份校验
                        # 看到一致的解码输入。
                        decode_params["word_timestamps"] = True
                    ctx.decode_params_cb(decode_params)
                checkpoint_session = None
                prior_segments: list[dict[str, Any]] = []
                if capability is not None:
                    prior_segments = ctx.prior_segments_cb() if ctx.prior_segments_cb else []
                    checkpoint_session = CheckpointSession(
                        capability=capability,
                        prior_segments=prior_segments,
                        cursor=ctx.checkpoint_cursor,
                        segment_cb=ctx.segment_cb,
                        window_started_cb=ctx.checkpoint_window_started_cb,
                        window_committed_cb=ctx.checkpoint_window_committed_cb,
                    )
                ctx.emit_progress("model_prepare", 100.0)
                transcription = self._transcriber.transcribe(
                    ctx.audio_path,
                    prompt=prompt,
                    initial_prompt=effective_prompt,
                    progress=True,
                    language=lang,
                    segment_cb=ctx.segment_cb if checkpoint_session is None else None,
                    checkpoint_session=checkpoint_session,
                    resume_start=ctx.resume_start,
                    cancel_event=ctx.cancel_event,
                )
                if checkpoint_session is not None:
                    merged_segments = checkpoint_session.segments
                    if merged_segments or prior_segments:
                        transcription = dict(transcription)
                        transcription["segments"] = merged_segments
                        transcription["text"] = " ".join(
                            str(segment.get("text") or "").strip() for segment in merged_segments
                        ).strip()
        finally:
            if slot_mb:
                ledger.release(slot_mb)
        if monitor.pressured:
            raise ResourcePressureError(
                t("STAGE_RESOURCE_PRESSURE", reason=monitor.pressure_reason)
            )
        ctx.raise_if_cancelled()  # ASR 后
        text = (transcription.get("text") or "").strip()
        if not text:
            from .audio_utils import detect_speech_segments, vad_available

            try:
                silent = vad_available() and not detect_speech_segments(ctx.audio_path)
            except (ImportError, OSError, ValueError):
                silent = False
            if silent:
                raise NoSpeechError(t("RESULT_NO_SPEECH"))
            raise TranscriptionEmptyError(t("STAGE_EMPTY_TRANSCRIPT"))
        ctx.transcription = transcription
        # O5 (2026-12-06 复盘): 低置信段告警 — 破碎输出(非词串)伴随低
        # avg_logprob/高 compression_ratio, 成稿 md 会列告警行, 此处同步
        # 打日志让后台任务日志里也能直接看到(实时落盘纪律)。
        low_conf = flag_low_confidence_segments(
            transcription.get("segments") if isinstance(transcription, dict) else None
        )
        if low_conf:
            head = "、".join(
                f"[{int(float(f['start'] or 0) // 60):02d}:{int(float(f['start'] or 0) % 60):02d}]"
                for f in low_conf[:5]
            )
            logger.warning(
                "检测到 %d 个低置信段(avg_logprob<-0.8 或 compression_ratio>2.4,"
                " 疑似 ASR 破碎输出), 审校优先回听: %s",
                len(low_conf),
                head,
            )
        # 引擎名随转写结果一起带下去 —— markdown 的「转录引擎」字段需要它
        # (此前只有模型名, 导致该字段把 "small" 标成了引擎名)
        if isinstance(transcription, dict):
            transcription.setdefault("engine", self._transcriber.name)
        ctx.text = text
        # 把 transcriber name 存到 ctx,供 AssembleStage._transcriber_name 使用
        ctx.engine_name = self._transcriber.name
        return ctx

    @staticmethod
    def _auto_prompt(ctx: PipelineContext) -> str | None:
        """Context-aware automatic prompt: resolves the term-injection
        themes (U1/② L2) — DownloadStage/VocabDetectStage 已解析的
        ctx.prompt_themes 优先, settings.prompt_theme 手动值为兜底."""
        themes = list(getattr(ctx, "prompt_themes", None) or [])
        if not themes:
            manual = getattr(ctx.settings, "prompt_theme", None)
            themes = [manual] if manual else []
        vocab = list(getattr(ctx, "vocab_nouns", None) or [])
        return TranscribeStage.auto_prompt_for_source(ctx.source, themes=themes, vocab_nouns=vocab)

    @staticmethod
    def auto_prompt_for_source(
        source: SourceRef | None,
        *,
        theme: str | None = None,
        themes: Optional[List[str]] = None,
        vocab_nouns: Optional[List[str]] = None,
    ) -> str | None:
        """Build the same automatic domain prompt used by transcription and resume.

        ``theme`` (O7) / ``themes`` (② L2, 2026-12-07): 选中的题材——命中的
        prompt_only 专名词条按题材序联合注入 prompt。主稿与 --cross-check
        对照稿必须传同一题材列表, 否则两稿 prompt 不一致会制造伪分歧。
        """
        try:
            from .post_process import get_prompt_template
        except Exception:
            get_prompt_template = None  # type: ignore
        try:
            from .learn import get_prompt_terms
        except Exception:
            get_prompt_terms = None  # type: ignore

        domain = "general"
        if source is not None:
            kind_to_domain: dict[str, str] = {
                "douyin": "education",
                "bilibili": "education",
                "youtube": "tech",
                "xiaohongshu": "general",
            }
            domain = kind_to_domain.get(source.kind, "general")

        learned = ""
        if get_prompt_terms is not None:
            learned = get_prompt_terms(theme=theme, themes=themes, vocab_nouns=vocab_nouns)
        # 2026-12-08 郭芙集实证: 领域模板只在词条在场时使用。裸模板(全新
        # 安装词条库为空 → 26 字符教育模板)在该类 AIGC 音频上确定性塌缩
        # 「明镜与点点」幻觉循环(6/6), 模板+短引导句同样塌缩; 模板+词条
        # (189 字符)与纯 zh 引导句(11 字符, CER 全场最优 0.0688)均正常。
        # 无词条 → 返回 None, 由引擎层 simplified_initial_prompt 填
        # SIMPLIFIED_ZH_PROMPT(=verify 无注入路径, 同音频实证存活)。
        parts: list[str] = []
        if learned:
            if get_prompt_template is not None:
                base = get_prompt_template(domain)
                if base:
                    parts.append(base)
            parts.append(learned)

        return " ".join(parts) if parts else None


class AssembleStage(Stage):
    """写 Markdown + metadata JSON,封装 :class:`TranscriptResult`。

    路径解析与 markdown 段落切分复用 v3.2.0a ``Pipeline`` 内的
    私有方法。``Pipeline`` 通过 :meth:`set_helpers` 注入,避免
    stage 持有整条 Pipeline 引用形成循环。
    """

    name = "assemble"

    def __init__(
        self,
        resolve_output_path: Callable[[str, Optional[Path]], Path],
        resolve_metadata_path: Callable[[Path], Path],
        build_markdown: Callable[..., str],
    ):
        self._resolve_output_path = resolve_output_path
        self._resolve_metadata_path = resolve_metadata_path
        self._build_markdown = build_markdown
        # v3.4.0: 签名探测 — 注入的 build_markdown 带 ``ctx`` 形参或
        # ``**kwargs`` 时才透传 PipelineContext (时间戳/来源),旧的
        # 4 参可调用(测试 lambda *a: ...) 保持不传,契约不破。
        import inspect

        try:
            params = inspect.signature(build_markdown).parameters
            self._accepts_ctx = "ctx" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._accepts_ctx = False

    def should_run(self, ctx: PipelineContext) -> bool:
        return bool(ctx.text)

    def run(self, ctx: PipelineContext) -> PipelineContext:
        """编排: 校验 → 文本三连后处理 → 渲染落盘 → 组装结果。

        (2026-11-03 拆分, 原 95 行 run 分为 _validate_inputs /
        _process_text / _render_markdown / _build_metadata 四个私有阶段;
        行为零变化, TestAssembleStage 契约网覆盖。)
        """
        self._validate_inputs(ctx)
        # mypy 类型收窄: _validate_inputs 已用 RuntimeError 保证以下字段
        # 非 None (assert 仅为类型提示, -O 剥掉后 RuntimeError 防线仍在)
        assert ctx.source is not None
        assert ctx.text is not None
        assert ctx.transcription is not None
        assert ctx.audio_path is not None
        base_name = ctx.base_name or ctx.source.display_name

        text, halluc_removed, repeated_pairs, llm_status, llm_model = self._process_text(
            ctx.text, ctx
        )
        ctx.raise_if_cancelled()  # LLM 后处理后(可能阻塞)

        try:
            transcript_path, metadata_path, metadata = self._write_outputs(
                ctx,
                ctx.source,
                ctx.transcription,
                base_name,
                text,
                halluc_removed,
                repeated_pairs,
                llm_status,
                llm_model,
            )
        except OSError as exc:
            raise ResultWriteError(t("RESULT_WRITE_FAILED", reason=str(exc))) from exc

        ctx.transcript_path = transcript_path
        ctx.metadata_path = metadata_path
        ctx.metadata = metadata
        ctx.result = TranscriptResult(
            source=ctx.source,
            engine=metadata["engine"],
            model=str(ctx.transcription.get("model") or ctx.settings.model or ""),
            text=text,
            audio_path=ctx.audio_path,
            transcript_path=transcript_path,
            video_path=ctx.video_path,
            metadata_path=metadata_path,
            metadata=metadata,
            segments=ctx.transcription.get("segments"),
            language=ctx.transcription.get("language"),
            speaker_diarization=ctx.transcription.get("speaker_diarization", False),
            duration_seconds=round(max(0.0, time.monotonic() - ctx.started_at), 3),
        )
        return ctx

    @staticmethod
    def _validate_inputs(ctx: PipelineContext) -> None:
        """跨 stage 边界的关键校验 (P2-11: -O 下 assert 会被剥掉, 改
        RuntimeError — ctx 不完整时会带着 None 一路炸到更深处)。"""
        if ctx.source is None:
            raise RuntimeError("AssembleStage requires ctx.source (run ParseSourceStage first)")
        if ctx.text is None:
            raise RuntimeError("AssembleStage requires ctx.text (run TranscribeStage first)")
        if ctx.transcription is None:
            raise RuntimeError(
                "AssembleStage requires ctx.transcription (run TranscribeStage first)"
            )
        ctx.raise_if_cancelled()  # 落盘前(LLM 后处理可能阻塞)
        # P2-11: TranscribeStage 已保证 audio_path 非空; 校验放在取消检查之后,
        # 取消请求优先于结构校验。
        if ctx.audio_path is None:
            raise RuntimeError("AssembleStage requires ctx.audio_path (run TranscribeStage first)")

    def _process_text(self, text: str, ctx: PipelineContext) -> tuple:
        """文本三连后处理: 术语校正 → 幻觉重复收敛 → LLM 后处理。

        返回 ``(text, halluc_removed, repeated_pairs, llm_status, llm_model)``。
        """
        # v3.2.0b: 自动后处理 (术语校正,含学习术语; U2 题材 contextual)
        text = self._post_process(text, ctx)

        # v3.4.2: 幻觉重复收敛 (ASR 解码循环 >=3 连相同句收敛为 1)
        text, halluc_removed, repeated_pairs = self._collapse_repeats(text)

        # v3.2.0d: LLM 后处理 (专有名词 / 同音字 / 标点 / 分段)
        # 失败时回退到原文,不阻塞 pipeline
        text, llm_status, llm_model = self._llm_post_process(text, ctx)
        return text, halluc_removed, repeated_pairs, llm_status, llm_model

    def _render_markdown(
        self,
        ctx: PipelineContext,
        base_name: str,
        text: str,
        halluc_removed: int,
        llm_status: str,
        llm_model: str,
    ) -> str:
        """构建 markdown 并插入后处理状态 banner。"""
        # v3.4.0: 注入 ctx 供 build_markdown 读 timestamps / source
        # (仅当注入的可调用签名接受时,见 __init__ 签名探测)
        if self._accepts_ctx:
            markdown = self._build_markdown(
                base_name, text, ctx.transcription, ctx.downloaded, ctx=ctx
            )
        else:
            markdown = self._build_markdown(base_name, text, ctx.transcription, ctx.downloaded)
        if not markdown.strip():
            raise ResultValidationError(t("RESULT_INVALID", reason="empty markdown"))
        extra = f"; 幻觉重复收敛 {halluc_removed} 句" if halluc_removed else ""
        return self._inject_status_banner(markdown, llm_status, llm_model, extra_note=extra)

    def _write_outputs(
        self,
        ctx: PipelineContext,
        source: SourceRef,
        transcription: Dict[str, Any],
        base_name: str,
        text: str,
        halluc_removed: int,
        repeated_pairs: list,
        llm_status: str,
        llm_model: str,
    ) -> tuple:
        """渲染 markdown + metadata 并原子落盘, 返回 (transcript, metadata 路径, metadata)。"""
        transcript_path = self._resolve_output_path(base_name, ctx.output)
        metadata_path = self._resolve_metadata_path(transcript_path)
        transcript_path.parent.mkdir(parents=True, exist_ok=True)

        markdown = self._render_markdown(
            ctx, base_name, text, halluc_removed, llm_status, llm_model
        )
        if not markdown.strip():
            raise ResultValidationError(t("RESULT_INVALID", reason="empty markdown"))
        reported_engine = transcription.get("engine")
        if reported_engine and reported_engine != self._transcriber_name(ctx):
            raise ResultValidationError(t("RESULT_INVALID", reason="engine metadata mismatch"))
        # v3.2.0e+: 原子写避免半写污染（markdown 通常 5-200KB）
        _atomic_write_text(transcript_path, markdown, encoding="utf-8")

        metadata = {
            "source": {
                "raw_input": source.raw_input,
                "kind": source.kind,
                "bv": source.bv,
                "url": source.url,
                "path": str(source.path) if source.path else None,
            },
            "engine": self._transcriber_name(ctx),
            "model": transcription.get("model"),
            "audio_path": str(ctx.audio_path) if ctx.audio_path else None,
            "video_path": str(ctx.video_path) if ctx.video_path else None,
            "download_metadata": ctx.downloaded.metadata if ctx.downloaded else None,
            "language": transcription.get("language"),
            "speaker_diarization": transcription.get("speaker_diarization", False),
            # U1 (2026-12-06): 解析后的题材落盘 — cross_check 读同一值
            # 拼对照稿 prompt, 保证主稿/对照稿题材同源(不产生伪分歧)
            "prompt_theme": ctx.prompt_theme,
            # ② L2 (2026-12-07): 多题材列表落盘（内容匹配可命中多个词表）
            "prompt_themes": list(ctx.prompt_themes),
            # 路径一 (2026-12-07): 内容证据词目落盘 — cross_check 同源注入
            "vocab_nouns": list(ctx.vocab_nouns),
            # 路径二 (2026-12-07): 语音纠错替换审计轨迹
            "phonetic_fixes": ctx.phonetic_fixes,
            "llm_post_process": {
                "status": llm_status,
                "model": llm_model,
            },
            "hallucination_repeats_removed": halluc_removed,
            "repeated_pairs_suspect": repeated_pairs[:10],
            # 资源守卫的降档/过载说明 —— 让用户知道「这次为什么用了小模型」
            "resource_notices": list(ctx.resource_notices),
            "resource_degrade_reasons": list(ctx.resource_degrade_reasons),
            "selection_requested": {
                "engine": ctx.settings.requested_engine,
                "model": ctx.settings.requested_model,
                "device": ctx.settings.requested_device,
            },
            "selection_effective": {
                "engine": ctx.engine_name or ctx.settings.engine,
                "model": transcription.get("model") or ctx.settings.model,
                "device": ctx.settings.device,
            },
            "generated_at": datetime.now().isoformat(),
        }
        _atomic_write_text(metadata_path, _json_dump(metadata), encoding="utf-8")

        return transcript_path, metadata_path, metadata

    @staticmethod
    def _transcriber_name(ctx: PipelineContext) -> str:
        # P2-12: engine_name 已在 PipelineContext 显式声明,直接读。
        return ctx.engine_name or "unknown"

    @staticmethod
    def _post_process(text: str, ctx: PipelineContext) -> str:
        """自动术语校正 (含学习术语; U2/② L2: 题材内 contextual 条目按
        解析题材列表生效)。"""
        try:
            from .post_process import post_process_transcript

            themes = list(getattr(ctx, "prompt_themes", None) or [])
            if not themes and ctx.prompt_theme:
                themes = [ctx.prompt_theme]
            text = post_process_transcript(text, themes=themes)
        except Exception:
            return text
        # 路径二 (2026-12-07): 语音键门控纠错——题材命中作用域内默认启用
        # （红线结构性成立: 无题材=无词表=零操作; 两场实录评估 precision 1.00,
        # 详见 output/reports/2026-12-07-guofu-verification-retro.md 附记）。
        # 提议随 metadata 落盘供审计。
        if themes:
            try:
                from .learn import theme_vocab_nouns
                from .phonetic_correct import phonetic_correct

                vocab = theme_vocab_nouns(themes)
                corrected, fixes = phonetic_correct(text, vocab)
                if fixes:
                    text = corrected
                    ctx.phonetic_fixes = [[f.start, f.old, f.new, f.term] for f in fixes]
                    logger.warning(
                        "语音键纠错: %d 处替换（题材 %s）— 审校注意核对",
                        len(fixes),
                        ",".join(themes),
                    )
            except Exception:  # noqa: BLE001 — 纠错失败不阻塞交付
                logger.debug("phonetic correction failed", exc_info=True)
        return text

    @staticmethod
    def _collapse_repeats(text: str) -> tuple:
        """幻觉重复收敛: >=3 连相同句收敛为 1。

        返回 ``(新文本, 删除句数, 2 连可疑列表)`` — 2 连不足自动收敛
        阈值(v3.4.3, 2026-10-02 复盘: 连续三集出现 2 连 ASR 伪影全靠
        审校手工发现), 这里只告警不修改, 供审校重点定位; metadata
        同步记录 ``repeated_pairs_suspect``。
        """
        if not text:
            return text, 0, []
        try:
            from .post_process import (
                collapse_hallucination_repeats,
                detect_repeated_pairs_detailed,
            )

            new_text, removed = collapse_hallucination_repeats(text)
            if removed:
                logger.warning("幻觉重复收敛: 删除 %d 句解码循环", removed)
            pairs = detect_repeated_pairs_detailed(new_text)
            if pairs:
                echo_n = sum(1 for p in pairs if p["kind"] == "echo")
                logger.warning(
                    "检测到 %d 处 2 连重复(未自动合并, 审校注意): 疑似应答式口语 %d 处、疑似伪影 %d 处 — %s",
                    len(pairs),
                    echo_n,
                    len(pairs) - echo_n,
                    "、".join(f"「{p['text'][:24]}」({p['kind']})" for p in pairs[:5]),
                )
            return new_text, removed, pairs
        except Exception:
            return text, 0, []

    @staticmethod
    def _llm_post_process(text: str, ctx: PipelineContext) -> tuple[str, str, str]:
        """LLM 后处理 (专有名词 / 同音字 / 标点 / 分段)。

        Returns
        -------
        (text, status, model) : tuple
            - text: 处理后文本 (失败回退原文)
            - status: ``llm-reviewed`` / ``llm-failed`` / ``llm-disabled`` /
              ``llm-skipped``
            - model: 使用的模型名 (未启用时为空字符串)
        """
        try:
            from .llm_post_process import LLMPostProcessor
        except ImportError:
            return text, "llm-disabled", ""
        try:
            processor = LLMPostProcessor.from_settings(ctx.settings)
            if processor is None:
                return text, "llm-disabled", ""
            processed, status = processor.post_process(
                text,
                context=_build_llm_context(ctx),
            )
            return processed, status, processor.model
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning("LLM post-process pipeline stage failed: %r", exc)
            return text, "llm-failed", ""

    @staticmethod
    def _inject_status_banner(markdown: str, status: str, model: str, extra_note: str = "") -> str:
        """在 markdown 头部插入后处理状态 HTML 注释。

        Banner 形如::

            <!-- post-process: llm-reviewed (model=deepseek-chat) -->

        ``extra_note`` 非空时追加进注释括号内(如 "; 幻觉重复收敛 3 句")。
        原有 markdown 内容保持不变。
        """
        try:
            from .llm_post_process import build_status_banner

            banner = build_status_banner(status, model)
        except Exception:
            banner = f"<!-- post-process: {status} -->"
        if extra_note and banner.rstrip().endswith("-->"):
            banner = banner.rstrip()[: -len("-->")].rstrip() + extra_note + " -->"
        return f"{banner}\n\n{markdown}"


def _build_llm_context(ctx: PipelineContext) -> dict:
    """从 PipelineContext 提取 LLM 后处理需要的上下文。"""
    context: dict = {}
    if ctx.downloaded and ctx.downloaded.metadata:
        meta = ctx.downloaded.metadata
        # 标题字段优先级: title > webpage_url_domain > None
        title = meta.get("title") or meta.get("webpage_url_domain")
        if title:
            context["title"] = title
    if ctx.source is not None:
        context["kind"] = ctx.source.kind
        if ctx.source.url:
            context["source_url"] = ctx.source.url
    return context


# ---------------------------------------------------------------------------
# v3.4.3: 中间媒体清理(转录成功后, settings.cleanup_media 开关)
# ---------------------------------------------------------------------------
def _probe_source_alive(url: str, timeout: float = 5.0) -> Optional[bool]:
    """轻量探测来源 URL 是否仍可回取 — 第三采样重下载的前提。

    Returns
    -------
    ``True``  页面/资源仍在 (2xx/3xx, 或 403/405 这类反爬挡板但资源存在);
    ``False`` 确定已失效 (404 / 410);
    ``None``  无法判定 (网络错误 / 超时 / 离线环境)。
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    # 只探测 http(s) 来源; 其它 scheme (file: 等) 视同不可回取
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return False

    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 — scheme 已白名单
            return True if resp.status < 400 else False
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return False
        if exc.code in (403, 405, 501):  # HEAD 被拒但资源大概率存在
            return True
        return None
    except Exception:
        return None


def _cleanup_force_enabled() -> bool:
    """MEDIASCRIBE_CLEANUP_FORCE 宽词表 (1/true/yes/on)。"""
    return os.environ.get("MEDIASCRIBE_CLEANUP_FORCE", "").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _history_media_for_source(
    settings: Settings, source_url: str, managed: tuple[Path, Path]
) -> List[Path]:
    """V2 (2026-12-07): 扫 metadata 目录, 收集同一 source.url 历史运行
    记录的中间媒体路径（仍限托管目录内、文件存在才收集）。

    同一源视频多轮重跑会各留一份指纹不同的中间媒体；metadata JSON
    是跨运行的产物→媒体路径权威映射。损坏条目跳过，绝不抛异常。
    """
    import json as _json

    meta_dir = settings.workspace_root / "metadata"
    if not meta_dir.is_dir():
        return []
    found: List[Path] = []
    for meta_file in sorted(meta_dir.glob("*.json")):
        try:
            payload = _json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        src = payload.get("source") or {}
        if src.get("url") != source_url:
            continue
        for key in ("audio_path", "video_path"):
            value = payload.get(key)
            if not value:
                continue
            try:
                path = Path(str(value))
                if path.is_file() and any(path.resolve().is_relative_to(d) for d in managed):
                    found.append(path)
            except Exception:
                continue
    return found


def cleanup_intermediate_media(
    settings: Settings,
    *paths: Optional[Path],
    source_url: Optional[str] = None,
    group_by_source: bool = False,
) -> List[Path]:
    """删除托管目录内的中间媒体文件, 返回成功删除的路径列表。

    安全边界: 只删 ``settings.audio_dir`` / ``settings.downloads_dir``
    下的文件 — 用户自备的本地视频/音频(kind=video/audio, 路径在托管
    目录之外)与持久化下载缓存目录内的文件一律不动。单个文件删除失败
    (Windows 文件占用等)只警告不抛, 绝不影响已交付的转录结果。

    2026-11-02 可逆性门控: 带 ``source_url`` 时删除前先探测来源是否
    仍可回取 — 平台视频一旦下架, 第三采样 (verify) 的重下载路径就
    **永久消失**。探测结果为 "已失效" 或 "无法判定" 时拒绝删除并
    明示; 确需离线批量清理可设 ``MEDIASCRIBE_CLEANUP_FORCE=1`` 跳过
    探测。本地文件来源 (无 URL) 不受影响。

    V2 (2026-12-07 郭芙场复盘): ``group_by_source=True`` 时按 metadata
    目录的历史记录归组——同一 ``source.url`` 的多轮重跑各留一份指纹
    不同的中间媒体（实测单集三轮留 2 wav + 3 m4a），清扫时按历史
    metadata 记录的 audio_path/video_path 一并删除（仍受托管目录
    白名单约束）。默认 False 保持旧行为。
    """
    managed = (settings.audio_dir.resolve(), settings.downloads_dir.resolve())
    deletable: List[Path] = []
    for p in paths:
        if p is None:
            continue
        try:
            path = Path(p)
            if not path.is_file():
                continue
            if not any(path.resolve().is_relative_to(d) for d in managed):
                continue
            deletable.append(path)
        except Exception as exc:
            logger.warning("清理中间媒体失败(忽略): %s: %r", p, exc)

    if group_by_source and source_url:
        deletable.extend(_history_media_for_source(settings, source_url, managed))
        # 去重保序
        seen: set[str] = set()
        deduped: List[Path] = []
        for path in deletable:
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                deduped.append(path)
        deletable = deduped

    if not deletable:
        return []

    if source_url and not _cleanup_force_enabled():
        alive = _probe_source_alive(source_url)
        if alive is not True:
            state = "gone" if alive is False else "unknown"
            logger.warning(
                "来源可达性探测未通过 (%s): %s — 拒绝清理, 详见打印警告", state, source_url
            )
            print(t("CLEANUP_SOURCE_UNREACHABLE", url=source_url))
            return []

    deleted: List[Path] = []
    for path in deletable:
        try:
            size_mb = path.stat().st_size / 1048576
            path.unlink()
            deleted.append(path)
            logger.info("已清理中间媒体: %s (%.1f MB)", path.name, size_mb)
        except Exception as exc:
            logger.warning("清理中间媒体失败(忽略): %s: %r", path, exc)
    return deleted


# 2026-10-08 复盘: cleanup 在 crosscheck 后即删媒体, 残余存疑(两模型同误处)
# 将失去回听/第三采样复核路径 — 删除前明示, 审校场景建议先验证再清理。
CLEANUP_REVIEW_HINT = (
    "⚠️ 清理提示: 中间媒体删除后, 转录稿存疑处将无法回听复核; "
    "审校场景建议先 `python -m mediascribe verify <转录稿>` 完成第三采样再清理"
    "(删除后可按 metadata 里的来源 URL 重新下载)。"
)


def print_cleanup_review_hint() -> None:
    """删除中间媒体前打印存疑复核提示(两个清理调用点共用)。"""
    print(CLEANUP_REVIEW_HINT)


def sweep_orphan_media(
    settings: Settings,
    *,
    min_age_s: float = 7200.0,
    now: Optional[float] = None,
) -> List[Path]:
    """清扫托管媒体目录中无 metadata 引用的孤儿文件 (U2, 2026-12-08)。

    黄袍怪场实录: 两次资源熔断各留一组同字节 wav+m4a, 与"成功运行须留到
    审校完"的媒体混放, 清理时需逐个甄别。孤儿判据:

    - 文件位于 ``settings.audio_dir`` / ``settings.downloads_dir`` (只动
      托管目录, 用户自备文件永不触碰);
    - 不被任何 ``metadata/*.json`` 的 ``audio_path`` / ``video_path`` 引用;
    - mtime 距今 ≥ ``min_age_s`` (默认 2h) — metadata 在转录完成后才写,
      年限窗保护并行在跑任务 (长视频下载→组装间隔可能超 30min)。

    逐文件容错, 返回成功删除的路径。典型调用点: Pipeline.transcribe()
    启动时顺带清扫。
    """
    referenced: set[str] = set()
    if settings.metadata_dir.is_dir():
        for meta_file in settings.metadata_dir.glob("*.json"):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue  # 损坏/非 json 跳过, 不影响其余
            if not isinstance(data, dict):
                continue
            for key in ("audio_path", "video_path"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    try:
                        referenced.add(str(Path(value).resolve()))
                    except Exception:
                        continue

    now_ts = time.time() if now is None else now
    deleted: List[Path] = []
    for directory in (settings.audio_dir, settings.downloads_dir):
        if not directory.is_dir():
            continue
        for f in sorted(directory.iterdir()):
            if not f.is_file():
                continue
            try:
                if str(f.resolve()) in referenced:
                    continue
                if now_ts - f.stat().st_mtime < min_age_s:
                    continue
                size_mb = f.stat().st_size / 1048576
                f.unlink()
                deleted.append(f)
                logger.info("孤儿媒体清扫: %s (%.1f MB, 无 metadata 引用)", f.name, size_mb)
            except Exception as exc:
                logger.warning("孤儿媒体清扫失败(忽略): %s: %r", f, exc)
    return deleted


def cleanup_after_success(
    settings: Settings,
    source_url: Optional[str],
    *paths: Optional[Path],
) -> List[Path]:
    """转录成功后的统一清理入口 — 提示 + 可逆门控 + 汇总打印。

    三个调用点共用 (2026-11-03 双轨收敛): stage 链的
    :class:`CleanupStage` / 公众号视频文章路径 (pipeline.py, 不走链) /
    ``--cross-check`` 延迟清理 (__main__.py)。门控语义改这里一处即可,
    不再需要每加一个非链上路径就手工补一份清理三件套。
    """
    print_cleanup_review_hint()
    deleted = cleanup_intermediate_media(settings, *paths, source_url=source_url)
    if deleted:
        print(t("CLI_CLEANUP_DONE", n=len(deleted)))
    return deleted


class CleanupStage(Stage):
    """转录成功后删除本任务的中间媒体(settings.cleanup_media=True 时)。

    链上最后一个 stage:``should_run`` 要求 ``ctx.result is not None`` —
    任一前置 stage 失败都到不了这里, 中间文件保留供断点续跑排查。
    用户自备的本地文件不在托管目录, :func:`cleanup_intermediate_media`
    的目录白名单保证其永不删除。
    """

    name = "cleanup"
    runs_after_result = True

    def should_run(self, ctx: PipelineContext) -> bool:
        return bool(getattr(ctx.settings, "cleanup_media", False)) and ctx.result is not None

    def run(self, ctx: PipelineContext) -> PipelineContext:
        source_ref = getattr(ctx, "source", None)
        source_url = source_ref.url if source_ref is not None else None
        cleanup_after_success(ctx.settings, source_url, ctx.audio_path, ctx.video_path)
        return ctx


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _json_dump(obj: Any) -> str:
    """:func:`json.dumps` 包装, ``ensure_ascii=False`` + ``indent=2``。

    抽出来便于 :class:`AssembleStage` 测试中替换(monkey-patch)。
    """
    import json

    return json.dumps(obj, ensure_ascii=False, indent=2)


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """原子写文本文件的稳定委托 — 实现见 :mod:`mediascribe.atomic_io`。

    保留本模块级名字: pipeline / chunked / 多个测试都从这里 import
    或 monkey-patch 该符号。约束(Path.write_text mock 兼容、同目录
    tmp、pid+uuid8 防碰撞)的完整说明在 atomic_io 模块 docstring。
    """
    from .atomic_io import atomic_write_text

    atomic_write_text(path, content, encoding=encoding)


# ---------------------------------------------------------------------------
# 默认 chain
# ---------------------------------------------------------------------------
def default_chain(
    transcriber: Transcriber,
    downloader: Optional[Downloader],
    downloader_getter: Optional[Callable[[SourceRef], Downloader]],
    resolve_output_path: Callable[[str, Optional[Path]], Path],
    resolve_metadata_path: Callable[[Path], Path],
    build_markdown: Callable[..., str],
) -> List[Stage]:
    """返回 :class:`Pipeline` 默认使用的 stage 链。

    暴露成模块级函数以便 :class:`Pipeline` 之外也能复用,例如
    v3.2.0b 的 ``asyncio.Pipeline`` 会直接拿这个 chain 然后
    ``asyncio.gather`` + ``asyncio.to_thread`` 包装。
    """
    return [
        ParseSourceStage(),
        DownloadStage(downloader, downloader_getter),
        ExtractAudioStage(),
        VocabDetectStage(),
        TranscribeStage(transcriber),
        AssembleStage(
            resolve_output_path=resolve_output_path,
            resolve_metadata_path=resolve_metadata_path,
            build_markdown=build_markdown,
        ),
        CleanupStage(),
    ]


__all__ = [
    "PipelineContext",
    "PipelineCancelled",
    "Stage",
    "ParseSourceStage",
    "DownloadStage",
    "ExtractAudioStage",
    "TranscribeStage",
    "AssembleStage",
    "CleanupStage",
    "cleanup_intermediate_media",
    "CLEANUP_REVIEW_HINT",
    "cleanup_after_success",
    "print_cleanup_review_hint",
    "default_chain",
    "URL_KINDS",
    "VIDEO_KINDS",
]
