"""The unit suite is hermetic, and the guards in ``tests/conftest.py`` keep it so.

Two failure classes from CI history are pinned here:

* a test that is meant to mock Playwright reached the real one because the
  browser singleton was reset underneath it (runs 35000878342,
  40107633535, 48834734431): on a runner without a browser that is a
  confusing crash, on a runner with one it silently visits douyin.com;
* a failed sync Playwright launch leaves a running event loop in the main
  thread, and unrelated ``asyncio.run()`` callers failed much later in the
  session (run 48834734431) with nothing pointing at the polluter.
"""

from __future__ import annotations

import asyncio
import unittest
import unittest.mock

import pytest
from conftest import running_loop_in_main_thread


def test_real_playwright_is_blocked_for_pytest_style_tests():
    from playwright.sync_api import sync_playwright

    with pytest.raises(AssertionError, match="real Playwright"):
        sync_playwright()


class TestGuardAppliesToUnittestCases(unittest.TestCase):
    """``tests/test_browser_module.py`` is unittest-style; the guard only
    helps if autouse fixtures reach that style too."""

    def test_real_playwright_is_blocked_for_unittest_cases(self):
        from playwright.sync_api import sync_playwright

        with self.assertRaisesRegex(AssertionError, "real Playwright"):
            sync_playwright()


def test_a_test_can_still_patch_the_factory_itself(monkeypatch):
    """The lifecycle tests in ``test_browser_module.py`` install their own
    ``sync_playwright`` mock; the guard must not get in their way.  Product
    code imports the name at call time, so that is how it is looked up here."""
    import playwright.sync_api

    fake = unittest.mock.Mock(name="sync_playwright")
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", fake)

    from playwright.sync_api import sync_playwright

    assert sync_playwright is fake
    sync_playwright()
    fake.assert_called_once_with()


def test_running_loop_detector_sees_nothing_outside_a_loop():
    assert running_loop_in_main_thread() is None


def test_running_loop_detector_sees_the_loop_it_runs_in():
    """The state a failed sync Playwright launch leaves behind is exactly
    "code running in the main thread while its loop is still running"."""

    async def probe():
        return running_loop_in_main_thread()

    loop = asyncio.new_event_loop()
    try:
        assert loop.run_until_complete(probe()) is loop
    finally:
        loop.close()
    assert running_loop_in_main_thread() is None
