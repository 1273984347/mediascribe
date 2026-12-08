"""一次性迁移工具: seed_learned_terms.py 字面量 → mediascribe/terms/data/ JSON。

背景 (2026-12-09 方案 A, 用户拍板): 词表数据从 983 行 seed 脚本迁至随包
分发的 JSON (manifest + works/*.json + general.json), 本脚本是那次迁移
的可重现工具 —— 也是"从旧版 seed 恢复/重新生成数据"的唯一路径。

用法:
    python scripts/tools/migrate_seed_to_terms_data.py
    # 逐目录断言转换结果与 seed 模块运行时值逐一相等, 不等即失败

支持的 seed 结构 (转换器实际处理过的全部形态, 缺一即断言失败):
- SAFE_TERMS = [...] / SAFE_TERMS += [...] 顶层块
- 程序展开变体循环: for _v in (...): SAFE_TERMS.append((_v, <常量>))
- PROMPT_TERMS_BY_THEME / CONTEXTUAL_TERMS 的 AnnAssign 字面量初值
- 同名字典的 Subscript 赋值/增量赋值 (须区分所属字典, 否则互相覆盖)
"""

import ast
import importlib.util
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "scripts" / "pipeline" / "seed_learned_terms.py"
DATA = Path(__file__).resolve().parents[2] / "mediascribe" / "terms" / "data"
LINES = SRC.read_text(encoding="utf-8").splitlines()

NL = chr(10)  # 写文件时的换行(避免源内反斜杠转义)


