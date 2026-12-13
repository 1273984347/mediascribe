"""
Pipeline performance profiling utilities.

1. ``@profile_step`` decorator — measure wall-time of any callable
   and record it in :data:`STEP_TIMES` for later inspection.  A
   per-run registry (:func:`begin_run_registry`) keeps concurrent
   pipeline runs from mixing their timings.
2. ``DownloadCache`` — a URL → on-disk-path cache for the lifetime of
   a single pipeline run, so the same URL is not re-downloaded.
"""

from __future__ import annotations

import contextvars
import functools
import hashlib
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# ---------------------------------------------------------------------------
# 1. Per-step timing decorator
# ---------------------------------------------------------------------------
STEP_TIMES: Dict[str, List[float]] = {}

# P2-7: per-run 计时上下文。并发 pipeline run 各自在自己的
# context 里持有一份注册表,不再互相清空/混写进程级 ``STEP_TIMES``。
# ``None`` 表示无 run 上下文 — 所有 API 回退到全局 ``STEP_TIMES``
# (向后兼容:老调用方直接读写 ``STEP_TIMES`` 的行为不变)。
_RUN_TIMES: contextvars.ContextVar[Optional[Dict[str, List[float]]]] = contextvars.ContextVar(
    "mediascribe_step_times_run", default=None
)


def _current_registry() -> Dict[str, List[float]]:
    """返回当前生效的计时注册表(run 上下文优先,否则全局)。"""
    reg = _RUN_TIMES.get()
    return STEP_TIMES if reg is None else reg


def begin_run_registry() -> Dict[str, List[float]]:
    """开启一个新的 per-run 计时注册表(context-local)。

    :meth:`Pipeline._run_stage_chain` 在 ``profile=True`` 时调用,
    使并发 run 的计时互不干扰。返回新注册表。
    """
    reg: Dict[str, List[float]] = {}
    _RUN_TIMES.set(reg)
    return reg


def profile_step(name: Optional[str] = None, *, log_to: Optional[Path] = None) -> Callable:
    """Decorator that times the wrapped function and stores the wall-clock
    duration (seconds) in the active timing registry (:data:`STEP_TIMES`
    unless a per-run registry is active, see :func:`begin_run_registry`).

    Usage::

        @profile_step("download")
        def download(self, url, ...):
            ...

    With ``log_to`` set, every call also appends a JSONL line to the
    given file for offline analysis by ``python -m mediascribe.profile``.
    """

    def deco(fn: Callable) -> Callable:
        label = name or fn.__qualname__

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                dur = time.perf_counter() - t0
                # R-14(2026-11-21 架构评审): 无 per-run 上下文时全局
                # STEP_TIMES 在 Web 长驻进程中无界追加 —— 单步封顶 500 条。
                reg = _current_registry().setdefault(label, [])
                reg.append(dur)
                if len(reg) > 500:
                    del reg[: len(reg) - 500]
                if log_to is not None:
                    _append_jsonl(log_to, label, dur)

        return wrapper

    return deco


def _append_jsonl(path: Path, label: str, duration: float) -> None:
    """Append a single timing record to ``path`` as a JSONL line."""
    import json
    from datetime import datetime, timezone

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "duration_sec": duration,
    }
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def clear_step_times() -> None:
    """Reset the timing registry (per-run one if active, plus the global).

    Useful between runs.  P2-7: 也把 run 上下文重置回全局模式,
    避免上一个 profile run 在本线程遗留的 per-run 注册表吞掉
    后续计时。
    """
    _RUN_TIMES.set(None)
    STEP_TIMES.clear()


def get_step_times() -> Dict[str, List[float]]:
    """Return a copy of the current timing registry (run-scoped if active)."""
    return {k: list(v) for k, v in _current_registry().items()}


# ---------------------------------------------------------------------------
# 2. download_cache
# ---------------------------------------------------------------------------
class DownloadCache:
    """A simple on-disk URL→path cache for the lifetime of a pipeline run.

    Entries live in a temporary directory; calling :meth:`clear` deletes
    them.  This is a single-run cache, not a persistent one (that
    would be a v3.2 feature).
    """

    def __init__(self, base: Optional[Path] = None) -> None:
        self._root = Path(base or tempfile.mkdtemp(prefix="v2t_dl_cache_"))
        self._seen: Dict[str, Path] = {}
        self._hits = 0
        self._misses = 0

    @property
    def root(self) -> Path:
        return self._root

    def get(self, url: str) -> Optional[Path]:
        """Return the cached path for ``url`` or None if not present."""
        p = self._seen.get(url)
        if p is not None and p.exists():
            self._hits += 1
            return p
        self._misses += 1
        return None

    def put(self, url: str, src: Path) -> Path:
        """Copy ``src`` into the cache under a stable name and remember it."""
        # R-11(2026-11-21 架构评审): 文件名 = sha256(url)[:32] —— 旧实现
        # 清洗+截断 200 字符,两个 URL 撞名即静默串台媒体(第二个 URL 复用
        # 第一个的错误音轨)。与 cache.py PersistentDownloadCache._key_for
        # 同方案,不再有碰撞面。
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
        dst = self._root / digest
        if not dst.exists():
            shutil.copy2(src, dst)
        self._seen[url] = dst
        return dst

    def stats(self) -> Dict[str, int]:
        return {"hits": self._hits, "misses": self._misses, "entries": len(self._seen)}

    def clear(self) -> None:
        if self._root.exists():
            shutil.rmtree(self._root, ignore_errors=True)
        self._seen.clear()
