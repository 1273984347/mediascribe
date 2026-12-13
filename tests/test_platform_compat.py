"""mediascribe.platform_compat 的测试 —— 迁入自 tests/test_coverage_gaps.py 与 tests/test_coverage_gaps_2.py(按被测模块归位)。"""

from __future__ import annotations

import pytest

###########################################################################
# 迁入自 tests/test_coverage_gaps.py —— TestPlatformCompatExtras(mediascribe.platform_compat)
###########################################################################


class TestPlatformCompatExtras:
    """Cover the pure helpers (path / filename).  ffmpeg detection is
    exercised in test_cross_platform; here we just check the small
    pure functions."""

    def test_safe_filename_basic(self):
        from mediascribe.platform_compat import safe_filename

        # Strips OS-invalid chars
        assert "/" not in safe_filename("a/b")
        assert "\\" not in safe_filename("a\\b")
        assert ":" not in safe_filename("a:b")
        assert "?" not in safe_filename("a?b")
        assert "*" not in safe_filename("a*b")
        # Windows reserved names are renamed with a leading underscore
        out = safe_filename("CON")
        assert out.startswith("_") and out.upper().endswith("CON")
        # Control chars gone
        assert "\x00" not in safe_filename("a\x00b")
        # Length cap
        long = "a" * 500
        assert len(safe_filename(long)) <= 200

    def test_check_ffmpeg_returns_bool(self):
        from mediascribe.platform_compat import check_ffmpeg

        result = check_ffmpeg()
        assert isinstance(result, bool)

    def test_get_os(self):
        from mediascribe import platform_compat as pc

        os = pc.get_os()
        assert os in {"windows", "macos", "linux", "unknown"}

    def test_safe_filename_strips_control(self):
        from mediascribe.platform_compat import safe_filename

        # All control chars (< 0x20) removed
        result = safe_filename("a\x01b\x1fc")
        assert "".join(ch for ch in result if ord(ch) < 32) == ""
