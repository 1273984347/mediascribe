"""语音键纠错器评估 — 对已交付审校稿回放 (路径二 U-WER 红线, 2026-12-07)

用法:
    python scripts/pipeline/eval_phonetic_correct.py <raw主稿.md> <审校稿.md> --theme <题材>

方法:
    对 raw 主稿正文跑语音纠错器（词表 = 指定题材的 prompt_only 词目）,
    把每条提议与人工审校结果对表:
      - 同意 (agree):    人工也把该处改成了词目（fix.old 不在审校稿 /
                         fix.new 在审校稿）
      - 反对 (disagree): 人工保留了原样（fix.old 仍在审校稿）——
                         即**误报**（近似 U-WER 恶化的最小单元）
      - 无法判定 (unknown): 人工改动方式不同（上下文重写等）
    输出 precision 代理 = agree / (agree + disagree)。
    红线: precision < 0.9 的题材不要默认启用。
"""

import argparse
import difflib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mediascribe.learn import _load_db  # noqa: E402
from mediascribe.phonetic_correct import phonetic_correct  # noqa: E402
from mediascribe.verify import extract_transcript_body  # noqa: E402


def theme_vocab(theme: str, db_path: Path | None = None) -> list[str]:
    db = _load_db(db_path)
    return [c.right for c in db.terms.values() if c.prompt_only and c.theme == theme and c.right]


def classify_fixes(
    raw_body: str, reviewed_body: str, fixes: list
) -> tuple[int, int, int, list[str]]:
    agree = disagree = unknown = 0
    details: list[str] = []
    reviewed_norm = reviewed_body.replace("\n", "")
    for fix in fixes:
        old_in_reviewed = fix.old in reviewed_norm
        new_in_reviewed = fix.new in reviewed_norm
        if new_in_reviewed and not old_in_reviewed:
            agree += 1
            details.append(f"  [agree] {fix.old} → {fix.new}")
        elif old_in_reviewed:
            disagree += 1
            details.append(f"  [disagree/误报] {fix.old} → {fix.new} (人工保留了原样)")
        else:
            unknown += 1
            details.append(f"  [unknown] {fix.old} → {fix.new} (人工上下文重写)")
    return agree, disagree, unknown, details


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="语音纠错器评估 (对已交付审校稿回放)")
    parser.add_argument("raw_md", help="raw 主稿 .md")
    parser.add_argument("reviewed_md", help="人工审校稿 .md")
    parser.add_argument("--theme", required=True, help="题材名（词表取自术语库）")
    parser.add_argument("--db", type=Path, default=None, help="术语库路径（默认标准位置）")
    parser.add_argument("--min-len", type=int, default=2)
    args = parser.parse_args(argv)

    raw = Path(args.raw_md).read_text(encoding="utf-8")
    reviewed = Path(args.reviewed_md).read_text(encoding="utf-8")
    raw_body = extract_transcript_body(raw)
    reviewed_body = extract_transcript_body(reviewed)

    vocab = theme_vocab(args.theme, args.db)
    if not vocab:
        print(f"题材 {args.theme} 无词表词目")
        return 1
    corrected, fixes = phonetic_correct(raw_body, vocab, min_len=args.min_len)

    agree, disagree, unknown, details = classify_fixes(raw_body, reviewed_body, fixes)
    total = agree + disagree
    precision = agree / total if total else float("nan")
    print(f"题材: {args.theme}  词表: {len(vocab)} 词目")
    print(f"提议: {len(fixes)} 条 = 同意 {agree} / 误报 {disagree} / 未知 {unknown}")
    if total:
        print(f"precision 代理: {precision:.2f}  （红线 0.90, 低于则不默认启用）")
    if details:
        print("\n".join(details))

    # 与人工审校稿的整体差异收敛量（corrected → reviewed 应比 raw → reviewed 更近）
    def _diff_chars(a: str, b: str) -> int:
        return sum(
            (op[2] - op[1]) + (op[4] - op[3])
            for op in difflib.SequenceMatcher(None, a, b).get_opcodes()
            if op[0] != "equal"
        )

    raw_dist = _diff_chars(raw_body, reviewed_body)
    corr_dist = _diff_chars(corrected, reviewed_body)
    print(f"\n与审校稿差异字符量: raw={raw_dist} → corrected={corr_dist}（负改善为正收益）")
    verdict = "建议默认启用" if (total == 0 or precision >= 0.9) else "不要默认启用（opt-in）"
    print(f"结论: {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
