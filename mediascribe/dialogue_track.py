"""
对白轨恢复(P1, 2026-12-18)——拉片/电影解说类视频的对白插段识别。

背景(《命案》第一集实弹验证, output/reports/2026-12-18-mingan-retro.md):
解说音轨为普通话, 粤语对白只存在于电影原声插段; 主转写(vad on + zh)
在插段处产出空段或幻觉串。本模块把插段的机械识别流程产品化:

1. 插段定位: 解说 segments 的时间戳空洞(>= min_gap_s 视为插段)
2. 切窗(加边距、合并重叠、弃过短) + ffmpeg DSP 预处理
   (立体声中置人声提取 stereotools 侧抑制 + 语音频段 + afftdn 降噪)
3. 强制 ``language=yue`` + vad off + 条件上下文关闭 重新转写
4. opencc 繁转简 + 分轨 markdown 渲染(对白块/未识别占位)

边界(实弹结论): 声源混叠(BGM/雨声/鼓点淹没)的插段机器只能到"片段级";
全文级对白以人工 ground truth / 回听为准——本模块产出的是"结构 + 低置信
片段 + 占位标记", 供审校层拼接。
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess  # noqa: S404 — 固定参数切窗/分离, 无 shell
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .i18n import t
from .zh_normalize import SIMPLIFIED_ZH_PROMPT, to_simplified

logger = logging.getLogger(__name__)

INSERT_MIN_GAP_S = 6.0
WINDOW_MARGIN_S = 2.0
MIN_WINDOW_S = 4.0

# ffmpeg DSP 预处理(《命案》第一集实弹: 中置提取+语音频段+降噪 恢复出
# 低置信片段; 16k mono 是 faster-whisper 的输入要求)
_DSP_STEREO = "stereotools=mlev=1:slev=0.25"
_DSP_BAND = "highpass=f=250,lowpass=f=3200,afftdn=nr=12"
_DSP_TAIL = "aresample=16000"

_DEMUCS_TIMEOUT_S = 900


# ---------------------------------------------------------------------------
# 插段定位
# ---------------------------------------------------------------------------
def detect_insert_zones(
    segments: list[dict[str, Any]],
    *,
    min_gap_s: float = INSERT_MIN_GAP_S,
    audio_duration: Optional[float] = None,
) -> list[tuple[float, float]]:
    """返回解说 segments 之间的时间戳空洞 ``[(start, end), ...]``。

    含文件头部空洞(首段 start >= min_gap_s 时 ``(0, first_start)``);
    传入 ``audio_duration`` 时同样处理尾部空洞。段长非法(e<=s)的段忽略。
    """
    spans: list[tuple[float, float]] = []
    for seg in segments:
        try:
            s = float(seg["start"])
            e = float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if e > s:
            spans.append((s, e))
    if not spans:
        if audio_duration and audio_duration >= min_gap_s:
            return [(0.0, audio_duration)]
        return []
    spans.sort()

    zones: list[tuple[float, float]] = []
    if spans[0][0] >= min_gap_s:
        zones.append((0.0, spans[0][0]))
    for (_s1, e1), (s2, _e2) in zip(spans, spans[1:], strict=False):
        if s2 - e1 >= min_gap_s:
            zones.append((e1, s2))
    if audio_duration is not None:
        tail_start = spans[-1][1]
        if audio_duration - tail_start >= min_gap_s:
            zones.append((tail_start, audio_duration))
    return zones


def build_windows(
    zones: list[tuple[float, float]],
    *,
    margin_s: float = WINDOW_MARGIN_S,
    min_len_s: float = MIN_WINDOW_S,
) -> list[tuple[float, float]]:
    """插段加边距、合并重叠、弃过短——得到可送转写的切窗列表。"""
    merged: list[tuple[float, float]] = []
    for zs, ze in zones:
        s = max(0.0, zs - margin_s)
        e = ze + margin_s
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [(s, e) for s, e in merged if e - s >= min_len_s]


# ---------------------------------------------------------------------------
# 切窗与预处理
# ---------------------------------------------------------------------------
def build_dsp_filter(stereo: bool) -> str:
    """构造 ffmpeg -af 链: 立体声做中置人声提取(侧抑制), 再语音频段+降噪。"""
    prefix = f"{_DSP_STEREO}," if stereo else ""
    return f"{prefix}{_DSP_BAND},{_DSP_TAIL}"


def probe_stereo(audio_path: Path) -> bool:
    """探测音频是否立体声(决定是否套中置提取)。探测失败按单声道。"""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return False
    try:
        out = subprocess.run(  # noqa: S603 — 固定参数, 无 shell
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=channels",
                "-of",
                "json",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        channels = int(json.loads(out.stdout)["streams"][0]["channels"])
        return channels >= 2
    except Exception:
        return False


def cut_clip(
    src: Path,
    start: float,
    end: float,
    dst: Path,
    *,
    stereo: bool = True,
    timeout_s: int = 120,
) -> Path:
    """按窗口切出 16k mono 预处理 wav(失败抛 CalledProcessError)。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(  # noqa: S603 — 固定参数, 无 shell
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            f"{start:.2f}",
            "-t",
            f"{end - start:.2f}",
            "-i",
            str(src),
            "-ac",
            "1",
            "-af",
            build_dsp_filter(stereo),
            str(dst),
        ],
        check=True,
        timeout=timeout_s,
    )
    return dst


