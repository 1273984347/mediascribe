"""
核心 Pipeline - 真正参考 bili2text 的实现
这是整个系统的核心工作流

v3.2.0b 重构：把 ``transcribe()`` 中的串行 4 步抽到
:mod:`mediascribe.pipeline_stages` 的 5 个 :class:`Stage` 子类,
:func:`Pipeline._run_stage_chain` 负责把 chain 串起来。
保留所有 v3.1.0 / v3.2.0a 公共契约:

* ``Pipeline(settings, downloader, transcriber)`` 签名不变
* ``Pipeline.transcribe(source_input, **kwargs)`` 签名与返回类型不变
* 微信公众号文本型文章走老的 ``_handle_wechat_mp`` 路径
"""

from __future__ import annotations

import json
import logging
import platform
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional, Type

from .audio_utils import extract_audio
from .checkpoint import CheckpointCapability, CheckpointCursor
from .config import Settings
from .downloaders import Downloader
from .i18n import t
from .inputs import preflight_source, safe_stem
from .markdown_builder import build_markdown as _build_markdown_structured
from .markdown_builder import split_into_paragraphs as _split_text_paragraphs
from .model_weights import ensure_model_ready
from .models import DownloadResult, SourceRef, TranscriptResult
from .pipeline_stages import (
    PipelineContext,
    Stage,
    _atomic_write_text,
    _smart_pick_downloader,
    cleanup_after_success,
    cleanup_intermediate_media,
    default_chain,
    sweep_orphan_media,
)
from .runtime_guard import plan as plan_resources
from .transcribers import (
    FasterWhisperTranscriber,
    Transcriber,
    WhisperCppTranscriber,
    WhisperTranscriber,
    WhisperXTranscriber,
)
from .transcribers.base import SegmentCallback
from .zh_normalize import is_yue_language

logger = logging.getLogger(__name__)

# 粤语(-l yue)在这些模型档位上基本不可用 — Whisper 官方对 yue 的训练
# 数据有限, 小模型常按普通话音素解码, 输出多为乱码级错字。只提示不
# 阻断; auto 档位对粤语已恒选 large-v3, 无需警告。
_YUE_WEAK_MODELS = frozenset({"tiny", "base", "small", "medium"})


def _warn_weak_cantonese_model(language: Optional[str], model_name: Optional[str]) -> None:
    """粤语转写落到弱模型档位时打印提示(只提示, 不改变行为)。"""
    if not is_yue_language(language):
        return
    name = str(model_name or "").strip().lower()
    if name in _YUE_WEAK_MODELS:
        print(t("YUE_WEAK_MODEL_WARNING", name=name))


def resolve_device(requested: Optional[str] = "auto") -> str:
    """把 ``"auto"`` / ``None`` / 显式设备字符串归一化成 backend 名称。

    v3.2.0b Tier 1 — 端到端 GPU 加速的第一块砖。返回的字符串直接
    喂给 ``faster_whisper.WhisperModel(device=...)`` 与
    ``whisperx.load_model(device=...)``。

    探测顺序
    --------
    1. 显式 ``requested`` 非 ``auto`` / ``None`` → 原样返回
    2. ``torch.cuda.is_available()``     → ``"cuda"``
    3. Apple Silicon                    → ``"metal"``
    4. AMD ROCm                         → ``"rocm"``
    5. 兜底                             → ``"cpu"``

    任何 torch 探测失败都会被吞掉并退回到 ``cpu``,绝不抛异常 —
    启动期 GPU 探测失败不应阻塞 CLI / Web 启动。
    """
    if requested and requested != "auto":
        return requested

    # 1. CUDA (nvidia)
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            return "cuda"
        # 2. Apple Silicon Metal
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "metal"
        # 3. AMD ROCm
        if getattr(torch.version, "hip", None):
            return "rocm"
    except Exception:
        # torch 未安装 / 损坏 — 退到 cpu 不抛错
        pass

    # 4. 兜底
    return "cpu"


def gpu_health() -> dict:
    """``GET /api/health`` 的 ``gpu`` 块 — 0.1 s 探针。

    v3.2.0b Tier 1 Tier 1 should-have 5。返回结构:

    .. code-block:: python

        {
            "available": True,
            "device": "cuda",
            "name": "NVIDIA GeForce RTX 4090",
            "vram_total_mb": 24576,
            "vram_used_mb": 10221,
            "temperature_c": 41,
            "utilisation_pct": 38,
            "backend": "torch",
        }

    任何子探测失败都会让 ``available`` 变 ``False`` 但不抛错。
    """
    info: dict = {
        "available": False,
        "device": "cpu",
        "name": None,
        "vram_total_mb": None,
        "vram_used_mb": None,
        "temperature_c": None,
        "utilisation_pct": None,
        "backend": None,
    }
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            info.update(
                available=True,
                device="cuda",
                backend="torch",
            )
            try:
                idx = torch.cuda.current_device()
                props = torch.cuda.get_device_properties(idx)
                info["name"] = props.name
                # 新版 API: torch.cuda.mem_get_info
                try:
                    free, total = torch.cuda.mem_get_info(idx)
                    info["vram_total_mb"] = int(total / (1024 * 1024))
                    info["vram_used_mb"] = int((total - free) / (1024 * 1024))
                except Exception:
                    pass
            except Exception:
                pass
            return info
        if (
            hasattr(torch.backends, "mps")
            and torch.backends.mps.is_available()
            and platform.system() == "Darwin"
        ):
            return {**info, "available": True, "device": "metal", "backend": "torch"}
    except Exception:
        pass
    return info


