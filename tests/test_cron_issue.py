"""Behaviour of the cron-failure issue steps in the workflows, executed in node.

Three workflows open or comment on an issue labelled ``cron-failure`` when
their scheduled run fails, and close it again when the next scheduled run is
green. The scripts are plain JavaScript inside the YAML; these tests run them
with a fake GitHub client, so what is checked is what the scripts call — not
what they look like. The property worth more than the rest: a green run of one
workflow must never close the issue another workflow opened.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

# workflow file → title prefix of the issue that workflow owns
TITLES = {
    "test.yml": "MediaScribe nightly tests cron failed",
    "bandit.yml": "MediaScribe weekly bandit cron failed",
    "docker.yml": "MediaScribe weekly docker build cron failed",
}
OTHER_WORKFLOW = "docker.yml"
RUN_URL = "https://github.invalid/o/r/actions/runs/123"

# Stands in for actions/github-script: it wraps the step's script in an async
# function and hands it the same three values, then prints every API call.
HARNESS = """
const fs = require('fs');
const calls = [];
const open = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const record = (name) => async (args) => { calls.push([name, args]); return { data: { number: 7 } }; };
const github = { rest: { issues: {
  listForRepo: async (args) => { calls.push(['listForRepo', args]); return { data: open }; },
  create: record('create'),
  createComment: record('createComment'),
  update: record('update'),
} } };
const context = { serverUrl: 'https://github.invalid', repo: { owner: 'o', repo: 'r' }, runId: 123 };
const core = { info() {}, notice() {}, warning() {}, setFailed(message) { throw new Error(message); } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
(async () => {
  const script = fs.readFileSync(process.argv[3], 'utf8');
  await new AsyncFunction('github', 'context', 'core', script)(github, context, core);
  process.stdout.write(JSON.stringify(calls));
})().catch((error) => { console.error(String((error && error.stack) || error)); process.exit(1); });
"""


def _steps(workflow: str) -> list[dict]:
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))[
        "jobs"
    ]
    return [step for job in jobs.values() for step in job["steps"]]


def _issue_step(workflow: str, kind: str) -> dict:
    """The step that owns the cron-failure issue: ``notify`` or ``close``."""
    wanted = {
        "notify": "Notify maintainer on cron failure",
        "close": "Close the cron-failure issue",
    }[kind]
    return next(step for step in _steps(workflow) if step.get("name", "").startswith(wanted))


def _title_prefix(step: dict) -> str:
    match = re.search(r"const titlePrefix = '([^']+)';", step["with"]["script"])
    assert match, "the script must name the issue it owns"
    return match.group(1)


def _run_script(tmp_path: Path, script: str, open_issues: list[dict]) -> list[tuple]:
    assert NODE is not None
    harness, issues, step = tmp_path / "harness.js", tmp_path / "open.json", tmp_path / "step.js"
    harness.write_text(HARNESS, encoding="utf-8")
    issues.write_text(json.dumps(open_issues), encoding="utf-8")
    step.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(harness), str(issues), str(step)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    return [tuple(call) for call in json.loads(proc.stdout)]


def _issue(workflow: str, number: int = 9) -> dict:
    return {"number": number, "title": f"{TITLES[workflow]} (100)"}


# ---------------------------------------------------------------------------
# structure: when each step fires, and which issue it looks for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("workflow", "notify_if", "close_if"),
    [
        (
            "test.yml",
            "contains(needs.*.result, 'failure')",
            "!contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled')",
        ),
        (
            "bandit.yml",
            "failure() && github.event_name == 'schedule'",
            "success() && github.event_name == 'schedule'",
        ),
        (
            "docker.yml",
            "failure() && github.event_name == 'schedule'",
            "success() && github.event_name == 'schedule'",
        ),
    ],
)
def test_notify_and_close_never_fire_in_the_same_run(workflow, notify_if, close_if):
    assert _issue_step(workflow, "notify")["if"] == notify_if
    assert _issue_step(workflow, "close")["if"] == close_if


@pytest.mark.parametrize("workflow", TITLES)
def test_notify_and_close_look_for_the_same_issue(workflow):
    """A prefix that drifts between the two steps would leave the issue open
    forever, with a green run closing nothing."""
    assert _title_prefix(_issue_step(workflow, "notify")) == TITLES[workflow]
    assert _title_prefix(_issue_step(workflow, "close")) == TITLES[workflow]


def test_the_nightly_issue_job_runs_after_every_scheduled_run():
    job = yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8"))["jobs"][
        "notify"
    ]
    assert " ".join(job["if"].split()) == "always() && github.event_name == 'schedule'"
    assert job["needs"] == ["lint", "unit", "integration"]
    assert job["permissions"] == {"contents": "read", "issues": "write"}


@requires_node
@pytest.mark.parametrize(
    ("results", "expected"),
    [
        (("failure", "skipped", "skipped"), (True, False)),
        (("success", "failure", "skipped"), (True, False)),
        (("success", "success", "failure"), (True, False)),
        (("success", "success", "success"), (False, True)),
        (("success", "success", "skipped"), (False, True)),
        (("cancelled", "skipped", "skipped"), (False, False)),
        (("success", "cancelled", "skipped"), (False, False)),
    ],
)
def test_the_nightly_steps_split_the_runs_as_intended(tmp_path, results, expected):
    """``needs.*.result`` of (lint, unit, integration) → (notify fires, close fires).

    The two step conditions are taken from the workflow and evaluated as written
    (``needs.*.result`` becomes ``needs['*'].result``, which is the same value
    in JavaScript). A cancelled run is neither a failure nor a recovery, so it
    must fire neither step.
    """
    notify = _issue_step("test.yml", "notify")["if"].replace("needs.*.result", "needs['*'].result")
    close = _issue_step("test.yml", "close")["if"].replace("needs.*.result", "needs['*'].result")
    script = tmp_path / "table.js"
    script.write_text(
        "const needs = { '*': { result: JSON.parse(process.argv[2]) } };\n"
        "const contains = (items, item) => items.some(i => i === item);\n"
        f"const fired = [{notify}, {close}];\n"
        "process.stdout.write(JSON.stringify(fired));\n",
        encoding="utf-8",
    )
    assert NODE is not None
    proc = subprocess.run(
        [NODE, str(script), json.dumps(results)], capture_output=True, text=True, encoding="utf-8"
    )

    assert proc.returncode == 0, proc.stderr
    assert tuple(json.loads(proc.stdout)) == expected


# ---------------------------------------------------------------------------
# a failed run
# ---------------------------------------------------------------------------


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_failure_opens_the_issue_when_none_is_open(tmp_path, workflow):
    calls = _run_script(tmp_path, _issue_step(workflow, "notify")["with"]["script"], [])

    assert [name for name, _ in calls] == ["listForRepo", "create"]
    created = calls[1][1]
    assert created["title"] == f"{TITLES[workflow]} (123)"
    assert created["labels"] == ["cron-failure"]
    assert RUN_URL in created["body"]


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_failure_comments_on_the_open_issue_instead_of_opening_another(tmp_path, workflow):
    calls = _run_script(
        tmp_path, _issue_step(workflow, "notify")["with"]["script"], [_issue(workflow, number=9)]
    )

    assert [name for name, _ in calls] == ["listForRepo", "createComment"]
    assert calls[1][1]["issue_number"] == 9
    assert RUN_URL in calls[1][1]["body"]


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_failure_never_comments_on_another_workflows_issue(tmp_path, workflow):
    foreign = _issue(OTHER_WORKFLOW if workflow != OTHER_WORKFLOW else "test.yml", number=5)
    calls = _run_script(tmp_path, _issue_step(workflow, "notify")["with"]["script"], [foreign])

    assert [name for name, _ in calls] == ["listForRepo", "create"]


# ---------------------------------------------------------------------------
# a green run
# ---------------------------------------------------------------------------


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_green_run_closes_the_issue_and_says_why(tmp_path, workflow):
    calls = _run_script(
        tmp_path, _issue_step(workflow, "close")["with"]["script"], [_issue(workflow, number=9)]
    )

    assert [name for name, _ in calls] == ["listForRepo", "createComment", "update"]
    assert calls[1][1]["issue_number"] == 9
    assert calls[1][1]["body"].startswith("Green again")
    assert RUN_URL in calls[1][1]["body"]
    assert calls[2][1]["state"] == "closed"
    assert calls[2][1]["state_reason"] == "completed"


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_green_run_leaves_another_workflows_issue_alone(tmp_path, workflow):
    """The reason this is behaviour and not a comment: a green nightly says
    nothing about a red bandit or docker cron."""
    foreign = _issue(OTHER_WORKFLOW if workflow != OTHER_WORKFLOW else "test.yml", number=5)
    calls = _run_script(tmp_path, _issue_step(workflow, "close")["with"]["script"], [foreign])

    assert [name for name, _ in calls] == ["listForRepo"]


@requires_node
@pytest.mark.parametrize("workflow", TITLES)
def test_a_green_run_with_nothing_open_touches_nothing(tmp_path, workflow):
    calls = _run_script(tmp_path, _issue_step(workflow, "close")["with"]["script"], [])

    assert [name for name, _ in calls] == ["listForRepo"]


@requires_node
def test_a_green_run_closes_every_open_issue_of_its_own(tmp_path):
    calls = _run_script(
        tmp_path,
        _issue_step("test.yml", "close")["with"]["script"],
        [_issue("test.yml", number=4), _issue("test.yml", number=9)],
    )

    closed = [args["issue_number"] for name, args in calls if name == "update"]
    assert closed == [4, 9]
