#!/usr/bin/env python3
"""Workflow-file gate: run actionlint on .github/workflows before a push.

Why this gate exists
--------------------
Five failed CI runs between 2026-09-10 and 2026-12-12 (four commits) never
started a single job: GitHub rejected the workflow file itself — a duplicated
``run`` key on 2026-11-21, an undefined ``context`` variable in an expression
on 2026-10-06. No CI job can catch that class, because the job that would
check the file is part of the file being rejected. Running actionlint on those
exact commits reports the cause every time, so the check runs before the push.
It runs in two places, like ``repo_hygiene_gate.py``:

1. the pre-push gate (``scripts/gates/pre_push_gate.py``);
2. the CI lint job (``.github/workflows/test.yml``), which covers pushes from
   clones without the hook.

actionlint sees syntax and expression errors. It does not see a missing
install step or a wrong extra, which caused four more failed runs.

The exit code is 0 when the workflow files are clean and 1 otherwise; the
message tells a finding from a problem with the linter itself.

Getting the linter
------------------
An ``actionlint`` found on PATH is used as it is. Otherwise the pinned
release below is downloaded from the official GitHub release, its SHA-256
compared with the pinned value, and the executable installed under the
user's cache directory — outside the repository. Later runs reuse it; a
corrupted cache entry is replaced automatically.

Only the standard library is used on purpose: the gate must work on a fresh
clone before anything from the dev extra is installed.

Usage:
    python scripts/gates/actionlint_gate.py
"""

from __future__ import annotations

import hashlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ACTIONLINT_VERSION = "1.7.12"
RELEASE = "https://github.com/rhysd/actionlint/releases"
USER_AGENT = "mediascribe-actionlint-gate"
# A release archive is ~2.5 MB; anything far larger is not a release archive.
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024

# Moving the staging file onto the target was refused once with "access denied"
# on Windows 11 (build 26300), in roughly five hundred observed moves. It has
# not reproduced since and the cause is unknown: the machine had no antivirus
# scan running (neither real-time nor scheduled) and the process held no handle
# of its own. The retries cover a refusal that lasts a moment; one that lasts
# longer is reported with the directory to delete. Nothing here assumes who
# holds the file.
_REPLACE_ATTEMPTS = 6

# SHA-256 of each release archive, copied from
# actionlint_1.7.12_checksums.txt of the pinned release. Bumping the version
# means replacing every digest here (and re-reading that file).
SHA256SUMS: dict[str, str] = {
    "linux_amd64.tar.gz": "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8",
    "linux_arm64.tar.gz": "325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6",
    "darwin_amd64.tar.gz": "5b44c3bc2255115c9b69e30efc0fecdf498fdb63c5d58e17084fd5f16324c644",
    "darwin_arm64.tar.gz": "aba9ced2dee8d27fecca3dc7feb1a7f9a52caefa1eb46f3271ea66b6e0e6953f",
    "windows_amd64.zip": "6e7241b51e6817ea6a047693d8e6fed13b31819c9a0dd6c5a726e1592d22f6e9",
    "windows_arm64.zip": "cadcf7ea4efe3a68728893813643cebe1185e5b1d4be5b96245f65c9a4d5ea41",
}

# (operating system, architecture) → release archive. The keys are the names
# Python reports after normalisation by ``_SYSTEMS`` / ``_MACHINES``.
ARCHIVES: dict[tuple[str, str], str] = {
    ("linux", "amd64"): "linux_amd64.tar.gz",
    ("linux", "arm64"): "linux_arm64.tar.gz",
    ("darwin", "amd64"): "darwin_amd64.tar.gz",
    ("darwin", "arm64"): "darwin_arm64.tar.gz",
    ("windows", "amd64"): "windows_amd64.zip",
    ("windows", "arm64"): "windows_arm64.zip",
}

_SYSTEMS = {"linux": "linux", "darwin": "darwin", "windows": "windows"}
_MACHINES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}

# shellcheck and pyflakes are switched off on purpose. Left to auto-detection,
# the verdict would depend on what else the machine has installed: a workflow
# could pass here and fail there on a finding the author cannot reproduce —
# the very gap this gate closes.
ARGS = ["-color=false", "-oneline", "-shellcheck=", "-pyflakes="]

# actionlint exit codes: 1 means findings in the workflow files; 3 means the
# linter itself failed (unreadable file, not inside a Git project, ...). The
# second is a tool problem and must not be reported as a finding.
EXIT_FINDINGS = 1
EXIT_TOOL_ERROR = 3


class GateError(RuntimeError):
    """The linter could not be obtained. Says nothing about the workflow files."""


def asset_for(system: str, machine: str) -> tuple[str, str]:
    """Return ``(archive name, sha256)`` for a platform, in release naming."""
    sysname = _SYSTEMS.get(system.lower())
    arch = _MACHINES.get(machine.lower())
    if sysname is None or arch is None:
        raise GateError(
            f"unsupported platform {system}/{machine}: install actionlint on PATH yourself"
        )
    suffix = ARCHIVES[(sysname, arch)]
    return f"actionlint_{ACTIONLINT_VERSION}_{suffix}", SHA256SUMS[suffix]


