"""Property-based tests（冲刺 A3, 2026-12-09）

把"修过的 bug"升级为性质: 对任意生成输入成立的不变量, 而不是单点
回归样例。四组性质:

1. ``sanitize_filename`` — 输出永不含路径分隔符/父目录引用, 永非空
2. ``safe_join_path`` — 结果为 None 或严格落在 base 内(防穿越)
3. 术语替换幂等性 — 当所有 right 不含任何 wrong 时, 应用两次 == 一次
4. ``match_platform`` vs ``TRUSTED_DOMAINS`` — 平台指纹与域名白名单
   对任意生成 URL 保持一致
5. ``get_prompt_terms`` 预算钳制 — 任意 budget 下输出不超过预算硬顶
"""

import tempfile
from pathlib import Path
from urllib.parse import quote

from hypothesis import given, settings
from hypothesis import strategies as st

from mediascribe.security import TRUSTED_DOMAINS, safe_join_path, sanitize_filename
from mediascribe.url_utils import _PLATFORM_FINGERPRINTS, host_matches, match_platform

# ---------------------------------------------------------------------------
# 1. sanitize_filename
# ---------------------------------------------------------------------------

funny_text = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs",),  # 排除孤立代理对(str 无效编码)
        max_codepoint=0x9FFF,
    ),
    max_size=60,
)


class TestSanitizeFilenameProperties:
    @settings(max_examples=300, deadline=None)
    @given(name=funny_text, max_length=st.integers(min_value=1, max_value=200))
    def test_output_never_contains_separators_or_traversal(self, name, max_length):
        out = sanitize_filename(name, max_length=max_length)
        assert out, "空输入也必须回退 'unnamed', 输出永非空"
        assert "/" not in out
        assert "\\" not in out
        assert ".." not in out
        assert len(out) <= max(max_length, len("unnamed"))

    @settings(max_examples=200, deadline=None)
    @given(name=funny_text)
    def test_idempotent(self, name):
        """清洗两次与一次结果一致(固定 max_length)。"""
        assert sanitize_filename(sanitize_filename(name)) == sanitize_filename(name)

    def test_traversal_examples(self):
        """既有回归样例保留: 显式穿越串。"""
        for evil in ("../../etc/passwd", "..\\..\\win", "a/../b", "....//....//x"):
            out = sanitize_filename(evil)
            assert ".." not in out
            assert "/" not in out and "\\" not in out


# ---------------------------------------------------------------------------
# 2. safe_join_path
# ---------------------------------------------------------------------------


