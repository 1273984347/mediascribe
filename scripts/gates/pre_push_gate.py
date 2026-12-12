#!/usr/bin/env python3
"""Pre-push gate: run CI's checks here, before they run on GitHub.

Each step mirrors a CI check with the same selection, so whatever fails here
would have failed there — minutes earlier and without a queue. A failing step
does not stop the ones after it, so one run shows everything that needs fixing.

    0. repo hygiene    tracked files carry no machine-specific or private
                       content (``repo_hygiene_gate.py``; CI lint job too)
    1. actionlint      workflow files are valid (``actionlint_gate.py``; CI lint
                       job too)
    2. ruff check, ruff format --check, mypy (CI lint job)
    3. bandit          same target, exclusions and threshold as the CI bandit
                       workflow
    4. mkdocs --strict only when the inputs of the CI docs workflow changed
    5. pytest fast suite, same selection as the CI unit job

Steps 1 and 3 were added on 2026-12-13. Of the 65 failed CI runs between
2026-09-10 and 2026-12-12, eight failed on checks the local gate never made:
five never started a job because GitHub rejected the workflow file, three on
real bandit findings. Two more failed on a Dockerfile regression, and that
one stays CI's job: the docker workflow builds the image whenever its inputs
change, and a minutes-long, multi-GB build has no place in a per-push gate.
Step 4 is here for the same reason — the docs workflow builds with
``--strict``, and a page missing from the navigation fails it — not because
docs builds failed in that period.

Usage:
    python scripts/gates/pre_push_gate.py              # everything
    python scripts/gates/pre_push_gate.py --no-test    # everything but pytest

    --no-hygiene, --no-actionlint, --no-lint, --no-bandit, --no-docs, --no-test
        leave that step out (``--no-lint`` covers actionlint, ruff and mypy).
        A missing tool is never skipped silently: the gate says which step
        went unchecked, how to install the tool, and which flag skips it.

Hooking it into git (either):
    just push                 # gate first, then git push
    # or install the hook into this clone (not committed):
    #   printf '#!/bin/sh\\npython scripts/gates/pre_push_gate.py\\n' > .git/hooks/pre-push && chmod +x .git/hooks/pre-push
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Same selection as the unit job of .github/workflows/test.yml.
PYTEST_ARGS = [
    "-m",
    "not integration and not network",
    "--ignore=tests/test_e2e_real_urls.py",
    "-q",
    "--tb=short",
    "-x",
]

# Same target, exclusions and threshold as .github/workflows/bandit.yml. Only
# the report differs: CI writes a JSON file, here the findings go to stdout.
BANDIT_ARGS = [
    "-r",
    "mediascribe",
    "--exclude",
    "mediascribe/web/static,tests",
    "-ll",
    "-q",
    "-f",
    "txt",
]

# Inputs of the docs workflow (.github/workflows/docs.yml, push paths). An
# entry ending in a slash is a directory and covers everything below it.
DOCS_INPUTS = ("docs/", "mkdocs.yml", "requirements-docs.txt", ".github/workflows/docs.yml")

# Where to look for the commit the current branch diverged from, in order.
UPSTREAM_FALLBACKS = ("@{upstream}", "origin/main", "main")


def _git(*args: str) -> str | None:
    """Output of a git command run in the repository, or None when it fails."""
    proc = subprocess.run(
        ["git", *args], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8"
    )
    return proc.stdout if proc.returncode == 0 else None


def upstream_merge_base() -> str | None:
    """Commit the current branch diverged from, or None when there is none."""
    for ref in UPSTREAM_FALLBACKS:
        commit = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        base = _git("merge-base", "HEAD", commit.strip()) if commit and commit.strip() else None
        if base and base.strip():
            return base.strip()
    return None


def changed_paths() -> set[str] | None:
    """Paths that differ from what is already on the remote.

    Committed changes since the branch left its upstream (or ``origin/main``),
    staged and unstaged edits, and untracked files. None when there is no
    reference to compare with: callers then treat everything as changed rather
    than skip a check because the diff looked empty.
    """
    base = upstream_merge_base()
    if base is None:
        return None
    changed: set[str] = set()
    for args in (
        ("diff", "--name-only", "-z", base, "HEAD"),
        ("diff", "--name-only", "-z", "HEAD"),
        ("ls-files", "--others", "--exclude-standard", "-z"),
    ):
        output = _git(*args)
        if output is None:
            return None
        changed.update(path for path in output.split("\0") if path)
    return changed


def touches(changed: set[str] | None, inputs: tuple[str, ...]) -> bool:
    """Whether any changed path is one of ``inputs`` (a trailing slash: a directory)."""
    if changed is None:
        return True
    return any(
        path == entry or (entry.endswith("/") and path.startswith(entry))
        for path in changed
        for entry in inputs
    )


def _forgiving_console() -> None:
    """Let the status lines out even where the console cannot show ✅.

    On Windows without UTF-8 mode, redirected or piped output uses the ANSI
    code page — GBK on Chinese systems — which has no such character. The gate
    then died with UnicodeEncodeError on its own status line: a clean tree
    came out as a failed gate, with a traceback that named no check. Unencodable
    characters are written as escapes instead.

    The same function stands in the other gate scripts; they share no module
    on purpose, because each must run on the standard library alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (ValueError, OSError):  # not a text wrapper this process owns
            pass


