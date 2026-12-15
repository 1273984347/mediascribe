#!/usr/bin/env python3
"""Rebuild the constraints/ci-*.txt locks from a green run's install logs.

Usage (run from the repository root, log files passed as arguments):

    python constraints/build_constraints.py <si-312.txt> <si-311.txt> <si-win311.txt> <si-win312.txt>

Each input file is the ``Successfully installed ...`` line copied out of one
cell's install step of the last green run (``gh run view --job <id> --log``),
in that order: ubuntu py3.12, ubuntu py3.11, windows py3.11, windows py3.12.
Mediascribe itself is excluded — the editable install is not constrained.

Why these files exist: CI resolves "today's PyPI" unless constrained.  The
pinned jobs set PIP_CONSTRAINT so a push reproduces the environment of the
last green run; the nightly never sets PIP_CONSTRAINT and stays the drift
detector (the push-green ≠ nightly-green divergence is that design, on
purpose).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PIP_VERSION = "26.3.1"  # keep in sync with the runner's upgraded pip
HERE = Path(__file__).resolve().parent


def entries_from_log(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").strip()
    # 日志行可能带 GH 时间戳前缀("2026-12-15T16:50:01Z Successfully installed
    # ..."), 视提取方式而存留 —— 先剥掉; 任何含 ":" 的 token 也不可能是
    # pin(pkg 版本里没有冒号), 双保险。12-16 首次铺 windows 格时, 未剥的
    # 时间戳被解析成 "2026-12==15T16:50:01Z" 直接打红 resolution。
    text = re.sub(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+", "", text)
    entries = []
    for tok in text.split():
        if "-" not in tok or ":" in tok or re.match(r"^\d{4}-\d{2}-\d{2}", tok):
            continue
        name, _, ver = tok.rpartition("-")
        if name.lower() == "mediascribe":
            continue  # editable 本体, 不约束
        entries.append(f"{name}=={ver}")
    entries.append(f"pip=={PIP_VERSION}")
    seen, uniq = set(), []
    for e in sorted(entries, key=str.lower):
        if e not in seen:
            seen.add(e)
            uniq.append(e)
    return uniq


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print(__doc__)
        print(
            "example: python constraints/build_constraints.py\n"
            "  <si-312.txt> <si-311.txt> <si-win311.txt> <si-win312.txt>"
        )
        return 2
    si312, si311, siwin311, siwin312 = (Path(a) for a in argv[1:])
    targets = {
        "ci-py3.12.txt": (
            si312,
            "# CI dependency lock — unit job (ubuntu, py3.12).  Regenerated from the\n"
            '# "Successfully installed" line of the last green run\'s install step;\n'
            "# mediascribe itself is excluded (editable).  Rebuild with\n"
            "# constraints/build_constraints.py (see its docstring).  Versions differ\n"
            "# from the other files on purpose: each cell pins what IT resolved.\n#\n",
        ),
        "ci-py3.11.txt": (
            si311,
            "# CI dependency lock — unit job (ubuntu, py3.11).  Regenerated from the\n"
            '# "Successfully installed" line of the last green run\'s install step;\n'
            "# mediascribe itself is excluded (editable).  Rebuild with\n"
            "# constraints/build_constraints.py (see its docstring).  Versions differ\n"
            "# from the other files on purpose: each cell pins what IT resolved.\n#\n",
        ),
        "ci-py3.11-win.txt": (
            siwin311,
            "# CI dependency lock — integration cell (windows, py3.11; runs the full\n"
            "# non-network suite).  Regenerated from the cell's own install log;\n"
            "# mediascribe itself is excluded (editable).  Windows resolves its own\n"
            "# package set, so this file pins what WINDOWS resolved — do not reuse\n"
            "# the ubuntu one.\n#\n",
        ),
        "ci-py3.12-win.txt": (
            siwin312,
            "# CI dependency lock — integration cell (windows, py3.12).  Regenerated\n"
            "# from the cell's own install log; mediascribe itself is excluded\n"
            "# (editable).  Windows resolves its own package set, so this file pins\n"
            "# what WINDOWS resolved — do not reuse the ubuntu one.\n#\n",
        ),
    }
    for out_name, (src, header) in targets.items():
        lines = entries_from_log(src)
        (HERE / out_name).write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
        print(f"{out_name}: {len(lines)} pins")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
