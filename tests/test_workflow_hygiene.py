"""Workflow hygiene: pin "one implementation" and "unique artifact names" as invariants.

Each rule below answers a real incident:

1. **ffmpeg must be installed through the composite action.** The logic used
   to be copied into four jobs, and the copy in ``release.yml`` had drifted
   back to apt — apt hangs on the runners until the job times out
   (retrospective of 2026-10-02, the largest source of red first pushes).

2. **Matrix jobs must put matrix variables in artifact names.** Since
   ``upload-artifact@v4`` artifact names must be unique within a run and can
   no longer be appended to; ``unit`` is a py3.11/3.12 pair, so a fixed name
   makes the cell that finishes second fail with 409 Conflict.

3. **The nightly must report every failure.** ``--maxfail=3`` stopped it at
   the third failure and hid the wheel-build failure behind the Playwright
   ones, so each fix revealed the next red light only a day later
   (2026-12-11/12).

All three are conventions that a copy-paste can bypass, so only a test can
hold them.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTION = ROOT / ".github" / "actions" / "setup-ffmpeg" / "action.yml"

# Jobs that need ffmpeg: a new one must be added here too, or "forgot to
# install it" goes unnoticed.
EXPECTED_CALL_SITES = {
    ("test.yml", "unit"),
    ("test.yml", "integration"),
    ("test.yml", "matrix"),
    ("release.yml", "first-success"),
}

# Fingerprints of an inline installation. Any hit counts as a regression.
INLINE_MARKERS = (
    "BtbN/FFmpeg-Builds",
    "brew install ffmpeg",
    "apt-get install -y ffmpeg",
)


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _workflows() -> list[tuple[str, dict]]:
    return [(p.name, _load(p)) for p in sorted(WORKFLOWS.glob("*.yml"))]


def _matrix_cells(job: dict) -> int:
    """Estimate the number of cells the matrix expands to (product of the
    dimensions, or the length of ``include``)."""
    matrix = (job.get("strategy") or {}).get("matrix")
    if not matrix:
        return 1
    dims = [v for k, v in matrix.items() if k != "include" and isinstance(v, list)]
    cells = 1
    for dim in dims:
        cells *= len(dim)
    if isinstance(matrix.get("include"), list):
        cells = max(cells, len(matrix["include"]))
    return cells


# ---------------------------------------------------------------------------
# 1. ffmpeg 安装单一来源
# ---------------------------------------------------------------------------


def test_action_is_a_composite_with_explicit_shells() -> None:
    meta = _load(ACTION)
    assert meta["runs"]["using"] == "composite"
    steps = meta["runs"]["steps"]
    assert steps, "the composite action must not be empty"
    for step in steps:
        # A run step inside a composite action must declare its shell —
        # unlike a workflow, a missing shell is a hard runtime error there,
        # not something the default shell absorbs.
        assert step.get("shell"), f"step {step.get('name')!r} has no shell"
        assert step["shell"] in {"bash", "pwsh", "sh", "cmd", "powershell"}


def test_action_covers_all_three_runner_oses() -> None:
    meta = _load(ACTION)
    conditions = " ".join(str(step.get("if", "")) for step in meta["runs"]["steps"])
    for os_name in ("Linux", "Windows", "macOS"):
        assert f"runner.os == '{os_name}'" in conditions, f"missing the {os_name} branch"


def test_expected_jobs_use_the_composite_action() -> None:
    found = set()
    for name, data in _workflows():
        for job_id, job in (data.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).endswith("./.github/actions/setup-ffmpeg"):
                    found.add((name, job_id))
    assert found == EXPECTED_CALL_SITES, (
        f"composite action call sites differ from the expected set; extra={found - EXPECTED_CALL_SITES}, "
        f"missing={EXPECTED_CALL_SITES - found}"
    )


def test_no_workflow_installs_ffmpeg_inline() -> None:
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for marker in INLINE_MARKERS:
            if marker in text:
                offenders.append(f"{path.name}: {marker}")
    assert not offenders, (
        "ffmpeg is installed inline; use .github/actions/setup-ffmpeg instead: "
        + "; ".join(offenders)
    )


# ---------------------------------------------------------------------------
# 2. artifact 命名唯一性
# ---------------------------------------------------------------------------


def _upload_steps(job: dict) -> list[dict]:
    return [s for s in job.get("steps") or [] if "upload-artifact" in str(s.get("uses", ""))]


def test_matrix_jobs_use_matrix_variables_in_artifact_names() -> None:
    offenders = []
    for name, data in _workflows():
        for job_id, job in (data.get("jobs") or {}).items():
            cells = _matrix_cells(job)
            if cells <= 1:
                continue
            for step in _upload_steps(job):
                artifact = str((step.get("with") or {}).get("name", ""))
                if "${{" not in artifact:
                    offenders.append(f"{name}:{job_id} ({cells} cells) -> {artifact!r}")
    assert not offenders, (
        "matrix jobs must put matrix variables in artifact names, otherwise "
        "upload-artifact@v4 returns 409 Conflict on the second cell: " + "; ".join(offenders)
    )


def test_literal_artifact_names_are_unique_within_a_workflow() -> None:
    offenders = []
    for name, data in _workflows():
        seen: dict[str, str] = {}
        for job_id, job in (data.get("jobs") or {}).items():
            for step in _upload_steps(job):
                artifact = str((step.get("with") or {}).get("name", ""))
                if "${{" in artifact:
                    continue  # dynamic names are covered by the test above
                if artifact in seen:
                    offenders.append(
                        f"{name}: {artifact!r} is uploaded by both {seen[artifact]} and {job_id}"
                    )
                seen[artifact] = job_id
    assert not offenders, "duplicate artifact names within a workflow: " + "; ".join(offenders)


# ---------------------------------------------------------------------------
# 3. The nightly reports every failure
# ---------------------------------------------------------------------------


def _triggers(workflow: dict) -> dict:
    # PyYAML applies YAML 1.1, so the ``on:`` key is parsed as boolean True.
    return workflow.get(True) or workflow.get("on") or {}


def test_nightly_integration_reports_every_failure() -> None:
    """2026-12-11/12: ``--maxfail=3`` stopped the nightly at the third failure
    and hid the wheel-build failure behind the Playwright ones, so every fix
    revealed the next red light a day later.  The nightly run — and a manual
    dispatch asking for the nightly environment — must report every failure,
    and the install branches and the pytest limits must key off the same
    condition, otherwise the on-demand reproduction tests something else."""
    test = _load(WORKFLOWS / "test.yml")
    nightly_input = _triggers(test)["workflow_dispatch"]["inputs"]["nightly_deps"]
    assert nightly_input["type"] == "boolean"

    job = test["jobs"]["integration"]
    maxfail = job["env"]["PYTEST_MAXFAIL"]
    assert "github.event_name == 'schedule'" in maxfail
    assert "inputs.nightly_deps" in maxfail

    runs = [s for s in job["steps"] if str(s.get("name", "")).startswith("Run integration tests")]
    assert len(runs) == 1, (
        "exactly one pytest invocation; the limit is injected via PYTEST_MAXFAIL only"
    )
    assert "--maxfail=${{ env.PYTEST_MAXFAIL }}" in runs[0]["run"]

    installs = [s for s in job["steps"] if str(s.get("name", "")).startswith("Install Python deps")]
    assert len(installs) == 2
    for step in installs:
        assert "inputs.nightly_deps" in str(step["if"]), f"{step['name']!r} ignores nightly_deps"
    whisperx = [s for s in installs if "whisperx" in s["run"]]
    assert len(whisperx) == 1
    assert "github.event_name == 'schedule'" in str(whisperx[0]["if"])
