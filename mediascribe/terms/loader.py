"""词表数据装载器 — `mediascribe/terms/data/` 的 manifest + 目录 JSON。

方案 A（2026-12-09 用户拍板）: 词表数据从 seed 脚本字面量迁至随包分发
的 JSON 文件（一作品一文件 + manifest 索引），本模块是唯一读取入口。

设计约束:
- 只依赖标准库（importlib.resources / json / functools），不反向依赖
  learn/pipeline —— 零循环。
- lru_cache: 数据是随包静态资产, 进程内只读一次; 调试时修改 data/*.json
  后需重启进程或调用 clear_cache()。
- **notes 字段仅用于审计/展示（实录证据保留），不参与 prompt 拼接** ——
  prompt 注入只消费 keywords/prompt_terms/contextual（经 learn 引擎）。
- 结构变化（新增字段）向后兼容: 消费方只读自己认识的键。
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any, cast

_DATA_ROOT = files("mediascribe.terms") / "data"


@lru_cache(maxsize=1)
def load_manifest() -> dict[str, Any]:
    """返回 manifest.json（catalog id → 路径/层级索引，保持声明序）。"""
    return cast(
        "dict[str, Any]", json.loads((_DATA_ROOT / "manifest.json").read_text(encoding="utf-8"))
    )


@lru_cache(maxsize=1)
def load_catalog(catalog_id: str) -> dict[str, Any]:
    """按 manifest 路径按需装载单个词表 JSON；未知 id 抛 KeyError。"""
    entry = load_manifest()["catalogs"].get(catalog_id)
    if entry is None:
        from ..i18n import t

        raise KeyError(t("TERMS_UNKNOWN_CATALOG", catalog_id=catalog_id))
    return cast(
        "dict[str, Any]", json.loads((_DATA_ROOT / entry["path"]).read_text(encoding="utf-8"))
    )


def load_theme_keywords() -> dict[str, tuple[str, ...]]:
    """全部作品级题材的关键字表（L1 detect_theme 输入），保持 manifest 声明序。"""
    out: dict[str, tuple[str, ...]] = {}
    for cid, entry in load_manifest()["catalogs"].items():
        if entry.get("level") == "work":
            out[cid] = tuple(load_catalog(cid)["keywords"])
    return out


def load_prompt_terms_by_theme() -> dict[str, list[str]]:
    """题材 → prompt 注入专名表（seed 灌库输入）。"""
    out: dict[str, list[str]] = {}
    for cid, entry in load_manifest()["catalogs"].items():
        if entry.get("level") == "work":
            out[cid] = list(load_catalog(cid)["prompt_terms"])
    return out


def load_contextual_terms() -> dict[str, list[tuple[str, str]]]:
    """题材 → 题材内替换对（错误写法是真实词/地名，仅题材命中时替换）。

    保持迁出前的稀疏语义: 只包含确实有 contextual 对的题材（空表题材
    不出现在字典中）。"""
    out: dict[str, list[tuple[str, str]]] = {}
    for cid, entry in load_manifest()["catalogs"].items():
        if entry.get("level") == "work":
            pairs = [(p[0], p[1]) for p in load_catalog(cid).get("contextual", [])]
            if pairs:
                out[cid] = pairs
    return out


def load_safe_terms() -> list[tuple[str, str]]:
    """全局 SAFE 替换对（general.json）。"""
    return [(p[0], p[1]) for p in load_catalog("general")["safe_terms"]]


def clear_cache() -> None:
    """调试逃生口: 修改 data/*.json 后清空装载缓存（否则需重启进程）。"""
    load_manifest.cache_clear()
    load_catalog.cache_clear()
