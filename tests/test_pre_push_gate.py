"""Tests for scripts/gates/pre_push_gate.py — the pre-push gate.

The gate shells out to real tools. Here every tool is replaced by a recorder,
so the tests state which steps run, in what order, with which arguments, and
what happens when a tool is missing. ``TestWiring`` reads the CI workflows and
pins the gate to them, so "same as CI" is a checked claim and not a comment.

The gate's own file actions (the ``.github`` check, the tool download) are
covered in ``tests/test_actionlint_gate.py``.
"""

from __future__ import annotations

import builtins
import importlib.util
import io
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# scripts/ has no package marker — load the gate by file location, the same
# way tests/test_repo_hygiene_gate.py does.
_SPEC = importlib.util.spec_from_file_location(
    "pre_push_gate", ROOT / "scripts" / "gates" / "pre_push_gate.py"
)
assert _SPEC is not None and _SPEC.loader is not None  # noqa: S101 - test assert
pre_push_gate = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("pre_push_gate", pre_push_gate)
_SPEC.loader.exec_module(pre_push_gate)

ALWAYS_ON = [
    "repo hygiene",
    "actionlint",
    "ruff check",
    "ruff format --check",
    "mypy (linux view)",
    "bandit (medium and above)",
    "pytest (unit selection)",
]
DOCS_STEP = "mkdocs build --strict"
DOCKER_STEP = "docker build"


class Tools:
    """Stands in for every tool the gate runs."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, list[str]]] = []
        self.failing: set[str] = set()
        self.changed: set[str] | None = set()
        self.modules: set[str] = {"bandit", "mkdocs"}
        self.docker: str | None = None
        self.removed_images: list[str] = []

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.steps]

    @property
    def args_by_label(self) -> dict[str, list[str]]:
        return dict(self.steps)

    def run(self, label: str, args: list[str]) -> bool:
        self.steps.append((label, args))
        return label not in self.failing


@pytest.fixture
def tools(monkeypatch) -> Tools:
    fake = Tools()
    monkeypatch.setattr(pre_push_gate, "_run", fake.run)
    monkeypatch.setattr(pre_push_gate, "changed_paths", lambda: fake.changed)
    monkeypatch.setattr(pre_push_gate, "_module_available", lambda name: name in fake.modules)
    monkeypatch.setattr(pre_push_gate, "_docker", lambda: fake.docker)
    monkeypatch.setattr(
        pre_push_gate, "remove_built_image", lambda docker: fake.removed_images.append(docker)
    )
    return fake


# ---------------------------------------------------------------------------
# the always-on steps
# ---------------------------------------------------------------------------


def test_a_clean_push_runs_every_always_on_step_in_order(tools):
    assert pre_push_gate.main([]) == 0
    assert tools.labels == ALWAYS_ON


def test_a_failed_step_fails_the_gate_and_the_later_steps_still_run(tools, capsys):
    """One run, every problem: the gate must not stop at the first failure."""
    tools.failing = {"ruff check"}
    assert pre_push_gate.main([]) == 1
    assert tools.labels == ALWAYS_ON
    assert "可以 push" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flag", "gone"),
    [
        ("--no-hygiene", ["repo hygiene"]),
        ("--no-actionlint", ["actionlint"]),
        ("--no-lint", ["actionlint", "ruff check", "ruff format --check", "mypy (linux view)"]),
        ("--no-bandit", ["bandit (medium and above)"]),
        ("--no-test", ["pytest (unit selection)"]),
    ],
)
def test_a_skip_flag_removes_exactly_its_own_steps(tools, flag, gone):
    assert pre_push_gate.main([flag]) == 0
    assert tools.labels == [label for label in ALWAYS_ON if label not in gone]


def test_skipping_every_check_is_refused():
    assert pre_push_gate.main(["--no-lint", "--no-bandit", "--no-test"]) == 2


def test_every_step_runs_the_tool_it_names(tools):
    pre_push_gate.main([])
    args = tools.args_by_label
    gates = Path("scripts") / "gates"
    assert (
        Path(args["actionlint"][1]).relative_to(pre_push_gate.ROOT) == gates / "actionlint_gate.py"
    )
    assert (
        Path(args["repo hygiene"][1]).relative_to(pre_push_gate.ROOT)
        == gates / "repo_hygiene_gate.py"
    )
    assert args["ruff check"][1:] == ["-m", "ruff", "check", "."]
    assert args["ruff format --check"][1:] == ["-m", "ruff", "format", "--check", "."]
    assert args["mypy (linux view)"][1:] == ["-m", "mypy", "mediascribe", "--platform", "linux"]
    assert args["bandit (medium and above)"][1:] == ["-m", "bandit", *pre_push_gate.BANDIT_ARGS]
    assert args["pytest (unit selection)"][1:] == ["-m", "pytest", *pre_push_gate.PYTEST_ARGS]


def test_the_gate_survives_a_console_that_cannot_show_its_symbols(tools, monkeypatch):
    """Seen for real on 2026-12-13: with PYTHONUTF8 unset, a Chinese Windows
    shell hands Python a GBK stdout as soon as the output is redirected or
    piped — and GBK has no ✅. The gate died on its own status line, so a
    clean tree came out as a failed gate with a traceback naming no check."""
    buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buffer, encoding="gbk", write_through=True))

    assert pre_push_gate.main([]) == 0

    text = buffer.getvalue().decode("gbk")
    assert "\\U0001f7e2 门禁全部通过" in text, "the symbol becomes an escape"
    assert "可以 push" in text, "while the words stay readable"


def test_a_real_step_reports_under_a_console_that_cannot_show_its_symbols(monkeypatch):
    """The same, through the real ``_run``: two tiny child processes stand in
    for the tools, so both the ✅ and the ❌ line are written for real."""
    buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buffer, encoding="gbk", write_through=True))
    pre_push_gate._forgiving_console()

    assert pre_push_gate._run("passing", [sys.executable, "-c", "pass"]) is True
    assert pre_push_gate._run("failing", [sys.executable, "-c", "raise SystemExit(1)"]) is False

    text = buffer.getvalue().decode("gbk")
    assert "\\u2705 passing" in text
    assert "\\u274c failing" in text


def test_step_headings_are_flushed_before_the_tool_runs(monkeypatch):
    """A tool writes straight to the terminal, while the gate's own lines sit
    in a buffer whenever stdout is a file. Unflushed, every gate log showed the
    heading and the command *below* the tool's output."""
    flushed: list[str] = []
    print_ = builtins.print

    def recording_print(*args, flush=False, **kwargs):
        if flush:
            flushed.append(str(args[0]))
        return print_(*args, flush=flush, **kwargs)

    monkeypatch.setattr(builtins, "print", recording_print)

    assert pre_push_gate._run("tool", [sys.executable, "-c", "pass"]) is True

    assert flushed == ["\n=== tool ===", "$ " + sys.executable + " -c pass"]


