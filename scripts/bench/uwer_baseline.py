"""U-WER baseline harness — measure ASR pollution from term-section injection.

优先级方案 P2（2026-12-08 拍板执行）: 量测「注入术语段对与术语无关音频的
拖累」。任何注入策略（门控/检索/裁决）只要让 U-WER 上升就不能默认开启 —
本 harness 给出那个"不能变差"的否决性数字。

设计
----
同一条音频 × 4 种 prompt 配置（large-v3 / cuda / 产品同款解码参数
vad_filter=True + beam_size=5 + zh 简体引导 prompt 分层）:

  none      纯 ASR 地板（仅产品默认的简体引导句, 无任何术语段）
  all       模拟门控前"全量注入": 通用词 + 全部题材词表（预算钳制内）
  correct   现行门控行为: 通用词 + 音频真实题材的词表
  mismatch  错配题材注入: 通用词 + 与内容无关的题材词表（污染探针）

每组输出 vs 人工审校参考稿的 CER（字符级, 去标点空白）与组间差值;
绝对 CER 含审校稿改写带来的地板, **配置间差值**才是注入污染的量度。

用法
----
  python scripts/bench/uwer_baseline.py --audio <wav> --reference <md/txt> \
      [--themes-correct shendiao] [--themes-mismatch xiyou] [--model large-v3]

依赖: faster-whisper（产品同款）; pypinyin 无关。仅标准库 + faster_whisper。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 本机直连 HF 常见 SSL 失败; 模型应已由正常 mediascribe 使用缓存到本地,
# 离线模式直接读缓存（首次使用请先跑一次 `python -m mediascribe doctor`
# / 任一转录以落缓存）。
os.environ.setdefault("HF_HUB_OFFLINE", "1")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from mediascribe.learn import THEME_KEYWORDS, get_prompt_terms  # noqa: E402
from mediascribe.zh_normalize import simplified_initial_prompt  # noqa: E402

# 产品同款: douyin/bilibili 域模板（与 TranscribeStage.auto_prompt_for_source 一致）
try:
    from mediascribe.post_process import get_prompt_template
except Exception:  # pragma: no cover
    get_prompt_template = None

_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def build_prompt(config: str, themes_correct: str, themes_mismatch: str) -> str | None:
    """按配置组装 prompt — 分层与产品 auto_prompt_for_source 一致。"""
    parts: list[str] = []
    if get_prompt_template is not None:
        base = get_prompt_template("education")
        if base:
            parts.append(base)
    if config == "none":
        learned = ""
    elif config == "all":
        learned = get_prompt_terms(themes=sorted(THEME_KEYWORDS))
    elif config == "correct":
        learned = get_prompt_terms(themes=[themes_correct])
    elif config == "mismatch":
        learned = get_prompt_terms(themes=[themes_mismatch])
    else:  # pragma: no cover
        raise ValueError(config)
    if learned:
        parts.append(learned)
    # 产品分层: 无显式 prompt 时 zh 任务仍有简体引导句（zh_normalize 层1）
    return simplified_initial_prompt(" ".join(parts) if parts else None, "zh")


def load_reference(path: Path) -> str:
    """审校稿/纯文本 → 参考正文字符串。

    审校稿取「## 转录内容（审校版）」到「### 审校说明」之间, 去 speaker
    标签/标题/markdown 符号; 再统一去标点空白留 CJK+字母数字。
    """
    text = path.read_text(encoding="utf-8")
    if "## 转录内容" in text:
        text = text.split("## 转录内容", 1)[1]
        for stop in ("### 审校说明", "## "):
            if stop in text:
                text = text.split(stop, 1)[0]
    text = re.sub(r"^\s*#+.*$", "", text, flags=re.M)  # 标题行
    text = re.sub(r"^\s*\*\*[^*]{1,20}\*\*[：:]", "", text, flags=re.M)  # speaker 标签
    text = text.replace("*", "").replace("`", "")
    return normalize(text)


def normalize(s: str) -> str:
    """CER 归一: 去标点/空白, 保留 CJK+字母数字, 小写。"""
    return _STRIP_RE.sub("", s).lower()


def cer(hyp: str, ref: str) -> float:
    """字符级 Levenshtein CER（len(ref) 归一）。"""
    h, r = normalize(hyp), normalize(ref)
    if not r:
        raise ValueError("empty reference")
    prev = list(range(len(r) + 1))
    for i, ch in enumerate(h):
        curr = [i + 1]
        for j, rc in enumerate(r):
            curr.append(prev[j] if ch == rc else 1 + min(prev[j], prev[j + 1], curr[j]))
        prev = curr
    return prev[-1] / len(r)


def join_segments(segments) -> str:
    return "".join(seg.text for seg in segments)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--audio", required=True, help="音频/视频文件（wav/mp3/m4a）")
    ap.add_argument("--reference", required=True, help="人工审校参考稿（md 或 txt）")
    ap.add_argument("--model", default="large-v3")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--language", default="zh")
    ap.add_argument("--themes-correct", default="shendiao", help="与音频内容匹配的题材")
    ap.add_argument("--themes-mismatch", default="xiyou", help="与音频内容无关的题材（污染探针）")
    ap.add_argument("--json-out", default="", help="结果 JSON 落盘路径（可选）")
    args = ap.parse_args()

    audio, ref_path = Path(args.audio), Path(args.reference)
    if not audio.exists():
        print(f"audio not found: {audio}")
        return 2
    reference = load_reference(ref_path)
    print(f"参考正文归一后 {len(reference)} 字符")

    from faster_whisper import WhisperModel

    # cuda→float16（产品同款）; cpu→int8（CPU 后端不支持高效 float16）
    compute_type = "int8" if args.device == "cpu" else "float16"
    model = WhisperModel(args.model, device=args.device, compute_type=compute_type)
    results: dict[str, dict] = {}
    for config in ("none", "all", "correct", "mismatch"):
        prompt = build_prompt(config, args.themes_correct, args.themes_mismatch)
        t0 = time.time()
        segments, info = model.transcribe(
            str(audio),
            language=args.language,
            initial_prompt=prompt,
            vad_filter=True,
            beam_size=5,
        )
        hyp = join_segments(list(segments))
        elapsed = time.time() - t0
        score = cer(hyp, reference)
        results[config] = {
            "prompt_chars": len(prompt or ""),
            "prompt_head": (prompt or "")[:80],
            "cer": round(score, 5),
            "hyp_chars": len(normalize(hyp)),
            "elapsed_s": round(elapsed, 1),
        }
        print(
            f"[{config:>8}] prompt {len(prompt or ''):>3} 字符  CER {score:.4f}  ({elapsed:.0f}s)"
        )

    base = results["none"]["cer"]
    for config in ("all", "correct", "mismatch"):
        d = results[config]["cer"] - base
        results[config]["delta_vs_none_pp"] = round((d) * 100, 3)
        print(f"Δ {config:>8} vs none: {d * 100:+.2f} pp")

    out = {
        "audio": str(audio),
        "reference": str(ref_path),
        "model": args.model,
        "themes_correct": args.themes_correct,
        "themes_mismatch": args.themes_mismatch,
        "results": results,
    }
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"JSON → {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
