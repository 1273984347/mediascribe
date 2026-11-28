from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
REUSABLE_MATRIX = "./.github/workflows/reusable-release-matrix.yml"
TEST_CHECKOUT_REF = (
    "${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha || github.sha }}"
)
RELEASE_CHECKOUT_REF = "${{ github.event_name == 'workflow_dispatch' && inputs.tag || github.ref }}"
ACTION_PINS = {
    "actions/checkout": ("11d5960a326750d5838078e36cf38b85af677262", "actions/checkout@v4"),
    "actions/setup-python": (
        "a26af69be951a213d495a4c3e4e4022e16d87065",
        "actions/setup-python@v5",
    ),
    "actions/upload-artifact": (
        "ea165f8d65b6e75b540449e92b4886f43607fa02",
        "actions/upload-artifact@v4",
    ),
    "actions/download-artifact": (
        "d3f86a106a0bac45b974a628896c90dbdf5c8093",
        "actions/download-artifact@v4",
    ),
    "actions/github-script": (
        "f28e40c7f34bde8b3046d885e986cb6290c5673b",
        "actions/github-script@v7",
    ),
    "actions/upload-pages-artifact": (
        "56afc609e74202658d3ffba0e8f6dda462b719fa",
        "actions/upload-pages-artifact@v3",
    ),
    "actions/deploy-pages": (
        "d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e",
        "actions/deploy-pages@v4",
    ),
    "astral-sh/setup-uv": (
        "e58605a9b6da7c637471fab8847a5e5a6b8df081",
        "astral-sh/setup-uv@v5",
    ),
    "codecov/codecov-action": (
        "04b047e8bb82a0c002c8312c1c880fbc6a999d45",
        "codecov/codecov-action@v5",
    ),
    "pypa/gh-action-pypi-publish": (
        "7245906fb61fa33a13554f9d5fb856fe61758086",
        "pypa/gh-action-pypi-publish@release/v1",
    ),
    "softprops/action-gh-release": (
        "3bb12739c298aeb8a4eeaf626c5b8d85266b0e65",
        "softprops/action-gh-release@v2",
    ),
}
EXPECTED_PERMISSIONS = {
    "test.yml": {
        "lock": {"contents": "read"},
        "lint": {"contents": "read"},
        "unit": {"contents": "read"},
        "integration": {"contents": "read"},
        "matrix": {"contents": "read"},
        "notify": {"contents": "read", "issues": "write"},
    },
    "release.yml": {
        "lint": {"contents": "read"},
        "test": {"contents": "read"},
        "release-matrix": {"contents": "read"},
        "build": {"contents": "read"},
        "first-success": {"contents": "read"},
        "publish-pypi": {"id-token": "write"},
        "github-release": {"contents": "write"},
        "release-summary": {"contents": "read"},
    },
    "bandit.yml": {
        "bandit": {"contents": "read"},
        "notify": {"contents": "read", "issues": "write"},
    },
    "docs.yml": {
        "build": {"contents": "read"},
        "deploy": {"pages": "write", "id-token": "write"},
    },
    "reusable-release-matrix.yml": {"matrix": {"contents": "read"}},
}


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML follows YAML 1.1 and parses the workflow key `on` as boolean True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def _workflow_paths(workflow_dir: Path) -> list[Path]:
    return sorted((*workflow_dir.glob("*.yml"), *workflow_dir.glob("*.yaml")))


def _subset(workflow_dir: Path, destination: Path, filename: str) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / filename
    shutil.copy2(workflow_dir / filename, target)
    return target


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job.get("steps", [])


def _walk_uses(node: Any) -> Iterator[tuple[str, int]]:
    if isinstance(node, MappingNode):
        for key, value in node.value:
            if isinstance(key, ScalarNode) and key.value == "uses":
                assert isinstance(value, ScalarNode), "Action reference must be a scalar"
                yield value.value, value.start_mark.line
            else:
                yield from _walk_uses(value)
    elif isinstance(node, SequenceNode):
        for value in node.value:
            yield from _walk_uses(value)


def _run_text(job: dict[str, Any]) -> str:
    return " ".join(" ".join(step.get("run", "").split()) for step in _steps(job) if "run" in step)


def _install_sequence(lock_name: str) -> str:
    return (
        f"python -m pip install --require-hashes -r requirements-build.lock "
        "python -m pip install -e . --no-deps --no-build-isolation "
        f"python -m pip install --require-hashes -r {lock_name}"
    )


