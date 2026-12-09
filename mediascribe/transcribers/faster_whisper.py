"""
faster-whisper 转录器（whisper.cpp 的 Python 版本）

v3.2.0e 优化：
- ``compute_type`` 按 device 自适应（CUDA→``int8_float16``，CPU→``int8``），
  CUDA 转录速度提升 2-3x。
- 模块级 ``_MODEL_CACHE`` 按 ``(model_name, device, compute_type)`` 复用
  ``WhisperModel`` 实例，Web 多请求场景模型加载 5s→0ms。
- ``vad_filter=True`` 默认开启，过滤长静音段，错字率降 20-30%，速度提升 15%。

v3.4.2 尾部覆盖守卫：
- 实测偶发非确定性尾部截断（末段结束比音频末尾早 60-170s，同代码同
  模型同音频不可复现）。转录完成后探测尾部缺口，超过阈值即对尾部
  切片无 VAD 重转并按时间线合并（``_rescue_tail``），并记录 warning。

缓存为 LRU（容量 ``_MODEL_CACHE_MAX``），多模型轮换时自动淘汰最久未用的
实例，避免显存只增不减。
"""

from __future__ import annotations

import logging
import tempfile
import threading
from collections import OrderedDict
from importlib import metadata
from pathlib import Path
from typing import Any, Optional, Tuple

from ..checkpoint import CheckpointSession
from ..gpu_budget import (
    ensure_resident_capacity,
    estimate_model_mb,
    register_family_clear,
    register_resident,
    unregister_family,
    unregister_resident,
)
from ..i18n import t
from ..model_weights import ModelDownloadError, ModelLoadError, check_weights, missing_hint
from ..zh_normalize import simplified_initial_prompt
from .base import SegmentCallback, Transcriber

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 尾部覆盖守卫 — 自愈式缺口补录
# ---------------------------------------------------------------------------
_TAIL_GAP_THRESHOLD = 30.0  # 末段结束距音频末尾超过该秒数视为尾部缺失
_TAIL_REWIND_SECONDS = 10.0  # 补录切片向前回退量, 保证衔接处有上下文

# 批量推理(BatchedInferencePipeline)的 batch_size。8 在 8GB 显存卡上
# 对 large-v3/int8_float16 有充足余量, 对 small 及以下更无压力;
# RTF 收益随 batch 增大趋平, 8 是收益/显存的保守交点。
_BATCHED_SIZE = 8


def _new_batched_pipeline(model: Any) -> Any:
    """构建 ``BatchedInferencePipeline`` 轻包装(无权重拷贝)。

    独立模块级函数仅为可测性: 测试 monkeypatch 此符号注入假管线。
    """
    from faster_whisper import BatchedInferencePipeline

    return BatchedInferencePipeline(model=model)


def _probe_duration_seconds(path: Path) -> Optional[float]:
    """ffprobe 探测媒体时长(秒); 不可用时返回 None, 守卫静默跳过。

    2026-11-03: 实现收敛到 audio_utils.probe_duration_seconds (搁置清单 #5)。
    """
    from ..audio_utils import probe_duration_seconds

    return probe_duration_seconds(path)


def _extract_tail_wav(src: Path, start: float, dst: Path) -> bool:
    """从 ``src`` 的 ``start`` 秒起切出 16k mono wav; 成功返回 True。"""
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-ss",
                f"{start:.3f}",
                "-i",
                str(src),
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(dst),
            ],
            check=True,
            timeout=300,
        )
        return True
    except Exception:
        return False


def tail_rescue_needed(
    seg_list: list, duration: Optional[float], threshold: float = _TAIL_GAP_THRESHOLD
) -> bool:
    """末段结束距音频末尾超过 ``threshold`` 即认为尾部缺失。"""
    if not duration or not seg_list:
        return False
    try:
        last_end = float(seg_list[-1]["end"])
    except (KeyError, TypeError, ValueError):
        return False
    return duration - last_end > threshold


# ---------------------------------------------------------------------------
# 模型缓存 — LRU，按 (model_name, device, compute_type) 复用 WhisperModel 实例
# ---------------------------------------------------------------------------
_MODEL_CACHE_MAX = 2
_MODEL_CACHE: "OrderedDict[Tuple[str, str, str], Any]" = OrderedDict()
_MODEL_CACHE_LOCK = threading.Lock()