class TestSafeJoinPathProperties:
    @settings(max_examples=300, deadline=None)
    @given(parts=st.lists(funny_text, min_size=0, max_size=4))
    def test_result_never_escapes_base(self, parts):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            result = safe_join_path(base, *parts)
            if result is None:
                return
            resolved_base = base.resolve()
            assert result.resolve().is_relative_to(resolved_base), (
                f"逃逸: base={resolved_base} result={result.resolve()} parts={parts!r}"
            )

    def test_explicit_traversal_returns_none_or_contained(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            assert safe_join_path(base, "..", "..", "x") is None
            assert safe_join_path(base, "a", "..", "..", "..", "b") is None
            inside = safe_join_path(base, "sub", "file.txt")
            assert inside is not None and inside.is_relative_to(base.resolve())


# ---------------------------------------------------------------------------
# 3. 术语替换幂等性 (post_process_transcript, 冲刺 A4 的 luding 教训面)
# ---------------------------------------------------------------------------

_REPLACE_ALPHABET = ["甲", "乙", "丙", "丁", "戊"]


class TestReplacementIdempotency:
    @settings(max_examples=200, deadline=None)
    @given(
        pairs=st.lists(
            st.tuples(st.sampled_from(_REPLACE_ALPHABET), st.sampled_from(_REPLACE_ALPHABET)),
            min_size=1,
            max_size=3,
        ),
        text=st.text(alphabet=_REPLACE_ALPHABET + ["、", "。"], max_size=40),
    )
    def test_apply_twice_equals_once_when_no_right_contains_wrong(self, pairs, text):
        """不变量: 当任意 right 不含任何 wrong 时, 替换幂等。

        这正是「复合替换对须长串在前」与 luding 事故背后的机制面:
        replace 链一旦 right 重新引入 wrong, 幂等性崩塌 → 审校回退。
        """
        from mediascribe.post_process import post_process_transcript

        mapping = {}
        for wrong, right in pairs:
            if wrong == right:
                continue
            # 约束: 任一 right 不得含任何 wrong(含其它对的 wrong)
            if any(w in right for w, _ in pairs):
                continue
            mapping[wrong] = right
        if not mapping:
            return
        once = post_process_transcript(
            text, custom_terms=mapping, merge_env=False, merge_learned=False
        )
        twice = post_process_transcript(
            once, custom_terms=mapping, merge_env=False, merge_learned=False
        )
        assert once == twice, f"非幂等: terms={mapping} text={text!r} once={once!r} twice={twice!r}"

    @settings(max_examples=100, deadline=None)
    @given(text=st.text(alphabet=_REPLACE_ALPHABET, max_size=30))
    def test_empty_terms_leave_text_unchanged(self, text):
        from mediascribe.post_process import post_process_transcript

        # 字母表字形不出现在 DEFAULT_TERMS 的场景假设: 用 merge 双关 + 无词表
        assert post_process_transcript(
            text, custom_terms={}, merge_env=False, merge_learned=False
        ) == (post_process_transcript(text, merge_env=False, merge_learned=False))


# ---------------------------------------------------------------------------
# 4. match_platform vs TRUSTED_DOMAINS 一致性
# ---------------------------------------------------------------------------

_domains = sorted({d for _, ds in _PLATFORM_FINGERPRINTS for d in ds})
_schemes = ["https://", "http://"]
_subdomains = ["", "www.", "m.", "v.", "xy12.", "a-b."]
_paths = ["", "/video/1", "/x?y=1#z", "/" + quote("中文/路径")]


class TestPlatformConsistencyProperties:
    @settings(max_examples=300, deadline=None)
    @given(
        domain=st.sampled_from(_domains),
        scheme=st.sampled_from(_schemes),
        sub=st.sampled_from(_subdomains),
        port=st.sampled_from(["", ":80", ":443", ":8080"]),
        path=st.sampled_from(_paths),
    )
    def test_fingerprint_url_matches_its_platform(self, domain, scheme, sub, port, path):
        url = f"{scheme}{sub}{domain}{port}{path}"
        platform = match_platform(url)
        expected = next(p for p, ds in _PLATFORM_FINGERPRINTS if host_matches(url, ds))
        assert platform == expected, f"{url} -> {platform}, 期望 {expected}"

    @settings(max_examples=200, deadline=None)
    @given(
        host=st.sampled_from(
            ["evil.com", "example.org", "notbilibili.com", "bilibili.com.evil.io"]
        ),
        scheme=st.sampled_from(_schemes),
        path=st.sampled_from(_paths),
    )
    def test_unknown_host_never_matches(self, host, scheme, path):
        assert match_platform(f"{scheme}{host}{path}") is None

    def test_fingerprint_domains_subset_of_trusted(self):
        """表级一致性: 每个平台指纹域都必须在 TRUSTED_DOMAINS 白名单内。

        (行为级一致性由 test_platform_consistency 钉死; 这里补表级包含
        的性质视图, 生成 URL 的行为一致性见上两个 property。)
        """
        trusted = set(TRUSTED_DOMAINS)
        for platform, domains in _PLATFORM_FINGERPRINTS:
            for d in domains:
                assert d in trusted, f"{platform} 指纹域 {d} 不在 TRUSTED_DOMAINS"


# ---------------------------------------------------------------------------
# 5. get_prompt_terms 预算钳制
# ---------------------------------------------------------------------------


class TestPromptBudgetProperties:
    @settings(max_examples=120, deadline=None)
    @given(
        budget=st.integers(min_value=0, max_value=400),
        theme=st.sampled_from(["xiyou", "shendiao", None]),
    )
    def test_output_within_budget_hard_cap(self, budget, theme):
        from mediascribe.learn import PROMPT_TERM_BUDGET_MAX_CHARS, get_prompt_terms

        out = get_prompt_terms(themes=[theme] if theme else [], budget_chars=budget)
        if not out:
            return
        prefix = "视频中可能涉及以下专有名词："
        assert out.startswith(prefix)
        assert len(out) <= len(prefix) + min(max(budget, 0), PROMPT_TERM_BUDGET_MAX_CHARS), (
            f"预算超限: budget={budget} len={len(out)} out={out!r}"
        )
