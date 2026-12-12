#!/usr/bin/env python3
"""Repository hygiene gate: no machine-specific or private content in tracked files.

After the content audit of 2026-12-07 the owner asked for this to be detected
automatically from then on: the public repository keeps only what the project
needs, and a fresh clone must work for anyone. The gate runs in two places:

1. the pre-push gate (``scripts/gates/pre_push_gate.py``) — before every push
   from this machine;
2. the CI lint job (``.github/workflows/test.yml``) — for pushes from anywhere
   else.

Two kinds of content are checked, in tracked files only (whatever .gitignore
covers is not in the repository to begin with):

A. Path rules — output artifacts / archive / site / web-workspace / cookies /
   local config / .env / reports and screenshots under docs / bench results /
   release drafts / AI-tool state / __pycache__ / media files (outside the
   fixture allow-list) / models / logs;
B. Content rules — a Windows user directory with a real user name, this
   checkout's absolute path, ``file://`` URIs, the account's numeric ID outside
   a github.com URL, and common secret shapes.

Placeholders (``<user>``, ``<u>``) and the ``tests/fixtures`` allow-list are not
flagged; a secret finding reports the location only, never the content. Any
finding makes the exit code non-zero.

Usage:
    python scripts/gates/repo_hygiene_gate.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 仓库所有者的 GitHub 数字 ID — 只允许出现在 github.com URL 语境
# (clone 地址 / badge / 链接); 脱离该语境出现即视为本地笔记泄入。
OWNER_ID = "1273984347"

# ---------------------------------------------------------------------------
# 路径规则 — 对 tracked 路径(posix 斜杠)逐条匹配
# ---------------------------------------------------------------------------
PATH_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("output-artifacts", re.compile(r"^output/(?!\.gitkeep$).+")),
    ("archive-dir", re.compile(r"(^|/)archive/")),
    ("site-build", re.compile(r"(^|/)site/")),
    ("web-workspace", re.compile(r"(^|/)web-workspace/")),
    ("cookies", re.compile(r"cookies\.txt$|\.cookies$")),
    (
        "local-config",
        re.compile(r"(^|/)(config\.json|config\.yaml|my_config\.json|config\.local\.json)$"),
    ),
    ("env-file", re.compile(r"(^|/)\.env$")),
    ("internal-reports", re.compile(r"(^|/)docs/reports/")),
    ("cli-screenshots", re.compile(r"(^|/)docs/cli-screenshots/")),
    ("bench-results", re.compile(r"(^|/)scripts/bench/[^/]+/results\.json$")),
    ("release-draft", re.compile(r"(^|/)GITHUB_RELEASE_")),
    (
        "ai-tool-state",
        re.compile(
            r"(^|/)(\.zcode|\.claude|\.cursor|\.continue|\.qoder|\.codebuddy|\.mimosa|\.writerHelper|\.workbuddy)/"
        ),
    ),
    ("trae-state", re.compile(r"(^|/)\.trae/(?!skills/)")),
    ("pycache", re.compile(r"__pycache__/|\.pyc$")),
    ("media-artifact", re.compile(r"\.(wav|m4a|mp3|mp4|flac|ogg|mkv)$")),
    ("log-file", re.compile(r"\.log$")),
    ("models-dir", re.compile(r"(^|/)models/")),
]

# 媒体文件白名单: 测试 fixture 是入库依赖, 不算产物
PATH_ALLOWLIST: list[tuple[str, re.Pattern[str]]] = [
    ("media-artifact", re.compile(r"^tests/fixtures/")),
]


# ---------------------------------------------------------------------------
# 内容规则 — 逐行匹配; redact=True 的命中不回显内容(密钥)
# ---------------------------------------------------------------------------
CONTENT_RULES: list[tuple[str, re.Pattern[str], bool]] = [
    # 真实用户名的用户目录: C:\Users\<name>\...; 占位符 <user>/<u> 由
    # 后置过滤放行(段首剥掉分隔符后以 "<" 开头即占位符)
    (
        "machine-user-path",
        re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([^\"'\s,;:)\]}]+)"),
        False,
    ),
    # 本仓库的本地检出绝对路径(如 D:/MediaScribe/...) — 包名 mediascribe
    # 自身不带盘符前缀, 不受影响
    ("local-checkout-path", re.compile(r"[A-Za-z]:[\\/]+MediaScribe\b"), False),
    ("file-uri", re.compile(r"file:///[A-Za-z]"), False),
    (
        "secret-pattern",
        re.compile(
            r"sk-[A-Za-z0-9]{20,}"
            r"|ghp_[A-Za-z0-9]{20,}"
            r"|gho_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
        ),
        True,
    ),
    ("secret-pattern", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), True),
    (
        "secret-pattern",
        re.compile(r"api[_-]?key\s*[=:]\s*[\"']([A-Za-z0-9_\-]{16,})[\"']", re.IGNORECASE),
        True,
    ),
]

# 内容白名单:
# - AGENTS.md 是规则文件本身, 引用这些模式是在陈述规则, 不是泄漏
#   (仅放行对应 kind, 该文件出现其他命中仍报);
# - tests/** 需要构造路径形状的合成输入来测 URL/路径安全
#   (file:///etc/passwd、C:/Users/test.mp4 等), 放行 machine-user-path
#   与 file-uri; local-checkout-path/owner-id/secret 在 tests/ 下仍生效。
CONTENT_ALLOWLIST: dict[str, set[str]] = {
    "AGENTS.md": {"file-uri", "machine-user-path", "local-checkout-path"},
}
CONTENT_ALLOWLIST_PREFIXES: list[tuple[str, set[str]]] = [
    ("tests/", {"machine-user-path", "file-uri"}),
]

# 内容扫描自排除: 门禁脚本自身(规则定义+文档示例)与其测试夹具(故意
# 栽种的违规串)必然包含这些模式 — 扫描它们只会自指误报。真实泄漏由
# gitleaks pre-commit 钩子兜底(提交时全量扫描)。
CONTENT_SCAN_EXCLUDED = frozenset(
    {
        "scripts/gates/repo_hygiene_gate.py",
        "tests/test_repo_hygiene_gate.py",
    }
)


def _content_allowed(path: str, kind: str) -> bool:
    if kind in CONTENT_ALLOWLIST.get(path, set()):
        return True
    return any(
        path.startswith(prefix) and kind in kinds for prefix, kinds in CONTENT_ALLOWLIST_PREFIXES
    )


@dataclass(frozen=True)
class Violation:
    """One finding. For a secret, ``detail`` names the location and kind only, never the content."""

    kind: str
    path: str
    line: int | None
    detail: str

    def __str__(self) -> str:
        loc = self.path if self.line is None else f"{self.path}:{self.line}"
        return f"  [{self.kind}] {loc}: {self.detail}"


def check_path(path: str) -> Violation | None:
    """Check one tracked path (POSIX separators); return a Violation when a rule matches it."""
    norm = path.replace("\\", "/")
    for allow_kind, allow_re in PATH_ALLOWLIST:
        if allow_kind and allow_re.search(norm):
            return None
    for kind, pattern in PATH_RULES:
        if pattern.search(norm):
            return Violation(kind=kind, path=norm, line=None, detail="tracked path")
    return None


def check_line(path: str, line_no: int, text: str) -> list[Violation]:
    """Check one line of text; return every finding in it (usually none or one)."""
    violations: list[Violation] = []

    # 账号数字 ID 脱离 github URL 语境 = 本地笔记泄入; 合法形态 =
    # github.com/<id>/* 链接、<id>.github.io Pages 地址、<id>/<repo> 简写
    if (
        OWNER_ID in text
        and f"github.com/{OWNER_ID}" not in text
        and f"{OWNER_ID}.github.io" not in text
        and f"{OWNER_ID}/mediascribe" not in text
    ):
        violations.append(Violation("bare-owner-id", path, line_no, "owner id outside github URL"))

    for kind, pattern, redact in CONTENT_RULES:
        if _content_allowed(path, kind):
            continue
        for m in pattern.finditer(text):
            if kind == "machine-user-path":
                # 占位符放行: 段首剥掉转义分隔符后以 "<" 开头(<user>/<u>)
                segment = m.group(1).lstrip("\\/")
                if segment.startswith("<"):
                    continue
            if kind == "secret-pattern" and m.lastindex:
                value = m.group(1) or ""
                if "YOUR" in value.upper() or "<" in value or "PLACEHOLDER" in value.upper():
                    continue
            detail = "(content redacted)" if redact else m.group(0)[:60]
            violations.append(Violation(kind=kind, path=path, line=line_no, detail=detail))
    return violations


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def scan_repo(root: Path = ROOT) -> list[Violation]:
    """Scan every tracked file under ``root``; return the findings (empty means clean)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    paths = [p.decode("utf-8", "replace") for p in proc.stdout.split(b"\x00") if p]

    violations: list[Violation] = []
    for raw_path in paths:
        v = check_path(raw_path)
        if v is not None:
            violations.append(v)

    for raw_path in paths:
        posix_path = raw_path.replace("\\", "/")
        if posix_path in CONTENT_SCAN_EXCLUDED:
            continue
        file_path = root / raw_path
        try:
            data = file_path.read_bytes()
        except OSError:
            continue
        if _is_binary(data):
            continue
        for line_no, line in enumerate(data.decode("utf-8", "replace").splitlines(), start=1):
            violations.extend(check_line(posix_path, line_no, line))
    return violations


def _forgiving_console() -> None:
    """Let the status lines out even where the console cannot show ✅.

    On Windows without UTF-8 mode, redirected or piped output uses the ANSI
    code page — GBK on Chinese systems — which has no such character. The gate
    then died with UnicodeEncodeError on its own status line: a clean tree
    came out as a failed gate, with a traceback that named no finding.
    Unencodable characters are written as escapes instead.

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


def main(argv: list[str]) -> int:
    _forgiving_console()
    violations = scan_repo()
    if violations:
        print(f"❌ 公开仓库纯净度门禁: {len(violations)} 处命中 — 全新克隆即用状态被破坏\n")
        for v in violations:
            print(str(v))
        print(
            "\n处理: 本机产物/报告移出 git tracked (确认 .gitignore); 文档中的"
            "本机路径改相对路径或占位符; 密钥立即轮换并从历史移除。"
        )
        return 1
    print("✅ 公开仓库纯净度门禁通过 — 无本机特征/私有内容/密钥形态命中")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