# ---------------------------------------------------------------------------
# P3: demucs 声源分离(可选重依赖, 优雅降级)
# ---------------------------------------------------------------------------
def separate_vocals(clip: Path, work_dir: Path) -> tuple[Path, bool]:
    """demucs 两轨分离取人声; 不可用/失败时原样返回 ``(clip, False)``。

    走 ``python -m demucs`` 子进程(避免依赖 demucs 内部 API 形状);
    需 ``pip install demucs``(见 pyproject ``dialogue`` extra)。
    """
    try:
        import demucs  # noqa: F401
    except ImportError:
        logger.warning(t("DLG_VOCAL_SEP_UNAVAILABLE"))
        return clip, False
    out_dir = work_dir / "demucs"
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(  # noqa: S603 — 固定参数, 无 shell
            [
                sys.executable,
                "-m",
                "demucs",
                "-n",
                "htdemucs",
                "--two-stems",
                "vocals",
                "-o",
                str(out_dir),
                str(clip),
            ],
            check=True,
            timeout=_DEMUCS_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(t("DLG_VOCAL_SEP_FAILED", exc=exc))
        return clip, False
    vocals = out_dir / "htdemucs" / clip.stem / "vocals.wav"
    if vocals.exists():
        return vocals, True
    return clip, False


# ---------------------------------------------------------------------------
# 转写与渲染
# ---------------------------------------------------------------------------
@dataclass
class DialogueBlock:
    """一个插段窗口的识别结果。"""

    start: float
    end: float
    lines: list[dict[str, Any]] = field(default_factory=list)  # start/end/text/logprob
    note: Optional[str] = None  # 非空时渲染为占位/备注行

    @property
    def recovered(self) -> bool:
        return bool(self.lines)


def transcribe_clip(
    model: Any,
    clip: Path,
    *,
    initial_prompt: Optional[str] = None,
) -> list[dict[str, Any]]:
    """强制 yue + vad off 转写单个切窗, 返回相对时间戳行(过滤空文本)。

    yue 的输出层繁转简在非 Windows 平台不可用(zh_normalize 零依赖兜底
    仅限 Windows), 因此按 zh_normalize 文档的"源头层"方案注入简体
    prompt, 让模型直接生成简体——跨平台一致。
    """
    prompt = SIMPLIFIED_ZH_PROMPT + " " + initial_prompt if initial_prompt else SIMPLIFIED_ZH_PROMPT
    segs, _info = model.transcribe(
        str(clip),
        language="yue",
        beam_size=5,
        best_of=5,
        vad_filter=False,
        condition_on_previous_text=False,
        initial_prompt=prompt,
    )
    return [
        {
            "start": float(s.start),
            "end": float(s.end),
            "text": s.text.strip(),
            "avg_logprob": float(getattr(s, "avg_logprob", 0.0) or 0.0),
        }
        for s in segs
        if s.text.strip()
    ]


def _fmt(t: float) -> str:
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


def render_dialogue_markdown(
    blocks: list[DialogueBlock],
    *,
    title: str,
    source_url: Optional[str] = None,
    model_name: str = "large-v3",
) -> str:
    """渲染分轨对白 markdown(对白块 + 未识别占位 + 置信度说明)。"""
    out = [f"# {to_simplified(title)}", ""]
    header = t(
        "DLG_MD_HEADER",
        model=model_name,
    )
    out += [f"> {to_simplified(header)}", ""]
    if source_url:
        out += [f"- {to_simplified('来源')}: {source_url}", ""]
    for b in blocks:
        out.append(f"## [{_fmt(b.start)}-{_fmt(b.end)}]")
        if b.recovered:
            for ln in b.lines:
                stamp = f"[{_fmt(ln['start'])}-{_fmt(ln['end'])}]"
                conf = "⚠" if ln["avg_logprob"] < -0.7 else ""
                out.append(f"- {stamp}{conf} {to_simplified(ln['text'])}")
        else:
            out.append(to_simplified(t("DLG_PLACEHOLDER")))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------
# 编排入口
# ---------------------------------------------------------------------------
def recover_dialogue_track(
    audio_path: Path,
    segments: list[dict[str, Any]],
    out_path: Path,
    *,
    model: Any,
    model_name: str = "large-v3",
    min_gap_s: float = INSERT_MIN_GAP_S,
    audio_duration: Optional[float] = None,
    vocal_separate: bool = False,
    initial_prompt: Optional[str] = None,
    source_url: Optional[str] = None,
    cut_fn: Optional[Callable[..., Path]] = None,
    transcribe_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
) -> Optional[Path]:
    """插段定位→切窗→强制 yue 转写→渲染, 写 ``out_path`` 并返回。

    无插段/无窗口时返回 ``None``(调用方决定如何提示)。
    ``cut_fn``/``transcribe_fn`` 注入点供单测使用(默认真实 ffmpeg/模型)。
    """
    cut = cut_fn or cut_clip
    speak = transcribe_fn or transcribe_clip

    zones = detect_insert_zones(segments, min_gap_s=min_gap_s, audio_duration=audio_duration)
    windows = build_windows(zones)
    if not windows:
        return None

    stereo = probe_stereo(audio_path)
    work_dir = out_path.parent / f"{out_path.stem}_clips"
    work_dir.mkdir(parents=True, exist_ok=True)

    blocks: list[DialogueBlock] = []
    for start, end in windows:
        clip = work_dir / f"win_{int(start * 100):04d}.wav"
        cut(audio_path, start, end, clip, stereo=stereo)
        use_clip = clip
        if vocal_separate:
            use_clip, _ok = separate_vocals(clip, work_dir)
        lines = speak(model, use_clip, initial_prompt=initial_prompt)
        # clip 内相对时间戳 → 全文件绝对时间戳
        for ln in lines:
            ln["start"] += start
            ln["end"] += start
        blocks.append(DialogueBlock(start=start, end=end, lines=lines))

    md = render_dialogue_markdown(
        blocks,
        title=t("DLG_MD_TITLE"),
        source_url=source_url,
        model_name=model_name,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    logger.info(t("DLG_TRACK_DONE", path=str(out_path)))

    # 切窗中间产物随审校流程统一清理, 这里保留(vad off 的产物对回听有用)
    return out_path
