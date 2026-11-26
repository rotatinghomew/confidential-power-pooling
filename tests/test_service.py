"""领域服务工作流测试：覆盖需求中陈述的全部业务规则。"""

import tempfile
import unittest
from pathlib import Path

from app.service import AuthError, Service, ServiceError


class ServiceTest(unittest.TestCase):
    # 固定在种子 T-36（09:00）之前、OUT-9（11:00）之前，保证合成单据的
    # “先发出询价、后撤权”时序在测试里可复现。
    FIXED_NOW = "2027-02-01T08:00:00+08:00"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "park.sqlite3"
        self.svc = Service(str(self.db), clock=lambda: self.FIXED_NOW)

    def tearDown(self):
        self.svc.close()
        self.tmp.cleanup()

    # ---------------------------------------------------------- 授权与修订

    def test_revision_chain_makes_old_version_unavailable(self):
        # D-4 修订 D-1：有效报量里只应出现 D-4，旧版本被取代。
        effective = {d["id"]: d for d in self.svc.effective_demands("winter")}
        self.assertNotIn("D-1", effective)
        self.assertIn("D-4", effective)
        self.assertEqual(effective["D-4"]["kwh"], 110)

    def test_register_demand_validation_and_one_round_scope(self):
        created = self.svc.register_demand(
            firm="G", window="Feb-N", kwh=200, min_kwh=120,
            max_price=60, round_="spring", site="新厂",
        )
        self.assertTrue(created["id"].startswith("D-"))
        with self.assertRaises(ServiceError):
            self.svc.register_demand(
                firm="G", window="Feb-N", kwh=50, min_kwh=80,
                max_price=60, round_="spring",
            )
        # 报量绑定单一轮次：spring 轮里看不到 winter 的报量。
        spring_ids = {d["id"] for d in self.svc.effective_demands("spring")}
        self.assertEqual(spring_ids, {created["id"]})

    def test_revoke_removes_from_future_outreach_but_keeps_history(self):
        self.svc.revoke(firm="E", item="D-8")
        effective = {d["id"] for d in self.svc.effective_demands("winter")}
        self.assertNotIn("D-8", effective)
        # 种子里 T-36 已经披露过，历史合计仍然存在并参与比较。
        history = self.svc._historical_totals("north-power")
        self.assertTrue(history)
        self.assertEqual(history[0].kwh, 420)

    def test_revoke_one_window_keeps_other_windows_of_same_firm(self):
        self.svc.revoke(firm="A", window="Jan-E")
        effective = self.svc.effective_demands("winter")
        ids = {d["id"]: d["window"] for d in effective if d["firm"] == "A"}
        self.assertNotIn("Jan-E", ids.values())   # D-5 被撤
        self.assertIn("D-4", ids)                 # Jan-N 不受影响

    # ---------------------------------------------------------- 披露闸门

    def _send_jan_n(self, contact="CH-1", items=("D-4", "D-2", "D-3")):
        return self.svc.send_outreach(
            contact_id=contact,
            round_="winter",
            selections=[{"window": "Jan-N", "items": list(items)}],
        )

    def test_three_firm_outreach_allowed_and_records_totals(self):
        result = self._send_jan_n(contact="CH-3")
        self.assertEqual(result["status"], "sent")
        labels = {t["label"]: t for t in result["totals"]}
        # 单窗口披露只给时段合计，不附带冗余的整轮合计。
        self.assertEqual(set(labels), {"Jan-N"})
        self.assertEqual(labels["Jan-N"]["contributor_count"], 3)
        self.assertEqual(labels["Jan-N"]["kwh"], 110 + 140 + 120)

    def test_single_firm_shrink_update_is_blocked_for_same_audience(self):
        # 种子 T-36 已向 north-power 披露过 D-1(160)/D-2/D-3 合计 420。
        # 现在 A 已用 D-4(110) 取代 D-1；直接重发相同受众会反推 A 改量。
        with self.assertRaises(ServiceError) as ctx:
            self._send_jan_n()
        self.assertEqual(ctx.exception.code, "disclosure_blocked")
        self.assertIn("A", ctx.exception.message)

    def test_audience_change_does_not_inherit_other_audience_history(self):
        # harbor-grid 没有历史，同样的组包可以发出。
        result = self._send_jan_n(contact="CH-3")
        self.assertEqual(result["audience"], "harbor-grid")
        self.assertEqual(result["status"], "sent")

    def test_mailbox_switch_keeps_audience_history(self):
        # CH-2 与 CH-1 同属 north-power，换联系人不能从头计算。
        with self.assertRaises(ServiceError) as ctx:
            self._send_jan_n(contact="CH-2")
        self.assertEqual(ctx.exception.code, "disclosure_blocked")

    def test_void_outreach_remains_in_disclosure_history(self):
        # harbor-grid 先发一版，作废；再发只剩 A 一家差额的更新时，
        # 作废询价的合计仍要参与相减。
        first = self._send_jan_n(contact="CH-3")
        self.svc.void_outreach(first["id"], note="需求改组")
        with self.assertRaises(ServiceError):
            self.svc.send_outreach(
                contact_id="CH-3",
                round_="winter",
                selections=[{"window": "Jan-N",
                             "items": ["D-4", "D-2", "D-3", "D-8"]}],
            )

    def test_requote_possible_when_three_firms_change(self):
        # 历史 T-36 是 D-1/D-2/D-3。新组包里三家都换成新版本/新企业，
        # 残留达到三家 -> 可以在约定内重新报价。
        # 先造出 B、C 的新版本（与 A 的 D-4 一样属于新不可变版本）。
        b2 = self.svc.register_demand("B", "Jan-N", 130, 100, 58, "winter",
                                      revises="D-2")
        c2 = self.svc.register_demand("C", "Jan-N", 115, 90, 70, "winter",
                                      revises="D-3")
        result = self.svc.send_outreach(
            contact_id="CH-1",
            round_="winter",
            selections=[{"window": "Jan-N",
                         "items": ["D-4", b2["id"], c2["id"]]}],
        )
        self.assertEqual(result["status"], "sent")

    def test_other_window_continues_after_one_window_blocked(self):
        # Jan-E 本身有 A/C/D 三家，与 T-36 的 Jan-N 构成不同，
        # 与历史合计相减残留 A/B/C/D 四家，可以继续独立询价。
        result = self.svc.send_outreach(
            contact_id="CH-1",
            round_="winter",
            selections=[{"window": "Jan-E", "items": ["D-5", "D-6", "D-7"]}],
        )
        self.assertEqual(result["status"], "sent")

    def test_revoked_item_cannot_be_included_in_new_outreach(self):
        self.svc.revoke(firm="C", item="D-3")
        with self.assertRaises(ServiceError) as ctx:
            self._send_jan_n()
        self.assertEqual(ctx.exception.code, "authorization_unavailable")

    def test_partial_component_subtraction_checked(self):
        # 对 harbor-grid 先发整量，再发只用 A 部分电量的更新，
        # B/C 抵销后差额只对应 A -> 禁止。
        self._send_jan_n(contact="CH-3")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.send_outreach(
                contact_id="CH-3",
                round_="winter",
                selections=[{"window": "Jan-N",
                             "items": ["D-4", "D-2", "D-3"],
                             "partial": {"D-4": 80}}],
            )
        self.assertEqual(ctx.exception.code, "disclosure_blocked")

    # ---------------------------------------------------------- 报价

    def _fresh_quote_scenario(self):
        """在 harbor-grid 上建立一条干净的询价并报价。"""
        outreach = self._send_jan_n(contact="CH-3")
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=outreach["id"],
            windows={"Jan-N": {"min": 300, "max": 370, "unit_cents": 58}},
            expires="2099-01-01T00:00:00+00:00",
        )
        return outreach, quote

    def test_quote_scoped_to_received_windows_only(self):
        outreach, _ = self._fresh_quote_scenario()
        with self.assertRaises(ServiceError) as ctx:
            self.svc.submit_quote(
                contact_id="CH-3",
                outreach_id=outreach["id"],
                windows={"Jan-E": {"min": 100, "max": 200, "unit_cents": 55}},
                expires="2099-01-01T00:00:00+00:00",
            )
        self.assertEqual(ctx.exception.code, "quote_out_of_scope")

    def test_quote_rejected_on_void_outreach(self):
        outreach, _ = self._fresh_quote_scenario()
        self.svc.void_outreach(outreach["id"])
        with self.assertRaises(ServiceError) as ctx:
            self.svc.submit_quote(
                contact_id="CH-3",
                outreach_id=outreach["id"],
                windows={"Jan-N": {"min": 1, "max": 9, "unit_cents": 55}},
                expires="2099-01-01T00:00:00+00:00",
            )
        self.assertEqual(ctx.exception.code, "outreach_unavailable")

    def test_supplier_cannot_quote_other_audience_outreach(self):
        outreach = self._send_jan_n(contact="CH-3")
        with self.assertRaises(AuthError):
            self.svc.submit_quote(
                contact_id="CH-1",  # north-power，不是收件受众
                outreach_id=outreach["id"],
                windows={"Jan-N": {"min": 1, "max": 9, "unit_cents": 55}},
                expires="2099-01-01T00:00:00+00:00",
            )

    # ---------------------------------------------------------- 接受与成单

    def test_acceptance_respects_caps_and_participation(self):
        _, quote = self._fresh_quote_scenario()
        qid = quote["id"]
        # 未参与该询价的企业 E 不能拿这个报价确认。
        with self.assertRaises(ServiceError) as ctx:
            self.svc.accept("E", qid, "Jan-N", "D-8", 85)
        self.assertEqual(ctx.exception.code, "not_a_participant")

        # A 的可签量受报价上限与自身报量约束；超下限/上限拒绝。
        with self.assertRaises(ServiceError):
            self.svc.accept("A", qid, "Jan-N", "D-4", 5)
        ok = self.svc.accept("A", qid, "Jan-N", "D-4", 100)
        self.assertEqual(ok["kwh"], 100)

        # B 的最高价是 58，单价 58 可以；超过上限的报价应拒绝。
        self.svc.accept("B", qid, "Jan-N", "D-2", 130)
        self.svc.accept("C", qid, "Jan-N", "D-3", 110)

    def test_price_cap_blocks_acceptance(self):
        outreach = self._send_jan_n(contact="CH-3")
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=outreach["id"],
            windows={"Jan-N": {"min": 300, "max": 400, "unit_cents": 60}},
            expires="2099-01-01T00:00:00+00:00",
        )
        # B 的 max_price=58 < 60。
        with self.assertRaises(ServiceError) as ctx:
            self.svc.accept("B", quote["id"], "Jan-N", "D-2", 130)
        self.assertEqual(ctx.exception.code, "price_exceeds_cap")

    def test_order_forms_when_threshold_met_and_keeps_confirmation(self):
        _, quote = self._fresh_quote_scenario()
        qid = quote["id"]
        self.svc.accept("A", qid, "Jan-N", "D-4", 100)
        self.svc.accept("B", qid, "Jan-N", "D-2", 130)
        self.svc.accept("C", qid, "Jan-N", "D-3", 110)  # 合计 340 ∈ [300,370]
        result = self.svc.form_order(qid)
        self.assertEqual(len(result["orders"]), 1)
        self.assertEqual(result["orders"][0]["total_kwh"], 340)

        # 成交后撤授权：订单保留，只阻止后续代询。
        self.svc.revoke("A", item="D-4")
        orders = self.svc.orders_for_firm("A")
        self.assertEqual(orders[0]["my_commitment"][0]["kwh"], 100)
        with self.assertRaises(ServiceError):
            self.svc.accept("A", qid, "Jan-N", "D-4", 100)

    def test_withdrawn_volume_cannot_prop_up_threshold(self):
        _, quote = self._fresh_quote_scenario()
        qid = quote["id"]
        self.svc.accept("A", qid, "Jan-N", "D-4", 100)
        self.svc.accept("B", qid, "Jan-N", "D-2", 130)
        # C 撤出：只剩两家且合计 230 < 300，不能拿退出者凑门槛。
        self.svc.revoke("C", item="D-3")
        result = self.svc.form_order(qid)
        self.assertEqual(result["orders"], [])
        self.assertTrue(result["not_formed"])

    def test_old_quote_cannot_cover_restructured_demand(self):
        _, quote = self._fresh_quote_scenario()
        qid = quote["id"]
        # C 撤权后用新版本重新登记：新报量不在原询价构成里，
        # 不能用旧报价确认新需求。
        self.svc.revoke("C", item="D-3")
        c_new = self.svc.register_demand("C", "Jan-N", 118, 90, 70, "winter",
                                         site="分厂")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.accept("C", qid, "Jan-N", c_new["id"], 110)
        self.assertEqual(ctx.exception.code, "not_a_participant")

    def test_failed_window_does_not_take_down_independent_window(self):
        # 一条询价同时含 Jan-N 与 Jan-E；报价也覆盖两个时段。
        outreach = self.svc.send_outreach(
            contact_id="CH-3",
            round_="winter",
            selections=[
                {"window": "Jan-N", "items": ["D-4", "D-2", "D-3"]},
                {"window": "Jan-E", "items": ["D-5", "D-6", "D-7"]},
            ],
        )
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=outreach["id"],
            windows={
                "Jan-N": {"min": 300, "max": 400, "unit_cents": 58},
                "Jan-E": {"min": 250, "max": 330, "unit_cents": 56},
            },
            expires="2099-01-01T00:00:00+00:00",
        )
        qid = quote["id"]
        # Jan-N 三家齐达成；Jan-E 只接受两家，达不到门槛。
        self.svc.accept("A", qid, "Jan-N", "D-4", 100)
        self.svc.accept("B", qid, "Jan-N", "D-2", 130)
        self.svc.accept("C", qid, "Jan-N", "D-3", 110)
        self.svc.accept("A", qid, "Jan-E", "D-5", 90)
        self.svc.accept("C", qid, "Jan-E", "D-6", 100)
        result = self.svc.form_order(qid)
        formed_windows = {o["window"] for o in result["orders"]}
        failed_windows = {f["window"] for f in result["not_formed"]}
        self.assertEqual(formed_windows, {"Jan-N"})
        self.assertEqual(failed_windows, {"Jan-E"})

    def test_all_or_none_requires_every_listed_window(self):
        outreach = self.svc.send_outreach(
            contact_id="CH-3",
            round_="winter",
            selections=[
                {"window": "Jan-N", "items": ["D-4", "D-2", "D-3"]},
                {"window": "Jan-E", "items": ["D-5", "D-6", "D-7"]},
            ],
        )
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=outreach["id"],
            windows={
                "Jan-N": {"min": 300, "max": 400, "unit_cents": 58},
                "Jan-E": {"min": 250, "max": 330, "unit_cents": 56},
            },
            expires="2099-01-01T00:00:00+00:00",
            all_or_none=True,
        )
        qid = quote["id"]
        self.svc.accept("A", qid, "Jan-N", "D-4", 100)
        self.svc.accept("B", qid, "Jan-N", "D-2", 130)
        self.svc.accept("C", qid, "Jan-N", "D-3", 110)
        result = self.svc.form_order(qid)
        self.assertEqual(result["orders"], [])  # Jan-E 未达成，整组不成团

    def test_expired_quote_cannot_be_accepted_or_formed(self):
        outreach = self._send_jan_n(contact="CH-3")
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=outreach["id"],
            windows={"Jan-N": {"min": 100, "max": 400, "unit_cents": 58}},
            expires="2000-01-01T00:00:00+00:00",
        )
        with self.assertRaises(ServiceError) as ctx:
            self.svc.accept("A", quote["id"], "Jan-N", "D-4", 100)
        self.assertEqual(ctx.exception.code, "quote_expired")

    def test_authorization_is_limited_to_one_round(self):
        # 自选参与轮次：winter 的报量不能被 spring 轮的询价引用。
        self.svc.open_round("spring")
        with self.assertRaises(ServiceError) as ctx:
            self.svc.send_outreach(
                contact_id="CH-3",
                round_="spring",
                selections=[{"window": "Jan-N", "items": ["D-4", "D-2", "D-3"]}],
            )
        self.assertEqual(ctx.exception.code, "authorization_unavailable")

    def test_closing_one_outreach_does_not_touch_independent_windows(self):
        # 两个独立时段各自询价；结束一个不影响另一个继续对外。
        first = self.svc.send_outreach(
            contact_id="CH-3", round_="winter",
            selections=[{"window": "Jan-E", "items": ["D-5", "D-6", "D-7"]}],
        )
        second = self.svc.send_outreach(
            contact_id="CH-3", round_="winter",
            selections=[{"window": "Jan-N", "items": ["D-4", "D-2", "D-3"]}],
        )
        self.svc.close_window_outreach(first["id"])
        statuses = {
            o["id"]: o["status"] for o in self.svc.list_outreach_for_agent()
        }
        self.assertEqual(statuses[first["id"]], "closed")
        self.assertEqual(statuses[second["id"]], "sent")
        # 已关闭的询价上不能再报价；另一时段的询价仍可回应。
        with self.assertRaises(ServiceError) as ctx:
            self.svc.submit_quote(
                contact_id="CH-3", outreach_id=first["id"],
                windows={"Jan-E": {"min": 1, "max": 9, "unit_cents": 55}},
                expires="2099-01-01T00:00:00+00:00",
            )
        self.assertEqual(ctx.exception.code, "outreach_unavailable")
        quote = self.svc.submit_quote(
            contact_id="CH-3", outreach_id=second["id"],
            windows={"Jan-N": {"min": 300, "max": 370, "unit_cents": 58}},
            expires="2099-01-01T00:00:00+00:00",
        )
        self.assertTrue(quote["id"].startswith("Q-"))

    # ---------------------------------------------------------- 角色隔离

    def test_agent_views_never_contain_single_firm_kwh(self):
        self._fresh_quote_scenario()
        for entry in self.svc.list_outreach_for_agent():
            serialized = repr(entry)
            for item_id in ("D-4", "D-2", "D-3"):
                self.assertNotIn(item_id, serialized)
        for entry in self.svc.list_quotes_for_agent():
            self.assertNotIn("acceptances", entry)

    def test_supplier_views_have_no_source_ids(self):
        self._fresh_quote_scenario()
        view = self.svc.list_outreach_for_supplier("CH-3")
        serialized = repr(view)
        for item_id in ("D-4", "D-2", "D-3", "D-1"):
            self.assertNotIn(item_id, serialized)
        self.assertIn("totals", view[0])

    def test_firm_readback_is_limited_to_own_data(self):
        mine = self.svc.my_demands("A")
        self.assertTrue(mine)
        self.assertTrue(all(row["firm"] == "A" for row in mine))
        # A 能看到 D-1 被 D-4 取代、自己参与过哪些询价与成交依据。
        by_id = {row["id"]: row for row in mine}
        self.assertFalse(by_id["D-1"]["is_current"])
        self.assertTrue(by_id["D-4"]["is_current"])
        self.assertIn("T-36", by_id["D-1"]["used_in_outreach"])

    def test_waiting_ranges_are_aggregate_only(self):
        ranges = self.svc.waiting_ranges()
        jan_n = next(r for r in ranges if r["window"] == "Jan-N")
        self.assertGreaterEqual(jan_n["contributor_count"], 3)
        self.assertNotIn("firm", repr(jan_n).lower().replace("contributor", ""))

    # ---------------------------------------------------------- 轮次

    def test_round_lifecycle_and_next_round(self):
        self.svc.close_round("winter")
        with self.assertRaises(ServiceError):
            self._send_jan_n()
        self.svc.open_round("spring")
        created = self.svc.register_demand("A", "Mar-N", 120, 90, 62, "spring")
        self.svc.register_demand("B", "Mar-N", 130, 100, 60, "spring")
        self.svc.register_demand("C", "Mar-N", 140, 100, 61, "spring")
        result = self.svc.send_outreach(
            contact_id="CH-3",
            round_="spring",
            selections=[{"window": "Mar-N",
                         "items": [created["id"],
                                   *[d["id"] for d in self.svc.effective_demands("spring")
                                     if d["firm"] in ("B", "C")]]}],
        )
        self.assertEqual(result["round"], "spring")
        # 新一轮的商业承诺通过实际接受的询价关联，不串 winter 的历史。
        quote = self.svc.submit_quote(
            contact_id="CH-3",
            outreach_id=result["id"],
            windows={"Mar-N": {"min": 300, "max": 400, "unit_cents": 55}},
            expires="2099-01-01T00:00:00+00:00",
        )
        spring_items = {d["firm"]: d["id"] for d in self.svc.effective_demands("spring")}
        for firm, kwh in (("A", 110), ("B", 120), ("C", 130)):
            self.svc.accept(firm, quote["id"], "Mar-N", spring_items[firm], kwh)
        formed = self.svc.form_order(quote["id"])
        self.assertEqual(len(formed["orders"]), 1)
        self.assertEqual(formed["orders"][0]["round"], "spring")


if __name__ == "__main__":
    unittest.main()
