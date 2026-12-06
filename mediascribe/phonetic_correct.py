"""语音键门控纠错器 — 路径二（2026-12-07, 外部研究输入）

背景: SAFE_TERMS/contextual 是**枚举式替换**（只纠见过的错写法）；本模块
对词表词目做**语音键门控的泛化纠错**——能纠没见过的同音误写（郭服/郭付→
郭芙）。外部参照: yazses vocab_correct 四道门（语音键/编辑距离/词长/固定点）。

中文同音密度极高（国服 guófú ≈ 郭芙 guōfú），**默认不启用**——必须 opt-in
（`--phonetic-correct` / 配置键 `phonetic_correct`），并先看评估报告
（`scripts/pipeline/eval_phonetic_correct.py` 对已交付审校稿回放）。

四道门（全部通过才替换）:
  G1 语音键: 候选片段拼音无调串 == 词目拼音无调串
  G2 字形重叠: 候选片段与词目至少共享 1 个汉字（过滤"国服 vs 郭芙"
     这类同音异字真实词——字无重叠即拒绝）
  G3 词目长度: 词目 ≥2 字（单字同音歧义无解, 不纠）
  G4 固定点: 文本中已是正确词目的片段永不动; 替换不连锁（一次扫描）
"""

from __future__ import annotations

from dataclasses import dataclass

from .learn import _edit_distance, _pinyin_lower

__all__ = ["PhoneticFix", "phonetic_correct"]


@dataclass
class PhoneticFix:
    """一处语音纠错提议（供审校/评估审阅）。"""

    start: int
    end: int
    old: str
    new: str
    term: str  # 词目


def _char_overlap(candidate: str, term: str) -> int:
    return len(set(candidate) & set(term))


def phonetic_correct(
    text: str,
    vocab: list[str],
    *,
    min_len: int = 2,
    max_edit: int = 1,
) -> tuple[str, list[PhoneticFix]]:
    """对 ``vocab`` 词目做语音键门控纠错, 返回 (新文本, 提议列表)。

    扫描方式: 对每个词目, 在文本上滑动等长窗口（含 ±1 长度——多字/少字
    误听），窗口拼音无调串与词目一致即候选；再过 G2/G4。一次从左到右
    扫描, 命中区间跳过（不连锁替换）。``vocab`` 为空或词目全部过短时
    原样返回。
    """
    if not text or not vocab:
        return text, []
    # 预计算文本各前缀长度的拼音串, 供窗口切取
    py_prefix: list[str] = [""]  # py_prefix[i] = text[:i] 的拼音串
    for ch in text:
        prev = py_prefix[-1]
        ch_py = _pinyin_lower(ch) or ""
        py_prefix.append(prev + ch_py)

    fixes: list[PhoneticFix] = []
    occupied: list[tuple[int, int]] = []  # 已替换/固定点区间, 防连锁/重叠

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for term in vocab:
        term = str(term or "").strip()
        if len(term) < min_len:
            continue  # G3
        # G4: 正确词目已在文本中——其出现区间标为固定点, 但仍继续扫描
        # 其他片段的误写变体（郭芙与郭福可共存于同一句）
        start = 0
        while True:
            idx = text.find(term, start)
            if idx < 0:
                break
            occupied.append((idx, idx + len(term)))
            start = idx + len(term)
        term_py = _pinyin_lower(term)
        if not term_py:
            continue
        n = len(text)
        for window_len in (len(term), len(term) + 1, len(term) - 1):
            if window_len < 1:
                continue
            for i in range(0, n - window_len + 1):
                if _overlaps(i, i + window_len):
                    continue  # G4 固定点/已替换区间
                window = text[i : i + window_len]
                if window == term:
                    continue  # G4 固定点
                if _char_overlap(window, term) < 1:
                    continue  # G2 字形重叠
                window_py = (py_prefix[i + window_len] or "")[len(py_prefix[i]) :]
                if not window_py:
                    continue
                # G1+G2 编辑距离: 前后鼻音/平翘舌误听（风林→风陵）为 1,
                # 全等为 0; 距离 >1 视为不同词
                if _edit_distance(window_py, term_py) > max_edit:
                    continue
                fixes.append(PhoneticFix(i, i + window_len, window, term, term))
                occupied.append((i, i + window_len))
                break  # 该窗口长度命中一处即前进
    if not fixes:
        return text, []
    # 从右向左应用, 保持偏移有效
    result = text
    for fix in sorted(fixes, key=lambda f: -f.start):
        result = result[: fix.start] + fix.new + result[fix.end :]
    return result, fixes