def validate_external_actions(workflow_dir: Path) -> None:
    """Reject mutable, unapproved, or uncommented external Action references."""
    for path in _workflow_paths(workflow_dir):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for reference, line_index in _walk_uses(yaml.compose(text)):
            line_number = line_index + 1
            if reference.startswith("./"):
                assert (ROOT / reference.removeprefix("./")).is_file(), reference
                continue
            action, separator, sha = reference.partition("@")
            assert separator and re.fullmatch(r"[0-9a-f]{40}", sha), (
                f"{path.name}:{line_number}: Action is not pinned to a full SHA: {reference}"
            )
            assert action in ACTION_PINS, f"unapproved Action: {action}"
            expected_sha, expected_comment = ACTION_PINS[action]
            assert sha == expected_sha, f"unapproved SHA for {action}: {sha}"
            comment = lines[line_index].partition("#")[2].strip()
            assert comment == expected_comment, (
                f"{path.name}:{line_number}: missing version comment for {action}"
            )


def validate_checkout_credentials(workflow_dir: Path) -> None:
    """Require every checkout to avoid persisting credentials in the workspace."""
    for path in _workflow_paths(workflow_dir):
        workflow = _load(path)
        for job_id, job in workflow.get("jobs", {}).items():
            for step in _steps(job):
                if step.get("uses", "").startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, (
                        f"{path.name}:{job_id}: checkout persists credentials"
                    )


def validate_permissions(workflow_dir: Path) -> None:
    """Require empty workflow defaults and the exact approved job grants."""
    for path in _workflow_paths(workflow_dir):
        workflow = _load(path)
        assert workflow.get("permissions") == {}, f"{path.name}: workflow permissions not empty"
        expected = EXPECTED_PERMISSIONS[path.name]
        assert set(workflow.get("jobs", {})) == set(expected), f"{path.name}: job set changed"
        for job_id, permissions in expected.items():
            assert workflow["jobs"][job_id].get("permissions") == permissions, (
                f"{path.name}:{job_id}: incorrect job permissions"
            )


def validate_evidence_names(workflow_dir: Path) -> None:
    """Keep stable evidence-oriented names used by review and required checks."""
    expected = {
        "test.yml": {
            "lock": "dependencies / lock-contracts",
            "lint": "lint / python-static",
            "notify": "Notify maintainer (cron failure)",
        },
        "release.yml": {"release-summary": "release · summary"},
        "bandit.yml": {"bandit": "security / bandit"},
        "docs.yml": {"build": "docs / strict-build"},
    }
    for filename, jobs in expected.items():
        workflow = _load(workflow_dir / filename)
        for job_id, name in jobs.items():
            assert workflow["jobs"][job_id]["name"] == name
    test = _load(workflow_dir / "test.yml")
    assert test["jobs"]["unit"]["name"] == "${{ matrix.name }}"
    assert test["jobs"]["integration"]["name"] == "${{ matrix.name }}"
    assert {cell["name"] for cell in test["jobs"]["unit"]["strategy"]["matrix"]["include"]} == {
        "unit / ubuntu-py311",
        "unit / ubuntu-py312",
    }
    assert {
        cell["name"] for cell in test["jobs"]["integration"]["strategy"]["matrix"]["include"]
    } == {
        "integration / url-contracts",
        "integration / url-contracts-py312",
        "integration / windows-py311",
        "integration / windows-py312",
    }


def validate_always_on_triggers(workflow_dir: Path) -> None:
    """Keep required Tests and Bandit checks available without path filters."""
    test = _load(workflow_dir / "test.yml")
    triggers = test["on"]
    assert triggers["push"]["branches"] == ["main", "develop"]
    assert triggers["push"]["tags"] == ["v*"]
    assert triggers["pull_request"]["branches"] == ["main", "develop"]
    assert "paths" not in triggers["pull_request"]
    assert "paths-ignore" not in triggers["pull_request"]
    assert "merge_group" in triggers
    assert "workflow_dispatch" in triggers
    assert "schedule" in triggers
    assert "if" not in test["jobs"]["matrix"]
    bandit = _load(workflow_dir / "bandit.yml")
    for event in ("push", "pull_request"):
        assert "paths" not in bandit["on"][event]
        assert "paths-ignore" not in bandit["on"][event]


def validate_reusable_matrix(workflow_dir: Path) -> None:
    """Require one reusable eight-cell release matrix implementation."""
    reusable = _load(workflow_dir / "reusable-release-matrix.yml")
    call = reusable["on"]["workflow_call"]
    assert call["inputs"]["ref"] == {
        "description": "Commit or tag to test",
        "required": True,
        "type": "string",
    }
    job = reusable["jobs"]["matrix"]
    checkout = next(
        step for step in _steps(job) if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ inputs.ref }}"
    matrix = job["strategy"]["matrix"]
    assert matrix["python-version"] == ["3.11", "3.12", "3.13"]
    assert matrix["os"] == ["ubuntu-latest", "macos-latest", "windows-latest"]
    assert matrix["exclude"] == [{"python-version": "3.13", "os": "macos-latest"}]
    assert job["name"].startswith("matrix / release-os-python")