def _resolve_compute_type(device: str) -> str:
    """按 device 自适应 ``compute_type``。

    - CUDA → ``int8_float16``（int8 权重 + float16 激活，速度/精度平衡）
    - CPU / 其他 → ``int8``（CPU 上 int8 最快且兼容性最好）

    实测 RTX 4060 上 ``int8_float16`` 比 ``int8`` 快 2-3x，错字率不升。
    """
    if device == "cuda":
        return "int8_float16"
    return "int8"


def _is_local_cache_miss(exc: BaseException) -> bool:
    """判断异常是否为"本地缓存没有该模型"类错误（可转联网下载重试）。"""
    name = type(exc).__name__
    if "LocalEntryNotFound" in name or "OfflineModeIsEnabled" in name:
        return True
    text = f"{exc}".lower()
    return "cached" in text or "local entry" in text or ("snapshot" in text and "cache" in text)


def _load_whisper_model(model_name: str, device: str, compute_type: str) -> Any:
    """新建 ``WhisperModel``：本地缓存优先，未命中再联网下载。

    模型已缓存时 faster-whisper 默认仍会请求 HuggingFace 校验 repo，
    网络受限环境（SSL 拦截/离线）会整轮报 SSL 错再回退——每次转录刷两行
    告警噪音（2026-10-08 复盘）。反转为 local-first：已缓存零网络请求；
    仅当本地确实没有该模型时才联网下载（新模型照常可下）。显式设置
    ``HF_HUB_OFFLINE=1`` 且缓存缺失时，联网重试会抛出离线模式错误，
    属预期的快速失败。
    """
    from faster_whisper import WhisperModel

    print(t("MODEL_PREPARE_START", engine="faster-whisper", model=model_name))
    try:
        model = WhisperModel(
            model_name, device=device, compute_type=compute_type, local_files_only=True
        )
    except Exception as exc:
        if not _is_local_cache_miss(exc):
            raise ModelLoadError(
                t(
                    "MODEL_LOAD_FAILED",
                    engine="faster-whisper",
                    model=model_name,
                    exc=exc,
                )
            ) from exc
        logger.info("本地缓存未命中 %s，尝试联网下载模型", model_name)
        try:
            model = WhisperModel(model_name, device=device, compute_type=compute_type)
        except Exception as exc2:
            # 联网也不成 ⇒ 多半是「权重没预置 + 机器离线」。
            # HuggingFace 的原始异常（LocalEntryNotFound / SSL 噪音）对用户
            # 没有可操作性 —— 换成带预置指引的中文错误。
            message = t(
                "FW_WEIGHTS_MISSING",
                model=model_name,
                exc=exc2,
                hint=missing_hint("faster-whisper", model_name),
            )
            if check_weights("faster-whisper", model_name).ok:
                raise ModelLoadError(
                    t(
                        "MODEL_LOAD_FAILED",
                        engine="faster-whisper",
                        model=model_name,
                        exc=exc2,
                    )
                ) from exc2
            raise ModelDownloadError(message) from exc2

    print(t("MODEL_PREPARE_DONE", engine="faster-whisper", model=model_name))
    return model


def _get_cached_model(model_name: str, device: str, compute_type: str) -> Any:
    """从 ``_MODEL_CACHE`` 取或新建 ``WhisperModel``（LRU，容量 2）。

    线程安全：多 Web 请求并发加载同一模型时只有一个会真正 ``__init__``。
    命中即 ``move_to_end`` 刷新 LRU 顺位；超过容量时弹出最久未用的
    实例并删除引用，交由 GC 释放显存。

    P1-4(2026-11-20 评审): 装新模型前走跨引擎驻留预算闸 —— 若各家族
    驻留模型估计之和加本模型将超预算,先清**其它**引擎家族的缓存
    (whisper/whisperx 轮换场景不再叠爆 8GB 卡)。
    """
    key = (model_name, device, compute_type)
    with _MODEL_CACHE_LOCK:
        cached = _MODEL_CACHE.get(key)
        if cached is not None:
            _MODEL_CACHE.move_to_end(key)
            return cached
        try:
            from faster_whisper import WhisperModel  # noqa: F401 -- 探测依赖, 报错给友好提示
        except ImportError as e:
            raise RuntimeError(t("FW_NOT_INSTALLED")) from e
        # P1-4: 注册本家族清缓存钩子(幂等),再过跨家族驻留预算闸。
        # ensure 在本锁内调用 —— 它只在锁外调**其它**家族的钩子(死锁规避)。
        register_family_clear("faster-whisper", clear_model_cache)
        estimate_mb = estimate_model_mb("faster-whisper", model_name, device)
        ensure_resident_capacity("faster-whisper", estimate_mb)
        logger.info(
            "加载 faster-whisper 模型: %s (device=%s, compute_type=%s)",
            model_name,
            device,
            compute_type,
        )
        model = _load_whisper_model(model_name, device, compute_type)
        register_resident("faster-whisper", key, estimate_mb)
        _MODEL_CACHE[key] = model
        while len(_MODEL_CACHE) > _MODEL_CACHE_MAX:
            _evicted_key, evicted_model = _MODEL_CACHE.popitem(last=False)
            del evicted_model
            unregister_resident("faster-whisper", _evicted_key)
        return model