# ---------------------------------------------------------------------------
# tools that are not installed
# ---------------------------------------------------------------------------


def test_a_missing_bandit_is_said_out_loud_and_fails_the_gate(tools, capsys):
    """Skipping it silently would make the gate agree with a CI that is not
    run: a push that passes here must pass there."""
    tools.modules = set()
    assert pre_push_gate.main([]) == 1
    assert "bandit (medium and above)" not in tools.labels
    out = capsys.readouterr().out
    assert "requirements-dev.txt" in out
    assert "--no-bandit" in out


def test_a_missing_docs_tool_is_said_out_loud_only_when_the_docs_changed(tools, capsys):
    tools.modules = {"bandit"}
    tools.changed = {"docs/index.md"}
    assert pre_push_gate.main([]) == 1
    assert DOCS_STEP not in tools.labels
    out = capsys.readouterr().out
    assert "requirements-docs.txt" in out
    assert "--no-docs" in out


def test_a_missing_docs_tool_costs_nothing_when_the_docs_are_untouched(tools, capsys):
    tools.modules = {"bandit"}
    tools.changed = {"mediascribe/browser.py"}
    assert pre_push_gate.main([]) == 0
    assert "没有检查" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# the documentation build
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "docs/index.md",
        "docs/assets/banner.jpg",
        "mkdocs.yml",
        "requirements-docs.txt",
        ".github/workflows/docs.yml",
    ],
)
def test_the_docs_are_built_when_their_inputs_change(tools, path):
    tools.changed = {path}
    assert pre_push_gate.main([]) == 0
    assert DOCS_STEP in tools.labels


@pytest.mark.parametrize(
    "changed",
    [set(), {"mediascribe/browser.py"}, {"README.md"}, {"docs.py"}, {".github/workflows/test.yml"}],
)
def test_untouched_documentation_costs_no_build(tools, changed):
    tools.changed = changed
    assert pre_push_gate.main([]) == 0
    assert DOCS_STEP not in tools.labels


