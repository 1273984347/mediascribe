"""隐含不变量锚测试（冲刺 A4, 2026-12-09）

正式化仓库已知但未被钉死的不变量。其余三项不变量已有覆盖（本轮
查漏结论, 见 output/reports/2026-12-09-heroic-sprint-a.md）:

- cookie 只发匹配平台/腾讯系域名 → tests/test_platform_consistency.py
- agent-output/v1 schema 字段稳定 → tests/test_agent_output.py
- resume 从任意断点收敛 → tests/test_checkpoint.py + 四引擎 checkpoint 套件
  + 真实证据 output/resume-gate/2026-12-05b/
"""

import unittest

from mediascribe.learn import LearnedTermsDB
from mediascribe.post_process import post_process_transcript


class TestCorrectionPositionInvariant(unittest.TestCase):
    """不变量: 纠错器只允许改「确属误识」的位置。

    luding 事故（2026-12-08《梦开始的地方》集, HANDOVER 在案）:
    旁白合法提及「康熙」→ L2 门控模糊凑数命中鹿鼎词表（门控层,
    P1 competing window 已知墙, 收紧不可行）→ 四门纠错把「四阿哥」
    改成「阿珂」（鹿鼎角色名）—— **损害通道 = 纠错器对合法词做不可逆
    替换且无归属校验**。审校已回退。

    T5 词条级门控（blacklist_when / lifecycle / 证据门槛, 设计文档
    ``output/reports/2026-12-08-term-level-gating-design.md``）落地后,
    此测试应转绿并移除 xfail 标记（strict=True 会把提前转绿变成
    红灯, 强制处理标记）。
    """

    def _store_with_luding_pair(self) -> LearnedTermsDB:
        db = LearnedTermsDB()
        # 复现事故对: wrong 形是常见真实称谓, right 形是鹿鼎角色名
        c = db.add("阿哥", "阿珂", context="四阿哥继位", source="luding-episode")
        c.theme = "luding"
        c.confirmed = True
        return db

    @unittest.expectedFailure
    def test_legal_real_word_survives_when_no_misrecognition_evidence(self):
        """合法词「四阿哥」在无归属校验时不得被跨题材纠错改写。

        现状（被钉死的缺陷行为）: pair 一旦 confirmed 且题材命中,
        replace 无差别改写所有「阿哥」出现位置。期望行为（T5）:
        纠错层要求归属/证据校验（如 blacklist_when 命中「康熙」上下文
        时不应用, 或要求同片段出现 luding 特有锚词）。
        """
        db = self._store_with_luding_pair()
        terms = db.get_active_terms(themes=["luding"])
        self.assertEqual(terms, {"阿哥": "阿珂"})  # 现状: pair 确实激活
        out = post_process_transcript(
            "康熙驾崩后，四阿哥继位", custom_terms=terms, merge_env=False, merge_learned=False
        )
        # 期望不变量（当前违反 → expectedFailure; T5 落地后转绿）
        self.assertIn("四阿哥", out)
        self.assertNotIn("阿珂", out)

    def test_pair_activation_itself_is_correct(self):
        """门控层行为单独核对: 题材命中时 pair 确实激活（非本测试修复面）。

        luding 归因结论（审查十一）: 门控匹配字面为真属 P1 已知墙;
        缺陷在纠错层无归属校验。此测试保证日后修 T5 时不会误改门控
        语义。
        """
        db = self._store_with_luding_pair()
        self.assertEqual(db.get_active_terms(themes=["luding"]), {"阿哥": "阿珂"})
        # 题材未命中时不激活（U2 既有语义）
        self.assertEqual(db.get_active_terms(themes=["xiyou"]), {})


if __name__ == "__main__":
    unittest.main()
