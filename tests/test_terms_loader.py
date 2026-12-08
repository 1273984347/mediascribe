"""词表数据装载器契约（方案 A, 2026-12-09）— data/ 目录 + loader 接线。

覆盖: manifest 结构、按需装载、与 learn/seed 运行时值逐一相等、
数据卫生（多字关键字/无重复）、打包配置接线。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mediascribe.learn import THEME_KEYWORDS, get_prompt_terms  # noqa: E402
from mediascribe.terms.loader import (  # noqa: E402
    load_catalog,
    load_contextual_terms,
    load_manifest,
    load_prompt_terms_by_theme,
    load_safe_terms,
    load_theme_keywords,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_seed_module():
    seed = ROOT / "scripts" / "pipeline" / "seed_learned_terms.py"
    import importlib.util

    spec = importlib.util.spec_from_file_location("seed_under_test", seed)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestManifest:
    def test_manifest_lists_general_plus_all_works(self):
        catalogs = load_manifest()["catalogs"]
        assert catalogs["general"]["level"] == "general"
        works = {cid for cid, e in catalogs.items() if e["level"] == "work"}
        assert works == set(THEME_KEYWORDS)
        # 声明序 = 迁出前定义序（fengshen 最先、qzg 最新）
        works_ordered = [c for c in catalogs if catalogs[c]["level"] == "work"]
        assert works_ordered == list(THEME_KEYWORDS)

    def test_unknown_catalog_raises_keyerror(self):
        with pytest.raises(KeyError):
            load_catalog("nonexistent")


class TestDataHygiene:
    def test_keywords_are_multichar_and_unique(self):
        for theme, cat in load_theme_keywords().items():
            data = load_catalog(theme)
            assert len(data["keywords"]) == len(set(data["keywords"]))
            assert list(cat) == data["keywords"]
            for k in data["keywords"]:
                assert len(k) >= 2, f"{theme} 关键字过宽: {k}"

    def test_prompt_terms_multichar_unique_nonempty(self):
        for theme, terms in load_prompt_terms_by_theme().items():
            assert terms, theme
            assert len(terms) == len(set(terms))
            for term in terms:
                assert len(term) >= 2, f"{theme} 词目过短: {term}"

    def test_safe_pairs_wellformed_no_dup_wrong_form(self):
        pairs = load_safe_terms()
        wrongs = [w for w, _ in pairs]
        assert len(wrongs) == len(set(wrongs)), "SAFE wrong-form 重复"
        for w, r in pairs:
            assert w != r
            assert len(w) >= 2 and len(r) >= 2

    def test_contextual_pairs_wellformed(self):
        for _theme, pairs in load_contextual_terms().items():
            for w, r in pairs:
                assert w != r
                assert len(w) >= 2 and len(r) >= 2

    def test_evidence_notes_preserved(self):
        """方案 A 的核心承诺: 迁移不丢实录证据（notes 字段）。"""
        qzg = load_catalog("qzg")
        assert "年羹尧" in qzg["notes"]  # 误识"年庚瑶"实录
        shendiao = load_catalog("shendiao")
        assert any("郭芙" in k for k in shendiao["notes"])


class TestRuntimeParity:
    """数据文件与运行时消费方逐一相等（零行为变化的契约）。"""

    def test_learn_theme_keywords_equal_data(self):
        assert THEME_KEYWORDS == load_theme_keywords()

    def test_seed_safe_terms_equal_data(self):
        mod = _load_seed_module()
        assert [tuple(p) for p in mod.SAFE_TERMS] == load_safe_terms()

    def test_seed_prompt_terms_equal_data(self):
        mod = _load_seed_module()
        assert mod.PROMPT_TERMS_BY_THEME == load_prompt_terms_by_theme()

    def test_seed_contextual_terms_equal_data(self):
        mod = _load_seed_module()
        assert {
            t: [tuple(p) for p in pairs] for t, pairs in mod.CONTEXTUAL_TERMS.items()
        } == load_contextual_terms()

    def test_qzg_prompt_terms_tail_has_core_nouns(self):
        """易误识核心专名排数据尾（U4 优先级规约：数据序即注入优先序）。

        注：不断言 get_prompt_terms 的运行时输出——它读用户态术语库，
        CI/全新克隆上为空，依赖它会做出 machine-specific 测试
        （2026-12-09 CI 实锤）。数据序即注入序（recency 反转规约）。"""
        terms = load_prompt_terms_by_theme()["qzg"]
        assert terms[-1] == "建极绥猷"
        assert terms[-2] == "胤禛"
        assert terms[-3] == "甄嬛传"


class TestPackagingWiring:
    def test_pyproject_includes_terms_package_and_data(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert '"mediascribe.terms"' in text
        assert "data/*.json" in text

    def test_data_files_resolvable_via_importlib_resources(self):
        from importlib.resources import files

        data = files("mediascribe.terms") / "data"
        assert (data / "manifest.json").is_file()
        assert (data / "works" / "qzg.json").is_file()


class TestWheelCarriesData:
    """审查十二-二: package-data 配对 ≠ 数据真的进 wheel。
    本测试真实构建 wheel 并逐名断言 data 文件在包内（打包经典陷阱的
    回归保护: dev 树全绿但 pip install 后 FileNotFoundError）。"""

    def test_wheel_contains_term_data_files(self, tmp_path):
        import subprocess
        import zipfile

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                str(ROOT),
                "-w",
                str(tmp_path),
                "--no-deps",
                "--no-build-isolation",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr[-2000:]
        wheels = list(tmp_path.glob("*.whl"))
        assert wheels, "wheel 构建失败"
        names = zipfile.ZipFile(wheels[0]).namelist()
        assert "mediascribe/terms/data/manifest.json" in names
        assert "mediascribe/terms/data/general.json" in names
        works_in_wheel = [n for n in names if n.startswith("mediascribe/terms/data/works/")]
        assert len(works_in_wheel) == len(THEME_KEYWORDS), works_in_wheel
