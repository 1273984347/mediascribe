"""mediascribe.security 的测试 —— 迁入自 tests/test_coverage_gaps.py(按被测模块归位)。"""

from __future__ import annotations

###########################################################################
# 迁入自 tests/test_coverage_gaps.py —— TestSecurityExtras(mediascribe.security)
###########################################################################


class TestSecurityExtras:
    """Edge cases for check_url_safety / sanitize_filename."""

    def test_check_url_safety_trusted_subdomain(self):
        from mediascribe.security import check_url_safety

        ok, reason = check_url_safety("https://www.bilibili.com/video/BV1")
        assert ok is True and reason == "OK"
        ok, reason = check_url_safety("https://m.bilibili.com/video/BV1")
        assert ok is True and reason == "OK"
        # Untrusted
        ok, reason = check_url_safety("https://evil.com/x")
        assert ok is False and "Untrusted" in reason

    def test_check_url_safety_custom_allowed_domains(self):
        from mediascribe.security import check_url_safety

        ok, _ = check_url_safety(
            "https://my-mirror.example.com/foo",
            allowed_domains={"my-mirror.example.com"},
        )
        assert ok is True

    def test_sanitize_filename_extreme_inputs(self):
        from mediascribe.security import sanitize_filename

        # Empty / None
        assert sanitize_filename("") == "unnamed"
        assert sanitize_filename(None) == "unnamed"  # type: ignore[arg-type]
        # Whitespace-only
        assert sanitize_filename("   ") == "unnamed"
        # Path separators
        assert "/" not in sanitize_filename("a/b/c")
        assert "\\" not in sanitize_filename("a\\b\\c")
        # Parent ref
        assert ".." not in sanitize_filename("..")
        # Length cap with extension preserved
        long = "a" * 250 + ".mp4"
        out = sanitize_filename(long, max_length=50)
        assert len(out) <= 50
        assert out.endswith(".mp4")