def download(url: str) -> bytes:
    """Fetch a release asset. Any failure becomes a :class:`GateError`."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except OSError as exc:  # URLError, HTTPError and timeouts are all OSError
        raise GateError(f"download failed: {exc}") from exc
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise GateError(f"download is larger than {MAX_DOWNLOAD_BYTES} bytes: {url}")
    return data


def extract_binary(data: bytes, binary_name: str) -> bytes:
    """Return the executable from a release archive, and nothing else.

    Members are read by name and never unpacked onto disk, so a malformed
    archive cannot write anywhere, let alone outside the cache directory.
    """
    if binary_name.endswith(".exe"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return archive.read(binary_name)
        except KeyError as exc:
            raise GateError(f"archive does not contain {binary_name}") from exc
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        try:
            handle = archive.extractfile(binary_name)
        except KeyError as exc:
            raise GateError(f"archive does not contain {binary_name}") from exc
        if handle is not None:
            return handle.read()
    raise GateError(f"archive does not contain {binary_name}")


def cache_dir() -> Path:
    """Where the downloaded linter lives: outside any repository."""
    system = _SYSTEMS.get(platform.system().lower(), platform.system().lower())
    machine = platform.machine().lower()
    return (
        Path.home()
        / ".cache"
        / "mediascribe-tools"
        / "actionlint"
        / ACTIONLINT_VERSION
        / f"{system}_{machine}"
    )


def _sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _move_into_place(staging: Path, target: Path) -> None:
    """Replace ``target`` with ``staging``, retrying while Windows refuses the move."""
    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            staging.replace(target)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS:
                raise GateError(
                    f"Windows still refuses to move {staging.name} onto {target.name} after "
                    f"{_REPLACE_ATTEMPTS} attempts (access denied). Delete {target.parent} "
                    f"and retry; close programs that may keep the file open."
                ) from None
            time.sleep(0.2 * attempt)


def _on_path(name: str) -> str | None:
    """Path of an executable on PATH. A named seam so tests need not patch ``shutil``."""
    return shutil.which(name)


def ensure_actionlint(system: str | None = None, machine: str | None = None) -> Path:
    """Return an actionlint executable: from PATH, from the cache, or freshly installed."""
    found = _on_path("actionlint")
    if found:
        return Path(found)

    asset, digest = asset_for(system or platform.system(), machine or platform.machine())
    binary_name = "actionlint.exe" if asset.endswith(".zip") else "actionlint"
    target = cache_dir() / binary_name
    stamp = target.with_name(target.name + ".sha256")
    if (
        target.is_file()
        and stamp.is_file()
        and _sha256_of(target) == stamp.read_text(encoding="ascii").strip()
    ):
        return target

    data = download(f"{RELEASE}/download/v{ACTIONLINT_VERSION}/{asset}")
    actual = hashlib.sha256(data).hexdigest()
    if actual != digest:
        raise GateError(
            f"sha256 mismatch for {asset}: expected {digest}, got {actual} — refusing to run it"
        )
    executable = extract_binary(data, binary_name)

    target.parent.mkdir(parents=True, exist_ok=True)
    # Written beside the target and moved into place, so an interrupted write
    # can never leave a half-written executable under the final name.
    staging = target.with_name(target.name + ".part")
    staging.write_bytes(executable)
    if os.name != "nt":
        staging.chmod(0o755)
    _move_into_place(staging, target)
    stamp.write_text(hashlib.sha256(executable).hexdigest() + "\n", encoding="ascii")
    return target


def run(argv: list[str]) -> int:
    """Run the linter on this repository and return its exit code."""
    proc = subprocess.run([*argv, *ARGS], cwd=str(ROOT))
    return proc.returncode


def forget_cached(executable: Path) -> bool:
    """Remove a linter this gate installed itself.

    Returns False — and deletes nothing — for an executable found on PATH:
    that one belongs to the user.
    """
    if executable.parent != cache_dir():
        return False
    executable.unlink(missing_ok=True)
    executable.with_name(executable.name + ".sha256").unlink(missing_ok=True)
    return True


def _lint_with(executable: Path) -> int:
    # Flushed because the linter is a child process writing straight to the
    # terminal: unflushed, this line would land after its findings in a log.
    print(f"$ {executable} {' '.join(ARGS)}", flush=True)
    code = run([str(executable)])
    if code == 0:
        print("✅ workflow 文件通过 actionlint")
        return 0
    if code == EXIT_FINDINGS:
        print("\n❌ workflow 文件未通过 actionlint — 修复后再 push")
        return 1
    # Not a finding: the linter failed itself (3 = fatal, e.g. it could not read
    # a file). Reporting that as "workflow files failed" would send the reader
    # looking for a defect that is not there.
    raise GateError(f"actionlint exited with {code}, which is its own failure code")


def lint() -> int:
    """Run the linter once; install it again if our own cached copy will not start.

    The cache check compares content with a stamp, so it cannot tell a file
    that is intact but not executable on this machine. Such a file is thrown
    away and fetched once more; if the replacement fails too, the error is
    reported like any other tool problem.
    """
    executable = ensure_actionlint()
    try:
        return _lint_with(executable)
    except OSError:
        if not forget_cached(executable):
            raise
    print("缓存里的 actionlint 无法启动, 丢弃后重新安装一次。")
    return _lint_with(ensure_actionlint())


def _forgiving_console() -> None:
    """Let the status lines out even where the console cannot show ✅.

    On Windows without UTF-8 mode, redirected or piped output uses the ANSI
    code page — GBK on Chinese systems — which has no such character. The gate
    then died with UnicodeEncodeError on its own status line: clean workflow
    files came out as a failed check, with a traceback that named no finding.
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
    try:
        return lint()
    except (GateError, OSError) as exc:
        print(f"❌ actionlint 无法运行: {exc}")
        print("   这是工具或网络的问题, 不是 workflow 文件有问题。")
        print("   装好 actionlint (或恢复网络) 后重试; 确要跳过本次检查:")
        print("     python scripts/gates/pre_push_gate.py --no-actionlint")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
