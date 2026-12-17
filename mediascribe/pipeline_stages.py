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

import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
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
class _TranscriptionResultError(RuntimeError):
    """A transcription did not produce a valid, persistent result."""

    code = "RESULT_INVALID"


class TranscriptionEmptyError(_TranscriptionResultError):
    code = "TRANSCRIPTION_EMPTY"


class NoSpeechError(_TranscriptionResultError):
    code = "NO_SPEECH"


class ResultValidationError(_TranscriptionResultError):
    code = "RESULT_INVALID"


class ResultWriteError(_TranscriptionResultError):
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


class DialogueTrackStage(Stage):
    """P1 (2026-12-18 命案场): 拉片/解说类对白轨恢复(--dialogue-track)。

    主转写(vad on + zh)在电影原声插段产出空段或幻觉串——本 stage 按解说
    时间戳空洞定位插段, 强制 yue + vad off + DSP 预处理(立体声中置提取)
    补识别, 产出 ``<base>-dialogue.md`` 分轨对白稿(对白块/占位标记),
    审校层按模板拼回正文。逻辑在 :mod:`mediascribe.dialogue_track`。

    需要 faster-whisper 引擎(其他引擎静默跳过, resource_notices 留痕);
    模型恒用 large-v3(粤语小模型不可用), 走 ``_get_cached_model`` 缓存
    ——主跑即 large-v3 时零额外显存。
    """

    name = "dialogue_track"

    def should_run(self, ctx: PipelineContext) -> bool:
        # 引擎不匹配时不在此拦截 —— run() 里发引擎跳过 notice(可发现性)
        return bool(
            ctx.settings.dialogue_track and ctx.audio_path is not None and ctx.transcription
        )

    def run(self, ctx: PipelineContext) -> PipelineContext:
        from .dialogue_track import recover_dialogue_track
        from .transcribers.faster_whisper import (
            _get_cached_model,
            _resolve_compute_type,
        )

        if not ctx.settings.dialogue_track:
            return ctx
        if ctx.engine_name != "faster-whisper":
            ctx.resource_notices.append(t("DLG_STAGE_SKIP_ENGINE", engine=ctx.engine_name or "?"))
            return ctx
        segments = (
            ctx.transcription.get("segments") if isinstance(ctx.transcription, dict) else None
        ) or []
        if not ctx.audio_path or not segments:
            return ctx
        ctx.raise_if_cancelled()
        device = ctx.settings.device or "cpu"
        model = _get_cached_model("large-v3", device, _resolve_compute_type(device))
        base = ctx.base_name or "transcript"
        out_path = ctx.settings.transcripts_dir / f"{base}-dialogue.md"
        source_url = ctx.downloaded.webpage_url if ctx.downloaded else None
        result = recover_dialogue_track(
            ctx.audio_path,
            segments,
            out_path,
            model=model,
            model_name="large-v3",
            vocal_separate=ctx.settings.vocal_separate,
            source_url=source_url,
        )
        if result is not None:
            ctx.resource_notices.append(t("DLG_STAGE_DONE", path=str(result)))
        else:
            ctx.resource_notices.append(t("DLG_STAGE_NO_INSERTS"))
        return ctx


# ---------------------------------------------------------------------------
# 2026-12-09 机械拆分: AssembleStage 与 Cleanup 家族迁至独立模块
# (mediascribe/assemble_stage.py / mediascribe/cleanup_stage.py)。
# 本模块经 PEP 562 __getattr__ 再导出全部搬移符号 —— 28 个既有消费方
# 的 `from .pipeline_stages import <符号>` 路径不变; 新模块反向 import
# 本模块的 Stage/PipelineContext 等基类, 模块级无循环(本模块不做
# 模块级反向 import, 属性访问时才触发)。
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
    # AssembleStage/CleanupStage 2026-12-09 拆至独立模块; 函数体内运行时
    # 导入, 避免模块级循环(两模块反向 import 本模块的基类)。
    from .assemble_stage import AssembleStage
    from .cleanup_stage import CleanupStage

    return [
        ParseSourceStage(),
        DownloadStage(downloader, downloader_getter),
        ExtractAudioStage(),
        VocabDetectStage(),
        TranscribeStage(transcriber),
        DialogueTrackStage(),
        AssembleStage(
            resolve_output_path=resolve_output_path,
            resolve_metadata_path=resolve_metadata_path,
            build_markdown=build_markdown,
        ),
        CleanupStage(),
    ]


from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 类型检查器可见的再导出声明
    from .assemble_stage import AssembleStage
    from .cleanup_stage import (
        CLEANUP_REVIEW_HINT,
        CleanupStage,
        cleanup_after_success,
        cleanup_intermediate_media,
        print_cleanup_review_hint,
        sweep_orphan_media,
    )
    from .cleanup_stage import (
        _atomic_write_text as _atomic_write_text,
    )
    from .cleanup_stage import (
        _build_llm_context as _build_llm_context,
    )
    from .cleanup_stage import (
        _json_dump as _json_dump,
    )

_EXPORTED = frozenset(
    {
        "AssembleStage",
        "CLEANUP_REVIEW_HINT",
        "_json_dump",
        "CleanupStage",
        "_atomic_write_text",
        "_build_llm_context",
        "_cleanup_force_enabled",
        "_history_media_for_source",
        "_probe_source_alive",
        "cleanup_after_success",
        "cleanup_intermediate_media",
        "print_cleanup_review_hint",
        "sweep_orphan_media",
    }
)


def __getattr__(name: str) -> Any:  # PEP 562
    if name == "AssembleStage":
        from .assemble_stage import AssembleStage

        return AssembleStage
    if name in _EXPORTED:
        from . import cleanup_stage

        return getattr(cleanup_stage, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "PipelineContext",
    "PipelineCancelled",
    "Stage",
    "ParseSourceStage",
    "DownloadStage",
    "ExtractAudioStage",
    "VocabDetectStage",
    "TranscribeStage",
    "AssembleStage",
    "CleanupStage",
    "cleanup_intermediate_media",
    "CLEANUP_REVIEW_HINT",
    "cleanup_after_success",
    "print_cleanup_review_hint",
    "sweep_orphan_media",
    "default_chain",
    "URL_KINDS",
    "VIDEO_KINDS",
]
