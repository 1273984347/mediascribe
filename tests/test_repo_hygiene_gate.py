"""Tests for scripts/gates/repo_hygiene_gate.py — 公开仓库纯净度自动检测.

2026-12-08 起: 用户要求「以后自动检测」公开仓库内容 — 本仓库的
tracked 文件不得含本机特征(用户名/绝对路径/内部产物/密钥),
保证其他用户全新克隆即用。门禁在 pre-push gate 与 CI lint job 双挂。
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# scripts/ 无包标记 — 按仓库惯例(test_gen_seed_candidates)以文件位置装载
_SPEC = importlib.util.spec_from_file_location(
    "repo_hygiene_gate", ROOT / "scripts" / "gates" / "repo_hygiene_gate.py"
)
assert _SPEC is not None and _SPEC.loader is not None  # noqa: S101 - test assert
repo_hygiene_gate = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("repo_hygiene_gate", repo_hygiene_gate)
_SPEC.loader.exec_module(repo_hygiene_gate)

Violation = repo_hygiene_gate.Violation
check_line = repo_hygiene_gate.check_line
check_path = repo_hygiene_gate.check_path
scan_repo = repo_hygiene_gate.scan_repo


# ---------------------------------------------------------------------------
# check_path — tracked 路径规则
# ---------------------------------------------------------------------------
class TestPathChecks:
    @pytest.mark.parametrize(
        ("path", "kind"),
        [
            ("output/transcripts/x.md", "output-artifacts"),
            ("archive/2026/x.md", "archive-dir"),
            ("site/index.html", "site-build"),
            ("web-workspace/w/x", "web-workspace"),
            ("cookies.txt", "cookies"),
            ("yt.cookies", "cookies"),
            ("config.json", "local-config"),
            ("my_config.json", "local-config"),
            ("docs/config.yaml", "local-config"),
            (".env", "env-file"),
            ("docs/reports/audit.md", "internal-reports"),
            ("docs/cli-screenshots/help.png", "cli-screenshots"),
            ("scripts/bench/asr/results.json", "bench-results"),
            ("GITHUB_RELEASE_v1.md", "release-draft"),
            (".zcode/cli/x", "ai-tool-state"),
            (".trae/state/x", "trae-state"),
            ("pkg/__pycache__/m.pyc", "pycache"),
            ("media/clip.m4a", "media-artifact"),
            ("notes/debug.log", "log-file"),
            ("models/large-v3/model.bin.meta", "models-dir"),
        ],
    )
    def test_forbidden_paths_are_flagged(self, path: str, kind: str) -> None:
        v = check_path(path)
        assert v is not None
        assert v.kind == kind

    @pytest.mark.parametrize(
        "path",
        [
            "output/.gitkeep",
            "config.example.json",
            ".env.example",
            "tests/fixtures/golden/us016/us014_zh_3min.wav",
            "scripts/bench/asr/bench_asr.py",
            "docs/web-ui.md",
            "mediascribe/pipeline.py",
            ".trae/skills/x.md",
        ],
    )
    def test_legit_paths_pass(self, path: str) -> None:
        assert check_path(path) is None


# ---------------------------------------------------------------------------
# check_line — tracked 内容规则
# ---------------------------------------------------------------------------
def _sk_line() -> str:
    # 合成密钥样例运行时拼接 — 源码不出现长密钥串, 免触发 gitleaks
    # pre-commit 钩子(12-08 实锤拦截); 收集期拼出完整 sk- 串, 运行时
    # 仍能命中门禁的 secret-pattern 规则
    return "token = '" + "sk-" + "abcdefghij" * 3 + "'"


class TestContentChecks:
    @pytest.mark.parametrize(
        ("line", "kind"),
        [
            # 本机绝对路径(真实用户名 / 本仓库检出路径 / file:// URI)
            (
                'python -m mediascribe.web.app --workspace "D:/MediaScribe/web-workspace"',
                "local-checkout-path",
            ),
            (r'cfg = load(r"C:\Users\12739\mediascribe\config.json")', "machine-user-path"),
            ("see file:///d:/MediaScribe/output/x.md", "file-uri"),
            # GitHub 账号数字 ID 出现在非 github.com URL 语境
            ("owner id 1273984347 owns this repo", "bare-owner-id"),
            # 密钥形态
            (_sk_line(), "secret-pattern"),
            ("-----BEGIN RSA PRIVATE KEY-----", "secret-pattern"),
        ],
    )
    def test_machine_specific_content_is_flagged(self, line: str, kind: str) -> None:
        # 一行可能同时命中多条规则(file URI 里的盘符路径等), 只要求
        # 期望的 kind 在场
        vs = check_line("docs/x.md", 1, line)
        assert kind in {v.kind for v in vs}, [str(v) for v in vs]

    @pytest.mark.parametrize(
        "line",
        [
            # 公开仓库自身 URL — 账号 ID 的唯一合法形态
            "git clone https://github.com/1273984347/mediascribe.git",
            "[![Tests](https://github.com/1273984347/mediascribe/actions/workflows/test.yml)]",
            # 占位符用户名(AGENTS.md 规则文本 / bench docstring)
            "任何含本机用户名/绝对路径的内容（`C:\\Users\\<user>\\...`）",
            r"复用用户级共享缓存 C:\\Users\\<u>\\AppData\\Local\\npm-cache 时",
            # 标准系统/安装路径探测 — 产品代码合法内容
            r"C:\ffmpeg\bin",
            "Path('C:/Program Files/whisper.cpp/bin')",
            "_SYSTEM_DIRS = ('C:/Windows/System32', 'C:/Windows/SysWOW64')",
            # 纯包名/普通文本
            "mediascribe is an offline transcription tool",
            "api_key = ''",
            'api_key = "YOUR_API_KEY"',
        ],
    )
    def test_legit_content_passes(self, line: str) -> None:
        assert check_line("docs/x.md", 1, line) == []


# ---------------------------------------------------------------------------
# 当前仓库自扫描 — 必须永远绿(有人塞入本机特征会在这里当场红)
# ---------------------------------------------------------------------------
class TestSelfScan:
    def test_current_tree_is_clean(self) -> None:
        violations = scan_repo(ROOT)
        assert violations == [], "\n".join(str(v) for v in violations)


# ---------------------------------------------------------------------------
# 接线断言 — 门禁真正挂在 pre-push 与 CI 上, 不是摆设
# ---------------------------------------------------------------------------
class TestWiring:
    def test_pre_push_gate_invokes_hygiene(self) -> None:
        src = (ROOT / "scripts/gates/pre_push_gate.py").read_text(encoding="utf-8")
        assert "repo_hygiene_gate" in src

    def test_ci_lint_job_runs_hygiene(self) -> None:
        wf = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
        assert "repo_hygiene_gate.py" in wf


# ---------------------------------------------------------------------------
# 控制台编码 — 门禁不能死在自己的状态符号上
# ---------------------------------------------------------------------------
class TestConsoleEncoding:
    """2026-12-13 实锤: 没设 PYTHONUTF8 的中文 Windows 上, 输出一被重定向/走
    管道, Python 拿到的 stdout 就是 GBK —— 没有 ✅/❌。门禁于是死在自己的
    第一行状态输出上: 干净的仓库被报成「门禁失败」, traceback 里没有任何检查项。"""

    @pytest.mark.parametrize("has_violation", [False, True])
    def test_the_verdict_gets_out_whatever_the_console_can_show(
        self, monkeypatch, has_violation
    ) -> None:
        violations = (
            [Violation(kind="output-artifacts", path="output/x.md", line=None, detail="d")]
            if has_violation
            else []
        )
        monkeypatch.setattr(repo_hygiene_gate, "scan_repo", lambda *args, **kwargs: violations)
        buffer = io.BytesIO()
        monkeypatch.setattr(
            sys, "stdout", io.TextIOWrapper(buffer, encoding="gbk", write_through=True)
        )

        assert repo_hygiene_gate.main([]) == (1 if has_violation else 0)

        text = buffer.getvalue().decode("gbk")
        assert ("\\u274c" if has_violation else "\\u2705") in text, "the symbol becomes an escape"
        assert "公开仓库纯净度门禁" in text, "while the words stay readable"


def test_violation_str_contains_path_and_kind() -> None:
    v = Violation(kind="local-checkout-path", path="docs/x.md", line=3, detail="…")
    text = str(v)
    assert "docs/x.md" in text and "local-checkout-path" in text
