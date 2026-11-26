"""披露约定规则层的单元测试（docs/exchange.md 逐条对应）。"""

import unittest

from app.disclosure import (
    MIN_CONTRIBUTORS,
    Component,
    Total,
    evaluate_disclosure,
)


def comp(firm: str, window: str, item: str, kwh: int) -> Component:
    return Component(firm=firm, window=window, item_id=item, kwh=kwh)


class DisclosureRuleTest(unittest.TestCase):
    def test_three_contributors_is_the_floor(self):
        total = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                      comp("B", "Jan-N", "D-2", 100)])
        decision = evaluate_disclosure([total], {}, "aud")
        self.assertFalse(decision.allowed)
        self.assertIn("不足", decision.reasons[0])

        total = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                      comp("B", "Jan-N", "D-2", 100),
                                      comp("C", "Jan-N", "D-3", 100)])
        self.assertTrue(evaluate_disclosure([total], {}, "aud").allowed)

    def test_legal_entity_not_site_is_the_contributor(self):
        # 同一企业两个厂区不能凑成两个贡献者。
        total = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                      comp("A", "Jan-N", "D-9", 80),
                                      comp("B", "Jan-N", "D-2", 90)])
        self.assertFalse(evaluate_disclosure([total], {}, "aud").allowed)

    def test_same_components_cancel_completely(self):
        t1 = Total.build("round:winter", [comp("A", "Jan-N", "D-1", 100),
                                          comp("B", "Jan-N", "D-2", 100),
                                          comp("C", "Jan-N", "D-3", 100)])
        t2 = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                   comp("B", "Jan-N", "D-2", 100),
                                   comp("C", "Jan-N", "D-3", 100)])
        # 两个合计构成完全相同，相减为空，不新增信息。
        self.assertTrue(
            evaluate_disclosure([t2], {"aud": [t1]}, "aud").allowed
        )

    def test_single_firm_shrink_is_blocked_by_history(self):
        # 场景：同受众已看过 A=160/B=140/C=120 的合计 420；
        # 仅 A 把同窗口报量改小（新版本 110），重发会反推出 A 的改量。
        history = Total.build("round:winter", [
            comp("A", "Jan-N", "D-1", 160),
            comp("B", "Jan-N", "D-2", 140),
            comp("C", "Jan-N", "D-3", 120),
        ])
        incoming = Total.build("round:winter", [
            comp("A", "Jan-N", "D-4", 110),
            comp("B", "Jan-N", "D-2", 140),
            comp("C", "Jan-N", "D-3", 120),
        ])
        decision = evaluate_disclosure([incoming], {"north-power": [history]},
                                       "north-power")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.violations[0][2], ["A"])

    def test_history_follows_audience_not_mailbox(self):
        # CH-1 已披露过；换同受众的 CH-2 重新询价，历史不能从头计算。
        history = Total.build("round:winter", [
            comp("A", "Jan-N", "D-1", 160),
            comp("B", "Jan-N", "D-2", 140),
            comp("C", "Jan-N", "D-3", 120),
        ])
        incoming = Total.build("round:winter", [
            comp("A", "Jan-N", "D-4", 110),
            comp("B", "Jan-N", "D-2", 140),
            comp("C", "Jan-N", "D-3", 120),
        ])
        blocked = evaluate_disclosure([incoming], {"north-power": [history]},
                                      "north-power")
        self.assertFalse(blocked.allowed)
        # 换一个没有历史的受众则不受此约束（自身仍需三家）。
        fresh = evaluate_disclosure([incoming], {"harbor-grid": []}, "harbor-grid")
        self.assertTrue(fresh.allowed)

    def test_window_and_round_totals_checked_within_one_disclosure(self):
        # 整轮合计与时段合计同时给出：两者相减只残留 Jan-E 的三家，
        # 恰好达到下限，允许；若只剩两家则禁止。
        jan_n = [comp("A", "Jan-N", "D-1", 100),
                 comp("B", "Jan-N", "D-2", 100),
                 comp("C", "Jan-N", "D-3", 100)]
        jan_e = [comp("A", "Jan-E", "D-5", 90),
                 comp("C", "Jan-E", "D-6", 90),
                 comp("D", "Jan-E", "D-7", 90)]
        window_total = Total.build("Jan-N", jan_n)
        round_total = Total.build("round:winter", jan_n + jan_e)
        self.assertTrue(
            evaluate_disclosure([window_total, round_total], {}, "aud").allowed
        )

        thin_e = [comp("A", "Jan-E", "D-5", 90),
                  comp("C", "Jan-E", "D-6", 90)]
        round_thin = Total.build("round:winter", jan_n + thin_e)
        decision = evaluate_disclosure([window_total, round_thin], {}, "aud")
        self.assertFalse(decision.allowed)

    def test_partial_usage_leaves_residual_attributed_to_firm(self):
        # 旧合计用了 A 的 160，新合计只用 A 的 100；B、C 同量抵销，
        # 差额仍对应 A 一家 -> 禁止。
        history = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 160),
                                        comp("B", "Jan-N", "D-2", 140),
                                        comp("C", "Jan-N", "D-3", 120)])
        incoming = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                         comp("B", "Jan-N", "D-2", 140),
                                         comp("C", "Jan-N", "D-3", 120)])
        decision = evaluate_disclosure([incoming], {"aud": [history]}, "aud")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.violations[0][2], ["A"])

    def test_two_firm_residual_is_blocked_three_is_allowed(self):
        history = Total.build("Jan-N", [comp("A", "Jan-N", "D-1", 100),
                                        comp("B", "Jan-N", "D-2", 100),
                                        comp("C", "Jan-N", "D-3", 100)])
        # 新版本里 A、B 都改了量，C 抵销 -> 残留两家，禁止。
        incoming_two = Total.build("Jan-N", [comp("A", "Jan-N", "D-4", 90),
                                             comp("B", "Jan-N", "D-5", 90),
                                             comp("C", "Jan-N", "D-3", 100)])
        self.assertFalse(
            evaluate_disclosure([incoming_two], {"aud": [history]}, "aud").allowed
        )
        # 三家都改 -> 残留三家，允许。
        incoming_three = Total.build("Jan-N", [comp("A", "Jan-N", "D-4", 90),
                                               comp("B", "Jan-N", "D-5", 90),
                                               comp("C", "Jan-N", "D-6", 95)])
        self.assertTrue(
            evaluate_disclosure([incoming_three], {"aud": [history]}, "aud").allowed
        )

    def test_constant_value(self):
        self.assertEqual(MIN_CONTRIBUTORS, 3)


if __name__ == "__main__":
    unittest.main()
