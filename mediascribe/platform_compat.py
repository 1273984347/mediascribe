"""
Cross-platform compatibility utilities
跨平台兼容性工具
"""

import os
import platform
import shutil
from pathlib import Path
from typing import Optional


def get_os() -> str:
    """Get OS name: windows, macos, linux"""
    system = platform.system().lower()
    if system.startswith("win"):
        return "windows"
    elif system.startswith("darwin"):
        return "macos"
    elif system.startswith("linux"):
        return "linux"
    return "unknown"


def check_ffmpeg() -> bool:
    """Check if ffmpeg is installed and accessible"""
    return shutil.which("ffmpeg") is not None


def safe_filename(name: str) -> str:
    """
    Make a string safe for use as a filename on all platforms.
    Removes/replaces invalid characters.

    规范实现：被 ``mediascribe.inputs.safe_stem``、``mediascribe.mcp_server`` 以及
    ``mediascribe.security.sanitize_filename`` 复用（后者在其基础上叠加安全规则）。
    行为契约稳定，改动需同步关注上述调用方与对应测试。
    """
    # Windows invalid chars
    invalid = '<>:"/\\|?*\x00'
    for ch in invalid:
        name = name.replace(ch, "_")

    # Strip control characters
    name = "".join(c for c in name if ord(c) >= 32)

    # Avoid reserved names on Windows
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
    if name.upper() in reserved:
        name = f"_{name}"

    # Limit length (255 is max on most filesystems)
    if len(name) > 200:
        name = name[:200]

    return name.strip()


def free_disk_mb(path: Path) -> Optional[int]:
    """目录所在卷的剩余空间(MB);探测失败返回 ``None``(调用方不拦)。"""
    try:
        return int(shutil.disk_usage(str(Path(path))).free // (1024 * 1024))
    except OSError:
        return None


def min_free_disk_mb() -> int:
    """批量下载前的最低剩余空间要求(MB)。

    优先级:``MEDIASCRIBE_MIN_FREE_MB`` 显式覆盖 > 2×单文件下载上限
    (MEDIASCRIBE_MAX_DOWNLOAD_MB,默认 4096 → 默认要求 8192MB)。
    P2-6(2026-11-20 架构评审): 盘满跑到一半产物半截,提前失败更便宜。"""
    raw = os.environ.get("MEDIASCRIBE_MIN_FREE_MB", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    raw_max = os.environ.get("MEDIASCRIBE_MAX_DOWNLOAD_MB", "").strip()
    max_mb = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else 4096
    return 2 * max_mb
