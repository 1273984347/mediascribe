"""Tests for scripts/gates/actionlint_gate.py — the workflow-file gate.

The gate runs before every push (``scripts/gates/pre_push_gate.py``) and in
the CI lint job; both call sites are pinned in ``tests/test_pre_push_gate.py``
and ``tests/test_workflow_hygiene.py``. Every test here is hermetic: the
download function is replaced and nothing touches the network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# scripts/ has no package marker — load the gate by file location, the same
# way tests/test_repo_hygiene_gate.py does.
_SPEC = importlib.util.spec_from_file_location(
    "actionlint_gate", ROOT / "scripts" / "gates" / "actionlint_gate.py"
)
assert _SPEC is not None and _SPEC.loader is not None  # noqa: S101 - test assert
actionlint_gate = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("actionlint_gate", actionlint_gate)
_SPEC.loader.exec_module(actionlint_gate)

GateError = actionlint_gate.GateError


def _archive(kind: str, binary_name: str, payload: bytes = b"MZ-not-a-real-binary") -> bytes:
    """Build a release-shaped archive: licence, docs and one executable."""
    buf = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("LICENSE.txt", "MIT")
            zf.writestr("docs/checks.md", "# checks")
            zf.writestr(binary_name, payload)
    else:
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in (("LICENSE.txt", b"MIT"), ("docs/checks.md", b"# checks")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo(binary_name)
            info.size = len(payload)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """Point the gate at an empty cache dir and a download function we control."""

    class Offline:
        def __init__(self) -> None:
            self.urls: list[str] = []
            self.payload: bytes = b""

        def download(self, url: str) -> bytes:
            self.urls.append(url)
            return self.payload

    state = Offline()
    monkeypatch.setattr(actionlint_gate, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(actionlint_gate, "download", state.download)
    monkeypatch.setattr(actionlint_gate, "_on_path", lambda name: None)
    return state


# ---------------------------------------------------------------------------
# asset selection
# ---------------------------------------------------------------------------


class TestAssetSelection:
    @pytest.mark.parametrize(
        ("system", "machine", "suffix"),
        [
            ("linux", "x86_64", "linux_amd64.tar.gz"),
            ("linux", "aarch64", "linux_arm64.tar.gz"),
            ("darwin", "x86_64", "darwin_amd64.tar.gz"),
            ("darwin", "arm64", "darwin_arm64.tar.gz"),
            ("windows", "AMD64", "windows_amd64.zip"),
            ("windows", "ARM64", "windows_arm64.zip"),
        ],
    )
    def test_supported_platforms_map_to_a_pinned_release_asset(self, system, machine, suffix):
        asset, digest = actionlint_gate.asset_for(system, machine)
        assert asset == f"actionlint_{actionlint_gate.ACTIONLINT_VERSION}_{suffix}"
        assert digest == actionlint_gate.SHA256SUMS[suffix]

    @pytest.mark.parametrize(
        ("system", "machine"), [("freebsd", "amd64"), ("linux", "sparc64"), ("sunos", "x86_64")]
    )
    def test_unsupported_platform_is_refused_before_any_download(self, system, machine, offline):
        with pytest.raises(GateError, match="unsupported platform"):
            actionlint_gate.asset_for(system, machine)
        assert offline.urls == []

    def test_every_supported_platform_has_a_digest_and_no_digest_is_orphaned(self):
        assert set(actionlint_gate.ARCHIVES.values()) == set(actionlint_gate.SHA256SUMS)
        for digest in actionlint_gate.SHA256SUMS.values():
            assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")


# ---------------------------------------------------------------------------
# installing the executable
# ---------------------------------------------------------------------------


class TestInstall:
    @pytest.mark.parametrize(
        ("kind", "binary_name"), [("zip", "actionlint.exe"), ("tar.gz", "actionlint")]
    )
    def test_only_the_executable_is_taken_from_the_archive(self, kind, binary_name):
        payload = b"MZ-not-a-real-binary"
        data = _archive("zip" if kind == "zip" else "tar", binary_name, payload)
        assert actionlint_gate.extract_binary(data, binary_name) == payload

    @pytest.mark.parametrize(
        ("kind", "binary_name"), [("zip", "actionlint.exe"), ("tar", "actionlint")]
    )
    def test_an_archive_without_the_executable_is_refused(self, kind, binary_name):
        with pytest.raises(GateError, match="actionlint"):
            actionlint_gate.extract_binary(
                _archive(kind, f"something-else{binary_name[len('actionlint') :]}"), binary_name
            )

    def test_a_tampered_download_is_refused_and_leaves_nothing_behind(self, offline, tmp_path):
        offline.payload = b"not the archive you are looking for"
        with pytest.raises(GateError, match="sha256"):
            actionlint_gate.ensure_actionlint("windows", "amd64")
        assert list(tmp_path.iterdir()) == []

    def test_a_verified_download_is_installed_and_then_reused(self, offline, tmp_path):
        offline.payload = _archive("zip", "actionlint.exe")
        digest = hashlib.sha256(offline.payload).hexdigest()
        # The pinned digest is replaced with the digest of our synthetic archive,
        # so the verification path runs for real against known-good input.
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(actionlint_gate.SHA256SUMS, "windows_amd64.zip", digest)
            first = actionlint_gate.ensure_actionlint("windows", "amd64")
        second = actionlint_gate.ensure_actionlint("windows", "amd64")

        assert first == second == tmp_path / "actionlint.exe"
        assert first.read_bytes() == b"MZ-not-a-real-binary"
        assert len(offline.urls) == 1, "the second call must come from the cache"
        assert offline.urls[0].endswith(
            f"/actionlint_{actionlint_gate.ACTIONLINT_VERSION}_windows_amd64.zip"
        )

    def test_a_corrupted_cached_executable_is_downloaded_again(self, offline, tmp_path):
        """A gate that fails on its own broken cache is worse than no gate:
        the cache must heal itself instead of raising a confusing error."""
        offline.payload = _archive("zip", "actionlint.exe")
        digest = hashlib.sha256(offline.payload).hexdigest()
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(actionlint_gate.SHA256SUMS, "windows_amd64.zip", digest)
            actionlint_gate.ensure_actionlint("windows", "amd64")
            (tmp_path / "actionlint.exe").write_bytes(b"truncated")
            repaired = actionlint_gate.ensure_actionlint("windows", "amd64")

        assert len(offline.urls) == 2
        assert repaired.read_bytes() == b"MZ-not-a-real-binary"

    def test_actionlint_on_path_is_used_and_nothing_is_downloaded(self, monkeypatch):
        monkeypatch.setattr(actionlint_gate, "_on_path", lambda name: "/usr/bin/actionlint")
        monkeypatch.setattr(
            actionlint_gate, "download", lambda url: pytest.fail("must not download")
        )
        assert actionlint_gate.ensure_actionlint("linux", "amd64") == Path("/usr/bin/actionlint")


class TestMoveIntoPlace:
    """Moving the staging file onto the target was refused once with WinError 5
    (access denied) on Windows, in roughly nine hundred observed moves. It has
    not reproduced since and the cause is unknown. What is pinned here is the
    behaviour for either kind of refusal: a short one is retried away, a lasting
    one is reported with the directory to delete instead of a bare traceback."""

    def test_a_file_that_is_briefly_held_is_still_replaced(self, monkeypatch, tmp_path):
        real_replace = Path.replace
        failures = {"left": 2}

        def flaky(self, target):
            if failures["left"]:
                failures["left"] -= 1
                raise PermissionError(13, "Access is denied")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", flaky)
        monkeypatch.setattr(actionlint_gate.time, "sleep", lambda seconds: None)
        staging, target = tmp_path / "a.part", tmp_path / "a.exe"
        staging.write_bytes(b"new")
        target.write_bytes(b"old")

        actionlint_gate._move_into_place(staging, target)

        assert target.read_bytes() == b"new"
        assert not staging.exists()

    def test_a_file_that_stays_held_is_reported_with_the_cache_location(
        self, monkeypatch, tmp_path
    ):
        def always_denied(self, target):
            raise PermissionError(13, "Access is denied")

        monkeypatch.setattr(Path, "replace", always_denied)
        monkeypatch.setattr(actionlint_gate.time, "sleep", lambda seconds: None)
        with pytest.raises(GateError) as info:
            actionlint_gate._move_into_place(tmp_path / "a.part", tmp_path / "a.exe")

        message = str(info.value)
        assert str(tmp_path) in message, "the message must say what to delete"
        assert "antivirus" not in message.lower(), "the cause is unknown; do not blame one"


# ---------------------------------------------------------------------------
# running the linter
# ---------------------------------------------------------------------------


def test_optional_linters_are_switched_off_so_every_machine_agrees():
    """Left to auto-detection, the verdict would depend on what else the
    machine has installed: a workflow could pass here and fail there on a
    shellcheck finding nobody can reproduce — the exact "green here, red
    there" gap this gate exists to close."""
    assert "-shellcheck=" in actionlint_gate.ARGS
    assert "-pyflakes=" in actionlint_gate.ARGS
    assert "-color=false" in actionlint_gate.ARGS


