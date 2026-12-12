"""Shared pytest configuration for the MediaScribe test suite.

把仓库根加进 sys.path, 取代此前 60+ 个测试文件各自复制的
``ROOT = Path(__file__).parent.parent.parent; sys.path.insert(...)``
样板(2026-10-03 审查收敛)。存量文件里的样板保留不动 —— 多余但无害;
新增测试直接 ``import mediascribe...`` 即可, 不再做路径体操。
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def running_loop_in_main_thread() -> asyncio.AbstractEventLoop | None:
    """Return the event loop that is still running in the main thread, if any.

    A failed sync Playwright launch returns to its caller without unwinding
    its own loop, which leaves the main thread logically inside
    ``run_forever``.  From then on every ``asyncio.run()`` in that thread
    fails with "cannot be called from a running event loop".
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


@pytest.fixture(autouse=True)
def _no_real_playwright(request, monkeypatch):
    """No test below the ``network`` marker may start a real browser.

    The downloader tests are all supposed to mock Playwright.  When one of
    them misses, the outcome depends on the machine: without an installed
    browser it is a confusing ``BrowserType.launch`` crash, with one the
    "mocked" test quietly opens douyin.com.  Both happened repeatedly in CI
    (2026-09-15, 2026-10-24..28, 2026-12-11) because the browser singleton in
    ``mediascribe.browser`` was reset underneath a test.  Refusing loudly
    turns either outcome into a failure that names the real problem.
    Tests marked ``network`` opt out; a test that needs its own stand-in
    patches ``playwright.sync_api.sync_playwright`` on top of this guard.
    """
    if request.node.get_closest_marker("network") is not None:
        return
    try:
        import playwright.sync_api
    except ImportError:
        return

    def _refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "real Playwright was started from a test that is supposed to be mocked "
            "(a mock was bypassed or the browser singleton was reset); "
            "mark the test with `network` to opt out"
        )

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", _refuse)


@pytest.fixture(autouse=True)
def _no_running_loop_left_behind():
    """Fail the test that leaks a running event loop into the main thread.

    The leak is invisible in the polluter and only surfaces much later, in
    whichever unrelated test next calls ``asyncio.run()`` (run 48834734431:
    two semaphore tests failed 50 % into the session, the cause sat at 4 %).
    Checking after every test reports the leak where it happens.
    """
    yield
    loop = running_loop_in_main_thread()
    if loop is not None:
        pytest.fail(
            "test left a running event loop in the main thread "
            f"({loop!r}); later asyncio.run() calls in this thread will fail. "
            "Typical cause: a sync Playwright session that was started and "
            "never stopped.",
            pytrace=False,
        )


def pytest_configure(config) -> None:
    """Keep automatic product telemetry out of real user profiles during tests."""
    test_data = Path(tempfile.gettempdir()) / "mediascribe-pytest-events"
    test_data.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MEDIASCRIBE_APP_DATA", str(test_data))
    os.environ.setdefault("MEDIASCRIBE_EVENT_DB", str(test_data / "events.sqlite3"))
    os.environ.setdefault("MEDIASCRIBE_INTERNAL_TEST", "1")


@pytest.fixture(scope="session", autouse=True)
def isolated_test_workspace(tmp_path_factory) -> Path:
    """Point ``MEDIASCRIBE_WORKSPACE`` at a session-scoped temporary directory.

    The web app resolves its default workspace from that environment
    variable, so any test that does **not** pass an explicit ``workspace=``
    used to write its job rows and transcripts into the *real* workspace
    (the repository's ``web-workspace/`` when pytest runs from the repo
    root).  Isolating the variable keeps every test inside a throw-away
    directory.

    The directory is session-scoped on purpose: a per-test directory would
    be rebuilt for every case and would multiply filesystem churn.
    """
    workspace = tmp_path_factory.mktemp("mediascribe-test-workspace")
    previous = os.environ.get("MEDIASCRIBE_WORKSPACE")
    os.environ["MEDIASCRIBE_WORKSPACE"] = str(workspace)
    try:
        yield workspace
    finally:
        if previous is None:
            os.environ.pop("MEDIASCRIBE_WORKSPACE", None)
        else:
            os.environ["MEDIASCRIBE_WORKSPACE"] = previous
