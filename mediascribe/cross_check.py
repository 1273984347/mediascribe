"""双模型交叉校对 — 同一条音频用第二个模型重转, diff 两稿聚焦人工复核。

动机(2026-10-01 复盘): 叁月聚粮/徐涛两个系列的审校都是手工再跑一遍
small 模型然后逐处 grep 对比。该流程固化为 ``--cross-check <model>``:
主稿转录完成后复用同一条音频, 用对照模型独立重转一次, 字符级 diff
产出分歧清单(上下文 + 两稿片段), 人工只需要复核清单上的位置。

对照稿是独立 ASR 结果, 不一定比主稿准 — 分歧点只代表"两模型不一致",
人工裁决以听原视频为准。
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .i18n import t

logger = logging.getLogger(__name__)

# 报告最多列出的实词分歧点数, 超出截断(长视频 100+ 分歧仍可能超)
MAX_DIVERGENCES = 100
_CONTEXT_CHARS = 20

_TIMESTAMP_RE = re.compile(r"\*{0,2}\[\d{1,2}:\d{2}(?::\d{2})?\]\*{0,2}")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\s,。?!;;,.;?!、;:'\"“”‘’()()《》<>·—…\-]")

# 虚词/语气词/第三人称代词 — 单字差异大概率不改变语义(的地得/吗呢啊吧/他她它),
# 报告只计数不逐条列(2026-10-02 复盘: 188 处分歧里这类噪音约占 2/3,
# 逐条列出会淹没真正需要人工裁决的实词分歧)
_NOISE_CHARS = frozenset("的地得吗呢啊吧呀哦嘛啦咯喔噢嗯了他她它")


@dataclass
class Divergence:
    """一处两稿分歧。"""

    main: str  # 主稿片段
    cross: str  # 对照稿片段
    context: str  # 主稿中该位置前后的上下文


def _normalize_for_diff(text: str) -> str:
    """去时间戳 + 压空白, 得到用于比对的规整文本。"""
    text = _TIMESTAMP_RE.sub("", text)
    return _WS_RE.sub("", text)


def _norm_punct(s: str) -> str:
    """抹掉标点后比较 — 仅标点/空格差异不算分歧。"""
    return _PUNCT_RE.sub("", s)


def _strip_noise_chars(s: str) -> str:
    """抹掉虚词/语气词/第三人称代词单字。"""
    return "".join(ch for ch in s if ch not in _NOISE_CHARS)


def _is_noise_divergence(d: Divergence) -> bool:
    """纯虚词/语气词/代词性别差异 → True(如 的↔地、他↔它、尾缀"了"增删)。

    保守起见噪音集合只收语气词/结构助词/他她它 — 在↔再、终↔中等
    同音实字不在集合内, 仍按实词分歧逐条列出。
    """
    return _strip_noise_chars(_norm_punct(d.main)) == _strip_noise_chars(_norm_punct(d.cross))


def divergence_tier(d: Divergence) -> str:
    """实词分歧分级 (O4, 2026-12-06 复盘)。

    - ``"major"``: 任一侧去标点后**非单字**(多字块/漏字单侧/长度不齐)
      — 抖音实录中驱动主稿修正的分歧全部是长串型
      (「我干了的」↔「天庭都被按」、漏字「维权」↔「维权起求」);
    - ``"minor"``: 双侧均为单字 — 多为对照稿同音噪声
      (夜/叶、宫/工、九/酒, 本次实录 35 处几乎无一是真错)。

    分级只改报告呈现顺序, 不改裁决语义 — 单字档同样逐条列出,
    只是归入"抽查即可"分组(单字分歧也藏过真错: 金↔进 实为「筋都抽了」)。
    """
    main_len = len(_norm_punct(d.main))
    cross_len = len(_norm_punct(d.cross))
    return "major" if main_len != 1 or cross_len != 1 else "minor"


def diff_transcripts(main_text: str, cross_text: str) -> list[Divergence]:
    """字符级 diff 两稿, 返回分歧点列表(按出现顺序)。

    只保留"实质内容不一致"的块: 纯标点/空白差异跳过; <2 字的
    插入/删除跳过(ASR 分段粒度差异噪音)。
    """
    main_norm = _normalize_for_diff(main_text)
    cross_norm = _normalize_for_diff(cross_text)
    matcher = difflib.SequenceMatcher(None, cross_norm, main_norm, autojunk=False)
    out: list[Divergence] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        cross_seg, main_seg = cross_norm[i1:i2], main_norm[j1:j2]
        if tag == "replace":
            if _norm_punct(cross_seg) == _norm_punct(main_seg):
                continue
        elif tag in ("insert", "delete"):
            if len(main_seg if tag == "insert" else cross_seg) < 2:
                continue
        else:  # equal
            continue
        start = max(0, j1 - _CONTEXT_CHARS)
        context = main_norm[start : j1 + _CONTEXT_CHARS]
        out.append(Divergence(main=main_seg, cross=cross_seg, context=context))
    return out


def build_report(
    divergences: list[Divergence],
    *,
    main_model: str,
    cross_model: str,
    audio_path: Optional[Path] = None,
) -> str:
    """把分歧列表渲染成 markdown 复核清单。

    O4 (2026-12-06 复盘): 实词分歧按 :func:`divergence_tier` 分两组 —
    高优先(任一侧多字/漏字)置顶详列, 单字同音(多为对照稿噪声)折叠在
    后, 只计数不逐条的虚词/语气词差异殿后。
    """
    content = [d for d in divergences if not _is_noise_divergence(d)]
    noise_count = len(divergences) - len(content)
    major = [d for d in content if divergence_tier(d) == "major"]
    minor = [d for d in content if divergence_tier(d) == "minor"]
    # 编号与 JSON payload 的 index 对齐: 按 content 原序全局编号
    index_of = {id(d): i for i, d in enumerate(content, 1)}
    lines = [
        "# 交叉校对报告",
        "",
        f"- **主稿模型**: {main_model}",
        f"- **对照稿模型**: {cross_model}(同一条音频独立重转)",
    ]
    if audio_path is not None:
        lines.append(f"- **音频**: `{audio_path}`")
    summary = (
        f"- **分歧点**: {len(divergences)} 处(实词 {len(content)} 处"
        f" = 高优先 {len(major)} / 单字低优先 {len(minor)}"
    )
    if noise_count:
        summary += f"; 虚词/语气词差异 {noise_count} 处只计数"
    summary += ")"
    lines += [
        summary,
        "",
        "> 分歧 ≠ 主稿有错: 对照稿只是另一个模型的独立识别结果。",
        "> 逐条听原视频裁决; 术语/专名以可查证来源为准。",
        "",
    ]
    if not content:
        if noise_count:
            lines.append(f"无实词分歧(仅虚词/语气词差异 {noise_count} 处), 无需人工比对。")
        else:
            lines.append("两稿实质内容一致(仅标点/分段差异), 无需人工比对。")
        return "\n".join(lines) + "\n"

    def _render_tier(items: list[Divergence]) -> list[str]:
        shown = items[:MAX_DIVERGENCES]
        out: list[str] = []
        for d in shown:
            idx = index_of[id(d)]
            out.append(f"### {idx}. 主稿「{d.main}」↔ 对照稿「{d.cross}」")
            out.append("")
            out.append(f"> …{d.context}…")
            out.append("")
        if len(items) > MAX_DIVERGENCES:
            out.append(
                f"(其余 {len(items) - MAX_DIVERGENCES} 处实词分歧略 —"
                " 完整清单含逐字原貌见同名 .crosscheck.json)"
            )
            out.append("")
        return out

    if major:
        lines.append(f"## 高优先实词分歧({len(major)} 处, 任一侧多字/漏字/长度不齐 — 优先逐条复核)")
        lines.append("")
        lines.extend(_render_tier(major))
    if minor:
        lines.append(f"## 单字同音分歧({len(minor)} 处, 低优先 — 多为对照稿同音噪声, 抽查即可)")
        lines.append("")
        lines.extend(_render_tier(minor))
    if noise_count:
        lines.append(f"## 虚词/语气词差异({noise_count} 处, 只计数不逐条)")
        lines.append("")
        lines.append(
            "的地得/吗呢啊吧/他她它 等单字差异大概率不改变语义, 无需逐条复核;"
            " 如需逐字原貌见 raw ASR 文件。"
        )
    return "\n".join(lines) + "\n"


def divergences_to_payload(
    divergences: list[Divergence],
    *,
    main_model: str,
    cross_model: str,
    audio_path: Optional[Path] = None,
) -> dict[str, Any]:
    """分歧清单的完整 JSON 载荷 — md 报告截断到 ``MAX_DIVERGENCES`` 处,
    JSON 不截断(含全部实词 + 虚词逐条), 供脚本化复核。

    (2026-10-02 复盘: 长视频 189 处实词分歧只列前 100, 后半段只能
    通读 raw 稿人工兜底 — 落一份完整机读清单。)
    """
    # 噪声判定先算一次: content/noise 计数与逐条 type 共用,
    # 谓词做正则替换, 避免每条分歧重复计算 3 次。
    noise_flags = [_is_noise_divergence(d) for d in divergences]
    tiers = [divergence_tier(d) for d in divergences]
    return {
        "main_model": main_model,
        "cross_model": cross_model,
        "audio": str(audio_path) if audio_path else None,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total": len(divergences),
        "content_count": sum(1 for flag in noise_flags if not flag),
        "noise_count": sum(noise_flags),
        "major_count": sum(1 for t in tiers if t == "major"),
        "minor_count": sum(1 for t in tiers if t == "minor"),
        "divergences": [
            {
                "index": i,
                "type": "noise" if flag else "content",
                "tier": tier,
                "main": d.main,
                "cross": d.cross,
                "context": d.context,
            }
            for i, (d, flag, tier) in enumerate(
                zip(divergences, noise_flags, tiers, strict=True), 1
            )
        ],
    }


def _build_prompt(
    source_kind: Optional[str],
    *,
    theme: Optional[str] = None,
    themes: Optional[list[str]] = None,
    vocab_nouns: Optional[list[str]] = None,
) -> Optional[str]:
    """复用 TranscribeStage 的领域模板 + 学习术语拼 prompt(与主稿一致)。

    ``theme`` (O7) / ``themes`` (② L2): 必须与主稿传同一题材列表,
    否则主稿/对照稿 prompt 不一致会制造伪分歧。
    """
    from types import SimpleNamespace

    try:
        from .pipeline_stages import TranscribeStage
    except Exception:
        return None
    try:
        # auto_prompt_for_source 只读 source.kind + theme; 传最小
        # duck-typed 桩避免为拼 prompt 构造完整 PipelineContext。
        stub = SimpleNamespace(
            source=None if source_kind is None else SimpleNamespace(kind=source_kind)
        )
        return TranscribeStage.auto_prompt_for_source(
            stub.source, theme=theme, themes=themes, vocab_nouns=vocab_nouns
        )
    except Exception:
        return None


def run_cross_check(pipeline: Any, result: Any, model: str) -> Optional[Path]:
    """对已完成的转录结果用 ``model`` 重转同一条音频, 写出交叉校对报告。

    Returns
    -------
    报告路径; 两模型相同时打印说明并返回 None(无对照价值)。
    失败时抛异常, 由 CLI 层捕获降级(不影响主稿交付)。
    """
    audio_path = getattr(result, "audio_path", None)
    if not audio_path:
        raise RuntimeError(t("XC_AUDIO_REQUIRED"))

    metadata = getattr(result, "metadata", None) or {}
    main_model = str(metadata.get("model") or getattr(result, "model", "") or "unknown")
    if model == main_model:
        print(t("XC_SAME_MODEL", model=model))
        return None

    import copy as _copy

    settings = _copy.copy(pipeline.settings)
    settings.model = model
    transcriber = pipeline._create_transcriber(settings, model=model)
    print(t("XC_RUNNING", engine=transcriber.name))
    # U1 (2026-12-06)/② L2 (2026-12-07): 主稿 metadata 落盘了解析后的题材
    # (列表), 对照稿优先复用同一列表(同源); metadata 缺失(旧稿件)时回退
    # settings 手动值。
    result_metadata = getattr(result, "metadata", None) or {}
    cross_themes: list[str] = list(result_metadata.get("prompt_themes") or [])
    if not cross_themes:
        single = result_metadata.get("prompt_theme") or getattr(
            getattr(pipeline, "settings", None), "prompt_theme", None
        )
        cross_themes = [single] if single else []
    cross_vocab: list[str] = list(result_metadata.get("vocab_nouns") or [])
    transcription = transcriber.transcribe(
        Path(audio_path),
        prompt=_build_prompt(
            getattr(result.source, "kind", None),
            themes=cross_themes,
            vocab_nouns=cross_vocab,
        ),
        progress=True,
        language=getattr(result, "language", None),
    )
    cross_text = (transcription.get("text") or "").strip()
    if not cross_text:
        raise RuntimeError(t("XC_EMPTY_RESULT"))

    divergences = diff_transcripts(result.text or "", cross_text)
    report = build_report(
        divergences,
        main_model=main_model,
        cross_model=model,
        audio_path=Path(audio_path),
    )
    report_path = Path(result.transcript_path).with_suffix(".crosscheck.md")
    report_path.write_text(report, encoding="utf-8")
    payload = divergences_to_payload(
        divergences,
        main_model=main_model,
        cross_model=model,
        audio_path=Path(audio_path),
    )
    json_path = report_path.with_name(report_path.stem + ".json")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    content_count = payload["content_count"]
    noise_count = payload["noise_count"]
    major_count = payload["major_count"]
    note = t("XC_NOTE_NOISE", noise_count=noise_count) if noise_count else ""
    if major_count:
        major_note = t("XC_NOTE_MAJOR", major_count=major_count)
        note = f"{major_note}{note}"
    print(
        t(
            "XC_DONE",
            count=content_count,
            note=note,
            name=report_path.name,
        )
    )
    return report_path