class _AutoModelTranscriber:
    """``settings.model == "auto"`` 时的惰性转写器代理 (v3.4.0)。

    ``auto_select_model`` 按视频时长推荐模型,但 Pipeline 构造时音频
    还没落地,真实时长未知 — 因此第一次 ``transcribe()`` 调用时才用
    ffprobe 探测音频时长并实例化真正的转写器。对 ``TranscribeStage``
    透明:``.name`` 与 ``.transcribe(audio_path, **kwargs)`` 契约一致。

    时长探测失败(无 ffprobe / 异常)按 0 秒处理,回退 ``"small"`` —
    保守选择,避免未知时长误配 large 拖慢小任务。
    """

    def __init__(self, pipeline: "Pipeline"):
        self._pipeline = pipeline
        self._real: Optional[Transcriber] = None
        self._duration_seconds: float = 0.0

    @property
    def name(self) -> str:
        return f"auto({self._resolve().name})"

    def _resolve(self) -> Transcriber:
        if self._real is None:
            import copy as _copy

            from .post_process import auto_select_model

            duration = self._duration_seconds
            language = getattr(self._pipeline.settings, "language", None)
            if duration and duration > 0:
                # language 透传: 粤语(yue)恒推荐 large-v3, 其余按时长分档
                model = auto_select_model(int(duration), language=language)
            elif is_yue_language(language):
                # 时长探测失败也不能把粤语落到小模型
                model = "large-v3"
            else:
                model = "small"
            settings = _copy.copy(self._pipeline.settings)
            settings.model = model
            self._real = self._pipeline._create_transcriber(settings, model=model)
        return self._real

    def prepare(self, **kwargs) -> Transcriber:
        return self._resolve()

    def checkpoint_capability(self) -> CheckpointCapability | None:
        return self._resolve().checkpoint_capability()

    def effective_decode_params(
        self, *, language: str | None, initial_prompt: str | None
    ) -> dict[str, Any]:
        return self._resolve().effective_decode_params(
            language=language,
            initial_prompt=initial_prompt,
        )

    def transcribe(self, audio_path, **kwargs) -> dict:
        if self._real is None:
            self._duration_seconds = _probe_audio_duration(Path(audio_path))
        return self._resolve().transcribe(audio_path, **kwargs)