def test_when_the_change_set_is_unknown_the_docs_are_built(tools):
    """An unknown diff is not an empty one: err towards running the check."""
    tools.changed = None
    assert pre_push_gate.main([]) == 0
    assert DOCS_STEP in tools.labels


def test_the_site_is_built_outside_the_repository_and_removed_afterwards(
    tools, tmp_path, monkeypatch
):
    monkeypatch.setattr(pre_push_gate, "ROOT", tmp_path / "repo")
    seen: dict[str, object] = {}
    record = tools.run

    def run(label: str, args: list[str]) -> bool:
        if label == DOCS_STEP:
            site = Path(args[args.index("-d") + 1])
            seen["site"] = site
            seen["existed_during_build"] = site.is_dir()
        return record(label, args)

    monkeypatch.setattr(pre_push_gate, "_run", run)
    tools.changed = {"docs/index.md"}

    assert pre_push_gate.main([]) == 0

    site = seen["site"]
    assert isinstance(site, Path)
    assert seen["existed_during_build"] is True
    assert not site.is_relative_to(tmp_path / "repo"), "the site must not land in the checkout"
    assert not site.exists(), "the site must not outlive the gate run"


def test_the_docs_build_is_strict_and_can_be_skipped(tools):
    tools.changed = {"docs/index.md"}
    assert pre_push_gate.main(["--no-docs"]) == 0
    assert DOCS_STEP not in tools.labels

    tools.steps.clear()
    pre_push_gate.main([])
    build = tools.args_by_label[DOCS_STEP]
    assert build[1:-1] == ["-m", "mkdocs", "build", "--strict", "-d"]
    assert Path(build[-1]).is_absolute()


# ---------------------------------------------------------------------------
# the docker build
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", pre_push_gate.DOCKER_INPUTS)
def test_changed_image_inputs_are_pointed_at_without_building(tools, capsys, path):
    """Building takes minutes and installs torch; it never happens unasked."""
    tools.changed = {path}
    assert pre_push_gate.main([]) == 0
    assert DOCKER_STEP not in tools.labels
    out = capsys.readouterr().out
    assert "--docker" in out
    assert "CI" in out


def test_untouched_image_inputs_stay_quiet(tools, capsys):
    tools.changed = {"mediascribe/browser.py", "docs/index.md"}
    assert pre_push_gate.main([]) == 0
    assert "=== docker ===" not in capsys.readouterr().out


def test_docker_on_the_machine_does_not_mean_a_build(tools):
    tools.docker = "/usr/bin/docker"
    assert pre_push_gate.main([]) == 0
    assert DOCKER_STEP not in tools.labels


def test_asked_for_the_image_is_built_and_its_tag_dropped(tools):
    tools.docker = "/usr/bin/docker"
    assert pre_push_gate.main(["--docker"]) == 0
    assert tools.args_by_label[DOCKER_STEP] == [
        "/usr/bin/docker",
        "build",
        "-t",
        pre_push_gate.DOCKER_TAG,
        str(pre_push_gate.ROOT),
    ]
    assert tools.removed_images == ["/usr/bin/docker"]


def test_asked_for_without_docker_it_says_so_and_fails(tools, capsys):
    tools.docker = None
    assert pre_push_gate.main(["--docker"]) == 1
    assert DOCKER_STEP not in tools.labels
    assert "--docker" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# what counts as "changed"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (None, True),
        ({"docs/index.md"}, True),
        ({"docs/a/b/c.md"}, True),
        ({"mkdocs.yml"}, True),
        ({"docs.py"}, False),
        ({"docs2/index.md"}, False),
        ({"mediascribe/mkdocs.yml"}, False),
        (set(), False),
    ],
)
def test_directory_inputs_cover_their_children_and_nothing_else(changed, expected):
    assert pre_push_gate.touches(changed, pre_push_gate.DOCS_INPUTS) is expected


def _git(cwd: Path, *args: str) -> None:
    """Run git in a throwaway repository: no signature, no hooks, no CRLF games."""
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=gate-test",
            "-c",
            "user.email=gate-test@example.invalid",
            *args,
        ],
        cwd=str(cwd),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def clone(tmp_path) -> Path:
    """A clone whose branch is one commit ahead of its origin/main."""
    upstream = tmp_path / "upstream"
    (upstream / "docs").mkdir(parents=True)
    (upstream / "tracked.txt").write_text("v1\n")
    (upstream / "docs" / "old.md").write_text("old\n")
    _git(upstream, "init", "-q", "-b", "main")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "base")

    work = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    (work / "tracked.txt").write_text("v2\n")
    _git(work, "mv", "docs/old.md", "docs/new.md")
    _git(work, "commit", "-q", "-am", "branch work")
    return work


