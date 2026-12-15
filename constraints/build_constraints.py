#!/usr/bin/env python3
"""Rebuild constraints/ci-py{311,312}.txt from a green run's install log.

Usage (run from the repository root, log files passed as arguments):

    python constraints/build_constraints.py <si-312.txt> <si-311.txt>

Each input file is the ``Successfully installed ...`` line copied out of the
unit job's install step of the last green run (gh run view --job <id> --log).
Mediascribe itself is excluded — the editable install is not constrained.

Why these files exist: CI resolves "today's PyPI" unless constrained.  The
unit job pins its environment with PIP_CONSTRAINT so a push is reproducible;
the nightly never sets PIP_CONSTRAINT and stays the drift detector (the
push-green ≠ nightly-green divergence is that design, on purpose).
"""

from __future__ import annotations

import sys
from pathlib import Path

PIP_VERSION = "26.3.1"  # keep in sync with the runner's upgraded pip
HERE = Path(__file__).resolve().parent


def entries_from_log(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").strip()
    entries = []
    for tok in text.split():
        if "-" not in tok:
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
    if len(argv) != 3:
        print(__doc__)
        return 2
    si312, si311 = Path(argv[1]), Path(argv[2])
    targets = {
        "ci-py3.12.txt": (
            si312,
            "# CI dependency lock — unit job (ubuntu, py3.12).  Regenerated from the\n"
            "# \"Successfully installed\" line of the last green run's install step;\n"
            "# mediascribe itself is excluded (editable).  Rebuild with\n"
            "# constraints/build_constraints.py (see its docstring).  Versions differ\n"
            "# from the py3.11 file on purpose: each cell pins what IT resolved.\n#\n",
        ),
        "ci-py3.11.txt": (
            si311,
            "# CI dependency lock — unit job (ubuntu, py3.11).  Regenerated from the\n"
            "# \"Successfully installed\" line of the last green run's install step;\n"
            "# mediascribe itself is excluded (editable).  Rebuild with\n"
            "# constraints/build_constraints.py (see its docstring).  Versions differ\n"
            "# from the py3.12 file on purpose: each cell pins what IT resolved.\n#\n",
        ),
    }
    for out_name, (src, header) in targets.items():
        lines = entries_from_log(src)
        (HERE / out_name).write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
        print(f"{out_name}: {len(lines)} pins")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
