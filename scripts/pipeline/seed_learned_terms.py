"""把人工核定的 ASR 修正表灌入 learn 术语库 (learned_terms.json)

用法:
    python scripts/pipeline/seed_learned_terms.py            # 幂等, 已存在则跳过
    python scripts/pipeline/seed_learned_terms.py --force    # 追加新词目/确认已有(不删已有, count 不膨胀)

效果:
- get_prompt_terms() 把正确词注入 Whisper initial_prompt (转录时防错)
- post_process_transcript(merge_learned=True) 事后自动替换 (兜底)

只收录"错误写法在汉语中不存在或在本领域必然错误"的高置信对;
像 分支/正经/本源/食物 这类真实词的语境级修正不放进来(有误伤风险)。
"""

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mediascribe.learn import (  # noqa: E402
    Correction,
    _load_db,
    _save_db,
    get_prompt_terms,
    learned_terms_path,
)

# ---------------------------------------------------------------------------
# 2026-12-09 方案 A: 词表数据迁至 mediascribe/terms/data/（manifest.json
# + works/*.json + general.json，一作品一文件，证据注释保留在 notes 字段）。
# 本脚本瘦身为灌库器: 读数据 -> 灌 learned_terms.json（--force 语义不变）。
# 新增/修改词表请编辑 mediascribe/terms/data/ 下的 JSON 数据文件。
# ---------------------------------------------------------------------------
from mediascribe.terms.loader import (  # noqa: E402
    load_contextual_terms,
    load_prompt_terms_by_theme,
    load_safe_terms,
)

SAFE_TERMS: list[tuple[str, str]] = load_safe_terms()
PROMPT_TERMS_BY_THEME: dict[str, list[str]] = load_prompt_terms_by_theme()
CONTEXTUAL_TERMS: dict[str, list[tuple[str, str]]] = load_contextual_terms()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="已存在时仍追加/确认")
    args = parser.parse_args()

    store = learned_terms_path()
    if store.exists() and not args.force:
        print(f"术语库已存在: {store}\n如需追加/确认请加 --force")
        return 0

    # 防呆 (10-03 复盘): 文件内重复对会让 test_seed_terms_are_wellformed 挂 CI,
    # 且并行会话共享本文件、各自追加无查重——回填前先在此处硬性拦截
    dupes = [k for k, v in Counter(SAFE_TERMS).items() if v > 1]
    if dupes:
        raise SystemExit(f"SAFE_TERMS 存在重复对, 请先查重再回填: {dupes}")
    for theme, terms in PROMPT_TERMS_BY_THEME.items():
        theme_dupes = [t for t, c in Counter(terms).items() if c > 1]
        if theme_dupes:
            raise SystemExit(f"PROMPT_TERMS_BY_THEME[{theme}] 存在重复词目: {theme_dupes}")

    db = _load_db()  # 复用 learn 的反序列化(dict -> Correction), 避免 --force 时 dict 崩溃

    # 幂等 upsert (2026-10-02 批四): 已存在的只 confirm, count 不膨胀 —
    # 旧实现每次 --force 走 add() 给旧词 count +1, 重播种 N 次膨胀到 N,
    # 挤掉新回填批次的注入名额(prompt 注入已改为 recency 优先, 见 learn.get_prompt_terms)
    added = 0
    confirmed = 0
    for wrong, right in SAFE_TERMS:
        if not wrong or not right:
            continue
        if db.has(wrong, right):
            db.confirm(wrong, right)
            confirmed += 1
        else:
            db.add(wrong, right)
            db.confirm(wrong, right)  # 人工核定, 直接确认
            added += 1

    # O7: prompt_only 题材专名 — 空 wrong + prompt_only 标记, 幂等按
    # (wrong="", right=词目) 键 upsert; 已存在的刷新 theme/prompt_only
    # 标记(容错手工改动), 不膨胀 count。
    prompt_added = 0
    for theme, terms in PROMPT_TERMS_BY_THEME.items():
        for term in terms:
            key = db._key("", term)
            existing = db.terms.get(key)
            if existing is None:
                db.terms[key] = Correction(
                    wrong="",
                    right=term,
                    count=1,
                    confirmed=True,
                    prompt_only=True,
                    theme=theme,
                )
                prompt_added += 1
            else:
                existing.prompt_only = True
                existing.theme = theme
                existing.confirmed = True

    # U2: contextual 条目 — 非 prompt_only + theme, 仅题材命中时替换
    contextual_added = 0
    for theme, pairs in CONTEXTUAL_TERMS.items():
        for wrong, right in pairs:
            key = db._key(wrong, right)
            existing = db.terms.get(key)
            if existing is None:
                db.terms[key] = Correction(
                    wrong=wrong,
                    right=right,
                    count=1,
                    confirmed=True,
                    theme=theme,
                )
                contextual_added += 1
            else:
                existing.theme = theme
                existing.prompt_only = False
                existing.confirmed = True

    _save_db(db)
    print(
        f"已灌入 {added} 条新术语 + {prompt_added} 条题材专名(prompt_only)"
        f" + {contextual_added} 条题材内替换(contextual),"
        f" 确认 {confirmed} 条已有术语 -> {store}"
    )

    # 2026-11-02: 落盘后跑卫生自检 (conflict/reverse/near_dup 等) —
    # SAFE_TERMS 重复对防呆只拦文件内重复, 拦不住与库内已有条目的冲突
    from mediascribe.learn import audit_terms

    findings = audit_terms()
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    if findings:
        print(f"\n术语库自检: {len(errors)} 错误 / {len(warnings)} 警告")
        for f in findings:
            print(f"  [{f.severity}] {f.kind}: {f.detail}")
        if errors:
            print("`learn audit` error 未清零, 请先处理再交付")
            return 1
    else:
        print("\n术语库自检: 通过")

    preview = get_prompt_terms()
    print(f"\nprompt 注入预览(无题材):\n  {preview[:180]}...")
    for theme in PROMPT_TERMS_BY_THEME:
        themed = get_prompt_terms(theme=theme)
        print(f"prompt 注入预览(theme={theme}):\n  {themed[:180]}...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
