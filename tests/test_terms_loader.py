"""Term-catalog loader contract (plan A, 2026-12-09) — the data/ directory and its wiring.

Covered: manifest structure, on-demand loading, value-for-value equality with
the runtime values of learn/seed, data hygiene (multi-character keywords, no
duplicates) and the packaging configuration.
"""

from __future__ import annotations

import importlib.metadata
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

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
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def unsatisfied_build_requirement() -> str | None:
    """Return the first ``build-system.requires`` entry this interpreter lacks.

    ``pip wheel --no-build-isolation`` builds with whatever is importable in
    the interpreter that runs the test, so the declared build requirements
    are a precondition of the wheel test, not an implementation detail.
    """
    for spec in PYPROJECT["build-system"]["requires"]:
        requirement = Requirement(spec)
        try:
            version = importlib.metadata.version(requirement.name)
        except importlib.metadata.PackageNotFoundError:
            return spec
        if not requirement.specifier.contains(version, prereleases=True):
            return f"{spec} (found {requirement.name} {version})"
    return None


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
        # Declaration order = definition order before the move
        # (fengshen first, qzg newest).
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
        """The core promise of plan A: moving the data keeps the recorded evidence (notes)."""
        qzg = load_catalog("qzg")
        assert "年羹尧" in qzg["notes"]  # evidence of the "年庚瑶" mishearing
        shendiao = load_catalog("shendiao")
        assert any("郭芙" in k for k in shendiao["notes"])


class TestRuntimeParity:
    """The data files equal the runtime consumers value for value (a zero-behaviour-change contract)."""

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
        """Core proper names that are easy to mishear sit at the tail of the data
        (the U4 priority rule: data order is injection priority).

        The runtime output of ``get_prompt_terms`` is deliberately not
        asserted: it reads the user-level term store, which is empty on CI
        and on a fresh clone, and depending on it would make the test
        machine-specific (seen in CI on 2026-12-09). Data order is injection
        order (the recency-reversal rule)."""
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

    def test_dev_extra_mirrors_build_requirements(self):
        """The wheel test builds with ``--no-build-isolation``, so ``[dev]``
        has to ship the declared build requirements.

        Until 2026-12-13 that held by luck only: the push cells passed
        because torch 2.15 happens to require ``setuptools>=77.0.3``, while
        the nightly whisperx resolution pins torch 2.8 and left the runner's
        setuptools 65 in place (runs 48317139340, 48588508464)."""
        declared = {
            str(Requirement(spec)).lower() for spec in PYPROJECT["build-system"]["requires"]
        }
        dev = {
            str(Requirement(spec)).lower()
            for spec in PYPROJECT["project"]["optional-dependencies"]["dev"]
        }
        missing = declared - dev
        assert not missing, (
            f"[dev] must carry every build requirement verbatim; missing: {sorted(missing)}"
        )


class TestBuildRequirementPrecondition:
    """The wheel test must skip, not fail, on an interpreter that cannot build."""

    @staticmethod
    def _reporting(monkeypatch, versions: dict[str, str]) -> None:
        def version(name: str) -> str:
            try:
                return versions[name]
            except KeyError as exc:
                raise importlib.metadata.PackageNotFoundError(name) from exc

        monkeypatch.setattr(importlib.metadata, "version", version)

    def test_satisfied_environment_returns_none(self, monkeypatch):
        self._reporting(monkeypatch, {"setuptools": "99.0", "wheel": "1.0"})
        assert unsatisfied_build_requirement() is None

    def test_missing_package_is_reported(self, monkeypatch):
        self._reporting(monkeypatch, {"wheel": "1.0"})
        assert unsatisfied_build_requirement() == "setuptools>=77.0"

    def test_outdated_package_is_reported_with_the_installed_version(self, monkeypatch):
        """The nightly runner on 2026-12-09: the toolcache ships setuptools 65.5."""
        self._reporting(monkeypatch, {"setuptools": "65.5.0", "wheel": "1.0"})
        assert unsatisfied_build_requirement() == "setuptools>=77.0 (found setuptools 65.5.0)"


class TestWheelCarriesData:
    """Pairing package data with its package is not the same as the data really
    ending up in the wheel.

    The wheel is built for real and the data files are asserted by name
    inside it — a regression guard against the classic packaging trap where
    the dev tree is green but ``pip install`` ends in ``FileNotFoundError``.

    ``--no-build-isolation`` keeps the build offline (this is a unit test),
    at the price of depending on the build backend that is importable here.
    That precondition is declared by ``[dev]`` and checked before building;
    an interpreter without it cannot answer the question, so the test skips.
    """

    def test_wheel_contains_term_data_files(self, tmp_path):
        import subprocess
        import zipfile

        unsatisfied = unsatisfied_build_requirement()
        if unsatisfied:
            pytest.skip(
                "pip wheel --no-build-isolation needs build-system.requires importable "
                f"in this interpreter; unsatisfied: {unsatisfied}"
            )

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