def test_run_returns_the_linter_exit_code(capfd):
    # capfd, not capsys: the linter is a child process writing to the real fd 1.
    code = actionlint_gate.run([sys.executable, "-c", "print('linter spoke'); raise SystemExit(3)"])
    assert code == 3
    assert "linter spoke" in capfd.readouterr().out


def test_a_missing_linter_is_reported_as_a_tool_problem_not_a_finding(monkeypatch, capsys):
    def unavailable() -> str:
        raise GateError("download failed: connection reset")

    monkeypatch.setattr(actionlint_gate, "ensure_actionlint", unavailable)
    assert actionlint_gate.main([]) == 1
    out = capsys.readouterr().out
    assert "connection reset" in out
    assert "--no-actionlint" in out


def test_findings_fail_the_gate(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(actionlint_gate, "ensure_actionlint", lambda: tmp_path / "actionlint")
    monkeypatch.setattr(actionlint_gate, "run", lambda argv: actionlint_gate.EXIT_FINDINGS)
    assert actionlint_gate.main([]) == 1
    out = capsys.readouterr().out
    assert "workflow 文件未通过" in out
    assert "--no-actionlint" not in out, "a real finding must be fixed, not skipped"


def test_the_linter_s_own_failure_is_not_reported_as_a_finding(monkeypatch, capsys, tmp_path):
    """actionlint exits 3 when it fails itself (unreadable file, not inside a
    Git project). A first version of the historical check read only the exit
    code and took five such failures for five caught defects."""
    monkeypatch.setattr(actionlint_gate, "ensure_actionlint", lambda: tmp_path / "actionlint")
    monkeypatch.setattr(actionlint_gate, "run", lambda argv: actionlint_gate.EXIT_TOOL_ERROR)
    assert actionlint_gate.main([]) == 1
    out = capsys.readouterr().out
    assert "workflow 文件未通过" not in out
    assert "不是 workflow 文件有问题" in out
    assert "--no-actionlint" in out


def test_status_lines_survive_a_console_that_cannot_show_the_symbols(monkeypatch):
    """Seen for real on 2026-12-13: with PYTHONUTF8 unset on Chinese Windows, a
    redirected stdout is GBK, which has no ✅ — and this gate died on its
    success line, reporting clean workflow files as a failed check."""
    buffer = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buffer, encoding="gbk", write_through=True))
    monkeypatch.setattr(actionlint_gate, "ensure_actionlint", lambda: Path("/usr/bin/actionlint"))
    monkeypatch.setattr(actionlint_gate, "run", lambda argv: 0)

    assert actionlint_gate.main([]) == 0

    text = buffer.getvalue().decode("gbk")
    assert "\\u2705 workflow" in text
    assert "通过 actionlint" in text


