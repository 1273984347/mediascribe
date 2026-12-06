"""
数据模型 - 参考 bili2text 的设计
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Literal, Optional

# A literal type for the *known* platform kinds.  We still keep ``kind``
# declared as ``str`` on the dataclass so the runtime doesn't crash on
# unknown kinds (defensive parsing of untrusted URLs), but the type
# alias is the single source of truth for code that wants strict checks.
SourceKind = Literal[
    "bilibili",
    "youtube",
    "douyin",
    "xiaohongshu",
    "wechat_mp",
    "tiktok",
    "video",  # local video file
    "audio",  # local audio file
    "unknown",  # parse_source() could not classify
]
KNOWN_SOURCE_KINDS: tuple[str, ...] = (
    "bilibili",
    "youtube",
    "douyin",
    "xiaohongshu",
    "wechat_mp",
    "tiktok",
    "video",
    "audio",
    "unknown",
)


@dataclass
class SourceRef:
    """输入源引用"""

    raw_input: str
    # ``kind`` is intentionally a plain ``str`` so unknown URLs (e.g.
    # a brand-new platform we haven't taught the parser about) don't
    # crash construction.  Use :data:`SourceKind` for type hints in
    # new code; use ``is_known_kind()`` at runtime if you need a
    # hard check.
    kind: str = "unknown"
    bv: Optional[str] = None
    url: Optional[str] = None
    path: Optional[Path] = None

    @property
    def display_name(self) -> str:
        if self.kind == "bilibili" and self.bv:
            return self.bv
        if self.path:
            # 2026-11-03 首航自测: 本地文件产物名不再携带原始扩展名
            # (test-audio.wav → test-audio, 而非 test-audio.wav-<时间戳>)
            return self.path.stem or self.path.name
        if self.url:
            return self.url
        return self.raw_input

    @property
    def is_known_kind(self) -> bool:
        """True iff ``self.kind`` is one of the supported platforms.

        Useful for downloader dispatch tables: ``unknown`` is the
        catch-all bucket from :mod:`mediascribe.inputs` and typically
        means we should fall back to the generic ``yt-dlp`` path.
        """
        return self.kind in KNOWN_SOURCE_KINDS


@dataclass
class DownloadResult:
    """下载结果"""

    source: SourceRef
    video_path: Path
    title: Optional[str] = None
    webpage_url: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None


@dataclass
class TranscriptResult:
    """转录结果"""

    source: SourceRef
    engine: str
    model: str
    text: str
    audio_path: Path
    transcript_path: Path
    video_path: Optional[Path] = None
    metadata_path: Optional[Path] = None
    metadata: Optional[Dict[str, Any]] = None
    segments: Optional[list] = None
    language: Optional[str] = None
    speaker_diarization: bool = False
    duration_seconds: Optional[float] = None


# ---------------------------------------------------------------------------
# O5 (2026-12-06 复盘): 低置信段告警 — 破碎输出可见化
# ---------------------------------------------------------------------------

# 保守阈值: avg_logprob 介于自信(≈-0.3)与 whisper 官方回退判定(-1.0)
# 之间取 -0.8; compression_ratio 用官方重复循环判定 2.4。只告警不改稿。
LOW_CONFIDENCE_LOGPROB = -0.8
LOW_COMPRESSION_RATIO = 2.4


def flag_low_confidence_segments(
    segments: Optional[list],
    *,
    logprob_threshold: float = LOW_CONFIDENCE_LOGPROB,
    compression_ratio_threshold: float = LOW_COMPRESSION_RATIO,
) -> list[Dict[str, Any]]:
    """挑出 ASR 低置信段(疑似破碎输出), 供审校优先回听。

    抖音实录教训: 「深识到饮食」「公牌也没飙销」这类非词串在
    faster-whisper 侧伴随低 ``avg_logprob`` / 高 ``compression_ratio``,
    但管线此前把两个信号直接丢弃, 破碎输出无任何告警。本函数只在
    字段缺失/非数值时静默跳过(其他引擎/桩不带置信度是常态)。

    Returns
    -------
    ``[{"start": ..., "text": ..., "reasons": ["avg_logprob=-0.95", ...]}]``
    """
    flags: list[Dict[str, Any]] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        lp = seg.get("avg_logprob")
        cr = seg.get("compression_ratio")
        reasons: list[str] = []
        if isinstance(lp, (int, float)) and lp < logprob_threshold:
            reasons.append(f"avg_logprob={lp:.2f}")
        if isinstance(cr, (int, float)) and cr > compression_ratio_threshold:
            reasons.append(f"compression_ratio={cr:.2f}")
        if reasons:
            flags.append(
                {
                    "start": seg.get("start"),
                    "text": str(seg.get("text", "")).strip(),
                    "reasons": reasons,
                }
            )
    return flags