def _run(label: str, args: list[str]) -> bool:
    # Flushed before the child runs: the tools write straight to the terminal,
    # and unflushed these two lines would land after their output in a log.
    print(f"\n=== {label} ===", flush=True)
    print("$ " + " ".join(args), flush=True)
    proc = subprocess.run(args, cwd=str(ROOT))
    if proc.returncode != 0:
        print(f"\n❌ {label} 失败 (exit {proc.returncode}) — 修复后再 push")
        return False
    print(f"✅ {label} 通过")
    return True


def _unchecked(label: str, install: str, skip_flag: str) -> None:
    """Say that a step did not run, how to enable it, and how to skip it on purpose."""
    print(f"\n=== {label} ===")
    print("❌ 这一步没有检查: 本机缺工具。")
    print(f"   装好再推: {install}")
    print(f"   确要跳过: python scripts/gates/pre_push_gate.py {skip_flag}")


def _module_available(name: str) -> bool:
    """Whether a tool's package can be imported. A named seam: tests patch this, not ``importlib``."""
    return importlib.util.find_spec(name) is not None


def main(argv: list[str]) -> int:
    _forgiving_console()
    do_lint = "--no-lint" not in argv
    do_test = "--no-test" not in argv
    do_hygiene = "--no-hygiene" not in argv
    do_actionlint = do_lint and "--no-actionlint" not in argv
    do_bandit = "--no-bandit" not in argv
    do_docs = "--no-docs" not in argv
    if not (do_lint or do_bandit or do_test):
        print("nothing to do: --no-lint, --no-bandit and --no-test leave no check to run")
        return 2

    gates = ROOT / "scripts" / "gates"
    ok = True
    if do_hygiene:
        # Sub-second, so it comes first: the fastest feedback wins.
        ok &= _run("repo hygiene", [sys.executable, str(gates / "repo_hygiene_gate.py")])
    if do_actionlint:
        ok &= _run("actionlint", [sys.executable, str(gates / "actionlint_gate.py")])
    if do_lint:
        ok &= _run("ruff check", [sys.executable, "-m", "ruff", "check", "."])
        ok &= _run("ruff format --check", [sys.executable, "-m", "ruff", "format", "--check", "."])
        # The Linux view on purpose: a Windows-only stub passed mypy on the
        # developer machine and failed only in CI (2026-10-29).
        ok &= _run(
            "mypy (linux view)",
            [sys.executable, "-m", "mypy", "mediascribe", "--platform", "linux"],
        )
    if do_bandit:
        if _module_available("bandit"):
            ok &= _run("bandit (medium and above)", [sys.executable, "-m", "bandit", *BANDIT_ARGS])
        else:
            _unchecked("bandit", "pip install -r requirements-dev.txt", "--no-bandit")
            ok = False

    changed = changed_paths()
    if do_docs and touches(changed, DOCS_INPUTS):
        if _module_available("mkdocs"):
            # Built into a temporary directory: the site is a CI artifact here,
            # not something to leave next to the sources.
            with tempfile.TemporaryDirectory(prefix="mediascribe-mkdocs-") as site:
                ok &= _run(
                    "mkdocs build --strict",
                    [sys.executable, "-m", "mkdocs", "build", "--strict", "-d", site],
                )
        else:
            _unchecked("mkdocs build --strict", "pip install -r requirements-docs.txt", "--no-docs")
            ok = False

    if do_test:
        ok &= _run("pytest (unit selection)", [sys.executable, "-m", "pytest", *PYTEST_ARGS])

    if ok:
        print("\n🟢 门禁全部通过 — 可以 push")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