class TestExecutableThatCannotStart:
    """Found by running the gate for real: the cache held a file whose stamp
    matched but which Windows refused to start (WinError 216), and the gate
    answered with a bare traceback. A linter this gate installed itself is
    replaced in that case; one found on PATH belongs to the user and is only
    reported."""

    @pytest.fixture
    def cache(self, monkeypatch, tmp_path):
        monkeypatch.setattr(actionlint_gate, "cache_dir", lambda: tmp_path)
        return tmp_path

    @staticmethod
    def cannot_start(argv):
        raise OSError(216, "not a valid Win32 application")

    def test_a_cached_executable_that_cannot_start_is_replaced_once(
        self, cache, monkeypatch, capsys
    ):
        cached = cache / "actionlint.exe"
        cached.write_bytes(b"not an executable")
        (cache / "actionlint.exe.sha256").write_text("irrelevant", encoding="ascii")
        seen: dict[str, object] = {"ensure": 0, "run": 0}

        def ensure():
            seen["ensure"] = int(seen["ensure"]) + 1
            if seen["ensure"] == 2:
                seen["stale_removed_before_reinstall"] = not cached.exists()
            return cached

        def run(argv):
            seen["run"] = int(seen["run"]) + 1
            if seen["run"] == 1:
                self.cannot_start(argv)
            return 0

        monkeypatch.setattr(actionlint_gate, "ensure_actionlint", ensure)
        monkeypatch.setattr(actionlint_gate, "run", run)

        assert actionlint_gate.main([]) == 0
        assert seen["ensure"] == 2, "one replacement, never a loop"
        assert seen["run"] == 2
        assert seen["stale_removed_before_reinstall"] is True
        assert not (cache / "actionlint.exe.sha256").exists()
        assert "重新安装" in capsys.readouterr().out

    def test_an_executable_from_path_is_reported_and_left_alone(
        self, monkeypatch, capsys, tmp_path
    ):
        monkeypatch.setattr(actionlint_gate, "cache_dir", lambda: tmp_path / "cache")
        foreign = tmp_path / "usr" / "bin" / "actionlint"
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(b"broken, but not ours to delete")
        runs: list[list[str]] = []

        def run(argv):
            runs.append(argv)
            self.cannot_start(argv)

        monkeypatch.setattr(actionlint_gate, "ensure_actionlint", lambda: foreign)
        monkeypatch.setattr(actionlint_gate, "run", run)

        assert actionlint_gate.main([]) == 1
        assert runs == [[str(foreign)]], "a linter from PATH is not replaced"
        assert foreign.exists()
        out = capsys.readouterr().out
        assert "not a valid Win32 application" in out
        assert "--no-actionlint" in out

    def test_a_replacement_that_still_cannot_start_is_reported(self, cache, monkeypatch, capsys):
        ensures: list[int] = []

        def ensure():
            ensures.append(1)
            return cache / "actionlint.exe"

        monkeypatch.setattr(actionlint_gate, "ensure_actionlint", ensure)
        monkeypatch.setattr(actionlint_gate, "run", self.cannot_start)

        assert actionlint_gate.main([]) == 1
        assert len(ensures) == 2, "exactly one replacement attempt"
        assert "not a valid Win32 application" in capsys.readouterr().out