def validate_matrix(workflow_dir: Path) -> None:
    """Keep one eight-cell matrix implementation shared by tests and releases."""
    validate_reusable_matrix(workflow_dir)
    test_caller = _load(workflow_dir / "test.yml")["jobs"]["matrix"]
    assert test_caller["uses"] == REUSABLE_MATRIX
    assert test_caller["name"] == "matrix / release-os-python"
    assert "if" not in test_caller
    assert test_caller["with"] == {"ref": TEST_CHECKOUT_REF}
    assert "strategy" not in test_caller
    release_caller = _load(workflow_dir / "release.yml")["jobs"]["release-matrix"]
    assert release_caller["uses"] == REUSABLE_MATRIX
    assert release_caller["name"] == "matrix / release-os-python"
    assert release_caller["with"] == {"ref": RELEASE_CHECKOUT_REF}
    assert "strategy" not in release_caller


def validate_install_contracts(workflow_dir: Path) -> None:
    """Require build-first, editable-without-deps, hashed runtime/test installation."""
    required = {
        "test.yml": {
            "lint": ("requirements-lint.lock",),
            "unit": ("requirements-ci.lock",),
            "integration": ("requirements-ci.lock",),
        },
        "release.yml": {
            "lint": ("requirements-lint.lock",),
            "test": ("requirements-ci.lock",),
        },
        "bandit.yml": {"bandit": ("requirements-lint.lock",)},
        "reusable-release-matrix.yml": {"matrix": ("requirements-release.lock",)},
    }
    for filename, jobs in required.items():
        path = workflow_dir / filename
        if not path.exists():
            continue
        workflow = _load(path)
        for job_id, locks in jobs.items():
            text = _run_text(workflow["jobs"][job_id])
            for lock_name in locks:
                assert _install_sequence(lock_name) in text, (
                    f"{filename}:{job_id}: missing ordered install for {lock_name}"
                )
            assert "pip install --upgrade pip" not in text
            assert "uv sync" not in text

    release_path = workflow_dir / "release.yml"
    if release_path.exists():
        release = _load(release_path)
        build_text = _run_text(release["jobs"]["build"])
        assert "python -m pip install --require-hashes -r requirements-build.lock" in build_text
        assert "python -m build --sdist --wheel --no-isolation" in build_text
        assert "pip install build" not in build_text
        assert release["jobs"]["build"]["needs"] == ["test", "release-matrix"]


def test_external_action_validator_rejects_flow_style_mutable_reference(
    tmp_path: Path,
) -> None:
    (tmp_path / "test.yml").write_text(
        "jobs:\n  scan:\n    steps:\n      - { uses: actions/checkout@v4 }\n",
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match="Action is not pinned to a full SHA"):
        validate_external_actions(tmp_path)


def test_external_actions_are_exact_approved_pins() -> None:
    validate_external_actions(WORKFLOWS)


def test_checkouts_do_not_persist_credentials() -> None:
    validate_checkout_credentials(WORKFLOWS)


def test_workflow_and_job_permissions_are_least_privilege() -> None:
    validate_permissions(WORKFLOWS)


def test_evidence_names_are_stable() -> None:
    validate_evidence_names(WORKFLOWS)


def test_required_workflows_have_no_path_filters() -> None:
    validate_always_on_triggers(WORKFLOWS)


def test_reusable_matrix_has_eight_cells() -> None:
    validate_reusable_matrix(WORKFLOWS)


def test_release_matrix_has_one_shared_eight_cell_definition() -> None:
    validate_matrix(WORKFLOWS)


def test_python_jobs_use_the_ordered_hashed_install_contract() -> None:
    validate_install_contracts(WORKFLOWS)


@pytest.mark.parametrize("filename", sorted(EXPECTED_PERMISSIONS))
def test_workflow_external_actions(filename: str, tmp_path: Path) -> None:
    _subset(WORKFLOWS, tmp_path, filename)
    validate_external_actions(tmp_path)


@pytest.mark.parametrize("filename", sorted(EXPECTED_PERMISSIONS))
def test_workflow_checkout_credentials(filename: str, tmp_path: Path) -> None:
    _subset(WORKFLOWS, tmp_path, filename)
    validate_checkout_credentials(tmp_path)


@pytest.mark.parametrize("filename", sorted(EXPECTED_PERMISSIONS))
def test_workflow_job_permissions(filename: str, tmp_path: Path) -> None:
    _subset(WORKFLOWS, tmp_path, filename)
    validate_permissions(tmp_path)


@pytest.mark.parametrize("filename", sorted(EXPECTED_PERMISSIONS))
def test_workflow_install_contract(filename: str, tmp_path: Path) -> None:
    _subset(WORKFLOWS, tmp_path, filename)
    validate_install_contracts(tmp_path)
