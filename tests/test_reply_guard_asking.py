"""不确定表述的判定测试。

规则：回复里如果承认自己定不了（可能 / 我无法确认 / 还待核实），
正文照发，只在结尾追加一句标注。说得确定的就不加。

区分要点：
  · 「需要开通 X 权限」是确定的事实，不加标注；
  · 「可能是缓存没刷新」是推测，加标注；
  · 有具体出处（文件名、行号、code）的推测算有依据，不加标注；
  · 「你不清楚就问 X」是在给对方指路，不是自己不确定。
"""

from __future__ import annotations

import unittest

from dws_dm_agent.reply_guard import (
    NEEDS_APPROVAL_MARK,
    has_uncertain_claim,
    reply_problem,
)


class UncertainClaimTests(unittest.TestCase):
    def test_speculation_is_flagged(self) -> None:
        self.assertTrue(has_uncertain_claim("大概是配置的问题。"))
        self.assertTrue(has_uncertain_claim("应该是权限没开导致的。"))

    def test_explicit_self_doubt_is_flagged(self) -> None:
        # 说了「我无法确认」，后面提日志只是打算去查，还没查
        self.assertTrue(has_uncertain_claim("这个我目前无法确认，需要查一下日志。"))
        self.assertTrue(has_uncertain_claim("这一点我需要再核实一下。"))

    def test_pending_verification_is_flagged(self) -> None:
        self.assertTrue(has_uncertain_claim("还待确认是不是数据同步的问题。"))

    def test_lack_of_evidence_is_flagged(self) -> None:
        self.assertTrue(has_uncertain_claim("没有足够的证据支撑这个结论。"))

    def test_stating_a_permission_requirement_passes(self) -> None:
        # 确定的事实：说清楚缺什么就行，不该加标注
        self.assertFalse(
            has_uncertain_claim("需要开通 ZX6093 的接口权限，开好后就能用了。")
        )
        self.assertFalse(
            has_uncertain_claim(
                "这个接口没有开通权限，日志里报的是 code 1002「没有该接口的访问权限」。"
            )
        )

    def test_completed_work_passes(self) -> None:
        self.assertFalse(
            has_uncertain_claim("导出功能已经修复并部署到测试环境，验证通过，文件能正常下载。")
        )
        self.assertFalse(
            has_uncertain_claim(
                "重庆产业链通用目录下的 mysql_编码更正_20261126.sql 已经生成并发到群里了。"
            )
        )

    def test_objective_statement_passes(self) -> None:
        self.assertFalse(has_uncertain_claim("列表显示 34 家，导出返回的是 xlsx 文件。"))
        self.assertFalse(
            has_uncertain_claim("DEMO-1522 的标题是：【标签筛选】链主企业没有数据。")
        )

    def test_directing_contact_elsewhere_passes(self) -> None:
        # 「你不清楚就问负责人」是在告诉对方怎么做，不是自己不确定
        self.assertFalse(has_uncertain_claim("不清楚的话可以问一下接口负责人。"))
        self.assertFalse(has_uncertain_claim("请看监控名单页面的导出按钮，点了会直接下载。"))

    def test_speculation_with_evidence_passes(self) -> None:
        # 有具体出处，属于有依据的推断
        self.assertFalse(
            has_uncertain_claim(
                "可能是缓存没刷新。我在 ChainInfoServiceImpl.java 第 128 行看到"
                "取值前没有强刷，建议先清一次缓存再看。"
            )
        )

    def test_mark_is_not_added_twice(self) -> None:
        text = f"可能是配置问题。{NEEDS_APPROVAL_MARK}"
        self.assertFalse(has_uncertain_claim(text))

    def test_reply_problem_reports_uncertain_claim(self) -> None:
        self.assertEqual(reply_problem("大概是配置的问题。"), "uncertain_claim")
        # 确定的不报
        self.assertEqual(reply_problem("已经改好了并验证通过。"), "")


if __name__ == "__main__":
    unittest.main()
