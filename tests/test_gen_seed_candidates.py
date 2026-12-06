"""W4 (2026-12-06 复盘): gen_seed_candidates — 审校稿 canon 修正表 →
seed 待粘片段。

背景: prompt_only 新专名（题材专名，无稳定错误写法可枚举）走不了
U3 保守闸——learn_from_edit_triaged 的准入条件是 right 命中库内已知
词表，而新专名的 right 恰恰不在库内，必进 pending。本脚本把审校稿
「审校说明」里的修正表解析成 seed 待粘片段（人工核定后入库），
让题材审校后的词表扩充变成机械动作。
"""

import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _load_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "pipeline" / "gen_seed_candidates.py"
    spec = importlib.util.spec_from_file_location("gen_seed_candidates", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_REVIEW_MD = """# 转录稿（人工审校版）

## 转录内容

正文不解析。三打白骨精 | 这行不是表格。

### 审校说明（修正要点与存疑项）

**一、同音/惯用语修正（高置信）**

| 位置 | 原稿 | 修正 | 依据 |
|---|---|---|---|
| 01:46 | 傻不愣灯 | **傻不愣登** | 惯用语正字 |
| 05:03 | 消无忘之灾 | **消无妄之灾** | 成语 |

**二、canon 修正（可查证来源）**

| 位置 | 原稿 | 修正 | 依据 |
|---|---|---|---|
| 03:59 | 五方接地 | **五方揭谛** | 《西游记》护法神团固定名目 |
| 04:00 | 四支弓槽 | **四值功曹** | 同上 |
| 06:15 | 金池大棚 | **金池长老** | 观音院金池长老 |

存疑项（保留原音）：颈不错 / 刀毙刀。
"""


class TestExtractCandidates:
    def test_parses_correction_tables_with_section_kind(self):
        mod = _load_module()
        cands = mod.extract_candidates(_REVIEW_MD)
        by_right = {r: (w, k) for w, r, _, k in cands}
        # 同音/惯用语表 → homophone；canon 表 → canon（小节标题分流）
        assert by_right["傻不愣登"] == ("傻不愣灯", "homophone")
        assert by_right["消无妄之灾"][1] == "homophone"
        assert by_right["五方揭谛"] == ("五方接地", "canon")
        assert by_right["金池长老"][1] == "canon"
        # 依据列保留（供人工核定参考）
        basis = {r: b for w, r, b, _ in cands}
        assert "护法神团" in basis["五方揭谛"]

    def test_ignores_non_table_lines_and_separators(self):
        mod = _load_module()
        cands = mod.extract_candidates(_REVIEW_MD)
        # 表格外正文/存疑行/分隔行不进候选
        assert all("白骨精" not in w for w, _, _, _ in cands)
        assert all("---" not in w for w, _, _, _ in cands)
        assert len(cands) == 5


class TestRenderFragment:
    def test_renders_two_mechanisms_and_skips_known(self):
        mod = _load_module()
        cands = mod.extract_candidates(_REVIEW_MD)
        fragment = mod.render_fragment(
            cands,
            theme="xiyou",
            known_rights={"五方揭谛"},  # canon 词目已在库 → 跳过
            known_pairs={("傻不愣灯", "傻不愣登")},  # homophone 对已在库 → 跳过
        )
        # canon → prompt_only 粘贴行
        assert "PROMPT_TERMS_BY_THEME" in fragment
        assert '"金池长老",  # 误识"金池大棚"' in fragment
        assert '"五方揭谛",' not in fragment  # 已在库, 不重复生成
        # homophone → SAFE_TERMS 替换对待粘行
        assert '("消无忘之灾", "消无妄之灾"),' in fragment
        assert '("傻不愣灯", "傻不愣登"),' not in fragment  # 已在库
        assert "跳过 2 条" in fragment

    def test_empty_candidates_message(self):
        mod = _load_module()
        fragment = mod.render_fragment([], theme="xiyou", known_rights=set(), known_pairs=set())
        assert "无候选" in fragment


class TestMain:
    def test_main_writes_out_file(self, tmp_path, capsys):
        mod = _load_module()
        review = tmp_path / "review.md"
        review.write_text(_REVIEW_MD, encoding="utf-8")
        out = tmp_path / "candidates.md"
        empty_db = tmp_path / "terms.json"  # 不存在 → 空库, 密封不依赖本机
        rc = mod.main([str(review), "--theme", "xiyou", "--out", str(out), "--db", str(empty_db)])
        assert rc == 0
        text = out.read_text(encoding="utf-8")
        assert "五方揭谛" in text
        assert '("傻不愣灯", "傻不愣登"),' in text
        assert "xiyou" in text

    def test_main_missing_file_errors(self, capsys):
        mod = _load_module()
        rc = mod.main(["does-not-exist.md", "--theme", "xiyou"])
        assert rc == 1


# ---------------------------------------------------------------------------
# (2026-12-06 郭芙场实录) 列布局鲁棒性: 审校稿修正表存在多种列布局
# （带位置列 4 列 / 无位置列 4 列 / 3 列），解析必须按表头映射列位，
# 不能写死下标——否则处数列会被当成 right 生成垃圾候选（实录实锤）。
# ---------------------------------------------------------------------------

_LAYOUT_DOCS = [
    # 布局 A: 位置|原稿|修正|依据 (唐僧场格式)
    (
        "| 位置 | 原稿 | 修正 | 依据 |\n|---|---|---|---|\n| 03:59 | 五方接地 | **五方揭谛** | 护法神团 |\n",
        ("五方接地", "五方揭谛", "护法神团"),
    ),
    # 布局 B: 原稿|修正|处数|依据 (郭芙场 canon 表)
    (
        "| 原稿 | 修正 | 处数 | 依据 |\n|---|---|---|---|\n| 郭福 | **郭芙** | 多处 | 神雕郭芙 |\n",
        ("郭福", "郭芙", "神雕郭芙"),
    ),
    # 布局 C: 原稿|修正|依据 (郭芙场同音表 3 列)
    (
        "| 原稿 | 修正 | 依据 |\n|---|---|---|\n| 这一保 | **这一宝** | 押宝语境 |\n",
        ("这一保", "这一宝", "押宝语境"),
    ),
]


@pytest.mark.parametrize("table,expected", _LAYOUT_DOCS, ids=["A-pos", "B-count", "C-3col"])
def test_extract_candidates_robust_to_column_layouts(table, expected):
    md = f"### 审校说明\n\n**一、canon 专名修正**\n\n{table}\n"
    mod = _load_module()
    cands = mod.extract_candidates(md)
    assert len(cands) == 1
    wrong, right, basis, kind = cands[0]
    assert (wrong, right) == (expected[0], expected[1])
    assert expected[2] in basis
    assert kind == "canon"
