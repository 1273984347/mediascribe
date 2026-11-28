from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gates" / "check_dependency_locks.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_dependency_locks", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hashed_requirement(name: str, version: str) -> str:
    return f"{name}=={version} \\\n    --hash=sha256:{'a' * 64}\n"


def test_regeneration_uses_hashes_universal_build_and_exact_extra_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    root = tmp_path / "repository with spaces"
    output = tmp_path / "generated locks"
    root.mkdir()
    calls: list[tuple[list[str], Path]] = []

    def fake_run(args: list[str], cwd: Path) -> None:
        calls.append((args, cwd))
        destination = Path(args[args.index("--output-file") + 1])
        if "pip" in args:
            package, version = "build", "1.3.0"
        elif "whisperx" in args:
            package, version = "whisperx", "3.8.6"
        elif args[-2:] == ["--extra", "dev"]:
            package, version = "ruff", "0.16.6"
        else:
            package, version = "pytest", "8.3.5"
        destination.write_text(_hashed_requirement(package, version), encoding="utf-8")

    monkeypatch.setattr(module, "_run", fake_run)

    paths = module.regenerate_locks(root, output)

    assert paths == (
        output / "requirements-build.lock",
        output / "requirements-lint.lock",
        output / "requirements-ci.lock",
        output / "requirements-release.lock",
    )
    assert all(path.is_file() for path in paths)
    assert all(cwd == root for _, cwd in calls)

    build_args = next(args for args, _ in calls if "pip" in args)
    assert build_args[:3] == ["uv", "pip", "compile"]
    assert "--universal" in build_args
    assert "--generate-hashes" in build_args
    assert "--no-header" in build_args
    assert "--no-annotate" in build_args
    assert build_args[-1] == str(output / "requirements-build.lock") or (
        "--output-file" in build_args
        and build_args[build_args.index("--output-file") + 1]
        == str(output / "requirements-build.lock")
    )

    lint_args = next(
        args for args, _ in calls if "export" in args and args[-2:] == ["--extra", "dev"]
    )
    ci_args = next(
        args
        for args, _ in calls
        if "export" in args and "whisperx" not in args and args[-2:] != ["--extra", "dev"]
    )
    release_args = next(args for args, _ in calls if "export" in args and "whisperx" in args)
    for args in (lint_args, ci_args, release_args):
        assert "--locked" in args
        assert "--no-emit-project" in args
        assert "--no-header" in args
        assert "--no-annotate" in args

    lint_extras = [lint_args[i + 1] for i, value in enumerate(lint_args) if value == "--extra"]
    ci_extras = [ci_args[i + 1] for i, value in enumerate(ci_args) if value == "--extra"]
    release_extras = [
        release_args[i + 1] for i, value in enumerate(release_args) if value == "--extra"
    ]
    assert lint_extras == ["dev"]
    assert ci_extras == ["dev", "ocr", "web", "mcp", "faster-whisper"]
    assert release_extras == [
        "dev",
        "ocr",
        "web",
        "mcp",
        "faster-whisper",
        "whisperx",
    ]


def test_validate_lock_hashes_rejects_a_naked_requirement(tmp_path: Path) -> None:
    module = _load_module()
    lock = tmp_path / "requirements-ci.lock"
    lock.write_text("pytest==8.3.5\n", encoding="utf-8")

    with pytest.raises(ValueError, match="pytest==8.3.5"):
        module.validate_lock_hashes(lock)


def test_validate_lock_hashes_rejects_unhashed_requirement_after_adjacent_hashed_one(
    tmp_path: Path,
) -> None:
    module = _load_module()
    lock = tmp_path / "requirements-ci.lock"
    lock.write_text(
        _hashed_requirement("pytest", "8.3.5") + "ruff==0.16.6\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ruff==0.16.6"):
        module.validate_lock_hashes(lock)


def test_validate_lock_hashes_accepts_multiline_hashes(tmp_path: Path) -> None:
    module = _load_module()
    lock = tmp_path / "requirements-ci.lock"
    lock.write_text(_hashed_requirement("pytest", "8.3.5"), encoding="utf-8")

    module.validate_lock_hashes(lock)


def test_find_drift_normalizes_newlines_and_reports_changed_files(tmp_path: Path) -> None:
    module = _load_module()
    tracked = tmp_path / "tracked"
    generated = tmp_path / "generated"
    tracked.mkdir()
    generated.mkdir()
    for name in module.LOCK_FILENAMES:
        (tracked / name).write_text("same==1.0.0\n", encoding="utf-8")
        (generated / name).write_text("same==1.0.0\n", encoding="utf-8")

    (generated / "requirements-ci.lock").write_bytes(b"different==2.0.0\r\n")

    assert module.find_drift(tracked, generated) == ("requirements-ci.lock",)


def test_write_mode_locks_before_regeneration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    calls: list[tuple[list[str], Path]] = []

    monkeypatch.setattr(module, "_check_uv_version", lambda executable: None)
    monkeypatch.setattr(module, "_run", lambda args, cwd: calls.append((args, cwd)))
    monkeypatch.setattr(
        module,
        "regenerate_locks",
        lambda root, output_dir, *, uv_executable: tuple(
            output_dir / name for name in module.LOCK_FILENAMES
        ),
    )

    result = module.main(["--write", "--root", str(tmp_path), "--uv", "uv-test"])

    assert result == 0
    assert calls == [(["uv-test", "lock"], tmp_path)]