def comment_at(lines: list[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        line = lines[lineno - 1]
        if "#" in line:
            return line.split("#", 1)[1].strip()
    return ""


def pairs_from(elts):
    out, notes = [], {}
    for e in elts:
        w, r = e.elts[0].value, e.elts[1].value
        out.append([w, r])
        c = comment_at(LINES, e.lineno)
        if c:
            notes[w] = c
    return out, notes


def strings_from(elts):
    out, notes = [], {}
    for e in elts:
        out.append(e.value)
        c = comment_at(LINES, e.lineno)
        if c:
            notes[e.value] = c
    return out, notes


def list_dispatch(elts):
    if elts and isinstance(elts[0], ast.Tuple):
        return pairs_from(elts)
    return strings_from(elts)


def sub_name(t):
    return t.value.id if isinstance(t.value, ast.Name) else None


def safe_loop_pairs(node):
    if not (isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple) and len(node.body) == 1):
        return None
    b = node.body[0]
    if not (
        isinstance(b, ast.Expr)
        and isinstance(b.value, ast.Call)
        and isinstance(b.value.func, ast.Attribute)
        and b.value.func.attr == "append"
    ):
        return None
    tgt = b.value.func.value
    if not (isinstance(tgt, ast.Name) and tgt.id == "SAFE_TERMS" and len(b.value.args) == 1):
        return None
    tup = b.value.args[0]
    if not (
        isinstance(tup, ast.Tuple)
        and len(tup.elts) == 2
        and isinstance(tup.elts[0], ast.Name)
        and isinstance(tup.elts[1], ast.Constant)
    ):
        return None
    if node.target.id != tup.elts[0].id:
        return None
    return [(e.value, tup.elts[1].value) for e in node.iter.elts]


def main() -> int:
    tree = ast.parse(SRC.read_text(encoding="utf-8"))

    safe_terms, safe_notes = [], {}
    prompt, prompt_notes = {}, {}
    ctx, ctx_notes = {}, {}
    theme_desc = {}

    for node in tree.body:
        lp = safe_loop_pairs(node)
        if lp is not None:
            for w, right in lp:
                safe_terms.append([w, right])
            continue
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SAFE_TERMS":
            p, n = pairs_from(node.value.elts)
            safe_terms += p
            safe_notes.update(n)
        elif isinstance(node, ast.AugAssign) and node.target.id == "SAFE_TERMS":
            p, n = pairs_from(node.value.elts)
            safe_terms += p
            safe_notes.update(n)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            t = node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
            if (
                isinstance(t, ast.Name)
                and t.id == "PROMPT_TERMS_BY_THEME"
                and isinstance(node.value, ast.Dict)
            ):
                for k, v in zip(node.value.keys, node.value.values, strict=True):
                    prompt[k.value], prompt_notes[k.value] = list_dispatch(v.elts)
            elif (
                isinstance(t, ast.Name)
                and t.id == "CONTEXTUAL_TERMS"
                and isinstance(node.value, ast.Dict)
            ):
                for k, v in zip(node.value.keys, node.value.values, strict=True):
                    ctx[k.value], ctx_notes[k.value] = list_dispatch(v.elts)
            elif isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant):
                theme = t.slice.value
                owner = sub_name(t)
                c = comment_at(LINES, node.lineno - 1)
                if c:
                    theme_desc.setdefault(owner or theme, c)
                if owner == "PROMPT_TERMS_BY_THEME":
                    prompt[theme], prompt_notes[theme] = list_dispatch(node.value.elts)
                elif owner == "CONTEXTUAL_TERMS":
                    ctx[theme], ctx_notes[theme] = list_dispatch(node.value.elts)
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Subscript)
            and isinstance(node.target.slice, ast.Constant)
        ):
            theme = node.target.slice.value
            owner = sub_name(node.target)
            if owner == "PROMPT_TERMS_BY_THEME":
                prompt[theme], prompt_notes[theme] = list_dispatch(node.value.elts)
            elif owner == "CONTEXTUAL_TERMS":
                p, n = list_dispatch(node.value.elts)
                ctx.setdefault(theme, []).extend(p)
                ctx_notes.setdefault(theme, {}).update(n)

    spec = importlib.util.spec_from_file_location("seed_migrate_src", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["seed_migrate_src"] = mod
    spec.loader.exec_module(mod)

    if not safe_terms and not prompt:
        # seed 已是装载器形态(方案 A 迁移后): 数据文件即为真源, 幂等通过
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from mediascribe.terms.loader import load_safe_terms

        got = load_safe_terms()
        assert len(got) > 0, "数据文件读取失败"
        print(f"seed 已是装载器形态(无字面量可迁); 数据文件在位: SAFE {len(got)} 对")
        return 0

    assert [tuple(p) for p in safe_terms] == [tuple(p) for p in mod.SAFE_TERMS], "SAFE mismatch"
    assert set(prompt) == set(mod.PROMPT_TERMS_BY_THEME)
    for t in prompt:
        assert prompt[t] == mod.PROMPT_TERMS_BY_THEME[t], f"prompt {t} mismatch"
    for t in ctx:
        assert [tuple(p) for p in ctx[t]] == [tuple(p) for p in mod.CONTEXTUAL_TERMS[t]], (
            f"ctx {t} mismatch"
        )
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from mediascribe.learn import THEME_KEYWORDS

    assert set(THEME_KEYWORDS) == set(prompt)
    print(
        f"AST == module 完全相等: SAFE {len(safe_terms)} | prompt themes {len(prompt)} | ctx themes {len(ctx)}"
    )

    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "works").mkdir(exist_ok=True)
    catalogs = {"general": {"path": "general.json", "level": "general"}}
    general = {
        "id": "general",
        "level": "general",
        "description": "全局 SAFE 替换对（错误写法在汉语中不存在或必然错误）",
        "safe_terms": safe_terms,
        "notes": safe_notes,
    }
    (DATA / "general.json").write_text(
        json.dumps(general, ensure_ascii=False, indent=2) + NL, encoding="utf-8"
    )
    for theme in THEME_KEYWORDS:
        cat = {
            "id": theme,
            "level": "work",
            "keywords": list(THEME_KEYWORDS[theme]),
            "prompt_terms": prompt[theme],
            "contextual": ctx.get(theme, []),
            "notes": {**prompt_notes.get(theme, {}), **ctx_notes.get(theme, {})},
        }
        if theme in theme_desc:
            cat["description"] = theme_desc[theme]
        (DATA / "works" / f"{theme}.json").write_text(
            json.dumps(cat, ensure_ascii=False, indent=2) + NL, encoding="utf-8"
        )
        catalogs[theme] = {"path": f"works/{theme}.json", "level": "work"}
    (DATA / "manifest.json").write_text(
        json.dumps({"version": "1", "catalogs": catalogs}, ensure_ascii=False, indent=2) + NL,
        encoding="utf-8",
    )
    print(f"data files written: {len(catalogs)} catalogs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