def clear_model_cache() -> None:
    """清空模型缓存，释放显存。测试与显存紧张时用。"""
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.clear()
    unregister_family("faster-whisper")


def _word_to_dict(word: Any) -> dict[str, Any]:
    """Normalize a word entry (dict or faster-whisper ``Word`` namedtuple)."""
    if isinstance(word, dict):
        return dict(word)
    as_dict = getattr(word, "_asdict", None)
    if callable(as_dict):
        return dict(as_dict())
    return {
        "word": getattr(word, "word", ""),
        "start": getattr(word, "start", None),
        "end": getattr(word, "end", None),
    }


class FasterWhisperTranscriber(Transcriber):
    """faster-whisper 转录器。

    Parameters
    ----------
    model : str
        Whisper 模型名，默认 ``"small"``。
    device : str, optional
        设备。``None`` 时用 ``"cpu"``（由 Pipeline 层解析 ``"auto"``）。
    compute_type : str, optional
        CTranslate2 compute type。``None`` 时按 :func:`_resolve_compute_type`
        自适应（CUDA→``int8_float16``，CPU→``int8``）。
    vad_filter : bool
        是否启用 VAD 滤波过滤静音段。默认 ``True``。
    batched : bool
        是否启用批量推理（``BatchedInferencePipeline``，faster-whisper
        同权重分批解码，长音频吞吐显著高于逐段）。默认 ``False``。
        满足任一条件时**该次调用自动回退单遍**：checkpoint 会话（词级
        合并路径）、resume 切片、verify 多档温度采样（主稿/对照稿需
        解码级独立）。
    """

    name = "faster-whisper"

    def __init__(
        self,
        model: str = "small",
        device: Optional[str] = None,
        *,
        compute_type: Optional[str] = None,
        vad_filter: bool = True,
        batched: bool = False,
    ):
        self.model_name = model
        self.device = device or "cpu"
        self.compute_type = compute_type or _resolve_compute_type(self.device)
        self.vad_filter = vad_filter
        self.batched = bool(batched)
        self._model: Any = None
        self._batched_pipeline: Any = None

    def _ensure_model(self) -> Any:
        """懒加载 / 取缓存模型。"""
        if self._model is None:
            self._model = _get_cached_model(self.model_name, self.device, self.compute_type)
        return self._model

    def _use_batched(
        self,
        checkpoint_session: Optional[CheckpointSession],
        resume_start: Optional[float],
        temperature: Optional[Any],
    ) -> bool:
        """批量推理资格判定: 开关开启且不触及三条未验证路径。

        回退是**静默**的(仅日志), 行为永远正确优先于速度:
        - checkpoint 会话: 词级几何合并按流式段边界设计, 批量路径未验证;
        - resume 切片: clip_timestamps 语义未在批量路径验证;
        - temperature 多档: verify 对照采样需要与主稿解码级独立,
          且批量模式的温度回退调度与逐段不同。
        """
        if not self.batched:
            return False
        if checkpoint_session is not None:
            logger.info("批量推理本次回退单遍: checkpoint 会话路径未验证")
            return False
        if resume_start is not None:
            logger.info("批量推理本次回退单遍: resume 切片路径未验证")
            return False
        if temperature is not None:
            logger.info("批量推理本次回退单遍: verify 温度采样需与主稿解码独立")
            return False
        logger.info("启用批量推理: batch_size=%d", _BATCHED_SIZE)
        return True

    def _get_batched_pipeline(self, model: Any) -> Any:
        """惰性构建并复用批量管线(轻包装, 每实例只建一次)。"""
        if self._batched_pipeline is None:
            self._batched_pipeline = _new_batched_pipeline(model)
        return self._batched_pipeline

    def prepare(self, **kwargs) -> Any:
        return self._ensure_model()

    def effective_decode_params(
        self, *, language: str | None, initial_prompt: str | None
    ) -> dict[str, Any]:
        """Return decode inputs used by the main transcription call."""
        try:
            package_version = metadata.version("faster-whisper")
        except metadata.PackageNotFoundError:
            package_version = "unknown"
        return {
            "engine": self.name,
            "package_version": package_version,
            "model": self.model_name,
            "device": self.device,
            "compute_type": self.compute_type,
            "language": language,
            "initial_prompt": initial_prompt,
            "vad_filter": self.vad_filter,
            "vad_parameters": {"min_silence_duration_ms": 500},
            "batched": self.batched,
            "runtime_defaults": {
                "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
                "beam_size": 5,
            },
        }

    def transcribe(
        self,
        audio_path: Path,
        *,
        prompt: Optional[str] = None,
        progress: Optional[Any] = None,
        segment_cb: Optional[SegmentCallback] = None,
        resume_start: Optional[float] = None,
        checkpoint_session: Optional[CheckpointSession] = None,
        **kwargs,
    ) -> dict[str, Any]:
        model = self._ensure_model()

        if progress:
            logger.info("转录中...")

        language = kwargs.get("language")
        # verify 等第三方采样场景: 多档温度让低置信段触发回退采样, 与主稿
        # (贪心) 形成解码级独立样本; 默认 None 走 faster-whisper 内部默认。
        temperature = kwargs.get("temperature")
        # Whisper 训练语料含大量繁体（维基、港台字幕），language="zh" 默认
        # 倾向繁体输出。当未显式传 prompt 且语言是中文时，注入简体中文
        # initial_prompt 引导模型输出简体。调用方显式传 prompt 时不覆盖
        # （让用户能自定义专有名词 prompt）。共用实现见
        # ``mediascribe.zh_normalize.simplified_initial_prompt``（与
        # openai-whisper / whisperx / whisper.cpp 共用同一口径）。
        initial_prompt = (
            kwargs["initial_prompt"]
            if "initial_prompt" in kwargs
            else simplified_initial_prompt(prompt, language)
        )
        transcribe_kwargs: dict[str, Any] = {
            "language": language,
            "initial_prompt": initial_prompt,
            "vad_filter": self.vad_filter,
            "vad_parameters": {"min_silence_duration_ms": 500},
        }
        if checkpoint_session is not None:
            # 持久会话路径要求词级时间轴: merge 按 cursor 做几何去重(设计 4.2
            # "时间与边界文本"), 相邻段重叠不再依赖脆弱的文本匹配。
            transcribe_kwargs["word_timestamps"] = True
        if temperature is not None:
            transcribe_kwargs["temperature"] = temperature
        if resume_start is not None:
            duration = _probe_duration_seconds(audio_path)
            if duration is None or duration <= resume_start:
                raise ValueError("resume window is outside the audio timeline")
            transcribe_kwargs["clip_timestamps"] = [resume_start, duration]
        backend: Any = model
        if self._use_batched(checkpoint_session, resume_start, temperature):
            backend = self._get_batched_pipeline(model)
            transcribe_kwargs["batch_size"] = _BATCHED_SIZE
        segments, info = backend.transcribe(str(audio_path), **transcribe_kwargs)

        seg_list = []
        text_parts = []
        for seg in segments:
            seg_dict = {
                "text": seg.text,
                "start": seg.start,
                "end": seg.end,
            }
            # O5 (2026-12-06 复盘): 保留置信度信号供低置信段告警
            # (破碎输出如「深识到饮食」通常 avg_logprob 低)。引擎未提供
            # 时不添假字段, 其他引擎/桩路径 schema 不变。
            avg_logprob = getattr(seg, "avg_logprob", None)
            if avg_logprob is not None:
                seg_dict["avg_logprob"] = float(avg_logprob)
            compression_ratio = getattr(seg, "compression_ratio", None)
            if compression_ratio is not None:
                seg_dict["compression_ratio"] = float(compression_ratio)
            if checkpoint_session is not None:
                seg_words = getattr(seg, "words", None)
                if seg_words:
                    seg_dict["words"] = [_word_to_dict(word) for word in seg_words]
            accepted = (
                checkpoint_session.accept(seg_dict) if checkpoint_session is not None else seg_dict
            )
            if accepted is None:
                continue
            seg_list.append(accepted)
            text_parts.append(accepted["text"])
            if checkpoint_session is None and segment_cb is not None:
                segment_cb(dict(accepted))

        rescued = []
        if resume_start is None:
            rescued = self._rescue_tail_if_truncated(
                audio_path,
                seg_list,
                text_parts,
                language=language,
                initial_prompt=initial_prompt,
                segment_cb=segment_cb,
                checkpoint_session=checkpoint_session,
            )
        if rescued:
            text_parts.extend(rescued)

        return {
            "text": " ".join(text_parts).strip(),
            "segments": seg_list,
            "language": info.language,
            "model": self.model_name,
        }

    def _rescue_tail_if_truncated(
        self,
        audio_path: Path,
        seg_list: list,
        text_parts: list,
        *,
        language: Optional[str],
        initial_prompt: Optional[str],
        segment_cb: Optional[SegmentCallback] = None,
        checkpoint_session: Optional[CheckpointSession] = None,
    ) -> list:
        """尾部覆盖守卫: 缺口超阈值时对尾部切片无 VAD 重转并合并。

        返回追加进 ``text_parts`` 的补录文本(无缺口/补录失败返回空表);
        新段直接追加进 ``seg_list``。任何失败都不影响主转录结果。
        """
        if not seg_list:
            return []
        audio_path = Path(audio_path)
        duration = _probe_duration_seconds(audio_path)
        # duration 为 None 时 tail_rescue_needed 必然返回 False, 此处提前收窄
        if duration is None or not tail_rescue_needed(seg_list, duration):
            return []
        last_end = float(seg_list[-1]["end"])
        slice_start = max(0.0, last_end - _TAIL_REWIND_SECONDS)
        logger.warning(
            "检测到尾部覆盖缺口 %.1fs(末段 %.1fs / 总长 %.1fs), 无 VAD 重转尾部补录: %s",
            duration - last_end,
            last_end,
            duration,
            audio_path.name,
        )
        fd, tmp = tempfile.mkstemp(suffix=".wav")
        import os

        os.close(fd)
        tmp_name = Path(tmp)
        try:
            if not _extract_tail_wav(audio_path, slice_start, tmp_name):
                logger.warning("尾部补录: 切片失败, 放弃补录")
                return []
            tail_segments, _ = self._ensure_model().transcribe(
                str(tmp_name),
                language=language,
                initial_prompt=initial_prompt,
                vad_filter=False,  # 无 VAD: 兜住 VAD 漏检的收尾语音
            )
            rescued_segments = []
            for seg in tail_segments:
                seg_dict = {
                    "text": seg.text,
                    "start": seg.start + slice_start,
                    "end": seg.end + slice_start,
                }
                if float(seg_dict["start"]) >= last_end - 0.5:
                    rescued_segments.append(seg_dict)
        except Exception as e:  # noqa: BLE001 — 守卫绝不能破坏主转录结果
            logger.warning("尾部补录失败(不影响主转录): %s", e)
            return []
        else:
            appended_text = []
            for seg_dict in rescued_segments:
                accepted = (
                    checkpoint_session.accept(seg_dict)
                    if checkpoint_session is not None
                    else seg_dict
                )
                if accepted is None:
                    continue
                seg_list.append(accepted)
                appended_text.append(accepted["text"])
                if checkpoint_session is None and segment_cb is not None:
                    segment_cb(dict(accepted))
            if appended_text:
                logger.info(
                    "尾部补录: 追加 %d 段(至 %.1fs)", len(appended_text), seg_list[-1]["end"]
                )
            return appended_text
        finally:
            try:
                tmp_name.unlink()
            except OSError:
                pass
