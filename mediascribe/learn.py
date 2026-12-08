"""
ASR 自动学习模块 v2 (v3.2.0b)

从错误中累积术语映射,越用越准。

核心改进 (v1 → v2)
------------------
1. **置信度计数器** — 同一错误出现 N 次自动确认,减少误替换
2. **拼音相似度过滤** — 只保留语音相似的替换,过滤语义差异
3. **learn_from_edit** — diff 用户编辑前后文本,比 compare 更实用
4. **上下文记录** — 存 5 条上下文示例,方便审查
5. **Prompt 注入** — 已确认术语以自然语言注入 Whisper prompt
6. **导出/导入** — 跨机器迁移术语库

术语库路径
----------
存储在持久缓存目录下 (遵循 ``$XDG_CACHE_HOME`` / ``%LOCALAPPDATA%``),
而非源码目录,避免 pip install 后丢失。

``post_process_transcript()`` 会自动加载**已确认**的学习术语,
无需手动调用。

用法
----
.. code-block:: python

    # 方式 1: 对比参考文本与转录
    from mediascribe.learn import compare, learn
    corrections = compare("霍去病是名将", "获取病是名将")
    learn(corrections)

    # 方式 2: 从用户编辑中学习 (推荐)
    from mediascribe.learn import learn_from_edit
    learn_from_edit(original_transcript, user_corrected_transcript)

    # 下次转录自动应用已确认术语
    from mediascribe.post_process import post_process_transcript
    fixed = post_process_transcript(raw_text)
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from .cache import persistent_cache_dir

__all__ = [
    "compare",
    "learn",
    "learn_from_edit",
    "learn_from_edit_triaged",
    "write_pending_review_md",
    "EditLearnReport",
    "get_learned_terms",
    "get_prompt_terms",
    "detect_theme",
    "detect_themes",
    "match_themes_by_content",
    "match_vocab",
    "theme_vocab_nouns",
    "confirm_term",
    "remove_term",
    "export_terms",
    "import_terms",
    "clear_learned_terms",
    "learned_terms_path",
    "audit_terms",
    "Correction",
    "LearnedTermsDB",
    "TermFinding",
]

# 置信度阈值: 同一错误出现 N 次后自动确认
AUTO_CONFIRM_THRESHOLD = 2

# 题材关键字表 (O7, 2026-12-06): prompt_only 术语按题材分组注入。
# key = 题材名(--prompt-theme 取值), value = 命中关键字。
# U1 (2026-12-06): detect_theme 用它做**标题自动检测** — 关键字必须
# 是多字词或强专名(单字过宽会在日常标题误命中, 如「敖」→敖德萨),
# test_detect_theme_keywords_not_single_char 钉死该约束。
# 新增题材时在此登记。
THEME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "fengshen": ("哪吒", "封神", "龙宫", "夜叉", "李靖", "陈塘", "敖丙", "敖广", "太乙"),
    # 2026-12-07 黄袍怪场: 奎木狼/黄袍怪 均为西游弧独占专名, 标题只带
    # 角色名不带"西游"字样时也能命中题材
    "xiyou": (
        "孙悟空",
        "唐僧",
        "西游",
        "取经",
        "猪八戒",
        "花果山",
        "金箍棒",
        "白骨精",
        "黄袍怪",
        "奎木狼",
    ),
    # U3 (2026-12-08 黄袍怪场复盘): 西游按弧细分词表 — 与基础 xiyou 联合
    # 注入 (L1 标题关键字 / L2 内容打分命中弧时, 弧词随题材组注入)。
    # 关键字为各弧独占专名/事件名, 日常标题不误命中 (≥2 字规约同全表)。
    "antian": (
        "安天大会",
        "大闹天宫",
        "弼马温",
        "齐天大圣",
        "蟠桃会",
        "蟠桃园",
        "八卦炉",
        "灵霄殿",
        "兜率宫",
    ),
    "baoxiang": (
        "黄袍怪",
        "奎木狼",
        "宝象国",
        "百花羞",
        "波月洞",
        "碗子山",
    ),
    # shendiao (2026-12-06 郭芙场): 金庸《神雕侠侣》题材——该场实录无题材
    # 注入时 专名误识 30+ 处（郭福/福妹/耶律奇/风陵渡/襄儿/镇关西），实证
    # 词表防错空间
    "shendiao": ("神雕", "郭芙", "杨过", "小龙女", "过芙", "绝情谷", "襄阳", "金轮法王", "全真"),
    # 金庸系按作品细分 (2026-12-07, 用户拍板"按内容匹配选择注入"):
    # 每个作品独立词表, 匹配器(L1 标题/L2 内容)只注入命中词表——
    # 跨作品专名(郭靖/黄蓉/桃花岛等)归其"主作品"词表, 靠 L2 多词表
    # 联合注入覆盖跨作品内容
    "shediao": ("射雕", "郭靖", "黄蓉", "九阴真经", "江南七怪", "华山论剑", "降龙十八掌", "东邪"),
    "yitian": ("倚天", "张无忌", "赵敏", "屠龙刀", "乾坤大挪移", "明教", "光明顶", "周芷若"),
    "tianlong": ("天龙八部", "乔峰", "段誉", "虚竹", "六脉神剑", "天山童姥", "慕容复", "聚贤庄"),
    "xiaoao": (
        "笑傲江湖",
        "令狐冲",
        "东方不败",
        "任我行",
        "岳不群",
        "辟邪剑谱",
        "独孤九剑",
        "五岳剑派",
    ),
    "luding": ("鹿鼎记", "韦小宝", "鳌拜", "陈近南", "建宁公主", "神龙教", "天地会", "四十二章经"),
    # 2026-12-08 星空《梦开始的地方》(甄嬛传第一集解说)实录: 标题无题材
    # 字样(L2 兜底命中了 luding 假阳性——康熙合法提及被模糊凑数), 新建
    # qzg 词表后本类内容 L1/L2 均有正确归宿
    "qzg": (
        "甄嬛传",
        "甄嬛",
        "华妃",
        "甄远道",
        "眉庄",
        "温实初",
        "翊坤宫",
        "景仁宫",
        "碎玉轩",
        "滴血验亲",
    ),
}


#: ② L2 预算管理 (2026-12-07 二轮评审): prompt 术语段硬预算（字符≈token，
#: CJK 场景 1 字 1 token）。faster-whisper get_prompt 只保留**最后**~223
#: token 且切割静默——术语按优先级贪心填充、超预算整词放弃，且**最高
#: 优先词目排在术语串末尾**（近音频、抗截断）。
#: U4 (2026-12-08): 90→150 — 90 是 V3 弧词表前的保守值; prefix 14 字符
#: + 150 术语段 ≈ 164 token, 仍在 223 token 截断线内。150 的实测 A/B
#: 见 output/measure/budget-ab-20261208/ (黄袍怪集音频, 已知误识词计数)。
PROMPT_TERM_BUDGET_CHARS = 150
#: 硬顶——调用方传更大 budget 也被钳到该值（术语段 ~180 token 上限,
#: 与 223 token 截断线留足余量）
PROMPT_TERM_BUDGET_MAX_CHARS = 180


def detect_themes(*texts: Optional[str]) -> list[str]:
    """按 :data:`THEME_KEYWORDS` 在标题/输入文本中探测**全部**命中题材。

    (② L2, 2026-12-07): L1 标题匹配升级——返回所有命中题材（关键表声明序）,
    供调用方在多候选时走 L2 内容匹配消歧; 空表 = L1 未命中。
    """
    hits: list[str] = []
    for theme, keywords in THEME_KEYWORDS.items():
        for kw in keywords:
            for text in texts:
                if text and kw in text:
                    hits.append(theme)
                    break
            else:
                continue
            break
    return hits


def detect_theme(*texts: Optional[str]) -> Optional[str]:
    """返回首个命中题材（兼容单题材时代的调用方）。"""
    hits = detect_themes(*texts)
    return hits[0] if hits else None


def _pinyin_lower(s: str) -> Optional[str]:
    try:
        from pypinyin import lazy_pinyin

        return "".join(lazy_pinyin(s)).lower()
    except Exception:
        return None


def match_themes_by_content(
    text: str,
    *,
    min_hits: int = 2,
    path: Optional[Path] = None,
) -> list[str]:
    """L2 内容匹配 — 用首转文本对全库 prompt_only 词表模糊打分。

    打分口径：题材内**不同词目**的命中数（完全子串命中，或拼音无调子串
    命中——首转误听如「郭福→郭芙」拼音全同仍算命中）；命中数 ≥
    ``min_hits`` 的题材入选，按命中数降序返回。pypinyin 不可用时降级为
    仅精确匹配。空文本/空词表返回空表（不乱注入）。
    """
    text = str(text or "").strip()
    if not text:
        return []
    db = _load_db(path)
    nouns_by_theme: dict[str, list[str]] = {}
    for c in db.terms.values():
        if c.prompt_only and c.theme:
            nouns_by_theme.setdefault(c.theme, []).append(c.right)
    if not nouns_by_theme:
        return []
    py_text = _pinyin_lower(text)
    scored: list[tuple[int, str]] = []
    for theme, nouns in nouns_by_theme.items():
        hits = 0
        for noun in nouns:
            if not noun:
                continue
            if noun in text:
                hits += 1
                continue
            py_noun = _pinyin_lower(noun)
            if py_noun and py_text and py_noun in py_text:
                hits += 1
        if hits >= min_hits:
            scored.append((hits, theme))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [theme for _, theme in scored]


def theme_vocab_nouns(themes: Sequence[str], path: Optional[Path] = None) -> list[str]:
    """收集题材的 prompt_only 词目（按 themes 序去重）——语音纠错词表来源。"""
    db = _load_db(path)
    out: list[str] = []
    seen: set[str] = set()
    by_theme: dict[str, list[str]] = {}
    for c in db.terms.values():
        if c.prompt_only and c.theme and c.right:
            by_theme.setdefault(c.theme, []).append(c.right)
    for t in themes:
        for n in by_theme.get(t, []):
            if n not in seen:
                seen.add(n)
                out.append(n)
    return out


@dataclass
class MatchVocabResult:
    """L2 双阈值软门控结果（2026-12-07 二轮评审改造）。

    - ``themes`` / ``inject_nouns``: **注入候选**——高区（相似度 ≥high，
      命中 ≥min_hits 个不同词目）的词表及其词目（分数降序、精确优先），
      上限 ``k``；
    - ``record_nouns``: **只记录不注入**——中区（mid ≤ 相似度 < high，
      如前后鼻音/平翘舌近音）与"分数接近被单表规则降级"的词表词目，
      转交语音纠错兜底；
    - ``scores``: 各题材命中数（审计）。
    """

    themes: list[str]
    inject_nouns: list[str]
    record_nouns: list[str]
    scores: dict[str, int]
    # ② L2 裁决/降级需要按词目回溯题材
    noun_themes: dict[str, str] = field(default_factory=dict)


def match_vocab(
    text: str,
    *,
    min_hits: int = 2,
    k: int = 20,
    path: Optional[Path] = None,
    high: float = 0.85,
    mid: float = 0.65,
) -> MatchVocabResult:
    """② L2 内容匹配 — 双阈值软门控（2026-12-07 二轮评审改造）。

    门禁只负责收窄候选词表，注入决策由双阈值承担：

    - 词目相似度：字符精确子串或拼音无调子串 → ``1.0``；近音窗口
      （首音节锚定 + 编辑距离 ≤1）→ ``0.8``（落中区，只记录）；更低不记。
    - 词表高区命中（不同词目）≥ ``min_hits`` 才进入注入候选；
    - **单表优先**：第二词表命中数 ≥ ``close_margin`` × 第一词表时视为
      分数接近，无法消歧 → 只注入最高分词表，其余词表的高区词目**降级
      进 record**（转语音纠错兜底，不在 prompt 里赌同音消歧）；
    - ``inject_nouns`` 上限 ``k``。

    未命中返回空结果（宁空勿塞——U-WER 红线）。
    """
    text = str(text or "").strip()
    if not text:
        return MatchVocabResult([], [], [], {})
    db = _load_db(path)
    nouns_by_theme: dict[str, list[str]] = {}
    for c in db.terms.values():
        if c.prompt_only and c.theme:
            nouns_by_theme.setdefault(c.theme, []).append(c.right)
    if not nouns_by_theme:
        return MatchVocabResult([], [], [], {})
    py_text = _pinyin_lower(text)
    if not py_text:
        return MatchVocabResult([], [], [], {})

    high_nouns: dict[str, list[tuple[str, float, int]]] = {}
    mid_nouns: dict[str, list[str]] = {}
    for theme, nouns in nouns_by_theme.items():
        for noun in nouns:
            if not noun:
                continue
            if noun in text:
                high_nouns.setdefault(theme, []).append((noun, 1.0, 2))
                continue
            py_noun = _pinyin_lower(noun)
            if not py_noun:
                continue
            if py_noun in py_text:
                high_nouns.setdefault(theme, []).append((noun, 1.0, 1))
                continue
            # 近音窗口: 首音节锚定 + 编辑距离 ≤1 → 中区 0.8（只记录）
            anchor = py_noun[:2]
            pos = py_text.find(anchor)
            best_sim = 0.0
            while pos >= 0:
                for wlen in (len(py_noun), len(py_noun) + 1, max(1, len(py_noun) - 1)):
                    window = py_text[pos : pos + wlen]
                    if not window:
                        continue
                    sim = 1.0 - _edit_distance(window, py_noun) / max(len(py_noun), len(window), 1)
                    best_sim = max(best_sim, sim)
                pos = py_text.find(anchor, pos + 1)
            if best_sim >= mid:
                mid_nouns.setdefault(theme, []).append(noun)

    # 词表高区命中数
    high_counts = {t: len(v) for t, v in high_nouns.items()}
    # 门禁只收窄候选词表（≥min_hits 高区命中全部保留为候选, 按命中数排序）；
    # 多候选的**消歧决策**交给 :func:`adjudicate_vocab`（路径三门禁/裁决分离）
    inject_themes = sorted(
        (t for t, c in high_counts.items() if c >= min_hits),
        key=lambda t: (-high_counts[t], t),
    )

    inject_nouns: list[str] = []
    seen: set[str] = set()
    record: list[str] = []
    record_seen: set[str] = set()
    for t in inject_themes:
        # 精确命中(kind=2)优先于拼音命中(kind=1), 组内按词表序
        for noun, _sim, _kind in sorted(
            high_nouns.get(t, []), key=lambda pair: (-pair[2], pair[0])
        ):
            if noun not in seen:
                seen.add(noun)
                inject_nouns.append(noun)
            if len(inject_nouns) >= k:
                break
        if len(inject_nouns) >= k:
            break
    for _t, nouns in mid_nouns.items():
        # 中区词目一律记录转纠错（含注入题材——高区代表不覆盖中区近音变体）
        for noun in nouns:
            if noun not in record_seen and noun not in seen:
                record_seen.add(noun)
                record.append(noun)
    noun_themes: dict[str, str] = {}
    for theme, pairs in high_nouns.items():
        if theme in inject_themes:
            for noun, _sim, _k in pairs:
                noun_themes.setdefault(noun, theme)
    return MatchVocabResult(
        themes=inject_themes,
        inject_nouns=inject_nouns[:k],
        record_nouns=record,
        scores=high_counts,
        noun_themes=noun_themes,
    )


def adjudicate_vocab(
    result: "MatchVocabResult",
    *,
    text: str,
    title: Optional[str] = None,
    min_gap: int = 1,
) -> "MatchVocabResult":
    """路径三裁决层 (2026-12-07, 用户第三轮评审): 门禁/裁决分离。

    门禁（:func:`match_vocab`）只收窄候选词表；当候选词表 ≥2 或需要决定
    "注入谁"时，本函数做一次**独立裁决**：

    - 证据分 = 高区词目命中数（首转文本证据）+ 标题关键字加分
      （该题材关键字出现在视频标题 → +1，音频之外的消歧条件）；
    - 证据分严格领先（top1 − top2 ≥ ``min_gap``）→ 只注入最高分词表，
      落选词表词目**降级进 record**（转语音纠错兜底）；
    - 平票/证据不足 → **默认不注入**：全部候选词目降 record（宁空勿塞，
      U-WER 红线），由纠错层按证据词目兜底。

    ``title``: 视频标题/web_title（音频之外的消歧证据来源）。
    """
    if len(result.themes) <= 1:
        return result  # 单候选/空候选无需裁决

    evidence: dict[str, int] = {}
    for theme in result.themes:
        score = result.scores.get(theme, 0)
        keywords = THEME_KEYWORDS.get(theme, ())
        if title and any(kw in title for kw in keywords):
            score += 1  # 标题加分: 音频之外的消歧条件
        evidence[theme] = score

    ranked = sorted(result.themes, key=lambda t: (-evidence[t], t))
    top1, rest = ranked[0], ranked[1:]
    if evidence[top1] - max((evidence[t] for t in rest), default=0) < min_gap:
        # 平票/证据不足 → 默认不注入, 全部降 record（纠错兜底）
        record = list(result.record_nouns)
        record_seen = set(record)
        for noun in result.inject_nouns:
            if noun not in record_seen:
                record_seen.add(noun)
                record.append(noun)
        return MatchVocabResult(
            themes=[],
            inject_nouns=[],
            record_nouns=record,
            scores=dict(result.scores),
            noun_themes=dict(result.noun_themes),
        )

    # 严格领先 → 只注入 top1 词表的词目, 其余词表词目降 record
    inject_nouns: list[str] = []
    seen: set[str] = set()
    loser_record: list[str] = list(result.record_nouns)
    loser_seen: set[str] = set(loser_record)
    for noun in result.inject_nouns:
        if result.noun_themes.get(noun) == top1:
            if noun not in seen:
                seen.add(noun)
                inject_nouns.append(noun)
        elif noun not in loser_seen:
            loser_seen.add(noun)
            loser_record.append(noun)
    return MatchVocabResult(
        themes=[top1],
        inject_nouns=inject_nouns,
        record_nouns=loser_record,
        scores=dict(result.scores),
        noun_themes=dict(result.noun_themes),
    )


@dataclass
class Correction:
    """单条校正记录。"""

    wrong: str  # ASR 错误文本; prompt_only 条目恒为 ""
    right: str  # 正确文本
    count: int = 1  # 出现次数
    confirmed: bool = False  # 是否已确认
    contexts: list[str] = field(default_factory=list)  # 上下文示例 (最多 5 条)
    source: str = ""  # 来源 (视频文件名等)
    # O7 (2026-12-06): 题材化 initial_prompt — prompt_only 条目按题材
    # 分组, 仅当转录请求的 theme 与之匹配时注入 prompt。默认空串 =
    # 无题材(普通替换条目, 注入不受 theme 过滤)。
    theme: str = ""
    # prompt_only 条目只进 initial_prompt, **不参与** post_process 替换:
    # 专名没有稳定的 ASR 错误写法可枚举(如「李艮」的误识「李根」是
    # 常见真实人名, 全局替换有误伤风险), prompt 防错 + 人工审校是
    # 正确分工。
    prompt_only: bool = False

    @property
    def confidence(self) -> float:
        """置信度 0-1。"""
        if self.confirmed:
            return 1.0
        return min(self.count / AUTO_CONFIRM_THRESHOLD, 0.99)

    def should_apply(self) -> bool:
        """是否应该应用此校正 (已确认或达到阈值)。prompt_only 不参与替换。"""
        if self.prompt_only:
            return False
        return self.confirmed or self.count >= AUTO_CONFIRM_THRESHOLD


@dataclass
class LearnedTermsDB:
    """术语库。"""

    terms: dict[str, Correction] = field(default_factory=dict)
    version: int = 2

    def _key(self, wrong: str, right: str) -> str:
        """内部 key: 用 NUL 分隔避免冲突。"""
        return f"{wrong}\x00{right}"

    def add(
        self,
        wrong: str,
        right: str,
        context: str = "",
        source: str = "",
    ) -> Correction:
        """添加或更新一条校正记录。"""
        key = self._key(wrong, right)
        if key in self.terms:
            c = self.terms[key]
            c.count += 1
            if context and len(c.contexts) < 5:
                c.contexts.append(context)
            if c.count >= AUTO_CONFIRM_THRESHOLD:
                c.confirmed = True
        else:
            c = Correction(
                wrong=wrong,
                right=right,
                count=1,
                confirmed=False,
                contexts=[context] if context else [],
                source=source,
            )
            self.terms[key] = c
        return self.terms[key]

    def confirm(self, wrong: str, right: str) -> bool:
        """手动确认一条校正。"""
        key = self._key(wrong, right)
        if key in self.terms:
            self.terms[key].confirmed = True
            return True
        return False

    def has(self, wrong: str, right: str) -> bool:
        """是否已存在同一 (wrong, right) 校正。"""
        return self._key(wrong, right) in self.terms

    def remove(self, wrong: str, right: str) -> bool:
        """删除一条校正。"""
        key = self._key(wrong, right)
        if key in self.terms:
            del self.terms[key]
            return True
        return False

    def get_active_terms(
        self,
        theme: Optional[str] = None,
        themes: Optional[Sequence[str]] = None,
    ) -> dict[str, str]:
        """获取应生效的术语映射 (已确认 + 达到阈值)。

        U2 (2026-12-06): 非 ``prompt_only`` 条目带 ``theme`` 时为
        **contextual 条目** — 仅当请求题材与之匹配时生效(「李根→李艮」
        类错误写法是真实人名的专名, 全局替换有误伤风险, 题材内替换
        兜底); themeless 条目保持全局生效。
        (② L2, 2026-12-07): ``themes`` 支持多题材——contextual 条目的
        theme 命中其中任一即生效。
        """
        selected = set(themes) if themes else ({theme} if theme else set())
        return {
            c.wrong: c.right
            for c in self.terms.values()
            if c.should_apply() and (not c.theme or c.theme in selected)
        }

    def get_unconfirmed(self) -> list[Correction]:
        """获取待确认的校正列表。"""
        return [c for c in self.terms.values() if not c.confirmed]

    def stats(self) -> dict[str, int]:
        """统计信息。"""
        return {
            "total": len(self.terms),
            "confirmed": sum(1 for c in self.terms.values() if c.confirmed),
            "pending": sum(1 for c in self.terms.values() if not c.confirmed),
            "active": len(self.get_active_terms()),
        }


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------
def learned_terms_path() -> Path:
    """返回学习术语库的文件路径。

    解析顺序(2026-10-03 数据治理): ``MEDIASCRIBE_LEARNED_TERMS`` 显式
    指定 > 缓存目录约定 (XDG / LOCALAPPDATA / MEDIASCRIBE_CACHE_DIR)。
    术语库是人工核定数月的**数据资产**, 不是可随意清除的缓存 —— 生产
    建议用环境变量把它放到有备份的位置, 并定期
    ``python -m mediascribe learn export <file>`` 留档。
    """
    env = os.environ.get("MEDIASCRIBE_LEARNED_TERMS", "").strip()
    if env:
        return Path(env)
    return persistent_cache_dir() / "learned_terms.json"


def _db_payload(db: LearnedTermsDB) -> dict:
    """术语库的序列化结构 — _save_db 与 export_terms 共用。"""
    return {
        "version": db.version,
        "terms": {key: asdict(c) for key, c in db.terms.items()},
    }


def _restore_terms(db: LearnedTermsDB, raw: dict) -> None:
    """把 JSON ``terms`` 映射重建进 db — _load_db 与 import_terms 共用。

    单条损坏(字段缺失/类型不符)跳过, 不影响其余条目。
    """
    for val in raw.get("terms", {}).values():
        try:
            c = Correction(**val)
            db.terms[db._key(c.wrong, c.right)] = c
        except (TypeError, KeyError):
            continue


def _load_db(path: Optional[Path] = None) -> LearnedTermsDB:
    """从文件加载术语库。"""
    store = path or learned_terms_path()
    if not store.exists():
        return LearnedTermsDB()
    try:
        raw = json.loads(store.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return LearnedTermsDB()

    db = LearnedTermsDB()
    _restore_terms(db, raw)
    return db


def _save_db(db: LearnedTermsDB, path: Optional[Path] = None) -> None:
    """保存术语库到文件 (原子写入, 实现见 mediascribe.atomic_io)。"""
    from .atomic_io import atomic_write_text

    store = path or learned_terms_path()
    data = _db_payload(db)
    atomic_write_text(store, json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# 拼音相似度过滤
# ---------------------------------------------------------------------------
def _is_phonetically_similar(wrong: str, right: str) -> bool:
    """两个词的拼音是否相似 (ASR 典型错误模式)。

    只保留语音相似的替换 (如 "获取病" vs "霍去病"),
    过滤掉语义差异 (如 "鲁迅" vs "周树人")。
    """
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        # pypinyin 不可用时不过滤,全部保留
        return True

    pinyin_w = "".join(lazy_pinyin(wrong))
    pinyin_r = "".join(lazy_pinyin(right))
    if not pinyin_w or not pinyin_r:
        return False

    dist = _edit_distance(pinyin_w, pinyin_r)
    max_len = max(len(pinyin_w), len(pinyin_r))
    # 编辑距离 / 最大长度 < 0.6 → 语音相似
    return dist / max_len < 0.6


def _edit_distance(s1: str, s2: str) -> int:
    """Levenshtein 编辑距离。"""
    if len(s1) < len(s2):
        return _edit_distance(s2, s1)
    if not s2:
        return len(s1)

    prev = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1):
        curr = [i + 1]
        for j, c2 in enumerate(s2):
            curr.append(prev[j] if c1 == c2 else 1 + min(prev[j], prev[j + 1], curr[j]))
        prev = curr
    return prev[-1]


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def _iter_correction_pairs(reference: str, transcript: str):
    """diff 两段文本, 产出 (wrong, right, context) 修正对生成器。

    :func:`compare` 与 :func:`learn_from_edit` 共用的核心循环:
    difflib 序列匹配 → 只保留 2-6 字、拼音相似的替换(ASR 典型错误
    模式), 过滤 n-gram 拼接产生的长串。
    """
    ref_tokens = _tokenize(reference)
    trans_tokens = _tokenize(transcript)

    matcher = difflib.SequenceMatcher(None, ref_tokens, trans_tokens)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "replace":
            continue
        wrong = "".join(trans_tokens[j1:j2])
        right = "".join(ref_tokens[i1:i2])
        if wrong and right and wrong != right:
            if 2 <= len(wrong) <= 6 and 2 <= len(right) <= 6:
                if _is_phonetically_similar(wrong, right):
                    yield wrong, right, right[:30]


def compare(
    reference: str,
    transcript: str,
    source: str = "",
) -> list[tuple[str, str, str]]:
    """对比正确文本与 ASR 转录,提取错误映射。

    使用 difflib 序列匹配 + 拼音相似度过滤,
    只保留语音相似的替换 (ASR 典型错误模式)。

    Parameters
    ----------
    reference
        正确文本 (人工校对后的版本)。
    transcript
        ASR 转录文本 (原始机器输出)。
    source
        来源标识 (视频文件名等),存入 Correction.source。

    Returns
    -------
    ``[(wrong, right, context), ...]`` 列表。
    """
    return list(_iter_correction_pairs(reference, transcript))


def learn_from_edit(
    original: str,
    corrected: str,
    source: str = "",
    path: Optional[Path] = None,
) -> LearnedTermsDB:
    """从用户编辑前后文本中学习 (推荐入口)。

    用户在转录结果上做了修改,系统 diff 前后差异,
    自动提取 ASR 错误映射。这比 :func:`compare` 更实用,
    因为用户只会改真正错的地方,噪音更低。

    .. note::
       U3 (2026-12-06) 起审校工作流推荐 :func:`learn_from_edit_triaged`
       — 保守闸版, 未知正确词不自动入库。

    Parameters
    ----------
    original
        ASR 原始转录文本。
    corrected
        用户校对后的文本。
    source
        来源标识。
    path
        自定义术语库路径 (测试用)。

    Returns
    -------
    更新后的术语库。
    """
    # diff 编辑前后文本
    db = _load_db(path)
    for wrong, right, context in _iter_correction_pairs(corrected, original):
        db.add(wrong, right, context=context, source=source)

    _save_db(db, path)
    return db


@dataclass
class EditLearnReport:
    """:func:`learn_from_edit_triaged` 的分流结果。"""

    accepted: list[tuple[str, str, str]]  # (wrong, right, context) 已入库
    pending: list[tuple[str, str, str]]  # right 未知, 待人工裁决


def _right_is_known(right: str, known_rights: set[str]) -> bool:
    """候选 right 是否命中库内已知正确词。

    命中规则: 全等, 或与任一已知词互为子串 — ``_iter_correction_pairs``
    的中文 n-gram 分词会把同一处修正拆成重叠复合对(实测「马原」修正
    产出「马原原是」「马原是原是必」), 全等判断会漏掉这些同源候选。
    """
    if right in known_rights:
        return True
    return any(r in right or right in r for r in known_rights)


def learn_from_edit_triaged(
    original: str,
    corrected: str,
    *,
    source: str = "",
    path: Optional[Path] = None,
) -> tuple[LearnedTermsDB, EditLearnReport]:
    """保守闸版编辑学习 (U3, 2026-12-06)。

    与 :func:`learn_from_edit` 的差异: 候选对只有 ``right`` 命中库内
    词表(已知正确词 — 含 prompt_only 题材专名; 子串级命中, 见
    :func:`_right_is_known`)时才自动入库; 其余进 ``pending``,
    **不写库** — 由人工拍板后走 ``learn save`` 或改 seed。
    防「语境级修正被语义脑补入库」(10-08 实锤: 退有度/不会礼贤下士
    被过度修正)。

    题材专名是天然的保守闸锚点: 审校里把「李根」改成「李艮」,
    而「李艮」已在 fengshen 词表 → 自动收; 把「退有度」改成
    语境级修正, right 不在库内 → 待审。
    """
    db = _load_db(path)
    known_rights = {c.right for c in db.terms.values()}
    accepted: list[tuple[str, str, str]] = []
    pending: list[tuple[str, str, str]] = []
    for wrong, right, context in _iter_correction_pairs(corrected, original):
        entry = (wrong, right, context)
        if _right_is_known(right, known_rights):
            db.add(wrong, right, context=context, source=source)
            accepted.append(entry)
        else:
            pending.append(entry)
    _save_db(db, path)
    return db, EditLearnReport(accepted=accepted, pending=pending)


def write_pending_review_md(
    pending: Sequence[tuple[str, str, str]],
    out_path: Path,
    *,
    source: str = "",
) -> Path:
    """把待审候选写成按对聚合的 markdown 清单 (U3)。

    同一 (wrong, right) 多次出现合并为一行, 上下文示例保留首条并
    标注重复次数; 人工裁决后逐条 ``learn save --wrong --right`` 入库,
    或直接改 seed 脚本。
    """
    grouped: dict[tuple[str, str], list[str]] = {}
    for wrong, right, context in pending:
        grouped.setdefault((wrong, right), []).append(context)
    lines = [
        "# 术语回填待审清单",
        "",
        f"- 来源: {source or '(未标注)'}",
        f"- 候选: {len(pending)} 处, 聚合 {len(grouped)} 对",
        "",
        "> 保守闸未自动收录这些候选(right 不在库内已知词表中)。",
        "> 人工核定后: `python -m mediascribe learn save --wrong <错> --right <对>`,",
        "> 或改 scripts/pipeline/seed_learned_terms.py; 确认放弃则忽略本清单。",
        "",
        "| 错误写法 | 正确写法 | 次数 | 上下文示例 |",
        "|---|---|---|---|",
    ]
    for (wrong, right), contexts in grouped.items():
        ctx = contexts[0].replace("|", "\\|")[:40]
        times = f"×{len(contexts)}" if len(contexts) > 1 else ""
        lines.append(f"| {wrong} | {right} | {times} | {ctx} |")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def learn(
    correction_pairs: Sequence[tuple[str, str] | tuple[str, str, str]],
    *,
    source: str = "",
    path: Optional[Path] = None,
) -> LearnedTermsDB:
    """将错误-正确映射累积到术语库。

    Parameters
    ----------
    correction_pairs
        ``(wrong, right)`` 或 ``(wrong, right, context)`` 列表。
    source
        来源标识。
    path
        自定义术语库路径 (测试用)。

    Returns
    -------
    更新后的术语库。
    """
    db = _load_db(path)
    for pair in correction_pairs:
        if len(pair) >= 3:
            wrong, right, context = pair[0], pair[1], pair[2]
        else:
            wrong, right = pair[0], pair[1]
            context = ""
        if wrong and right and wrong != right:
            db.add(wrong, right, context=context, source=source)
    _save_db(db, path)
    return db


def get_learned_terms(
    path: Optional[Path] = None,
    theme: Optional[str] = None,
    themes: Optional[Sequence[str]] = None,
) -> dict[str, str]:
    """获取应生效的术语映射 (已确认 + 达到阈值)。

    ``theme`` / ``themes`` (U2/② L2): 带 theme 的 contextual 条目仅当
    题材命中时纳入 — 见 :meth:`LearnedTermsDB.get_active_terms`。

    Returns
    -------
    ``{wrong: right}`` 字典,可直接用于 ``str.replace``。
    """
    return _load_db(path).get_active_terms(theme=theme, themes=themes)


def get_prompt_terms(
    path: Optional[Path] = None,
    theme: Optional[str] = None,
    themes: Optional[Sequence[str]] = None,
    vocab_nouns: Optional[Sequence[str]] = None,
    budget_chars: int = PROMPT_TERM_BUDGET_CHARS,
) -> str:
    """获取用于 Whisper prompt 的自然语言术语字符串。

    把已确认的正确词融入自然语言句子,而非术语堆砌,
    因为 Whisper 对自然语言 prompt 效果更好。

    O7 (2026-12-06): ``prompt_only`` 条目(题材专名)仅当 ``theme`` 与
    其 ``theme`` 字段匹配时注入 — 题材不匹配时不占注入名额; 普通
    替换条目不受 ``theme`` 过滤(既有行为不变)。

    U4 (2026-12-06): theme 命中时**题材专名显式队首**(组内仍按
    recency), 普通词按 recency 填满剩余名额, 合并上限 40 不变 —
    题材是当前转录的最强信号, 不应被新近入库的普通词挤到队尾
    (seed 插入序靠后时 reversed 会偶然把题材词排前, 但此后任何
    learn 入库都会插队, 必须显式分区)。

    ② L2 (2026-12-07): ``themes`` 支持多题材联合注入——题材组按
    ``themes`` 列表顺序排队首（组内 recency），命中多的题材由调用方
    排前面。``themes`` 给定时覆盖单 ``theme``。

    注入优先级 (2026-10-02 批四): **最近入库/回填的优先** — terms dict
    保持插入序, 直接倒序取, 上限 40 条 (Whisper prompt ~224 tokens
    安全上限内)。旧实现按 count 降序, 但 seed 脚本 ``--force`` 重灌走
    ``add()`` 会给旧词 count 每次 +1 (重播种 N 次膨胀到 N), 新回填批次
    count=1 永远挤不进上限 — 实锤"卦象"集 21 对新词目注入为零; 而
    "最近回填的批次"最能代表当前在录的系列。未注入的术语仍由
    ``post_process_transcript`` 事后替换兜底 (不受上限影响)。
    """
    db = _load_db(path)
    theme_list = list(themes) if themes else ([theme] if theme else [])
    vocab_list = [v for v in (vocab_nouns or []) if v]
    entries = [
        c
        for c in db.terms.values()
        if (
            # 2026-12-07 黄袍怪场实锤: contextual 条目(theme 内替换, U2)不得
            # 进 prompt — should_apply() 不感知题材, 不挡住会把「巡山/八极」
            # 注入所有题材并挤占预算(反向错误偏置)。contextual 只走
            # post_process 替换; prompt_only 由下方题材组门控注入。
            (c.should_apply() and not c.theme)
            or (c.prompt_only and bool(c.theme) and c.theme in theme_list)
            or (bool(vocab_list) and c.right in vocab_list)
        )
    ]
    if not entries:
        return ""
    # 优先级序列（高→低）: vocab_nouns（L2 内容证据）> 题材组（L1 标题,
    # 组内 recency）> 普通词（recency）
    priority: list[str] = []
    seen: set[str] = set()

    def _push(term: str) -> None:
        if term and term not in seen:
            seen.add(term)
            priority.append(term)

    for v in vocab_list:
        _push(v)  # 路径一: 内容证据词目
    if not vocab_list:
        # U4 (2026-12-08 黄袍怪场复盘): 分层轮转 — 多题材命中(基础表+弧表)
        # 时按题材轮流取词, 防止先声明的题材独吞预算把后位题材词挤光
        # (平铺顺序下 90 字符会被基础表吃满, 弧词注入为零)。组内仍按
        # recency 反转(尾词=高优先先出); 队列耗尽的题材自然退出轮转。
        from collections import deque

        queues: dict[str, deque[str]] = {}
        for t in theme_list:
            q = deque(c.right for c in reversed(entries) if c.prompt_only and c.theme == t)
            if q:
                queues[t] = q
        while any(queues.values()):
            for t in theme_list:
                queue = queues.get(t)
                if queue:  # 耗尽的题材队列剩空 deque, falsy — 跳过
                    _push(queue.popleft())  # 组内 recency 尾词先出
    for c in reversed(entries):
        if c.prompt_only and bool(c.theme):
            if vocab_list:
                continue  # 路径一: 无证据题材词目不注入（宁空勿塞）
            if c.theme in theme_list:
                continue  # L1: 已按题材组轮转入列
        _push(c.right)  # 普通词 recency

    # 预算贪心: 按优先级整词填充, 超预算即止（高优先大词占满, 后序让位——
    # 严格优先级, 不做凑数游戏）
    budget = min(budget_chars, PROMPT_TERM_BUDGET_MAX_CHARS)
    picked: list[str] = []
    used = 0
    for term in priority:
        cost = len(term) + (1 if picked else 0)
        if used + cost > budget:
            break
        used += cost
        picked.append(term)
    if not picked:
        return ""
    # 输出反转: 最高优先词目排术语串**末尾**（近音频, 抗 224-token 截断）
    rights = list(reversed(picked))
    return "视频中可能涉及以下专有名词：" + "、".join(rights)


def catalog_terms_for_theme(
    themes: Optional[Sequence[str]] = None,
    path: Optional[Path] = None,
) -> list[str]:
    """审校同音候选比对库 (U5, 2026-12-08 黄袍怪场复盘)。

    返回题材 prompt_only 词目(命中题材的) + 全局 SAFE 正字词 —
    :func:`mediascribe.homophone.build_index` 的词表来源。verify 报告
    对交叉分歧词做拼音比对, 同音即给「高概率应为 XX」候选。

    Parameters
    ----------
    themes
        命中题材列表(如 metadata 的 prompt_themes); None/空 → 仅 SAFE 词。
    path
        自定义术语库路径 (测试用)。
    """
    db = _load_db(path)
    selected = {t for t in (themes or []) if t}
    out: list[str] = []
    seen: set[str] = set()
    for c in db.terms.values():
        if c.right in seen:
            continue
        if c.prompt_only:
            # 题材专名: 仅命中题材纳入 (宁空勿塞, 与注入门控一致)
            if c.theme and c.theme in selected:
                out.append(c.right)
                seen.add(c.right)
        elif c.should_apply() and not c.theme:
            out.append(c.right)
            seen.add(c.right)
    return out


def confirm_term(wrong: str, right: str, path: Optional[Path] = None) -> bool:
    """手动确认一条校正。"""
    db = _load_db(path)
    result = db.confirm(wrong, right)
    _save_db(db, path)
    return result


def remove_term(wrong: str, right: str, path: Optional[Path] = None) -> bool:
    """删除一条校正。"""
    db = _load_db(path)
    result = db.remove(wrong, right)
    _save_db(db, path)
    return result


def export_terms(output_path: Path, db_path: Optional[Path] = None) -> None:
    """导出术语库到指定路径。"""
    db = _load_db(db_path)
    output_path.write_text(
        json.dumps(_db_payload(db), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def import_terms(
    input_path: Path,
    merge: bool = True,
    db_path: Optional[Path] = None,
) -> LearnedTermsDB:
    """从文件导入术语库。"""
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    db = _load_db(db_path) if merge else LearnedTermsDB()
    _restore_terms(db, raw)
    _save_db(db, db_path)
    return db


def clear_learned_terms(path: Optional[Path] = None) -> None:
    """清空学习记录。

    术语库是人工核定的数据资产, 清空前先留一份带时间戳的
    ``.bak`` 备份(同目录), 误清可手工恢复。
    """
    store = path or learned_terms_path()
    if store.exists():
        backup = store.with_name(f"{store.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(store, backup)
        store.unlink()


# ---------------------------------------------------------------------------
# 术语库卫生自检 (2026-11-02: SAFE_TERMS 重复对事故的工具化)
# ---------------------------------------------------------------------------
@dataclass
class TermFinding:
    """一条术语库自检发现。"""

    severity: str  # "error" | "warning"
    kind: str  # "conflict" | "reverse" | "chain" | "near_dup" | "noop"
    detail: str  # 证据 (英文, 日志风格; CLI 外框文案走 t())


def _norm_term(s: str) -> str:
    """变体归一化: 去空白/标点/下划线 + casefold。"""
    return re.sub(r"[\W_]+", "", s, flags=re.UNICODE).casefold()


def audit_terms(path: Optional[Path] = None) -> list[TermFinding]:
    """术语库卫生自检 — 回填前后都应跑一次 (error 级清零才回填)。

    四类检查:
    - ``conflict`` (error): 同一 wrong 映射多个不同 right — 生效表
      ``get_active_terms()`` 按插入序静默取最后一条, 前面的全部失效;
    - ``reverse`` (error): A→B 与 B→A 同时存在 — 顺序替换自反污染;
    - ``chain`` (warning): A→B 且 B→C — 顺序替换会双跳;
    - ``near_dup`` (warning): 归一化后相同的变体对 (SAFE_TERMS 重复对
      事故的直接形态 — 纯空白/标点/大小写差异的冗余条目);
    - ``noop`` (warning): 归一化后 wrong==right — 纯大小写/标点变体。

    注意 (2026-11-03 实库校准): **不同 wrong → 同一 right 的同音变体
    组不算问题** — post_process 逐 wrong 做 str.replace, 每个误识写法
    (马元/马源/马园/马圆→马原) 都需要独立规则, 合并反而丢失纠正能力。
    曾按拼音全同报 warning, 实库 355 条首跑即 27 条全是此类误报,
    训练用户忽略 audit 输出 — 已移除该检查。

    注意 (O7, 2026-12-06): ``prompt_only`` 条目(wrong="" 的题材专名)
    **不参与**以上任何检查 — 五类检查全部针对"替换对"语义
    (conflict 的"只留最后一条"对 prompt 注入条目不存在), 且它们
    共享 wrong="" 的约定, 逐对检查只会产出误报。
    """
    db = _load_db(path)
    findings: list[TermFinding] = []
    pairs = [(c.wrong, c.right) for c in db.terms.values() if not c.prompt_only]
    if not pairs:
        return findings

    # conflict: 同 wrong 多 right
    by_wrong: dict[str, list[str]] = {}
    for w, r in pairs:
        by_wrong.setdefault(w, []).append(r)
    for w, rights in by_wrong.items():
        uniq = list(dict.fromkeys(rights))
        if len(uniq) > 1:
            shown = " / ".join(repr(r) for r in uniq)
            findings.append(
                TermFinding(
                    "error",
                    "conflict",
                    f"wrong={w!r} maps to {len(uniq)} distinct rights: {shown}; "
                    "only the last one takes effect",
                )
            )

    pair_set = set(pairs)
    # reverse: A→B 与 B→A
    for w, r in sorted(pair_set):
        if w < r and (r, w) in pair_set:
            findings.append(
                TermFinding("error", "reverse", f"{w!r}->{r!r} and {r!r}->{w!r} both present")
            )

    # chain: A→B 且 B→C (C != B)
    targets: dict[str, set[str]] = {}
    for w, r in pairs:
        targets.setdefault(w, set()).add(r)
    for w, r in sorted(pair_set):
        for t in sorted(targets.get(r, set())):
            if t != r:
                findings.append(
                    TermFinding(
                        "warning",
                        "chain",
                        f"{w!r}->{r!r} and {r!r}->{t!r}: sequential replace hits twice",
                    )
                )

    # near_dup + noop: 归一化分组
    norm_groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for w, r in pairs:
        nw, nr = _norm_term(w), _norm_term(r)
        if nw == nr:
            findings.append(
                TermFinding("warning", "noop", f"{w!r}->{r!r}: identical after normalization")
            )
        norm_groups.setdefault((nw, nr), []).append((w, r))
    for group in norm_groups.values():
        if len(group) > 1:
            shown = ", ".join(f"{w!r}->{r!r}" for w, r in group)
            findings.append(TermFinding("warning", "near_dup", f"variant duplicates: {shown}"))

    return findings


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _tokenize(text: str) -> list[str]:
    """中文友好的分词。

    策略: 对连续中文字符生成 2-gram + 3-gram + 单字,
    连续英文保留为词,数字保留,标点和空白忽略。

    n-gram 只在**同一连续中文片段内**生成,不会跨片段拼接。
    """
    tokens: list[str] = []
    spans = re.findall(r"[\u4e00-\u9fff]+|[a-zA-Z]+|\d+", text)

    for span in spans:
        # 英文/数字: 整体作为一个 token
        if not re.match(r"[\u4e00-\u9fff]", span):
            tokens.append(span)
            continue

        # 中文: 生成多粒度 n-gram (仅在此片段内)
        chars = list(span)
        tokens.extend(chars)
        for i in range(len(chars) - 1):
            tokens.append(chars[i] + chars[i + 1])
        for i in range(len(chars) - 2):
            tokens.append(chars[i] + chars[i + 1] + chars[i + 2])

    return tokens