def test_changed_paths_cover_committed_staged_unstaged_and_untracked_work(clone, monkeypatch):
    (clone / "staged.txt").write_text("s\n")
    _git(clone, "add", "staged.txt")
    (clone / "tracked.txt").write_text("v3\n")
    (clone / "untracked.txt").write_text("u\n")
    (clone / "ignored.txt").write_text("i\n")
    (clone / ".gitignore").write_text("ignored.txt\n")
    monkeypatch.setattr(pre_push_gate, "ROOT", clone)

    changed = pre_push_gate.changed_paths()

    assert changed is not None
    assert {"tracked.txt", "docs/new.md", "staged.txt", "untracked.txt", ".gitignore"} <= changed
    assert "ignored.txt" not in changed


def test_without_a_remote_the_branch_is_compared_with_local_main(clone, monkeypatch):
    _git(clone, "checkout", "-q", "-b", "feature")
    (clone / "docs" / "feature.md").write_text("f\n")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "feature")
    _git(clone, "remote", "remove", "origin")
    monkeypatch.setattr(pre_push_gate, "ROOT", clone)

    assert pre_push_gate.changed_paths() == {"docs/feature.md"}


def test_with_nothing_to_compare_against_the_change_set_is_unknown(tmp_path, monkeypatch):
    lonely = tmp_path / "lonely"
    lonely.mkdir()
    (lonely / "a.txt").write_text("a\n")
    _git(lonely, "init", "-q", "-b", "feature")
    _git(lonely, "add", "-A")
    _git(lonely, "commit", "-q", "-m", "one")
    monkeypatch.setattr(pre_push_gate, "ROOT", lonely)

    assert pre_push_gate.changed_paths() is None


# ---------------------------------------------------------------------------
# wiring — the gate and CI are two halves of one claim
# ---------------------------------------------------------------------------


def _workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _verdict_tokens(tokens: list[str]) -> list[str]:
    """The tokens that decide pass or fail: not the report format or its file."""
    kept: list[str] = []
    skip_value = False
    for token in tokens:
        if skip_value:
            skip_value = False
            continue
        if token in ("-f", "-o"):
            skip_value = True
            continue
        if token == "||":
            break
        if token != "-q":
            kept.append(token)
    return kept


def _first_bandit_command(script: str) -> list[str]:
    """Tokens of the first bandit invocation in a workflow run script."""
    for line in script.replace("\\\n", " ").splitlines():
        tokens = shlex.split(line)
        if tokens[:1] == ["bandit"]:
            return tokens[1:]
    raise AssertionError("no bandit command in the workflow")


class TestWiring:
    def test_the_ci_lint_job_runs_actionlint_before_any_lint_tool(self):
        steps = _workflow("test.yml")["jobs"]["lint"]["steps"]
        runs = [step.get("run", "") for step in steps]
        actionlint = next(i for i, run in enumerate(runs) if "actionlint_gate.py" in run)
        ruff = next(i for i, run in enumerate(runs) if run.startswith("ruff check"))
        assert actionlint < ruff, (
            "a workflow GitHub rejects is the cheapest failure to report, and the "
            "gate needs no lint tools installed"
        )

    def test_the_pre_push_gate_runs_actionlint(self):
        source = (ROOT / "scripts" / "gates" / "pre_push_gate.py").read_text(encoding="utf-8")
        assert "actionlint_gate.py" in source

    def test_bandit_judges_exactly_what_ci_judges(self):
        script = next(
            step["run"]
            for step in _workflow("bandit.yml")["jobs"]["bandit"]["steps"]
            if step.get("name") == "Run Bandit"
        )
        assert _verdict_tokens(_first_bandit_command(script)) == _verdict_tokens(
            pre_push_gate.BANDIT_ARGS
        )

    @pytest.mark.parametrize(
        ("workflow", "inputs"),
        [("docs.yml", pre_push_gate.DOCS_INPUTS), ("docker.yml", pre_push_gate.DOCKER_INPUTS)],
    )
    def test_conditional_steps_use_the_ci_trigger_paths(self, workflow, inputs):
        """If CI builds it on a path, the gate must look at the same path."""
        triggers = _workflow(workflow)[True]
        for event in ("push", "pull_request"):
            paths = tuple(path.rstrip("*") for path in triggers[event]["paths"])
            assert paths == inputs, f"{workflow}: {event} paths differ from the gate"
