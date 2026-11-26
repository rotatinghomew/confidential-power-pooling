"""HTTP 接口端到端测试：认证、角色隔离与完整业务流。"""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from app.api import build_server
from app.service import Service

FIXED_NOW = "2027-02-01T08:00:00+08:00"


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "park.sqlite3"
        # 先建库（含种子），HTTP 服务再以同一数据库文件打开。
        bootstrap = Service(str(self.db), clock=lambda: FIXED_NOW)
        bootstrap.close()
        self.server = build_server(str(self.db), 0, clock=lambda: FIXED_NOW)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.service.close()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, method: str, path: str, token: str | None = None,
             body: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_auth_required_and_unknown_token_rejected(self):
        status, payload = self.call("GET", "/api/agent/waiting-ranges")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "forbidden")
        status, _ = self.call("GET", "/api/agent/waiting-ranges", token="nope")
        self.assertEqual(status, 403)

    def test_role_separation_across_endpoints(self):
        # 工厂令牌不能调代理端点，反之亦然。
        status, _ = self.call("GET", "/api/agent/waiting-ranges", token="firm-A")
        self.assertEqual(status, 403)
        status, _ = self.call("GET", "/api/firms/me/demands", token="agent-token")
        self.assertEqual(status, 403)
        # 供电方只能走自己的端点。
        status, _ = self.call("GET", "/api/supplier/outreach", token="firm-A")
        self.assertEqual(status, 403)

    def test_firm_cannot_read_another_firm_and_sees_only_own_data(self):
        status, mine = self.call("GET", "/api/firms/me/demands", token="firm-A")
        self.assertEqual(status, 200)
        self.assertTrue(mine)
        self.assertTrue(all(row["firm"] == "A" for row in mine))
        # 没有按 id 查别人数据的端点；A 的返回里不应出现 B/C 的报量标识。
        serialized = json.dumps(mine, ensure_ascii=False)
        for foreign in ("D-2", "D-3", "D-6", "D-8"):
            self.assertNotIn(foreign, serialized)

    def test_agent_endpoints_redact_single_firm_volumes(self):
        status, ranges = self.call("GET", "/api/agent/waiting-ranges",
                                   token="agent-token")
        self.assertEqual(status, 200)
        self.assertTrue(ranges)
        serialized = json.dumps(ranges, ensure_ascii=False)
        for item_id in ("D-1", "D-2", "D-4"):
            self.assertNotIn(item_id, serialized)

        status, outreach = self.call("GET", "/api/agent/outreach",
                                     token="agent-token")
        self.assertEqual(status, 200)
        self.assertEqual(outreach[0]["id"], "T-36")
        self.assertNotIn("items", json.dumps(outreach))

    def test_agent_audit_shows_authorization_links_without_kwh(self):
        status, audit = self.call(
            "GET", "/api/agent/outreach/T-36/authorizations",
            token="agent-token",
        )
        self.assertEqual(status, 200)
        firms = {a["firm"] for a in audit["authorizations"]}
        self.assertEqual(firms, {"A", "B", "C"})
        # 授权核查可见企业与报量版本关联，但精确电量不出现。
        serialized = json.dumps(audit, ensure_ascii=False)
        for leaked in ("160", "140", "120", '"kwh"'):
            self.assertNotIn(leaked, serialized)
        # 工厂与供电方都不能调代理的核查端点。
        status, _ = self.call(
            "GET", "/api/agent/outreach/T-36/authorizations", token="firm-A"
        )
        self.assertEqual(status, 403)

    def test_supplier_sees_totals_but_never_source_ids(self):
        # CH-1 与 CH-2 同受众，都能看到 T-36 的合计，但没有来源报量 id。
        for token in ("contact-CH-1", "contact-CH-2"):
            status, view = self.call("GET", "/api/supplier/outreach", token=token)
            self.assertEqual(status, 200)
            self.assertTrue(any(o["id"] == "T-36" for o in view))
            serialized = json.dumps(view, ensure_ascii=False)
            for item_id in ("D-1", "D-2", "D-3"):
                self.assertNotIn(item_id, serialized)
        # harbor-grid 看不到 north-power 的询价。
        status, harbor = self.call("GET", "/api/supplier/outreach",
                                   token="contact-CH-3")
        self.assertEqual(harbor, [])

    def test_full_workflow_inquiry_quote_accept_order(self):
        # 1) harbor-grid 上没有历史，代理可发三厂联合询价。
        status, outreach = self.call(
            "POST", "/api/agent/outreach", token="agent-token",
            body={"contact": "CH-3", "round": "winter",
                  "selections": [{"window": "Jan-N",
                                  "items": ["D-4", "D-2", "D-3"]}]},
        )
        self.assertEqual(status, 200)
        outreach_id = outreach["id"]

        # 2) 同受众更新若只剩单户差额，披露闸门拒绝（HTTP 422）。
        status, blocked = self.call(
            "POST", "/api/agent/outreach", token="agent-token",
            body={"contact": "CH-3", "round": "winter",
                  "selections": [{"window": "Jan-N",
                                  "items": ["D-4", "D-2", "D-3"],
                                  "partial": {"D-4": 80}}]},
        )
        self.assertEqual(status, 422)
        self.assertEqual(blocked["error"], "disclosure_blocked")

        # 3) 供电方只给部分时间窗、且不能超出询价范围。
        status, bad_quote = self.call(
            "POST", "/api/supplier/quotes", token="contact-CH-3",
            body={"outreach": outreach_id,
                  "windows": {"Jan-E": {"min": 1, "max": 9, "unit_cents": 55}},
                  "expires": "2099-01-01T00:00:00+00:00"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(bad_quote["error"], "quote_out_of_scope")

        status, quote = self.call(
            "POST", "/api/supplier/quotes", token="contact-CH-3",
            body={"outreach": outreach_id,
                  "windows": {"Jan-N": {"min": 300, "max": 370,
                                        "unit_cents": 58}},
                  "expires": "2099-01-01T00:00:00+00:00"},
        )
        self.assertEqual(status, 200)
        qid = quote["id"]

        # 4) 各厂只看到自己的可签量，互看不到对方。
        status, offers_a = self.call("GET", "/api/firms/me/offers",
                                     token="firm-A")
        self.assertEqual(status, 200)
        self.assertEqual(offers_a[0]["quote"], qid)
        self.assertIn("Jan-N", offers_a[0]["windows"])
        self.assertNotIn("D-2", json.dumps(offers_a))

        # 5) 三家在承诺窗口内接受自己的量。
        for token, item, kwh in (("firm-A", "D-4", 100),
                                 ("firm-B", "D-2", 130),
                                 ("firm-C", "D-3", 110)):
            status, ack = self.call(
                "POST", "/api/firms/me/acceptances", token=token,
                body={"quote": qid, "window": "Jan-N",
                      "item": item, "kwh": kwh},
            )
            self.assertEqual(status, 200, ack)
            self.assertEqual(ack["kwh"], kwh)

        # 6) 代理交付订单；供电方随后可查可交割总量。
        status, formed = self.call("POST", "/api/agent/orders",
                                   token="agent-token", body={"quote": qid})
        self.assertEqual(status, 200)
        self.assertEqual(len(formed["orders"]), 1)
        self.assertEqual(formed["orders"][0]["total_kwh"], 340)

        status, deliverables = self.call("GET", "/api/supplier/deliverables",
                                         token="contact-CH-3")
        self.assertEqual(status, 200)
        self.assertEqual(deliverables["deliverable_orders"][0]["total_kwh"], 340)
        # 供电方的可交割视图里依旧没有来源标识。
        self.assertNotIn("D-4", json.dumps(deliverables))

        # 7) 工厂读回成交依据，且撤授权不抹掉已成立订单。
        status, orders_a = self.call("GET", "/api/firms/me/orders",
                                     token="firm-A")
        self.assertEqual(status, 200)
        self.assertEqual(orders_a[0]["my_commitment"][0]["kwh"], 100)

        status, _ = self.call("POST", "/api/firms/revocations", token="firm-A",
                              body={"item": "D-4"})
        self.assertEqual(status, 200)
        status, orders_a2 = self.call("GET", "/api/firms/me/orders",
                                      token="firm-A")
        self.assertEqual(orders_a2[0]["my_commitment"][0]["kwh"], 100)

    def test_supplier_quote_views_never_expose_firms_or_items(self):
        outreach = self.call(
            "POST", "/api/agent/outreach", token="agent-token",
            body={"contact": "CH-3", "round": "winter",
                  "selections": [{"window": "Jan-N",
                                  "items": ["D-4", "D-2", "D-3"]}]},
        )[1]
        quote = self.call(
            "POST", "/api/supplier/quotes", token="contact-CH-3",
            body={"outreach": outreach["id"],
                  "windows": {"Jan-N": {"min": 300, "max": 370,
                                        "unit_cents": 58}},
                  "expires": "2099-01-01T00:00:00+00:00"},
        )[1]
        self.call("POST", "/api/firms/me/acceptances", token="firm-A",
                  body={"quote": quote["id"], "window": "Jan-N",
                        "item": "D-4", "kwh": 100})
        # 报价提交回执与报价列表都不能含企业、报量标识或接受明细。
        status, listing = self.call("GET", "/api/supplier/quotes",
                                    token="contact-CH-3")
        self.assertEqual(status, 200)
        for blob in (json.dumps(quote, ensure_ascii=False),
                     json.dumps(listing, ensure_ascii=False)):
            for leaked in ("firm", "D-4", "D-2", "D-3", "acceptance", "item"):
                self.assertNotIn(leaked, blob)

    def test_withdrawn_firm_cannot_be_counted_toward_threshold(self):
        status, outreach = self.call(
            "POST", "/api/agent/outreach", token="agent-token",
            body={"contact": "CH-3", "round": "winter",
                  "selections": [{"window": "Jan-N",
                                  "items": ["D-4", "D-2", "D-3"]}]},
        )
        q = self.call(
            "POST", "/api/supplier/quotes", token="contact-CH-3",
            body={"outreach": outreach["id"],
                  "windows": {"Jan-N": {"min": 300, "max": 370,
                                        "unit_cents": 58}},
                  "expires": "2099-01-01T00:00:00+00:00"},
        )[1]
        self.call("POST", "/api/firms/me/acceptances", token="firm-A",
                  body={"quote": q["id"], "window": "Jan-N",
                        "item": "D-4", "kwh": 100})
        self.call("POST", "/api/firms/me/acceptances", token="firm-B",
                  body={"quote": q["id"], "window": "Jan-N",
                        "item": "D-2", "kwh": 130})
        self.call("POST", "/api/firms/revocations", token="firm-C",
                  body={"item": "D-3"})
        status, formed = self.call("POST", "/api/agent/orders",
                                   token="agent-token", body={"quote": q["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(formed["orders"], [])
        self.assertTrue(formed["not_formed"])


if __name__ == "__main__":
    unittest.main()
