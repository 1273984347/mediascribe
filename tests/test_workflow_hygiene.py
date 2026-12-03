"""Workflow 卫生检查：把「一份实现」「artifact 名唯一」钉成不变量。

两条规则，各自对应一次真实的翻车：

1. **ffmpeg 安装必须走复合动作。** 这段逻辑曾在 4 个 job 里各写一份，其中
   release.yml 那份已经漂移回 apt —— 而 apt 装 ffmpeg 在 runner 上会挂到
   job 超时（2026-10-02 复盘，首推红灯最大来源）。

2. **矩阵 job 的 artifact 名必须带矩阵变量。** ``upload-artifact@v4`` 起
   artifact 名称在同一个 workflow run 内必须唯一，不再允许追加；``unit``
   是 py3.11/3.12 双 cell，固定名会让后完成的那格 409 Conflict 直接红灯。

两条都属于「复制粘贴就能绕过、只能靠测试兜住」的约定。
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ACTION = ROOT / ".github" / "actions" / "setup-ffmpeg" / "action.yml"

# 需要 ffmpeg 的 job：新增时必须同步这里，否则「少装」不会被发现。
EXPECTED_CALL_SITES = {
    ("test.yml", "unit"),
    ("test.yml", "integration"),
    ("test.yml", "matrix"),
    ("release.yml", "first-success"),
}

# 内联安装的指纹。命中任意一条即视为回归。
INLINE_MARKERS = (
    "BtbN/FFmpeg-Builds",
    "brew install ffmpeg",
    "apt-get install -y ffmpeg",
)


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _workflows() -> list[tuple[str, dict]]:
    return [(p.name, _load(p)) for p in sorted(WORKFLOWS.glob("*.yml"))]


def _matrix_cells(job: dict) -> int:
    """估算矩阵展开后的 cell 数（dims 连乘，include 取长度）。"""
    matrix = (job.get("strategy") or {}).get("matrix")
    if not matrix:
        return 1
    dims = [v for k, v in matrix.items() if k != "include" and isinstance(v, list)]
    cells = 1
    for dim in dims:
        cells *= len(dim)
    if isinstance(matrix.get("include"), list):
        cells = max(cells, len(matrix["include"]))
    return cells


# ---------------------------------------------------------------------------
# 1. ffmpeg 安装单一来源
# ---------------------------------------------------------------------------


def test_action_is_a_composite_with_explicit_shells() -> None:
    meta = _load(ACTION)
    assert meta["runs"]["using"] == "composite"
    steps = meta["runs"]["steps"]
    assert steps, "复合动作不应为空"
    for step in steps:
        # 复合动作里的 run 步骤必须显式声明 shell —— 与 workflow 不同，
        # 缺失会在运行时直接报错，而不是被默认 shell 兜住。
        assert step.get("shell"), f"步骤 {step.get('name')!r} 缺少 shell"
        assert step["shell"] in {"bash", "pwsh", "sh", "cmd", "powershell"}


def test_action_covers_all_three_runner_oses() -> None:
    meta = _load(ACTION)
    conditions = " ".join(str(step.get("if", "")) for step in meta["runs"]["steps"])
    for os_name in ("Linux", "Windows", "macOS"):
        assert f"runner.os == '{os_name}'" in conditions, f"缺少 {os_name} 分支"


def test_expected_jobs_use_the_composite_action() -> None:
    found = set()
    for name, data in _workflows():
        for job_id, job in (data.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).endswith("./.github/actions/setup-ffmpeg"):
                    found.add((name, job_id))
    assert found == EXPECTED_CALL_SITES, (
        f"复合动作的调用点与预期不符；多出={found - EXPECTED_CALL_SITES}，"
        f"缺少={EXPECTED_CALL_SITES - found}"
    )


def test_no_workflow_installs_ffmpeg_inline() -> None:
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for marker in INLINE_MARKERS:
            if marker in text:
                offenders.append(f"{path.name}: {marker}")
    assert not offenders, "ffmpeg 被内联安装，请改用 .github/actions/setup-ffmpeg：" + "; ".join(
        offenders
    )


# ---------------------------------------------------------------------------
# 2. artifact 命名唯一性
# ---------------------------------------------------------------------------


def _upload_steps(job: dict) -> list[dict]:
    return [s for s in job.get("steps") or [] if "upload-artifact" in str(s.get("uses", ""))]


def test_matrix_jobs_use_matrix_variables_in_artifact_names() -> None:
    offenders = []
    for name, data in _workflows():
        for job_id, job in (data.get("jobs") or {}).items():
            cells = _matrix_cells(job)
            if cells <= 1:
                continue
            for step in _upload_steps(job):
                artifact = str((step.get("with") or {}).get("name", ""))
                if "${{" not in artifact:
                    offenders.append(f"{name}:{job_id} ({cells} cells) -> {artifact!r}")
    assert not offenders, (
        "矩阵 job 的 artifact 名必须带矩阵变量，否则 upload-artifact@v4 会在"
        "第二个 cell 上 409 Conflict：" + "; ".join(offenders)
    )


def test_literal_artifact_names_are_unique_within_a_workflow() -> None:
    offenders = []
    for name, data in _workflows():
        seen: dict[str, str] = {}
        for job_id, job in (data.get("jobs") or {}).items():
            for step in _upload_steps(job):
                artifact = str((step.get("with") or {}).get("name", ""))
                if "${{" in artifact:
                    continue  # 动态名交给上一条测试
                if artifact in seen:
                    offenders.append(
                        f"{name}: {artifact!r} 同时被 {seen[artifact]} 与 {job_id} 上传"
                    )
                seen[artifact] = job_id
    assert not offenders, "同一 workflow 内 artifact 名重复：" + "; ".join(offenders)
