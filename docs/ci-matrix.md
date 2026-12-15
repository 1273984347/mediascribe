# CI matrix

The repo runs different job sets depending on the trigger:
**PR / push to main** runs the fast gate; **tags** run the full matrix.
There is no `develop` branch — the earlier `develop` entries were dead
configuration and were removed on 2026-12-03. Source of truth:
`.github/workflows/test.yml`.

## Jobs

| Job | Purpose | Trigger | Matrix |
|-----|---------|---------|--------|
| `lint` | `actionlint` on the workflow files + `ruff check .` + `ruff format --check .` + repository hygiene (no machine-specific or private content in tracked files) + `mypy mediascribe`. Lint tool versions come from the `dev` extra — `pyproject.toml` is the single source of truth; the actionlint release is pinned in `scripts/gates/actionlint_gate.py` | every PR/push to main | 1 cell |
| `unit` | fast unit suite (`-m "not integration and not network"`, `--ignore=tests/test_e2e_real_urls.py`) **with coverage** (`pytest --cov`, **75 %** floor matching the README badge; Codecov + `coverage.xml` artifact uploaded here) | every PR/push to main | Ubuntu × py3.11, 3.12 |
| `integration` | `-m integration` selection (the real-URL E2E in `tests/test_e2e_real_urls.py`); the Windows py3.11 cell instead runs the full `-m "not network"` suite as a regression guard | push to main / tags / nightly cron / manual dispatch with `run_integration=true` (add `nightly_deps=true` for the nightly environment, see [Nightly runs](#nightly-runs)) | Ubuntu+Windows × py3.11, 3.12 |
| `matrix` | full cross-platform smoke | tags only | Ubuntu/macOS/Windows × py3.11, 3.12, 3.13 (macOS: 2 of 3) |

There is no standalone `coverage` job since 2026-11-21: it duplicated
the `unit` selection exactly, so `pytest --cov` now runs **inside**
`unit` (one install, one test pass).

actionlint is the only check that can catch a workflow file GitHub rejects
before starting a single job, because the job that would check the file is
part of the file being rejected. Five runs failed that way before the step
existed (one on 2026-11-21 and four across three pushes on 2026-10-06);
running actionlint on those commits reports the cause each time.

Test jobs install through **pip + cache** (`uv` is used only in `lint`,
where it measured 4× faster on a two-tool install). The integration job runs
the `integration` selection on Ubuntu and Windows; those tests only exercise
URL parsing and **do not install Playwright Chromium** — the four Playwright
steps were removed on 2026-11-22. No test may open a browser: the Windows
py3.11 cell runs the whole non-network suite, and `tests/conftest.py` guards
it with two autouse fixtures — one fails any test below the `network` marker
that reaches real Playwright, the other fails any test that leaves a running
event loop in the main thread. The guards exist because the mocked browser
tests in `tests/test_browser_module.py` did reach real Playwright three
times (2026-09-15, 2026-10-24..28, 2026-12-11) when the singleton in
`mediascribe.browser` was reset underneath them. WhisperX is installed only
for nightly, tag coverage and on-demand nightly reproductions; the other
cells deliberately skip it because
`pyannote → speechbrain → lightning` added ~1m40s per job (torch itself is
already present through the `ocr` extra).

Every test job installs the `ocr` extra. Only the OCR-specific cases
degrade through `patch.dict(sys.modules, {...: None})`, but `easyocr` also
brings in `torch`, which several whisper cache tests rely on directly —
`_get_cached_model()` checks `torch is None` before using the fake module
passed by the test. Removing `ocr` made both unit cells fail with
`ModuleNotFoundError: No module named 'torch'` on 2026-12-03.

WhisperX is still omitted from the normal cells: what that removal saves is
the `pyannote → speechbrain → lightning` chain (~1m40s per job), not torch
itself, since `ocr` already supplies it.

## Nightly runs

The nightly cron is the dependency-drift detector. It is the only regular
run that installs the `whisperx` extra, so it resolves a different
environment than the push cells do (on 2026-12-09: torch 2.8 instead of
2.15) — a green push run therefore says nothing about the nightly. Two
rules follow from a four-day streak of red nightlies on one unchanged
commit:

- **It reports every failure.** Push and tag runs stop after three failures
  for fast feedback; the nightly runs to the end (`PYTEST_MAXFAIL=0`),
  because the early stop hid one failure behind another and each fix only
  revealed the next one a day later.
- **It can be reproduced on demand.** `workflow_dispatch` with
  `run_integration=true` and `nightly_deps=true` installs the nightly
  dependency set and applies the same pytest limit, so a nightly fix is
  verified in minutes instead of at the next cron.

`tests/test_workflow_hygiene.py` pins both rules.

**The unit cells are pinned.** Their install step sets
`PIP_CONSTRAINT=constraints/ci-py<version>.txt`, so a push run reproduces
the environment of the last green run instead of re-resolving "today's
PyPI" (the 2026-09-10 → 2026-12-12 window had 11 drift-caused red runs).
Each file pins exactly what that cell resolved — py3.11 and py3.12
deliberately differ on six packages (`numpy`, `scipy`, `av`, `networkx`,
`tifffile`, `setuptools`) because each Python version resolves its own
wheels. Rebuild them from a green run's install log with
`constraints/build_constraints.py`. The nightly **never** sets
`PIP_CONSTRAINT`: it stays the drift detector, and the push-green ≠
nightly-green divergence is that design, not a bug.

- **Its issue closes itself.** A red nightly opens, or comments on, an issue
  labelled `cron-failure`. The next green nightly comments on that issue and
  closes it, so an open issue always means "still broken" and never "fixed but
  nobody closed it". A cancelled run does neither: it is evidence of neither a
  failure nor a recovery. The weekly `bandit.yml` cron does the
  same, and each workflow only touches the issue it opened itself — a green
  nightly never closes a red bandit cron. `tests/test_cron_issue.py` runs the
  issue scripts in node and pins all of this.

ffmpeg/ffprobe installation lives in exactly one place:
`.github/actions/setup-ffmpeg` (BtbN static builds on Linux and Windows,
Homebrew on macOS). Four jobs call it — `unit`, `integration`, `matrix`, and
release's `first-success`. `tests/test_workflow_hygiene.py` fails the build if
any workflow starts inlining the download again, if a job that needs ffmpeg
stops calling the action, or if a matrix job names its artifact without a
matrix variable (`upload-artifact@v4` rejects duplicate names within a run).

## The local gate

`python scripts/gates/pre_push_gate.py` runs CI's checks on the developer
machine before a push, with the same selection, so that what fails here would
have failed there — minutes earlier and without a queue. `make gate`,
`just gate`, `make push` and `just push` call it.

| Step | Mirrors | When |
|---|---|---|
| repository hygiene | `lint` job | always |
| actionlint | `lint` job | always |
| `ruff check`, `ruff format --check`, `mypy` | `lint` job (`mypy --platform linux`, the view CI takes) | always |
| bandit, MEDIUM and above | `bandit.yml` | always |
| `mkdocs build --strict` | `docs.yml` | only when the push touches the inputs of `docs.yml`; the site is built into a temporary directory |
| pytest, unit selection | `unit` job | always |

- A missing tool is never skipped silently. The gate names the step that went
  unchecked, how to install the tool, and the flag that skips it on purpose
  (`--no-actionlint`, `--no-bandit`, `--no-docs`; `--no-hygiene`, `--no-lint`
  and `--no-test` turn whole groups off).
- Bandit comes with `requirements-dev.txt`; MkDocs with
  `requirements-docs.txt`, and it is only needed when documentation changes.
- actionlint needs no installation: on its first run the gate downloads the
  pinned release, compares it with a pinned SHA-256 and keeps it under the
  user's cache directory, outside the repository. An `actionlint` already on
  `PATH` is used instead.
- The gate scripts write their status lines with ✅ and ❌. Where the console
  cannot show them (a GBK-encoded Windows shell), the characters appear as
  escapes such as `\u2705`; the gate never fails on its own output.

The release workflow builds sdist/wheel, prepares an offline wheelhouse and a
fixed faster-whisper model revision, then runs
`scripts/gates/first_success_gate.py` in a fresh venv against the golden local
WAV. PyPI and GitHub publishing depend on that first-success gate.

Measured wall times for main-push `Tests` runs (diagnosis report:
`output/reports/ci-perf-diagnosis-2026-11-22.md`): 6m43s (pre-4811cff)
→ 5m51s (dedup round) → ~3-4m expected with a warm uv cache.

The `lint` and `unit` jobs are **gating**: a red light
on any of them blocks merge.  `bandit.yml` runs a single-Ubuntu
Bandit scan on paths touching production code (**MEDIUM+ blocks**);
the release workflow re-runs it gating on **HIGH only**, so a medium
finding stops the merge but does not by itself stop a tag release.

## Docs gate

- `docs.yml` builds the site with `mkdocs build --strict` on **every PR that
  touches `docs/**`, `mkdocs.yml` or `requirements-docs.txt`**, and deploys
  only from `main`. Doc dependencies are pinned in `requirements-docs.txt`
  (`mkdocs<2` / `mkdocs-material<10`) because MkDocs 2.0 removes the plugin
  system and has no migration path.

The [local gate](#the-local-gate) watches the same inputs for the
documentation: it builds the site when `docs.yml` would.
`tests/test_pre_push_gate.py` fails if the gate's trigger paths drift from
the docs workflow.

## Python floor

`requires-python = ">=3.11"` (pyproject.toml).  3.8/3.9/3.10 are
EOL; the oldest interpreter CI exercises is 3.11.  WhisperX is
only exercised on 3.11/3.12 (its support for brand-new CPython
releases lags).

## Concurrency

`test.yml` cancels in-progress runs of the same branch unless the branch
is `main` or a tag (so we always see the result of every commit
on `main`, and never cancel a release run).

`bandit.yml` keys its concurrency group on the **event
name** as well as the ref, so a weekly cron run can never be cancelled by a
concurrent push — a cancelled run reports neither success nor failure, so it
neither opens nor closes a `cron-failure` issue.

`release.yml` serialises on `release-<ref>` with `cancel-in-progress: false`:
two concurrent publishes would race on an immutable PyPI version.

## Adding a new Python or OS

1. Edit the matrix in `.github/workflows/test.yml`.
2. Update the `requires-python` field and classifiers in
   `pyproject.toml` if you are changing the floor.
3. Update this page so the table above stays honest.
4. Push — the matrix will refresh on the next run.