def _probe_audio_duration(path: Path) -> float:
    """ffprobe 探测音频时长(秒);失败返回 0.0 不抛错。"""
    import shutil
    import subprocess

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        out = subprocess.run(  # noqa: S603 — 固定参数,无 shell
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return float(out.stdout.strip())
    except Exception:
        return 0.0


def _print_transcript_done(transcript_path: Path, metadata_path: Path) -> None:
    """交付物落盘后的统一完成提示(文本型/视频型公众号两条路径共用)。"""
    print(t("PIPE_DONE"))
    print(t("PIPE_TRANSCRIPT", path=transcript_path))
    print(t("PIPE_METADATA", path=metadata_path))


def cleanup_failed_run_media(settings: Settings, ctx: PipelineContext) -> List[Path]:
    """失败/取消且无转录产物时, 即弃本次运行的中间媒体 (U2, 2026-12-08)。

    黄袍怪场实录: 两次资源熔断各留一组同字节 wav+m4a, 与"成功运行须留到
    审校完"的媒体混放, 清理阶段要按字节数+时长逐个甄别。失败运行没有
    可审校的产物, 媒体留着只会变孤儿。安全边界:

    - ``ctx.result is not None`` (交付链已走到组装) 时不动 — 成功路径的
      媒体按既有纪律处置 (``--cleanup-media`` / 一体任务留档);
    - 复用 :func:`pipeline_stages.cleanup_intermediate_media` 的托管目录
      约束, 只删 ``audio_dir`` / ``downloads_dir`` 内的文件;
    - best-effort: 单文件失败只警告, 绝不吞掉原始异常。

    Returns
    -------
    成功删除的路径列表。
    """
    if ctx.result is not None:
        return []
    try:
        deleted = cleanup_intermediate_media(settings, ctx.audio_path, ctx.video_path)
    except Exception as exc:
        logger.warning("失败运行媒体清理(忽略): %r", exc)
        return []
    if deleted:
        logger.info(
            "失败运行清理中间媒体 %d 个: %s",
            len(deleted),
            [p.name for p in deleted],
        )
    return deleted


def _build_wechat_text_markdown(base_name: str, text: str, meta: dict) -> str:
    """构建文本型公众号文章的 markdown(标题 + 基本信息 + 正文 + OCR 附录)。"""
    lines = [f"# {base_name}", "", "## 基本信息", ""]
    if meta.get("nickname"):
        lines.append(f"- **公众号**: {meta['nickname']}")
    if meta.get("author"):
        lines.append(f"- **作者**: {meta['author']}")
    if meta.get("url"):
        lines.append(f"- **原文链接**: {meta['url']}")
    lines.append("- **类型**: 微信公众号图文")
    # OCR 状态
    ocr_total = int(meta.get("ocr_total") or 0)
    ocr_success = int(meta.get("ocr_success") or 0)
    if ocr_total:
        lines.append(f"- **图片 OCR**: {ocr_success}/{ocr_total}（已附在文末）")
    wechat_status = meta.get("wechat_mp_status") or "success"
    lines.append(f"- **状态**: {wechat_status}")
    lines.append(f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")
    lines.append("## 正文")
    lines.append("")
    # 段落分隔保留
    for paragraph in text.split("\n\n"):
        if paragraph.strip():
            lines.append(paragraph.strip())
            lines.append("")

    # OCR 内容追加到文末（如果有）
    ocr_texts = meta.get("ocr_texts") or []
    if ocr_texts:
        lines.append("## 图片 OCR 文本")
        lines.append("")
        for i, ocr in enumerate(ocr_texts, 1):
            lines.append(f"### 图片 {i}")
            lines.append("")
            lines.append(ocr.strip())
            lines.append("")
    return "\n".join(lines)


def _bilingual_video_label_lines(transcription: dict, messages_cls) -> list:
    """视频型公众号消息的双语标签行(平台/说话人分离 + 字幕说明块)。

    ``messages_cls`` 是 ``mediascribe.i18n.Messages``; i18n 模块不可
    用时由调用方降级为基础模式, 本函数不负责降级。
    """
    lines: list = []
    diar = bool(transcription.get("speaker_diarization", False))
    enabled_zh = messages_cls.LABEL_BILINGUAL_ENABLED.get("zh", "已启用")
    enabled_en = messages_cls.LABEL_BILINGUAL_ENABLED.get("en", "Enabled")
    disabled_zh = messages_cls.LABEL_BILINGUAL_DISABLED.get("zh", "未启用")
    disabled_en = messages_cls.LABEL_BILINGUAL_DISABLED.get("en", "Disabled")
    speaker_label = f"{enabled_zh} / {enabled_en}" if diar else f"{disabled_zh} / {disabled_en}"
    platform_zh = messages_cls.PLATFORM_WECHAT_MP.get("zh", "微信公众号")
    platform_en = messages_cls.PLATFORM_WECHAT_MP.get("en", "WeChat MP")
    platform_label_zh = messages_cls.LABEL_BILINGUAL_PLATFORM.get("zh", "平台")
    platform_label_en = messages_cls.LABEL_BILINGUAL_PLATFORM.get("en", "Platform")
    speakers_label_zh = messages_cls.LABEL_BILINGUAL_SPEAKERS.get("zh", "说话人分离")
    speakers_label_en = messages_cls.LABEL_BILINGUAL_SPEAKERS.get("en", "Speaker Diarization")
    lines.append(f"- **{platform_label_zh} / {platform_label_en}**: {platform_zh} / {platform_en}")
    lines.append(f"- **{speakers_label_zh} / {speakers_label_en}**: {speaker_label}")
    lines.append("")

    # 文末追加字幕说明块
    engine_label_zh = messages_cls.LABEL_BILINGUAL_ENGINE.get("zh", "转录引擎")
    engine_label_en = messages_cls.LABEL_BILINGUAL_ENGINE.get("en", "Transcription Engine")
    lang_label_zh = messages_cls.LABEL_BILINGUAL_LANG.get("zh", "检测语言")
    lang_label_en = messages_cls.LABEL_BILINGUAL_LANG.get("en", "Detected Language")
    subtitle_header_zh = messages_cls.LABEL_BILINGUAL_SUBTITLE_HEADER.get("zh", "## 字幕")
    lines.append(subtitle_header_zh)
    lines.append("")
    lines.append(
        f"- **{engine_label_zh} / {engine_label_en}**: {transcription.get('model', 'unknown')}"
    )
    lines.append(
        f"- **{lang_label_zh} / {lang_label_en}**: {transcription.get('language', 'unknown')}"
    )
    # 段级别标签
    segments = transcription.get("segments") or []
    if segments and isinstance(segments, list):
        lines.append("")
        zh_prefix_template = messages_cls.LABEL_BILINGUAL_SEGMENT_PREFIX.get("zh", "[片段 {idx}]")
        en_prefix_template = messages_cls.LABEL_BILINGUAL_SEGMENT_PREFIX.get(
            "en", "[Segment {idx}]"
        )
        for idx, seg in enumerate(segments, 1):
            if not isinstance(seg, dict):
                continue
            seg_text = (seg.get("text") or "").strip()
            if not seg_text:
                continue
            zh_prefix = zh_prefix_template.format(idx=idx)
            en_prefix = en_prefix_template.format(idx=idx)
            ts = seg.get("start")
            if ts is None:
                ts = seg.get("t0")
            if ts is not None:
                ts_str = f" @ {float(ts):.1f}s"
            else:
                ts_str = ""
            lines.append(f"{zh_prefix} {seg_text} {en_prefix}{ts_str}")
        lines.append("")
    return lines


class Pipeline:
    """核心工作流 Pipeline"""

    def __init__(
        self,
        settings: Settings,
        downloader: Optional[Downloader] = None,
        transcriber: Optional[Transcriber] = None,
        *,
        profile: bool = False,
        profile_log: Optional[Path] = None,
    ):
        """
        Parameters
        ----------
        profile
            v3.2.0c Tier 2.  When ``True``, every ``stage.run_with_progress``
            call is wrapped in :func:`mediascribe.performance.profile_step`
            so per-stage wall-clock is recorded in ``STEP_TIMES`` and
            (optionally) appended to ``profile_log`` as JSONL.  Use the
            v3.2.0a ``profile`` CLI to read it back.
        profile_log
            Optional JSONL path; only used when ``profile=True``.
            If ``None``, timings are still recorded in memory via
            :data:`mediascribe.performance.STEP_TIMES` and can be
            inspected via :func:`get_step_times`.
        """
        self.settings = settings
        self.downloader = downloader
        # 资源守卫的降档/过载说明 —— 会随转写稿 metadata 落盘，
        # 让用户知道「这次为什么用了小模型 / 为什么中止」。
        self._resource_notices: List[str] = []
        self._resource_degrade_reasons: List[str] = []
        if settings.engine_notice:
            self._resource_notices.append(settings.engine_notice)
        self.transcriber = transcriber or self._create_transcriber(settings)
        self.profile = bool(profile)
        self.profile_log = Path(profile_log) if profile_log else None

    def _create_transcriber(self, settings: Settings, model: Optional[str] = None) -> Transcriber:
        """根据设置创建转录器

        v3.2.0x P1-1: ``"auto"`` 必须先经 :func:`resolve_device` 归一化 —
        原样透传会让 faster-whisper 拿不到 ``int8_float16`` (CUDA 加速
        静默失效),whisperx 则把 ``"auto"`` 传进 ``.to(device)`` 直接崩。

        v3.4.0: ``model="auto"`` 时返回 :class:`_AutoModelTranscriber`
        惰性代理 — 真实时长要等音频落地才知道,不能在 ``__init__``
        就把模型定死。``model`` 参数供代理解析后回填使用。
        """
        device = resolve_device(settings.device)
        settings.device = device
        resolved_model = model or settings.model
        if resolved_model == "auto":
            return _AutoModelTranscriber(self)  # type: ignore[return-value]

        # ---- 资源守卫：按当前硬件自动降档 / 换引擎 ----
        # 决策依据见 mediascribe/runtime_guard.py（每条规则都有实测出处）。
        # 降档是**自动**的，但**必须明确通知** —— 通知会进转写稿 metadata，
        # 不能只写日志（用户看不到日志）。
        decision = plan_resources(
            settings.engine,
            resolved_model,
            device,
            allow_engine_switch=not getattr(settings, "engine_explicit", False),
            allow_model_degrade=not getattr(settings, "model_explicit", False),
        )
        for notice in decision.notices:
            logger.warning("资源守卫: %s", notice)
            self._resource_notices.append(notice)
        self._resource_degrade_reasons.extend(decision.reasons)

        effective_engine = settings.engine
        effective_model = resolved_model
        effective_device = device
        if decision.engine != settings.engine:
            if getattr(settings, "engine_explicit", False):
                notice = t("RUNTIME_EXPLICIT_ENGINE_PROTECTED", engine=settings.engine)
                logger.warning("资源守卫: %s", notice)
                self._resource_notices.append(notice)
                self._resource_degrade_reasons.append("explicit-engine-protected")
            else:
                effective_engine = decision.engine
        if decision.model != resolved_model:
            if getattr(settings, "model_explicit", False):
                notice = t("RUNTIME_EXPLICIT_MODEL_PROTECTED", model=resolved_model)
                logger.warning("资源守卫: %s", notice)
                self._resource_notices.append(notice)
                self._resource_degrade_reasons.append("explicit-model-protected")
            else:
                effective_model = decision.model
        if decision.device != device:
            if getattr(settings, "device_explicit", False):
                notice = t("RUNTIME_EXPLICIT_DEVICE_PROTECTED", device=device)
                logger.warning("资源守卫: %s", notice)
                self._resource_notices.append(notice)
                self._resource_degrade_reasons.append("explicit-device-protected")
            else:
                effective_device = decision.device

        if (
            effective_engine != settings.engine
            or effective_model != resolved_model
            or effective_device != device
        ):
            settings.engine = effective_engine
            settings.model = effective_model
            settings.device = effective_device
            device = effective_device
            resolved_model = effective_model

        weight_status = ensure_model_ready(
            settings.engine,
            resolved_model,
            allow_download=bool(getattr(settings, "allow_model_download", False)),
        )
        if not weight_status.ok:
            notice = t("MODEL_DOWNLOAD_NOTICE")
            logger.warning("%s", notice)
            self._resource_notices.append(notice)

        engine = settings.engine
        if engine == "whisperx":
            return WhisperXTranscriber(
                model=resolved_model,
                device=device,
                hf_token=settings.hf_token,
                diarization=settings.diarization,
                allow_model_download=bool(settings.allow_model_download),
            )
        elif engine == "faster-whisper":
            return FasterWhisperTranscriber(
                model=resolved_model,
                device=device,
                batched=bool(getattr(settings, "batched", False)),
            )
        elif engine == "whisper-cpp":
            return WhisperCppTranscriber(
                model=resolved_model,
                device=device,
            )
        else:
            return WhisperTranscriber(
                model=resolved_model,
                device=device,
            )

    def _get_downloader(self, source: SourceRef) -> Downloader:
        """根据源类型获取合适的下载器。

        v3.2.0x P2-14: fallback 链唯一实现收敛到
        :func:`mediascribe.pipeline_stages._smart_pick_downloader`,
        这里只处理「显式传入的下载器优先」并委托,删除旧副本。

        路由策略见 :func:`_smart_pick_downloader` 的 docstring。
        """
        if self.downloader:
            return self.downloader
        return _smart_pick_downloader(source)

    def transcribe(
        self,
        source_input: str,
        *,
        prompt: Optional[str] = None,
        output: Optional[Path] = None,
        language: Optional[str] = None,
        ocr_engine: Optional[str] = None,
        ocr_lang: Optional[str] = None,
        save_images: bool = False,
        bilingual: bool = False,
        timestamps: bool = False,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str, float], None]] = None,
        segment_cb: Optional[SegmentCallback] = None,
        resume_start: Optional[float] = None,
        resume_source: Optional[SourceRef] = None,
        resume_audio_path: Optional[Path] = None,
        audio_path_cb: Optional[Callable[[Path], None]] = None,
        decode_params_cb: Optional[Callable[[dict[str, Any]], None]] = None,
        checkpoint_capability: Optional[CheckpointCapability] = None,
        checkpoint_cursor: Optional[CheckpointCursor] = None,
        prior_segments_cb: Optional[Callable[[], list[dict[str, Any]]]] = None,
        checkpoint_window_started_cb: Optional[Callable[[int, float, float], None]] = None,
        checkpoint_window_committed_cb: Optional[
            Callable[[int, float, float, str | None], None]
        ] = None,
    ) -> TranscriptResult:
        """
        完整的转录流程：
        1. 解析输入源
        2. 下载（如果是 URL）
        3. 提取音频
        4. 转录
        5. 保存结果

        v3.2.0b: 1-5 步被 :func:`mediascribe.pipeline_stages.default_chain`
        拆成 5 个 :class:`Stage` 子类顺序执行;本方法只负责组装
        :class:`PipelineContext`、跑 chain,并在微信公众号文本型文章
        这条分支上走老的 ``_handle_wechat_mp``。

        WeChat MP 专属参数（仅在 source.kind == "wechat_mp" 时生效）：
        - ``ocr_engine``：auto / paddleocr / pytesseract / easyocr
        - ``ocr_lang``：OCR 语言代码（默认 chi_sim+eng）
        - ``save_images``：是否把图片 URL 下载到本地
        - ``bilingual``：公众号视频消息是否输出双语字幕标签

        v3.4.0 新增：
        - ``timestamps``：Markdown 正文按 ASR segments 分段,且每段前缀
          ``**[mm:ss]**`` 时间戳。False 时仍按 segments 分段但不带时间戳。

        v3.2.0x P1-8: ``cancel_event`` 可选注入 — 置位后各 stage 在
        阻塞点抛 :class:`PipelineCancelled` 协作式退出(由
        :class:`AsyncPipeline` 传入实现批量任务的协作取消)。
        """

        def _emit(stage: str, percent: float) -> None:
            if progress_cb is None:
                return
            try:
                progress_cb(stage, percent)
            except Exception:
                pass

        _emit("preflight", 0.0)
        source = (
            resume_source
            if resume_source is not None
            else preflight_source(source_input, self.settings, output)
        )
        _emit("preflight", 100.0)
        self.settings.ensure_directories()

        # v3.4.0: --timestamps 可经 Settings（--config JSON / CLI 公共选项）
        # 全局打开，kwargs 显式传 True 优先。
        effective_timestamps = timestamps or bool(getattr(self.settings, "timestamps", False))

        print(t("PIPE_PROCESSING", name=source.display_name))
        print(t("PIPE_KIND", kind=source.kind))

        # 粤语 + 弱模型档位 → 提示(每次转写一条, 不阻断)
        _warn_weak_cantonese_model(
            language or getattr(self.settings, "language", None),
            getattr(self.transcriber, "model_name", None) or getattr(self.settings, "model", None),
        )

        # 微信公众号文本型文章：跳过 ASR，直接落盘 markdown
        if source.kind == "wechat_mp":
            return self._handle_wechat_mp(
                source,
                output=output,
                ocr_engine=ocr_engine,
                ocr_lang=ocr_lang,
                save_images=save_images,
                bilingual=bilingual,
            )

        # ---- v3.2.0b stage chain ----
        ctx = PipelineContext(
            settings=self.settings,
            source_input=source_input,
            # 资源守卫在转录器创建阶段产生的降档说明 ⇒ 带进 ctx ⇒ 进 metadata
            resource_notices=list(self._resource_notices),
            resource_degrade_reasons=list(self._resource_degrade_reasons),
            prompt=prompt,
            output=output,
            language=language,
            ocr_engine=ocr_engine,
            ocr_lang=ocr_lang,
            save_images=save_images,
            bilingual=bilingual,
            timestamps=effective_timestamps,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            segment_cb=segment_cb,
            resume_start=resume_start,
            resume_audio_path=resume_audio_path,
            audio_path_cb=audio_path_cb,
            decode_params_cb=decode_params_cb,
            checkpoint_capability=checkpoint_capability,
            checkpoint_cursor=checkpoint_cursor,
            prior_segments_cb=prior_segments_cb,
            checkpoint_window_started_cb=checkpoint_window_started_cb,
            checkpoint_window_committed_cb=checkpoint_window_committed_cb,
            source=source,
            audio_path=resume_audio_path,
        )
        if resume_audio_path is not None and audio_path_cb is not None:
            audio_path_cb(resume_audio_path)
        # U2 (2026-12-08 黄袍怪场复盘): 启动时顺带清扫托管媒体目录的
        # 无主孤儿(两次熔断各留一组同字节 wav+m4a, 与"成功留档"混放)。
        # 2h 年限窗保护并行在跑任务; best-effort 不影响主流程。
        try:
            sweep_orphan_media(self.settings)
        except Exception as exc:
            logger.warning("孤儿媒体清扫(忽略): %r", exc)
        try:
            result = self._run_stage_chain(ctx).result
        except Exception:
            # U2: 失败/取消且无转录产物时即弃本次中间媒体 — 失败运行没有
            # 可审校的产物, 媒体留着只会变孤儿; 成功路径按既有纪律处置
            # (--cleanup-media / 一体任务留档)不受影响。
            cleanup_failed_run_media(self.settings, ctx)
            raise
        if result is None:
            # AssembleStage 必然写入 result; 走到这里说明 stage 被旁路, 静默返回
            # None 会把 None 解引用炸到调用方更深处, 不如在此显式失败。
            raise RuntimeError("stage chain finished without producing a TranscriptResult")
        return result

    # ------------------------------------------------------------------
    # v3.2.0b stage chain orchestrator
    # ------------------------------------------------------------------
    def _run_stage_chain(self, ctx: PipelineContext) -> PipelineContext:
        """按 :func:`default_chain` 顺序跑每个 stage,中途失败立即抛。

        chain 由 :meth:`_build_chain` 构造,默认 5 个 stage
        (parse → download → extract_audio → transcribe → assemble)。
        v3.2.0b Tier 1 会在 ``asyncio.Pipeline`` 中用
        ``asyncio.to_thread(stage.run, ctx)`` 取代本方法 — 同步版本
        必须保留以维持 :class:`Pipeline` 公共契约。

        v3.2.0c Tier 2 — 当 ``self.profile=True`` 时,每个 stage 调用
        被 :func:`mediascribe.performance.profile_step` 包装,记录
        wall-clock 到 per-run 计时注册表 (内存) + 可选 JSONL 文件。

        v3.2.0x P2-7: 计时注册表用 :class:`contextvars.ContextVar`
        按 run 隔离,并发 run 不再互相清空/混入全局 ``STEP_TIMES``;
        ``get_step_times`` 无 run 上下文时回退全局,API 兼容。
        """
        if ctx.resume_audio_path is not None:
            ctx.audio_path = ctx.resume_audio_path
        # Lazy import so performance.py is only touched when profile is used.
        if self.profile:
            from .performance import (
                begin_run_registry,
                clear_step_times,
                profile_step,
            )

            clear_step_times()  # fresh slate (全局) + 脱离残留 run registry
            begin_run_registry()  # per-run 隔离的计时注册表 (P2-7)
        for stage in self._build_chain():
            if ctx.resume_audio_path is not None and stage.name in {"download", "extract_audio"}:
                continue
            # P1-8: stage 之间协作式取消检查点 — cancel_event 置位时
            # 抛 PipelineCancelled,让 AsyncPipeline 提早退出而非等
            # 当前阻塞操作完成。
            ctx.raise_if_cancelled()
            if not stage.should_run(ctx):
                continue
            if self.profile:
                # Wrap stage.run_with_progress with profile_step so the
                # timing label matches the stage name.  ``log_to`` is
                # passed through so the JSONL sidecar is written if the
                # user supplied ``profile_log``.
                runner = profile_step(stage.name, log_to=self.profile_log)(stage.run_with_progress)
                ctx = runner(ctx)
            else:
                ctx = stage.run_with_progress(ctx)
            if ctx.result is not None and not getattr(stage, "runs_after_result", False):
                # 微信公众号文本型文章等场景:assemble 提前写入 result 后
                # chain 也应停止,避免后续 stage 在不完整 ctx 上出错;
                # runs_after_result 的收尾 stage(如 cleanup)除外,必须在
                # result 交付后执行。
                break
        if ctx.result is None:
            # P2-11: 跨 stage 边界的关键校验不用 assert —
            # ``python -O`` 会剥掉 assert,静默放行 None。
            raise RuntimeError("stage chain did not produce a result")
        return ctx

    def _build_chain(self) -> List[Stage]:
        """构造 :class:`Pipeline` 使用的 stage 链。"""
        return default_chain(
            transcriber=self.transcriber,
            downloader=self.downloader,
            downloader_getter=self._get_downloader,
            resolve_output_path=self._resolve_output_path,
            resolve_metadata_path=self._resolve_metadata_path,
            build_markdown=self._build_markdown_content,
        )

    def _build_markdown_content(
        self,
        title: str,
        text: str,
        transcription: dict,
        downloaded: Optional[DownloadResult],
        ctx: Optional["PipelineContext"] = None,
    ) -> str:
        """构建 Markdown 格式的内容 (v3.4.0 委托 markdown_builder)。

        升级点：
        * H1 优先用平台元数据真实标题（不再是 ``douyin_<id>.mp4``）
        * 「基本信息」聚合 平台 / 作者 / 时长 / 来源链接
        * 正文按 ASR ``segments`` 分段，不再输出无标点文字墙
        * ``ctx.timestamps=True``（CLI ``--timestamps``）时每段前缀时间戳

        ``ctx`` 为可选参数 — :class:`AssembleStage` 通过签名探测决定
        是否注入；直接调用本方法的旧代码无需改动。
        """
        timestamps = bool(getattr(ctx, "timestamps", False))
        source = getattr(ctx, "source", None)
        # 中文简繁统一开关（Settings.zh_simplify，默认开）——
        # 换引擎不应改变用户看到的转写稿字形。
        zh_simplify = bool(getattr(getattr(ctx, "settings", None), "zh_simplify", True))
        return _build_markdown_structured(
            title,
            text,
            transcription,
            downloaded,
            timestamps=timestamps,
            source=source,
            zh_simplify=zh_simplify,
        )

    def _split_into_paragraphs(self, text: str) -> list[str]:
        """将文本分割成段落（逻辑已迁至 markdown_builder,保留委托）。"""
        return _split_text_paragraphs(text)

    def _resolve_output_path(self, base_name: str, output: Optional[Path] = None) -> Path:
        """解析输出路径 - 参考 bili2text"""
        if output is None:
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            return self.settings.transcripts_dir / f"{safe_stem(base_name)}-{timestamp}.md"

        output = output.expanduser()
        if output.suffix.lower() != ".md":
            if output.exists() and output.is_dir():
                return output / f"{safe_stem(base_name)}.md"
            return output.with_suffix(".md")
        return output

    def _resolve_metadata_path(self, transcript_path: Path) -> Path:
        """解析元数据路径"""
        if transcript_path.is_relative_to(self.settings.workspace_root):
            return self.settings.metadata_dir / f"{transcript_path.stem}.json"
        return transcript_path.with_suffix(".json")

    # ------------------------------------------------------------------
    # 微信公众号特殊处理
    # ------------------------------------------------------------------
    def _handle_wechat_mp(
        self,
        source: SourceRef,
        *,
        output: Optional[Path] = None,
        ocr_engine: Optional[str] = None,
        ocr_lang: Optional[str] = None,
        save_images: bool = False,
        bilingual: bool = False,
    ) -> TranscriptResult:
        """
        处理微信公众号来源。

        两种模式：
        - 文本文章：直接保存正文为 markdown（跳过 ASR）
        - 视频消息：走标准 ASR 流程（递归调用 transcriber）

        支持的可选参数：
        - ``ocr_engine`` / ``ocr_lang`` / ``save_images`` 透传给
          ``WechatMpDownloader.download()``，仅对图片型文章生效。
        - ``bilingual``：视频消息输出双语字幕标签（中英对照）
        """
        print(t("PIPE_WECHAT_DOWNLOADING"))
        from .downloaders.wechat_mp import WechatMpDownloader

        downloader = self._get_downloader(source)
        # OCR 参数仅 WechatMpDownloader.download 支持; 其他下载器(如 WechatMp
        # 初始化失败后回退的 yt-dlp)按基础接口调用, 否则会 TypeError。
        if isinstance(downloader, WechatMpDownloader):
            downloaded = downloader.download(
                source,
                self.settings,
                ocr_engine=ocr_engine,
                ocr_lang=ocr_lang,
                save_images=save_images,
            )
        else:
            downloaded = downloader.download(source, self.settings)

        meta = downloaded.metadata or {}
        base_name = downloaded.title or source.display_name

        # 视频型公众号消息：递归走 ASR 流程
        if meta.get("kind") == "wechat_mp_video":
            return self._transcribe_video_article(
                source, downloaded, base_name, output=output, bilingual=bilingual
            )

        # 文本型公众号文章：直接落盘
        text = (meta.get("text") or "").strip()
        if not text:
            raise RuntimeError(t("PIPE_WECHAT_EMPTY_BODY"))

        print(t("PIPE_WECHAT_TEXT_SKIP"))
        transcript_path = self._resolve_output_path(base_name, output)
        metadata_path = self._resolve_metadata_path(transcript_path)
        transcript_path.parent.mkdir(parents=True, exist_ok=True)

        markdown_content = _build_wechat_text_markdown(base_name, text, meta)
        _atomic_write_text(transcript_path, markdown_content, encoding="utf-8")

        # metadata
        metadata = {
            "source": {
                "raw_input": source.raw_input,
                "kind": source.kind,
                "url": source.url,
            },
            "engine": "wechat_mp_text",
            "model": "n/a",
            "audio_path": str(downloaded.video_path),
            "video_path": None,
            "download_metadata": meta,
            "language": "zh",
            "speaker_diarization": False,
            "generated_at": datetime.now().isoformat(),
        }
        _atomic_write_text(
            metadata_path,
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        _print_transcript_done(transcript_path, metadata_path)
        return TranscriptResult(
            source=source,
            engine="wechat_mp_text",
            model="n/a",
            text=text,
            audio_path=downloaded.video_path,
            transcript_path=transcript_path,
            video_path=None,
            metadata_path=metadata_path,
            metadata=metadata,
            segments=None,
            language="zh",
            speaker_diarization=False,
        )

    def _transcribe_video_article(
        self,
        source: SourceRef,
        downloaded: DownloadResult,
        base_name: str,
        *,
        output: Optional[Path] = None,
        bilingual: bool = False,
    ) -> TranscriptResult:
        """视频型公众号消息：提取音频 → ASR → 落盘。

        当 ``bilingual=True`` 时，markdown 中除了 ASR 原文（中文）外，
        还会附加 ``LABEL_BILINGUAL_*`` 双语标签（中英对照），让 Agent /
        编辑器能直接读出哪个平台、用什么引擎、识别语种。
        """
        video_path = downloaded.video_path
        print(t("PIPE_EXTRACTING_AUDIO"))
        audio_result = extract_audio(video_path, self.settings.audio_dir, safe_stem(base_name))
        if audio_result is None:
            raise RuntimeError(t("PIPE_EXTRACT_FAILED"))
        audio_path = audio_result

        print(t("PIPE_TRANSCRIBING"))
        transcription = self.transcriber.transcribe(
            audio_path, prompt=None, progress=True, language=self.settings.language
        )
        text = transcription.get("text", "").strip()
        if not text:
            raise RuntimeError(t("PIPE_TRANSCRIBE_EMPTY"))

        transcript_path = self._resolve_output_path(base_name, output)
        metadata_path = self._resolve_metadata_path(transcript_path)
        transcript_path.parent.mkdir(parents=True, exist_ok=True)

        # 视频文章走 ASR，但元数据依然要包含"双语字幕"标签
        markdown_content = self._build_video_article_markdown(
            base_name, text, transcription, downloaded, bilingual=bilingual
        )
        _atomic_write_text(transcript_path, markdown_content, encoding="utf-8")

        metadata = self._build_video_article_metadata(
            source, downloaded, transcription, audio_path, video_path, bilingual=bilingual
        )
        _atomic_write_text(
            metadata_path,
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        _print_transcript_done(transcript_path, metadata_path)
        # 公众号视频文章不走 stage chain — 清理走与链上同源的统一入口
        # (2026-11-03 双轨收敛, 门控语义只在 pipeline_stages 定义一处)
        if getattr(self.settings, "cleanup_media", False):
            cleanup_after_success(self.settings, source.url, audio_path, video_path)
        return TranscriptResult(
            source=source,
            engine=self.transcriber.name,
            model=str(transcription.get("model", "")),
            text=text,
            audio_path=audio_path,
            transcript_path=transcript_path,
            video_path=video_path,
            metadata_path=metadata_path,
            metadata=metadata,
            segments=transcription.get("segments"),
            language=transcription.get("language"),
            speaker_diarization=transcription.get("speaker_diarization", False),
        )

    def _build_video_article_metadata(
        self,
        source: SourceRef,
        downloaded: DownloadResult,
        transcription: dict,
        audio_path: Path,
        video_path: Path,
        *,
        bilingual: bool = False,
    ) -> dict:
        """组装视频型公众号消息的元数据 JSON(bilingual 时附 i18n 标签)。

        ``bilingual`` 标签始终记录, 方便 Agent / 脚本直接读 JSON 判断
        双语模式是否开启; ``i18n_labels`` 仅在 i18n 模块可用时补充。
        """
        meta = downloaded.metadata or {}
        metadata = {
            "source": {
                "raw_input": source.raw_input,
                "kind": source.kind,
                "url": source.url,
            },
            "engine": self.transcriber.name,
            "model": transcription.get("model"),
            "audio_path": str(audio_path),
            "video_path": str(video_path),
            "download_metadata": meta,
            "language": transcription.get("language"),
            "speaker_diarization": transcription.get("speaker_diarization", False),
            "bilingual": bilingual,
            "generated_at": datetime.now().isoformat(),
        }
        if bilingual:
            # i18n labels for Agent / scripts that consume JSON
            try:
                from mediascribe.i18n import (
                    Messages,
                    get_language,
                    set_language,
                )

                messages_cls: Optional[Type[Messages]] = Messages
            except Exception:
                messages_cls = None
            if messages_cls is not None:
                prev_lang = get_language()
                labels_en: dict = {}
                labels_zh: dict = {}
                for lang in ("en", "zh"):
                    set_language(lang)
                    if lang == "en":
                        labels_en["platform"] = messages_cls.PLATFORM_WECHAT_MP.get(lang, "")
                    else:
                        labels_zh["platform"] = messages_cls.PLATFORM_WECHAT_MP.get(lang, "")
                set_language(prev_lang)
                metadata["i18n_labels"] = {
                    "en": labels_en,
                    "zh": labels_zh,
                    "active_lang": prev_lang,
                }
        return metadata

    def _build_video_article_markdown(
        self,
        title: str,
        text: str,
        transcription: dict,
        downloaded: DownloadResult,
        *,
        bilingual: bool = False,
    ) -> str:
        """
        构建视频型公众号消息的 markdown。

        - 基础模式：标题 + 基本信息 + 转录内容（与标准 ASR 流程一致）
        - bilingual 模式：基本信息区以「中文 / English」形式输出双语标签，
          文末追加字幕说明块（Subtitle / 字幕）。
        """
        lines: list = []
        lines.append(f"# {title}")
        lines.append("")

        lines.append("## 基本信息 / Basic Information")
        lines.append("")

        meta = downloaded.metadata or {}
        if meta.get("nickname"):
            lines.append(f"- **公众号 / WeChat Account**: {meta['nickname']}")
        if meta.get("author"):
            lines.append(f"- **作者 / Author**: {meta['author']}")
        if meta.get("url"):
            lines.append(f"- **原文链接 / Source URL**: {meta['url']}")
        lines.append("- **类型 / Type**: 微信公众号视频消息 / WeChat MP video message")
        lines.append(
            f"- **生成时间 / Generated At**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        lines.append(f"- **转录引擎 / Engine**: {transcription.get('model', 'unknown')}")
        lines.append(
            f"- **识别语言 / Detected Language**: {transcription.get('language', 'unknown')}"
        )
        lines.append("")

        if bilingual:
            # 引入 i18n 模块失败时优雅降级到基础模式
            try:
                from mediascribe.i18n import Messages

                messages_cls: Optional[Type[Messages]] = Messages
            except Exception:
                messages_cls = None

            if messages_cls is not None:
                lines.extend(_bilingual_video_label_lines(transcription, messages_cls))

        # 转录内容
        lines.append("## 转录内容 / Transcript")
        lines.append("")
        for paragraph in self._split_into_paragraphs(text):
            if paragraph.strip():
                lines.append(paragraph)
                lines.append("")

        return "\n".join(lines)
