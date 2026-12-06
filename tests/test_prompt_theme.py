"""O7 (2026-12-06, 用户已拍板): 题材化 initial_prompt 最小实现。

封神/哪吒题材专名(李艮/九湾河/文殊广法天尊…)以 ``prompt_only`` 术语
入库, 只在 ``--prompt-theme`` 命中题材时注入 initial_prompt:

- ``prompt_only`` 条目**不参与** post_process 替换(prompt 注入防错
  足够, 且专名没有稳定的 ASR 错误写法, 全局替换有误伤风险 —
  同集实录的「李根→李艮」就是反例);
- theme 不匹配时不注入, 不挤占其他题材的注入名额(recency 优先
  + 40 条上限, 见 ``learn.get_prompt_terms``);
- 旧版 JSON(无 theme/prompt_only 字段)必须照常加载(向后兼容)。
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mediascribe.learn  # noqa: F401 -- 确保子模块已加载进 sys.modules
from mediascribe.config import Settings
from mediascribe.cross_check import _build_prompt
from mediascribe.learn import (
    THEME_KEYWORDS,
    Correction,
    LearnedTermsDB,
    _load_db,
    _save_db,
    get_learned_terms,
    get_prompt_terms,
)
from mediascribe.pipeline_stages import TranscribeStage

# 包 __init__ 把 learn 函数重导出到包属性上(遮蔽同名子模块),
# monkeypatch 目标必须取 sys.modules 里真正的模块对象
learn_module = sys.modules["mediascribe.learn"]


# ---------------------------------------------------------------------------
# learn 层: prompt_only 条目的注入/替换隔离 + 向后兼容
# ---------------------------------------------------------------------------


def _seed_store(tmp_path: Path) -> Path:
    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    regular = Correction(wrong="马元", right="马原", count=1, confirmed=True)
    db.terms[db._key("马元", "马原")] = regular
    prompt_only = Correction(
        wrong="", right="李艮", count=1, confirmed=True, prompt_only=True, theme="fengshen"
    )
    db.terms[db._key("", "李艮")] = prompt_only
    _save_db(db, store)
    return store


def test_prompt_only_not_in_replacement_map(tmp_path):
    store = _seed_store(tmp_path)
    assert get_learned_terms(path=store) == {"马元": "马原"}


def test_prompt_only_injected_only_with_matching_theme(tmp_path):
    store = _seed_store(tmp_path)
    assert "李艮" in get_prompt_terms(path=store, theme="fengshen")
    assert "李艮" not in get_prompt_terms(path=store)
    assert "李艮" not in get_prompt_terms(path=store, theme="kaoyan")
    # 普通条目不受 theme 过滤影响
    assert "马原" in get_prompt_terms(path=store, theme="kaoyan")


def test_old_json_without_new_fields_loads(tmp_path):
    store = tmp_path / "terms.json"
    store.write_text(
        json.dumps(
            {
                "version": 2,
                "terms": {
                    "k": {
                        "wrong": "获取病",
                        "right": "霍去病",
                        "count": 1,
                        "confirmed": True,
                        "contexts": [],
                        "source": "",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db = _load_db(store)
    assert db.get_active_terms() == {"获取病": "霍去病"}


def test_audit_ignores_prompt_only_entries(tmp_path):
    """prompt_only 共享 wrong="" 约定, 不得触发 conflict 误报(O7)。"""
    from mediascribe.learn import audit_terms

    store = tmp_path / "terms.json"
    db = LearnedTermsDB()
    for term in ("李艮", "敖丙", "九湾河"):
        c = Correction(
            wrong="", right=term, count=1, confirmed=True, prompt_only=True, theme="fengshen"
        )
        db.terms[db._key("", term)] = c
    _save_db(db, store)
    assert audit_terms(store) == []


def test_theme_keywords_include_fengshen():
    # 题材关键字表是后续标题自动检测的地基; fengshen 是第一个题材
    assert "fengshen" in THEME_KEYWORDS
    kw = THEME_KEYWORDS["fengshen"]
    assert any("哪吒" in k or "封神" in k for k in kw)


# ---------------------------------------------------------------------------
# 管线/交叉校对链路: theme 透传
# ---------------------------------------------------------------------------


def test_auto_prompt_for_source_passes_theme(monkeypatch):
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None):
        captured["theme"] = theme
        if theme == "fengshen":
            return "视频中可能涉及以下专有名词：李艮"
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    source = SimpleNamespace(kind="douyin")
    out = TranscribeStage.auto_prompt_for_source(source, theme="fengshen")
    assert captured["theme"] == "fengshen"
    assert "李艮" in out
    TranscribeStage.auto_prompt_for_source(source)
    assert captured["theme"] is None


def test_auto_prompt_uses_settings_prompt_theme(monkeypatch):
    """TranscribeStage.run 的实际路径(_auto_prompt)从 settings 取题材。"""
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None):
        captured["theme"] = theme
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    settings = Settings(prompt_theme="fengshen")
    ctx = SimpleNamespace(settings=settings, source=SimpleNamespace(kind="douyin"))
    TranscribeStage._auto_prompt(ctx)
    assert captured["theme"] == "fengshen"


def test_build_prompt_passes_theme(monkeypatch):
    captured = {}

    def fake_get_prompt_terms(path=None, theme=None):
        captured["theme"] = theme
        return ""

    monkeypatch.setattr(learn_module, "get_prompt_terms", fake_get_prompt_terms)
    _build_prompt("douyin", theme="fengshen")
    assert captured["theme"] == "fengshen"


# ---------------------------------------------------------------------------
# Settings / CLI 接线
# ---------------------------------------------------------------------------


def test_settings_prompt_theme_default_and_explicit(tmp_path):
    assert Settings(workspace_root=tmp_path).prompt_theme is None
    s = Settings(workspace_root=tmp_path, prompt_theme="fengshen")
    assert s.prompt_theme == "fengshen"


def test_cli_parses_prompt_theme():
    from mediascribe.__main__ import _common_transcribe_opts

    args = _common_transcribe_opts.parse_args(["--prompt-theme", "fengshen"])
    assert args.prompt_theme == "fengshen"
    # 未显式传入时不产生属性(SUPPRESS 语义), 配置文件回填得以生效
    args2 = _common_transcribe_opts.parse_args([])
    assert not hasattr(args2, "prompt_theme")


# ---------------------------------------------------------------------------
# seed 脚本: 题材词表数据卫生
# ---------------------------------------------------------------------------


def _load_seed_module():
    script = Path(__file__).resolve().parents[1] / "scripts" / "pipeline" / "seed_learned_terms.py"
    spec = importlib.util.spec_from_file_location("seed_learned_terms_o7", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_prompt_terms_by_theme_wellformed():
    mod = _load_seed_module()
    prompt_terms = getattr(mod, "PROMPT_TERMS_BY_THEME", None)
    assert prompt_terms, "seed 脚本应定义 PROMPT_TERMS_BY_THEME"
    for theme, terms in prompt_terms.items():
        assert theme in THEME_KEYWORDS, f"未知题材: {theme}"
        assert terms, f"题材 {theme} 词表为空"
        seen = set()
        for term in terms:
            assert term and len(term) >= 2, f"词目过短: {term!r}"
            assert term not in seen, f"{theme} 内重复: {term}"
            seen.add(term)


@pytest.mark.parametrize("theme", ["fengshen"])
def test_seed_covers_fengshen_canonical_names(theme):
    mod = _load_seed_module()
    terms = set(mod.PROMPT_TERMS_BY_THEME[theme])
    # 本次实录踩过的专名必须覆盖
    for name in ("李艮", "九湾河", "文殊广法天尊", "敖丙", "陈塘关"):
        assert name in terms, f"fengshen 词表缺 {name}"
