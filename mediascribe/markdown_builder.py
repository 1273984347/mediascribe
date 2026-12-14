"""Markdown 输出构建 (v3.4.0)

把转录结果整理成可读的结构化 Markdown，解决旧版输出三大痛点：

1. **文字墙** — 旧版把整段 ASR 文本交给按句号分段的
   ``_split_into_paragraphs``，而 ASR 原文往往整段无标点，结果
   输出成一整面无分段的文字墙。新版直接按 ASR ``segments`` 分段
   （按字符数 + 停顿边界聚合），无 segments 时才回退旧逻辑。
2. **文件名当标题** — 旧版 H1 是 ``douyin_<id>.mp4`` 这类文件名；
   新版优先用平台元数据里的真实标题。
3. **元数据浪费** — 平台元数据里的作者 / 时长 / 来源链接以前
   大多丢弃，新版聚合进「基本信息」块。

公共入口是 :func:`build_markdown`；``Pipeline._build_markdown_content``
委托到这里，旧调用方契约不变。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from .models import flag_low_confidence_segments
from .zh_normalize import normalize_text

__all__ = [
    "build_markdown",
    "clean_display_title",
    "_format_timestamp",
    "_group_segments_into_paragraphs",
    "split_into_paragraphs",
    "resolve_display_title",
]

# 平台 kind → 展示名
_PLATFORM_LABELS: Dict[str, str] = {
    "douyin": "抖音",
    "bilibili": "哔哩哔哩",
    "youtube": "YouTube",
    "xiaohongshu": "小红书",
    "wechat_mp": "微信公众号",
    "tiktok": "TikTok",
    "video": "本地视频",
    "audio": "本地音频",
}

# W1 (2026-12-06 复盘): 页面标题清洗 — 抖音页面标题形如
# 「正题 #tag1 #tag2 - 抖音」, hashtag 段与平台尾巴不进成稿 H1。
# 检测侧 (pipeline_stages._apply_prompt_theme) 仍吃原始串, hashtag 线索保留。
_HASHTAG_RUN_RE = re.compile(r"\s#.*$", re.DOTALL)  # 正文中首个 hashtag 起整段截断
_LEADING_HASHTAGS_RE = re.compile(r"^(?:\s*#\S+)+\s*")  # 标题以 hashtag 开头(纯标签串)
_PLATFORM_TAIL_RE = re.compile(
    r"[\s\-–—]*[-–—]\s*(抖音|YouTube|哔哩哔哩|bilibili|小红书|TikTok|微信公众号|腾讯视频)\s*$"
)


def clean_display_title(title: str) -> str:
    """清洗平台页面标题供成稿 H1 使用 (W1, 2026-12-06)。

    规则: 剥平台尾巴（如「- 抖音」）→ 从正文中首个 hashtag (`` #``) 起
    整段截断 → 剥标题开头的纯 hashtag 串 → 去首尾空白与残留连接符。
    全部剥空返回空串（调用方回退 base_name）。只影响展示;
    检测/溯源仍用原始串。
    """
    text = str(title or "").strip()
    if not text:
        return ""
    text = _PLATFORM_TAIL_RE.sub("", text)
    text = _HASHTAG_RUN_RE.sub("", text)
    text = _LEADING_HASHTAGS_RE.sub("", text)
    text = text.strip().strip("-–—·|").strip()
    return text


# 正文单段目标字符数 / 硬上限 / 长停顿阈值 / 长停顿换段的最小字数
_PARAGRAPH_TARGET_CHARS = 450
_PARAGRAPH_HARD_CAP = 900
_PARAGRAPH_PAUSE_SECONDS = 2.0
_PARAGRAPH_MIN_CHARS = 120


def _format_timestamp(seconds: Optional[float]) -> str:
    """秒 → ``mm:ss``（超过 1 小时为 ``h:mm:ss``），非法输入返回空串。"""
    if seconds is None:
        return ""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _segment_field(seg: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = seg.get(k)
        if v is not None:
            return v
    return None


def _group_segments_into_paragraphs(
    segments: Optional[List[Any]],
    *,
    target_chars: int = _PARAGRAPH_TARGET_CHARS,
    hard_cap: int = _PARAGRAPH_HARD_CAP,
    pause_seconds: float = _PARAGRAPH_PAUSE_SECONDS,
    min_chars: int = _PARAGRAPH_MIN_CHARS,
) -> List[Dict[str, Any]]:
    """把 ASR segments 聚合成自然段落。

    聚合策略：顺序累加 segment 文本，满足任一条件即换段 —

    * 累计 ≥ ``target_chars`` 且与上一条之间有停顿（≥ 0.5 s）
    * 累计 ≥ ``min_chars`` 且出现长停顿（≥ ``pause_seconds``，
      说话人换气/换话题的强边界信号）
    * 累计 ≥ ``hard_cap``（无标点文本的兜底硬切）

    Returns
    -------
    list of ``{"start": float | None, "text": str}``，start 为该段
    首条 segment 的开始时间（秒），供 ``--timestamps`` 前缀使用。
    空/非法输入返回空列表。
    """
    groups: List[Dict[str, Any]] = []
    if not segments:
        return groups

    buf: List[str] = []
    buf_start: Optional[float] = None
    buf_len = 0
    prev_end: Optional[float] = None

    def flush() -> None:
        nonlocal buf, buf_start, buf_len
        text = "".join(buf).strip()
        if text:
            groups.append({"start": buf_start, "text": text})
        buf = []
        buf_start = None
        buf_len = 0

    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start = _segment_field(seg, "start", "t0")
        end = _segment_field(seg, "end", "t1")
        try:
            start_f = float(start) if start is not None else None
        except (TypeError, ValueError):
            start_f = None
        try:
            end_f = float(end) if end is not None else None
        except (TypeError, ValueError):
            end_f = None

        if buf:
            gap = start_f - prev_end if (prev_end is not None and start_f is not None) else None
            if (
                (buf_len >= target_chars and gap is not None and gap >= 0.5)
                or (buf_len >= min_chars and gap is not None and gap >= pause_seconds)
                or buf_len >= hard_cap
            ):
                flush()

        if not buf:
            buf_start = start_f
        buf.append(text)
        buf_len += len(text)
        if end_f is not None:
            prev_end = end_f

    flush()
    return groups


def split_into_paragraphs(text: str) -> List[str]:
    """旧版标点分段逻辑（无 segments 时的回退路径）。

    从 ``Pipeline._split_into_paragraphs`` 原样迁入：按中英文句末
    标点切句，每 3 句合成一段。对无标点的 ASR 原文基本退化为单段，
    只在有标点时有效。
    """
    sentences: List[str] = []
    current: List[str] = []

    chars = list(text)
    i = 0
    n = len(chars)

    while i < n:
        c = chars[i]
        current.append(c)

        if c in ["。", "！", "？", "!", "?"] and i + 1 < n:
            if len(current) > 50 or chars[i + 1] in [" ", "\n", "\t"]:
                sentences.append("".join(current).strip())
                current = []
        i += 1

    if current:
        sentences.append("".join(current).strip())

    paragraphs: List[str] = []
    current_paragraph: List[str] = []

    for sentence in sentences:
        if sentence:
            current_paragraph.append(sentence)
            if len(current_paragraph) >= 3:
                paragraphs.append("".join(current_paragraph))
                current_paragraph = []

    if current_paragraph:
        paragraphs.append("".join(current_paragraph))

    return paragraphs if paragraphs else [text]


def resolve_display_title(base_name: str, downloaded: Any = None) -> str:
    """H1 标题：优先平台元数据真实标题，回退 base_name。

    (2026-12-06) 抖音路径真实标题在 ``metadata["web_title"]``
    (Playwright page.title() 抓取); DownloadResult.title 是 URL 推导
    的数字 ID, 只作文件命名, 不作展示标题。
    (W1, 2026-12-06) 真实标题过 :func:`clean_display_title` 清洗 —
    hashtag 段与平台尾巴不进成稿; 清洗后为空则回退 base_name。
    """
    meta: Dict[str, Any] = {}
    if downloaded is not None:
        meta = getattr(downloaded, "metadata", None) or {}
    title = clean_display_title(str(meta.get("title") or ""))
    if not title:
        title = clean_display_title(str(meta.get("web_title") or ""))
    if title:
        return title
    return str(base_name or "转录结果").strip()


def build_markdown(
    title: str,
    text: str,
    transcription: Optional[Dict[str, Any]],
    downloaded: Any = None,
    *,
    timestamps: bool = False,
    source: Any = None,
    zh_simplify: bool = True,
) -> str:
    """构建结构化 Markdown 转录稿。

    Parameters
    ----------
    title
        基础标题（通常是文件名 / display_name），仅当平台元数据
        缺少真实标题时使用。
    text
        转录全文（已过术语校正 / LLM 后处理）。
    transcription
        ASR 返回 dict，可含 ``segments`` / ``model`` / ``language``。
    downloaded
        :class:`~mediascribe.models.DownloadResult` 或 None。
    timestamps
        True 时每个段落前缀 ``**[mm:ss]**`` 时间戳。
    source
        :class:`~mediascribe.models.SourceRef` 或 None，用于「平台」
        标签与来源链接兜底。
    zh_simplify
        True 时把正文统一转成**简体**（Windows 兜底；其它平台依赖
        引擎侧的简体 prompt 注入）。默认 True。
    """
    meta: Dict[str, Any] = {}
    if downloaded is not None:
        meta = getattr(downloaded, "metadata", None) or {}

    display_title = resolve_display_title(title, downloaded)

    lines: List[str] = [f"# {display_title}", ""]

    # ---- 基本信息 ----
    lines.append("## 基本信息")
    lines.append("")

    kind = getattr(source, "kind", None)
    if kind and kind in _PLATFORM_LABELS:
        lines.append(f"- **平台**: {_PLATFORM_LABELS[kind]}")

    uploader = meta.get("uploader") or meta.get("nickname") or meta.get("author")
    if uploader:
        lines.append(f"- **作者**: {uploader}")

    duration = meta.get("duration")
    if isinstance(duration, (int, float)) and duration > 0:
        duration_min = int(duration // 60)
        duration_sec = int(duration % 60)
        lines.append(f"- **时长**: {duration_min}分{duration_sec}秒")

    # v3.4.2: 覆盖范围自检 — 末段结束远小于总长说明尾部可能缺失
    _segments_all = (transcription or {}).get("segments") or []
    if _segments_all:
        try:
            covered_to = float(_segments_all[-1].get("end") or 0)
        except (TypeError, ValueError, AttributeError):
            covered_to = 0.0
        if covered_to > 0:
            cm, cs = divmod(int(covered_to), 60)
            if isinstance(duration, (int, float)) and duration > 0:
                tm, tsec = divmod(int(duration), 60)
                lines.append(f"- **覆盖范围**: [{cm:02d}:{cs:02d}] – [{tm:02d}:{tsec:02d}]")
            else:
                lines.append(f"- **覆盖范围**: 至 [{cm:02d}:{cs:02d}]")

    source_url = meta.get("webpage_url") or meta.get("url") or getattr(source, "url", None)
    if source_url:
        lines.append(f"- **来源**: {source_url}")

    # O5 (2026-12-06 复盘): 低置信段告警 — 破碎输出(如「深识到饮食」)
    # 伴随 avg_logprob<-0.8 / compression_ratio>2.4, 此前无任何提示,
    # 全靠审校通读撞见。只告警不改稿; 审校时优先回听这些时间点。
    low_conf = flag_low_confidence_segments((transcription or {}).get("segments"))
    if low_conf:
        stamps: List[str] = []
        for flag in low_conf[:5]:
            ts = _format_timestamp(flag.get("start")) if flag.get("start") is not None else ""
            stamps.append(f"[{ts}]" if ts else "[?]")
        suffix = f" 等 {len(low_conf)} 段" if len(low_conf) > 5 else ""
        lines.append(
            f"- **低置信告警**: {len(low_conf)} 段 avg_logprob<-0.8 或 compression_ratio>2.4,"
            f" 疑似 ASR 破碎输出 — 审校优先回听: {'、'.join(stamps)}{suffix}"
        )

    lines.append(f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    engine = (transcription or {}).get("engine") or (transcription or {}).get("model") or "unknown"
    model_name = (transcription or {}).get("model") or ""
    lines.append(f"- **转录引擎**: {engine}")
    # 模型名与引擎名分开列 —— 此前该字段错显模型名（如把 "small" 标成引擎）
    if model_name and model_name != engine:
        lines.append(f"- **模型**: {model_name}")
    language = (transcription or {}).get("language")
    if language:
        lines.append(f"- **识别语言**: {language}")
    lines.append("")

    # ---- 转录内容 ----
    lines.append("## 转录内容")
    lines.append("")

    # v3.4.3 修复(2026-10-02): segments 分支只在 --timestamps 下启用。
    # 此前只要 ASR 返回 segments(faster-whisper 恒有),正文就用
    # group["text"] 原始分段拼装,把传入的 ``text``(已过术语校正/
    # 幻觉收敛/LLM 润色的全文)整个丢弃 — 后处理链在默认路径上从未
    # 进入成稿。默认路径现在始终使用后处理后的全文;timestamps 模式
    # 仍按 ASR 分段(段落级时间戳必须锚定原始 segments,其文本为
    # raw ASR,属已知取舍)。
    segments = (transcription or {}).get("segments")
    groups = _group_segments_into_paragraphs(segments) if (segments and timestamps) else []
    if groups:
        for group in groups:
            prefix = ""
            if timestamps and group["start"] is not None:
                ts = _format_timestamp(group["start"])
                if ts:
                    prefix = f"**[{ts}]** "
            lines.append(prefix + normalize_text(group["text"], language, zh_simplify))
            lines.append("")
    else:
        for paragraph in split_into_paragraphs(text):
            if paragraph.strip():
                lines.append(normalize_text(paragraph, language, zh_simplify))
                lines.append("")

    return "\n".join(lines)
