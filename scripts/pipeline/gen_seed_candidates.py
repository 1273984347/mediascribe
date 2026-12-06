"""审校稿 canon 修正表 → seed 待粘片段 (W4, 2026-12-06)

用法:
    python scripts/pipeline/gen_seed_candidates.py <审校稿.md> --theme xiyou
    python scripts/pipeline/gen_seed_candidates.py <审校稿.md> --theme xiyou --out cands.md

动机:
    prompt_only 新专名（题材专名，无稳定错误写法可枚举，如「李艮」「揭谛」）
    走不了 U3 保守闸——learn_from_edit_triaged 的准入条件是 right 命中库内
    已知词表，而新专名的 right 恰恰不在库内，必进 pending。本脚本把审校稿
    「审校说明」的修正表解析成 seed 待粘片段，题材审校后的词表扩充变成
    机械动作（人工核定后粘贴入库）。

约定:
    - 审校说明中的修正表为 4 列 markdown 表格（位置 | 原稿 | 修正 | 依据），
      修正列允许 ``**加粗**``；
    - 只解析含「修正」+「原稿」表头的表格，分隔行/表头/表格外正文忽略；
    - 表格按其上方小节标题分流：canon 专名 → ``PROMPT_TERMS_BY_THEME``
      prompt_only 待粘行；同音/惯用语 → ``SAFE_TERMS`` 替换对待粘行；
    - right/pair 已存在于术语库的候选自动跳过并注明。
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mediascribe.learn import _load_db  # noqa: E402


def _strip_markdown(cell: str) -> str:
    """去加粗/行内代码标记与首尾空白。"""
    return str(cell or "").replace("**", "").replace("`", "").strip()


def _section_kind(bold_line: str) -> str:
    """从小节标题分流候选种类。"""
    if "canon" in bold_line or "专名" in bold_line:
        return "canon"
    return "homophone"


def extract_candidates(md_text: str) -> list[tuple[str, str, str, str]]:
    """解析审校稿修正表，返回候选 ``(wrong, right, basis, kind)``。

    kind: ``"canon"``（专名 → prompt_only 待粘行）或 ``"homophone"``
    （同音/惯用语 → SAFE_TERMS 替换对待粘行），由修正表上方最近的小节
    标题（``**一、…**`` 类加粗行）分流。只认含「修正」+「原稿」表头的
    markdown 表格；表格外正文、分隔行、表头行忽略。

    (2026-12-06 郭芙场实录) 列位**按表头映射**而非写死下标——修正表存在
    多种布局（位置|原稿|修正|依据 / 原稿|修正|处数|依据 / 原稿|修正|依据），
    写死下标会把「处数」列当 right 生成垃圾候选。basis 列缺失时取空串。
    """
    candidates: list[tuple[str, str, str, str]] = []
    in_table = False
    section = ""
    col: dict[str, int] = {}
    for line in md_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("**") and stripped.endswith("**") and len(stripped) > 4:
            section = stripped.strip("*").strip()
            in_table = False
            continue
        if not stripped.startswith("|"):
            in_table = False
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if all(set(c) <= {"-", ":", " "} for c in cells if c) and any("-" in c for c in cells):
            continue  # 分隔行 |---|---|
        if "修正" in "".join(cells) and "原稿" in "".join(cells):
            in_table = True  # 表头行: 按表头文本映射列位
            col = {}
            for i, c in enumerate(cells):
                if "原稿" in c:
                    col["wrong"] = i
                elif "修正" in c:
                    col["right"] = i
                elif "依据" in c:
                    col["basis"] = i
            continue
        if not in_table or "wrong" not in col or "right" not in col:
            continue
        if len(cells) <= max(col.get("wrong", 0), col.get("right", 0)):
            continue
        wrong = _strip_markdown(cells[col["wrong"]])
        right = _strip_markdown(cells[col["right"]])
        basis = (
            _strip_markdown(cells[col["basis"]])
            if "basis" in col and col["basis"] < len(cells)
            else ""
        )
        if wrong and right and wrong != right:
            candidates.append((wrong, right, basis, _section_kind(section)))
    return candidates


def render_fragment(
    candidates: list[tuple[str, str, str, str]],
    *,
    theme: str,
    known_rights: set[str],
    known_pairs: set[tuple[str, str]],
    source: str = "",
) -> str:
    """渲染 seed 待粘片段。

    - canon 候选 → ``PROMPT_TERMS_BY_THEME`` prompt_only 行（right 已知跳过）;
    - homophone 候选 → ``SAFE_TERMS`` 替换对行（pair 已知跳过）。
    """
    header = [
        f"# seed 候选片段 — 主题: {theme}",
        f"# 来源: {source or '(未标注)'}",
    ]
    fresh_prompt = [
        (w, r, b) for w, r, b, k in candidates if k == "canon" and r not in known_rights
    ]
    fresh_pairs = [
        (w, r, b) for w, r, b, k in candidates if k == "homophone" and (w, r) not in known_pairs
    ]
    skipped = len(candidates) - len(fresh_prompt) - len(fresh_pairs)
    if skipped:
        header.append(f"# 跳过 {skipped} 条（词目/替换对已在术语库）")
    if not fresh_prompt and not fresh_pairs:
        header.append("# 无候选需要入库。")
        return "\n".join(header) + "\n"
    howto = [
        "# 人工核定后粘贴进 scripts/pipeline/seed_learned_terms.py, 然后跑:",
        "#   python scripts/pipeline/seed_learned_terms.py --force  (自检必须通过)",
        "#   python -m pytest tests/test_detect_repeated_pairs.py tests/test_terms_audit.py -q",
        "",
    ]
    lines: list[str] = []
    if fresh_prompt:
        lines += [
            f"# --- canon 专名（人工核定后粘进 PROMPT_TERMS_BY_THEME['{theme}'] 列表）---",
            f"# 来源: {source or '(未标注)'}",
            "",
        ]
        for wrong, right, basis in fresh_prompt:
            basis_note = f" — {basis}" if basis else ""
            lines.append(f'    "{right}",  # 误识"{wrong}"{basis_note}')
        lines.append("")
    if fresh_pairs:
        lines += [
            "# --- 同音/惯用语替换对（人工核定后粘进 SAFE_TERMS 列表）---",
            "",
        ]
        for wrong, right, basis in fresh_pairs:
            basis_note = f"  # {basis}" if basis else ""
            lines.append(f'    ("{wrong}", "{right}"),{basis_note}')
        lines.append("")
    return "\n".join(header + howto) + "\n" + "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审校稿 canon 修正表 → seed 待粘片段 (W4)")
    parser.add_argument("review_md", help="审校稿 .md 路径（含审校说明修正表）")
    parser.add_argument("--theme", required=True, help="题材名（如 xiyou / fengshen）")
    parser.add_argument("--out", type=Path, default=None, help="输出文件（默认 stdout）")
    parser.add_argument("--db", type=Path, default=None, help="术语库路径（默认标准位置）")
    args = parser.parse_args(argv)

    review = Path(args.review_md)
    if not review.exists():
        print(f"审校稿不存在: {review}")
        return 1

    candidates = extract_candidates(review.read_text(encoding="utf-8"))
    db = _load_db(args.db)
    known = {c.right for c in db.terms.values()}
    pairs = {(c.wrong, c.right) for c in db.terms.values()}
    fragment = render_fragment(
        candidates,
        theme=args.theme,
        known_rights=known,
        known_pairs=pairs,
        source=review.name,
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(fragment, encoding="utf-8")
        print(f"候选片段已写入: {args.out}")
    else:
        print(fragment)
    return 0


if __name__ == "__main__":
    sys.exit(main())
