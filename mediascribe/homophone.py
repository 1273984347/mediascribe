"""同音候选辅助裁决 (U5, 2026-12-08 黄袍怪场复盘)。

审校裁决的大头是「同音串 → canon 词」的同音重建: 黄袍怪场 19 组实锤
修正绝大多数是三采样同音一致误识 (二十八秀→二十八宿 / 四玉→四御 /
九药→九曜 / 抗金龙→亢金龙 / 碧月屋→毕月乌 …)。本模块把这一步机械化
一半——对交叉分歧词自动比对题材词表 + SAFE 正字词的 tone-less 全拼,
同音(或前缀同音)即给出「高概率应为 XX」候选, 人工一键采纳/否决。

与 :mod:`mediascribe.pinyin_search` 的区别: 那是 wiki 模糊搜索 (方言
模糊音折叠 zh/z、an/ang、h/f 等, 宁宽勿漏); 这里是审校裁决建议 (宁严
勿滥 — 只做 tone-less 全拼同音 + 词长不一致的前缀兜底, 不做模糊折叠,
避免给审校人喂不可信候选)。

降级: pypinyin 不可用时 key 返回 ``None`` → 建议恒空, 审校流程不阻塞
(与 pinyin_search 同款 fail-open 约定)。
"""

from __future__ import annotations

import logging
from typing import Iterable

logger = logging.getLogger(__name__)

__all__ = ["pinyin_key", "build_index", "suggest_homophones"]


def pinyin_key(word: str) -> str | None:
    """``word`` 的 tone-less 全拼 key; 不可计算时返回 ``None``。

    无 CJK 字符或 pypinyin 不可导入均返回 ``None`` (调用方视为
    「同音比对不可用」)。
    """
    if not word or not any("\u4e00" <= ch <= "\u9fff" for ch in word):
        return None
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return None
    try:
        return "".join(lazy_pinyin(word)).lower()
    except Exception:  # 单字异常读音等 — 降级不抛
        logger.debug("pinyin key 失败: %r", word, exc_info=True)
        return None


def build_index(catalog: Iterable[str]) -> dict[str, list[str]]:
    """词表 → {拼音 key: [词目]} 索引; 不可计算 key 的词目跳过。"""
    index: dict[str, list[str]] = {}
    for term in catalog:
        if not term:
            continue
        key = pinyin_key(term)
        if key is not None:
            index.setdefault(key, []).append(term)
    return index


def suggest_homophones(
    word: str,
    index: dict[str, list[str]],
    *,
    max_n: int = 3,
) -> list[str]:
    """``word`` 的同音候选词目 (按索引序, 至多 ``max_n``)。

    规则:
    - 全拼 key 精确相等 (tone 差异折叠: 宿 xiù ↔ 秀 xiù);
    - 精确无候选时做**前缀**兜底 — 词长不一致的同根串 (五月四 →
      五岳四渎) 也是黄袍怪场实录形态之一;
    - 与 ``word`` 完全同形的词目不算候选 (它就是自己, 不是建议)。
    """
    key = pinyin_key(word)
    if not key:
        return []
    out: list[str] = []

    def _take(terms: Iterable[str]) -> bool:
        for term in terms:
            if term != word and term not in out:
                out.append(term)
                if len(out) >= max_n:
                    return True
        return False

    if _take(index.get(key, [])):
        return out
    for k, terms in index.items():
        if k != key and (k.startswith(key) or key.startswith(k)):
            if _take(terms):
                return out
    return out
