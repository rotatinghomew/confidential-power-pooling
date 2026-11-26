"""领域服务：办理实际询价，替代采购员手工抄表。

角色与可见性边界（约定：园区人员可核查授权，单家工厂只可回查自己的
明细，供电方无权看来源 ID）：

- ``agent``（园区采购代理）：掌握授权/状态/进度与对外合计，服务返回
  中不含任何单户电量；
- ``firm``：只能读到本企业的报量、授权使用与成交依据；
- ``supplier``：只能读到发给其所属受众的合计、自己的报价与可交割总量。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from . import disclosure
from .db import connect, seed

MIN_CONTRIBUTORS = disclosure.MIN_CONTRIBUTORS


class ServiceError(Exception):
    """业务规则拒绝，``code`` 供 API 层映射状态码。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class NotFound(ServiceError):
    def __init__(self, message: str):
        super().__init__("not_found", message, 404)


class AuthError(ServiceError):
    def __init__(self, message: str = "令牌无效或无权访问该资源"):
        super().__init__("forbidden", message, 403)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Service:
    def __init__(self, db_path: str, clock: Callable[[], str] | None = None):
        self.db_path = db_path
        # 可注入时钟，保证带时间语义的测试（撤权先后、接受期限）可复现。
        self.clock = clock or _now
        self.conn = connect(db_path)
        seed(self.conn)

    # ------------------------------------------------------------------ 认证

    def authenticate(self, token: str | None) -> dict[str, str]:
        if not token:
            raise AuthError("缺少访问令牌")
        row = self.conn.execute(
            "SELECT role, subject FROM tokens WHERE token = ?", (token,)
        ).fetchone()
        if row is None:
            raise AuthError()
        return {"role": row["role"], "subject": row["subject"]}

    # ------------------------------------------------------------ 报量与授权

    def register_demand(
        self,
        firm: str,
        window: str,
        kwh: int,
        min_kwh: int,
        max_price: int,
        round_: str,
        site: str = "未注明",
        revises: str | None = None,
    ) -> dict[str, Any]:
        if not (isinstance(kwh, int) and isinstance(min_kwh, int) and isinstance(max_price, int)):
            raise ServiceError("bad_input", "kwh/min/max_price 必须为整数")
        if kwh <= 0 or min_kwh <= 0 or min_kwh > kwh or max_price <= 0:
            raise ServiceError("bad_input", "报量约束不合法（需 0 < min <= kwh 且 max_price > 0）")
        if revises:
            prior = self.conn.execute(
                "SELECT * FROM demand WHERE id = ? AND firm = ?", (revises, firm)
            ).fetchone()
            if prior is None:
                raise NotFound(f"待修订报量 {revises} 不存在或不属于本企业")
            window = prior["window"]
            round_ = prior["round"]
        demand_id = f"D-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            """INSERT INTO demand
               (id, firm, site, window, kwh, min_kwh, max_price, round, revises)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (demand_id, firm, site, window, kwh, min_kwh, max_price, round_, revises),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO round_state(round, status) VALUES (?, 'open')", (round_,)
        )
        self.conn.commit()
        return self._demand_view(self.conn.execute(
            "SELECT * FROM demand WHERE id = ?", (demand_id,)
        ).fetchone())

    def revoke(self, firm: str, item: str | None = None, window: str | None = None,
               at: str | None = None) -> dict[str, Any]:
        """撤授权：可撤单条报量版本，也可按企业+时段撤销。

        已成立订单的确认保留；撤回只阻止后续代询与尚未成立的承诺。
        尚未发出的询价本就不含该授权；已经看到的合计保留在披露比较中。
        """

        if item is None and window is None:
            raise ServiceError("bad_input", "撤权必须指定 item 或 window")
        if item is not None:
            row = self.conn.execute(
                "SELECT * FROM demand WHERE id = ? AND firm = ?", (item, firm)
            ).fetchone()
            if row is None:
                raise NotFound(f"报量 {item} 不存在或不属于本企业")
            window = row["window"]
        revocation_id = f"OUT-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO revocations(id, firm, item, window, at) VALUES (?, ?, ?, ?, ?)",
            (revocation_id, firm, item, window, at or self.clock()),
        )
        self.conn.commit()
        return {"id": revocation_id, "firm": firm, "item": item, "window": window}

    def _is_revoked(self, firm: str, item_id: str, window: str,
                    as_of: str | None = None) -> bool:
        """是否在 ``as_of`` 时点（含）已撤权。

        撤权只禁止未来再用该授权：在已发出询价之后才登记的撤权，不改变
        该询价及其后报价/成单的历史构成（约定：已看到的合计保持纳入
        比较，作废只改变可用状态）。
        """

        sql = (
            "SELECT at FROM revocations "
            "WHERE firm = ? AND (item = ? OR (item IS NULL AND window = ?))"
        )
        rows = self.conn.execute(sql, (firm, item_id, window)).fetchall()
        if as_of is None:
            return bool(rows)
        return any(r["at"] <= as_of for r in rows)

    def _chain_tip(self, item_id: str) -> str:
        """沿 revises 链找到最新版本 id。"""

        current = item_id
        while True:
            nxt = self.conn.execute(
                "SELECT id FROM demand WHERE revises = ?", (current,)
            ).fetchone()
            if nxt is None:
                return current
            current = nxt["id"]

    def effective_demands(self, round_: str, as_of: str | None = None) -> list[sqlite3.Row]:
        """某一轮在 ``as_of`` 时点仍有效（最新版本且当时未撤权）的报量。"""

        if as_of is None:
            as_of = self.clock()
        rows = self.conn.execute(
            "SELECT * FROM demand WHERE round = ? ORDER BY id", (round_,)
        ).fetchall()
        tips: dict[str, sqlite3.Row] = {}
        for row in rows:
            if self._chain_tip(row["id"]) != row["id"]:
                continue  # 已被更新版本取代的旧版本
            if self._is_revoked(row["firm"], row["id"], row["window"], as_of):
                continue
            tips[row["id"]] = row
        return list(tips.values())

    def my_demands(self, firm: str) -> list[dict[str, Any]]:
        """工厂回查自己的报量与每条授权当前的使用/撤换状态。"""

        rows = self.conn.execute(
            "SELECT * FROM demand WHERE firm = ? ORDER BY round, window, id", (firm,)
        ).fetchall()
        result = []
        for row in rows:
            view = self._demand_view(row)
            view["revoked"] = self._is_revoked(firm, row["id"], row["window"])
            view["is_current"] = self._chain_tip(row["id"]) == row["id"]
            view["used_in_outreach"] = [
                r["total_id"].split(":")[0]
                for r in self.conn.execute(
                    "SELECT DISTINCT total_id FROM total_components WHERE item_id = ?",
                    (row["id"],),
                ).fetchall()
            ]
            view["deals"] = [
                {
                    "order": r["order_id"],
                    "kwh": r["kwh"],
                    "window": r["window"],
                }
                for r in self.conn.execute(
                    "SELECT order_id, kwh, window FROM order_components WHERE item_id = ?",
                    (row["id"],),
                ).fetchall()
            ]
            result.append(view)
        return result

    @staticmethod
    def _demand_view(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "firm": row["firm"],
            "site": row["site"],
            "window": row["window"],
            "kwh": row["kwh"],
            "min": row["min_kwh"],
            "max_price": row["max_price"],
            "round": row["round"],
            "revises": row["revises"],
        }

    # ------------------------------------------------------------- 等待中的范围

    def waiting_ranges(self) -> list[dict[str, Any]]:
        """采购代理视角：哪些（轮次, 时段）还在等其他厂加入。

        只给企业数、合计与价格带，不含单户报量。
        """

        out = []
        for state in self.conn.execute("SELECT round, status FROM round_state ORDER BY round"):
            if state["status"] != "open":
                continue
            grouped: dict[str, list[sqlite3.Row]] = {}
            for d in self.effective_demands(state["round"]):
                grouped.setdefault(d["window"], []).append(d)
            for window, items in sorted(grouped.items()):
                firms = sorted({d["firm"] for d in items})
                # 代理视角只给聚合：授权数量、状态计数，绝不含单户标识或电量。
                ready = sum(
                    1 for d in items
                    if len({x["firm"] for x in grouped[d["window"]]}) >= MIN_CONTRIBUTORS
                )
                out.append({
                    "round": state["round"],
                    "window": window,
                    "contributor_count": len(firms),
                    "authorization_count": len(items),
                    "total_kwh": sum(d["kwh"] for d in items),
                    "price_band": {
                        "min_max_price": min(d["max_price"] for d in items),
                        "max_max_price": max(d["max_price"] for d in items),
                    },
                    "meets_min_contributors": len(firms) >= MIN_CONTRIBUTORS,
                    "authorizations_ready": ready,
                    "authorizations_waiting_others": len(items) - ready,
                })
        return out

    # ------------------------------------------------------------------ 询价

    def _audience_of_contact(self, contact_id: str) -> str:
        row = self.conn.execute(
            "SELECT audience FROM contacts WHERE id = ?", (contact_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"销售联系人 {contact_id} 不存在")
        return row["audience"]

    def _historical_totals(self, audience: str) -> list[disclosure.Total]:
        """该受众已经看到的全部合计。

        作废（void）与关闭（closed）的询价都保留：作废只改变可用状态，
        历史精确量仍参与相减比较。更换同受众联系人不会从头计算。
        """

        rows = self.conn.execute(
            """
            SELECT t.id, t.label, tc.firm, tc.window, tc.item_id, tc.kwh
            FROM totals t
            JOIN outreach o ON o.id = t.outreach
            JOIN contacts c ON c.id = o.contact
            LEFT JOIN total_components tc ON tc.total_id = t.id
            WHERE c.audience = ?
            ORDER BY t.id
            """,
            (audience,),
        ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            bucket = grouped.setdefault(
                r["id"], {"label": r["label"], "components": []}
            )
            if r["item_id"] is not None:
                bucket["components"].append(
                    disclosure.Component(r["firm"], r["window"], r["item_id"], r["kwh"])
                )
        return [
            disclosure.Total.build(bucket["label"], bucket["components"])
            for bucket in grouped.values()
        ]

    def send_outreach(
        self,
        contact_id: str,
        round_: str,
        selections: list[dict[str, Any]],
        at: str | None = None,
    ) -> dict[str, Any]:
        """组联合询价并通过披露闸门后发出。

        ``selections`` 每项形如 ``{"window": "Jan-N", "items": ["D-4", ...],
        "partial": {"D-4": 100}}``；``partial`` 可选，表示该合计只使用
        报量中的部分电量。同时给出时段合计与整轮合计时，约定要求两两
        相减检查（同次披露内的比较）。
        """

        state = self.conn.execute(
            "SELECT status FROM round_state WHERE round = ?", (round_,)
        ).fetchone()
        if state is None or state["status"] != "open":
            raise ServiceError("round_closed", f"轮次 {round_} 未开启或已结束")
        audience = self._audience_of_contact(contact_id)
        send_at = at or self.clock()
        effective = {d["id"]: d for d in self.effective_demands(round_, send_at)}

        window_totals: list[disclosure.Total] = []
        chosen: list[tuple[str, str, str, int]] = []  # window, firm, item, kwh
        for sel in selections:
            window = sel["window"]
            partial = sel.get("partial") or {}
            comps: list[disclosure.Component] = []
            for item_id in sel["items"]:
                d = effective.get(item_id)
                if d is None:
                    raise ServiceError(
                        "authorization_unavailable",
                        f"报量 {item_id} 已撤权、被修订取代或不属于轮次 {round_}，"
                        "撤出尚未发出的询价后不得再被包含",
                    )
                if d["window"] != window:
                    raise ServiceError("bad_input", f"报量 {item_id} 不属于时段 {window}")
                use_kwh = partial.get(item_id, d["kwh"])
                if not isinstance(use_kwh, int) or use_kwh <= 0 or use_kwh > d["kwh"]:
                    raise ServiceError("bad_input", f"报量 {item_id} 的使用电量不合法")
                comps.append(disclosure.Component(d["firm"], window, item_id, use_kwh))
                chosen.append((window, d["firm"], item_id, use_kwh))
            if not comps:
                raise ServiceError("bad_input", f"时段 {window} 没有任何有效报量")
            window_totals.append(disclosure.Total.build(window, comps))

        if not window_totals:
            raise ServiceError("bad_input", "询价至少包含一个时段")

        # 整轮合计只在确实覆盖两个及以上时段时才一并给出：单窗口时它与
        # 时段合计完全同量、不携带新信息，却会在与历史整轮合计相减时平白
        # 产生可反推单户改量的差额。多窗口同时给出时，按约定做同次披露内
        # 两个合计的相减检查。
        incoming = list(window_totals)
        if len(window_totals) >= 2:
            incoming.append(
                disclosure.Total.build(
                    f"round:{round_}",
                    [
                        disclosure.Component(firm, window, item_id, kwh)
                        for window, firm, item_id, kwh in chosen
                    ],
                )
            )
        decision = disclosure.evaluate_disclosure(
            incoming, {audience: self._historical_totals(audience)}, audience
        )
        if not decision.allowed:
            raise ServiceError(
                "disclosure_blocked",
                "披露约定禁止本次询价：" + "；".join(decision.reasons),
                422,
            )

        outreach_id = f"T-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO outreach(id, contact, round, status, at) VALUES (?, ?, ?, 'sent', ?)",
            (outreach_id, contact_id, round_, send_at),
        )
        for total in incoming:
            total_id = f"{outreach_id}:{total.label}"
            self.conn.execute(
                "INSERT INTO totals(id, outreach, label, kwh) VALUES (?, ?, ?, ?)",
                (total_id, outreach_id, total.label, total.kwh),
            )
            self.conn.executemany(
                """INSERT INTO total_components(total_id, firm, window, item_id, kwh)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (total_id, c.firm, c.window, c.item_id, c.kwh)
                    for c in total.components
                ],
            )
        self.conn.commit()
        return {
            "id": outreach_id,
            "contact": contact_id,
            "audience": audience,
            "round": round_,
            "status": "sent",
            "totals": [
                {"label": t.label, "kwh": t.kwh,
                 "contributor_count": len({c.firm for c in t.components})}
                for t in incoming
            ],
        }

    def void_outreach(self, outreach_id: str, note: str | None = None) -> dict[str, Any]:
        """作废已发出的询价。历史披露保留，仍参与后续相减比较。"""

        row = self.conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (outreach_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"询价 {outreach_id} 不存在")
        if row["status"] != "sent":
            raise ServiceError("bad_state", f"询价当前状态为 {row['status']}，不可作废")
        self.conn.execute(
            "UPDATE outreach SET status = 'void', void_at = ?, note = ? WHERE id = ?",
            (self.clock(), note, outreach_id),
        )
        self.conn.commit()
        return {"id": outreach_id, "status": "void"}

    def close_window_outreach(self, outreach_id: str) -> dict[str, Any]:
        """结束某部分对外询价；不影响其他独立可成团时段。"""

        row = self.conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (outreach_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"询价 {outreach_id} 不存在")
        if row["status"] != "sent":
            raise ServiceError("bad_state", f"询价当前状态为 {row['status']}，不可关闭")
        self.conn.execute(
            "UPDATE outreach SET status = 'closed' WHERE id = ?", (outreach_id,)
        )
        self.conn.commit()
        return {"id": outreach_id, "status": "closed"}

    def audit_outreach_authorizations(self, outreach_id: str) -> dict[str, Any]:
        """园区核查某次询价背后用了哪些授权（约定：园区人员可核查授权）。

        给出企业、报量版本、时段与授权状态的关联，但不含任何单户电量——
        精确电量只通过过闸后的合计对外，单户明细仅企业本人可回查。
        """

        row = self.conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (outreach_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"询价 {outreach_id} 不存在")
        links = self.conn.execute(
            """SELECT DISTINCT tc.firm, tc.window, tc.item_id
               FROM total_components tc
               JOIN totals t ON t.id = tc.total_id
               WHERE t.outreach = ? ORDER BY tc.window, tc.firm""",
            (outreach_id,),
        ).fetchall()
        authorizations = []
        for link in links:
            d = self.conn.execute(
                "SELECT * FROM demand WHERE id = ?", (link["item_id"],)
            ).fetchone()
            authorizations.append({
                "firm": link["firm"],
                "item": link["item_id"],
                "window": link["window"],
                "round": d["round"],
                "revises": d["revises"],
                "is_current_version": self._chain_tip(link["item_id"]) == link["item_id"],
                "revoked_now": self._is_revoked(
                    link["firm"], link["item_id"], link["window"], self.clock()
                ),
            })
        return {
            "outreach": outreach_id,
            "status": row["status"],
            "round": row["round"],
            "contact": row["contact"],
            "audience": self._audience_of_contact(row["contact"]),
            "authorizations": authorizations,
        }

    def list_outreach_for_agent(self) -> list[dict[str, Any]]:
        """代理视角的询价记录：只含合计与贡献方数，绝不含单户电量。"""

        out = []
        for o in self.conn.execute("SELECT * FROM outreach ORDER BY at, id"):
            audience = self._audience_of_contact(o["contact"])
            totals = []
            for t in self.conn.execute(
                "SELECT * FROM totals WHERE outreach = ? ORDER BY label", (o["id"],)
            ):
                n = self.conn.execute(
                    "SELECT COUNT(DISTINCT firm) AS n FROM total_components WHERE total_id = ?",
                    (t["id"],),
                ).fetchone()["n"]
                totals.append({"label": t["label"], "kwh": t["kwh"],
                               "contributor_count": n})
            out.append({
                "id": o["id"],
                "contact": o["contact"],
                "audience": audience,
                "round": o["round"],
                "status": o["status"],
                "at": o["at"],
                "totals": totals,
            })
        return out

    def list_outreach_for_supplier(self, contact_id: str) -> list[dict[str, Any]]:
        """供电方视角：可见同受众全部询价的精确合计，但无来源 ID。"""

        audience = self._audience_of_contact(contact_id)
        result = []
        for o in self.conn.execute(
            """SELECT o.* FROM outreach o JOIN contacts c ON c.id = o.contact
               WHERE c.audience = ? ORDER BY o.at, o.id""",
            (audience,),
        ):
            totals = [
                {"label": t["label"], "kwh": t["kwh"]}
                for t in self.conn.execute(
                    "SELECT label, kwh FROM totals WHERE outreach = ? ORDER BY label",
                    (o["id"],),
                )
            ]
            result.append({
                "id": o["id"],
                "round": o["round"],
                "status": o["status"],
                "at": o["at"],
                "totals": totals,
            })
        return result

    # ------------------------------------------------------------------ 报价

    def submit_quote(
        self,
        contact_id: str,
        outreach_id: str,
        windows: dict[str, dict[str, int]],
        expires: str,
        all_or_none: bool = False,
    ) -> dict[str, Any]:
        """供电方报价。只对其收到的询价范围有效，可只覆盖部分时间窗。"""

        outreach = self.conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (outreach_id,)
        ).fetchone()
        if outreach is None:
            raise NotFound(f"询价 {outreach_id} 不存在")
        if outreach["status"] != "sent":
            raise ServiceError(
                "outreach_unavailable",
                f"询价 {outreach_id} 已 {outreach['status']}，报价只对有效询价范围有效",
            )
        audience = self._audience_of_contact(contact_id)
        if self._audience_of_contact(outreach["contact"]) != audience:
            raise AuthError("该询价未发送给本受众")
        disclosed_windows = {
            r["window"]: r
            for r in self.conn.execute(
                """SELECT DISTINCT tc.window, t.label
                   FROM total_components tc JOIN totals t ON t.id = tc.total_id
                   WHERE t.outreach = ? AND t.label NOT LIKE 'round:%'""",
                (outreach_id,),
            ).fetchall()
        }
        unknown = set(windows) - set(disclosed_windows)
        if unknown:
            raise ServiceError(
                "quote_out_of_scope",
                f"报价时段 {sorted(unknown)} 不在本受众收到的询价范围内",
            )
        for window, spec in windows.items():
            if spec["min"] <= 0 or spec["max"] < spec["min"] or spec["unit_cents"] <= 0:
                raise ServiceError("bad_input", f"时段 {window} 报价条款不合法")
        _parse_ts(expires)  # 校验时间格式

        quote_id = f"Q-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            """INSERT INTO quotes(id, outreach, contact, expires, all_or_none, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (quote_id, outreach_id, contact_id, expires, 1 if all_or_none else 0, self.clock()),
        )
        self.conn.executemany(
            """INSERT INTO quote_windows(quote, window, min_kwh, max_kwh, unit_cents)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (quote_id, w, s["min"], s["max"], s["unit_cents"])
                for w, s in windows.items()
            ],
        )
        self.conn.commit()
        return self._quote_view(quote_id, audience=audience, redact_firms=True)

    def list_quotes_for_agent(self) -> list[dict[str, Any]]:
        return [
            self._quote_view(r["id"], redact_firms=True)
            for r in self.conn.execute("SELECT id FROM quotes ORDER BY created_at, id")
        ]

    def list_quotes_for_supplier(self, contact_id: str) -> list[dict[str, Any]]:
        audience = self._audience_of_contact(contact_id)
        rows = self.conn.execute(
            """SELECT q.id FROM quotes q JOIN contacts c ON c.id = q.contact
               WHERE c.audience = ? ORDER BY q.created_at, q.id""",
            (audience,),
        ).fetchall()
        return [
            self._quote_view(r["id"], audience=audience, redact_firms=True)
            for r in rows
        ]

    def _quote_view(self, quote_id: str, audience: str | None = None,
                    redact_firms: bool = False) -> dict[str, Any]:
        q = self.conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        windows = {
            r["window"]: {
                "min": r["min_kwh"],
                "max": r["max_kwh"],
                "unit_cents": r["unit_cents"],
            }
            for r in self.conn.execute(
                "SELECT * FROM quote_windows WHERE quote = ? ORDER BY window", (quote_id,)
            )
        }
        view = {
            "id": q["id"],
            "outreach": q["outreach"],
            "contact": q["contact"],
            "audience": audience or self._audience_of_contact(q["contact"]),
            "expires": q["expires"],
            "all_or_none": bool(q["all_or_none"]),
            "windows": windows,
        }
        if not redact_firms:
            # 仅在面向具体工厂的确认材料中附带其本户的可签量。
            view["acceptances"] = [
                {
                    "firm": r["firm"],
                    "window": r["window"],
                    "item": r["item_id"],
                    "kwh": r["kwh"],
                    "status": r["status"],
                }
                for r in self.conn.execute(
                    "SELECT * FROM acceptances WHERE quote = ? ORDER BY window, firm",
                    (quote_id,),
                )
            ]
        return view

    # ------------------------------------------------------------- 接受与成单

    def offers_for_firm(self, firm: str) -> list[dict[str, Any]]:
        """交给实际获准参与工厂确认的材料：只含本户可签量与接受期限。"""

        out = []
        rows = self.conn.execute(
            """
            SELECT DISTINCT q.*, qw.window AS q_window
            FROM quotes q
            JOIN quote_windows qw ON qw.quote = q.id
            JOIN outreach o ON o.id = q.outreach
            JOIN total_components tc
              ON tc.total_id IN (SELECT id FROM totals WHERE outreach = o.id)
             AND tc.window = qw.window AND tc.firm = ?
            WHERE o.status = 'sent'
            ORDER BY q.expires, q.id
            """,
            (firm,),
        ).fetchall()
        seen_quotes = set()
        for r in rows:
            if r["id"] in seen_quotes:
                continue
            seen_quotes.add(r["id"])
            windows = {}
            for qw in self.conn.execute(
                "SELECT * FROM quote_windows WHERE quote = ? ORDER BY window", (r["id"],)
            ):
                comp = self.conn.execute(
                    """SELECT tc.* FROM total_components tc
                       JOIN totals t ON t.id = tc.total_id
                       JOIN outreach o ON o.id = t.outreach
                       WHERE o.id = ? AND tc.window = ? AND tc.firm = ?
                         AND t.label NOT LIKE 'round:%'""",
                    (r["outreach"], qw["window"], firm),
                ).fetchone()
                if comp is None:
                    continue  # 改组后不再获准参与的时段不出现在确认材料里
                d = self.conn.execute(
                    "SELECT * FROM demand WHERE id = ?", (comp["item_id"],)
                ).fetchone()
                if self._is_revoked(firm, comp["item_id"], comp["window"],
                                    self.clock()):
                    continue  # 撤授权后尚未成立的承诺不得再确认
                signable = min(comp["kwh"], d["kwh"], qw["max_kwh"])
                windows[qw["window"]] = {
                    "unit_cents": qw["unit_cents"],
                    "quote_min": qw["min_kwh"],
                    "quote_max": qw["max_kwh"],
                    "firm_disclosed_kwh": comp["kwh"],
                    "signable_kwh": signable,
                    "firm_min_kwh": d["min_kwh"],
                    "max_price_ok": qw["unit_cents"] <= d["max_price"],
                }
            if windows:
                accepted = {
                    (a["window"], a["item_id"]): a["kwh"]
                    for a in self.conn.execute(
                        "SELECT * FROM acceptances WHERE quote = ? AND firm = ?",
                        (r["id"], firm),
                    )
                }
                out.append({
                    "quote": r["id"],
                    "outreach": r["outreach"],
                    "expires": r["expires"],
                    "all_or_none": bool(r["all_or_none"]),
                    "windows": windows,
                    "my_acceptances": [
                        {"window": w, "item": item, "kwh": kwh}
                        for (w, item), kwh in accepted.items()
                    ],
                })
        return out

    def accept(self, firm: str, quote_id: str, window: str, item_id: str,
               kwh: int) -> dict[str, Any]:
        """承诺窗口内工厂接受自己的量。"""

        q = self.conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if q is None:
            raise NotFound(f"报价 {quote_id} 不存在")
        if _parse_ts(q["expires"]) < _parse_ts(self.clock()):
            raise ServiceError("quote_expired", "已超过报价接受期限")
        d = self.conn.execute(
            "SELECT * FROM demand WHERE id = ? AND firm = ?", (item_id, firm)
        ).fetchone()
        if d is None:
            raise NotFound("报量不存在或不属于本企业")
        if d["window"] != window:
            raise ServiceError("bad_input", "报量与时段不一致")
        if self._is_revoked(firm, item_id, window, self.clock()):
            raise ServiceError("authorization_revoked", "授权已撤回，不能再成立承诺")
        qw = self.conn.execute(
            "SELECT * FROM quote_windows WHERE quote = ? AND window = ?",
            (quote_id, window),
        ).fetchone()
        if qw is None:
            raise ServiceError("quote_out_of_scope", "该报价未覆盖此时段")
        comp = self.conn.execute(
            """SELECT tc.* FROM total_components tc
               JOIN totals t ON t.id = tc.total_id
               WHERE t.outreach = ? AND tc.window = ? AND tc.firm = ?
                 AND tc.item_id = ? AND t.label NOT LIKE 'round:%'""",
            (q["outreach"], window, firm, item_id),
        ).fetchone()
        if comp is None:
            raise ServiceError(
                "not_a_participant",
                "改组后的询价范围不含本企业该报量，不能拿旧报价确认新需求",
            )
        if not (isinstance(kwh, int) and d["min_kwh"] <= kwh <= min(d["kwh"], comp["kwh"], qw["max_kwh"])):
            raise ServiceError(
                "bad_input",
                f"接受电量需在本户下限 {d['min_kwh']} 与可签量 "
                f"{min(d['kwh'], comp['kwh'], qw['max_kwh'])} 之间",
            )
        if qw["unit_cents"] > d["max_price"]:
            raise ServiceError(
                "price_exceeds_cap",
                f"单价 {qw['unit_cents']} 分超过本企业最高价 {d['max_price']} 分",
            )
        existing = self.conn.execute(
            "SELECT id FROM acceptances WHERE quote = ? AND window = ? AND firm = ? AND item_id = ?",
            (quote_id, window, firm, item_id),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE acceptances SET kwh = ?, accepted_at = ?, status = 'active' WHERE id = ?",
                (kwh, self.clock(), existing["id"]),
            )
        else:
            self.conn.execute(
                """INSERT INTO acceptances(quote, window, firm, item_id, kwh, accepted_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (quote_id, window, firm, item_id, kwh, self.clock()),
            )
        self.conn.commit()
        return {"quote": quote_id, "window": window, "firm": firm,
                "item": item_id, "kwh": kwh, "status": "active"}

    def form_order(self, quote_id: str) -> dict[str, Any]:
        """把满足成团条件的接受交付为可执行订单；逐时段独立判定。

        条件：报价仍有效且在接受期内、每时段接受量落在报价可售区间、
        企业单价上限满足、all_or_none 组须同时达成，且成交合计本身
        通过披露闸门（成交合计同样是对外精确电量）。
        达不到门槛的时段单独结束，不牵连其他独立可成团时段。
        """

        q = self.conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if q is None:
            raise NotFound(f"报价 {quote_id} 不存在")
        outreach = self.conn.execute(
            "SELECT * FROM outreach WHERE id = ?", (q["outreach"],)
        ).fetchone()
        if outreach["status"] != "sent":
            raise ServiceError("outreach_unavailable", "对应询价已作废或关闭，不能成单")
        if _parse_ts(q["expires"]) < _parse_ts(self.clock()):
            raise ServiceError("quote_expired", "报价接受期限已过")

        qws = self.conn.execute(
            "SELECT * FROM quote_windows WHERE quote = ? ORDER BY window", (quote_id,)
        ).fetchall()
        per_window: dict[str, dict[str, Any]] = {}
        for qw in qws:
            accepts = self.conn.execute(
                "SELECT * FROM acceptances WHERE quote = ? AND window = ? AND status = 'active'",
                (quote_id, qw["window"]),
            ).fetchall()
            firms = {a["firm"] for a in accepts}
            total = sum(a["kwh"] for a in accepts)
            problems = []
            if len(firms) < MIN_CONTRIBUTORS:
                problems.append(f"贡献方 {len(firms)} 家，不足 {MIN_CONTRIBUTORS} 家")
            if total < qw["min_kwh"] or total > qw["max_kwh"]:
                problems.append(f"接受合计 {total} 不在报价可售区间 "
                                f"[{qw['min_kwh']}, {qw['max_kwh']}]")
            for a in accepts:
                d = self.conn.execute(
                    "SELECT * FROM demand WHERE id = ?", (a["item_id"],)
                ).fetchone()
                if qw["unit_cents"] > d["max_price"]:
                    problems.append(f"企业 {a['firm']} 单价上限不足")
                # 撤授权阻止仍未成立的承诺：接受之后、成单之前撤权的量
                # 必须剔除，不能再计入成团门槛。
                if self._is_revoked(a["firm"], a["item_id"], a["window"],
                                    self.clock()):
                    problems.append(f"企业 {a['firm']} 已撤回该时段授权")
            per_window[qw["window"]] = {
                "accepts": accepts, "total": total, "problems": problems,
                "all_or_none": bool(q["all_or_none"]),
            }

        if q["all_or_none"]:
            blocked = [w for w, spec in per_window.items() if spec["problems"]]
            for w in blocked:
                for other in per_window:
                    spec = per_window[other]
                    msg = f"all_or_none 组内 {blocked} 未达成，整组不能成交"
                    if msg not in spec["problems"]:
                        spec["problems"].append(msg)

        audience = self._audience_of_contact(q["contact"])
        historical = self._historical_totals(audience)
        orders = []
        failed = []
        for window, spec in per_window.items():
            if spec["problems"]:
                failed.append({"window": window, "reasons": spec["problems"]})
                continue
            deal_total = disclosure.Total.build(
                f"deal:{window}",
                [
                    disclosure.Component(a["firm"], window, a["item_id"], a["kwh"])
                    for a in spec["accepts"]
                ],
            )
            decision = disclosure.evaluate_disclosure([deal_total], {audience: historical}, audience)
            if not decision.allowed:
                failed.append({"window": window, "reasons": decision.reasons})
                continue
            order_id = f"O-{uuid.uuid4().hex[:8]}"
            self.conn.execute(
                """INSERT INTO orders(id, quote, window, round, all_or_none_group, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (order_id, quote_id, window, outreach["round"],
                 f"{quote_id}:aon" if q["all_or_none"] else None, self.clock()),
            )
            self.conn.executemany(
                """INSERT INTO order_components(order_id, firm, window, item_id, kwh)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (order_id, a["firm"], window, a["item_id"], a["kwh"])
                    for a in spec["accepts"]
                ],
            )
            historical.append(deal_total)  # 同一批多时段时，后一个能看到前一个成交合计
            orders.append({
                "id": order_id,
                "quote": quote_id,
                "window": window,
                "round": outreach["round"],
                "total_kwh": spec["total"],
                "contributor_count": len({a["firm"] for a in spec["accepts"]}),
                "unit_cents": next(
                    qw["unit_cents"] for qw in qws if qw["window"] == window
                ),
            })
        self.conn.commit()
        return {"quote": quote_id, "orders": orders, "not_formed": failed}

    def orders_for_firm(self, firm: str) -> list[dict[str, Any]]:
        """工厂读回成交依据：当时同意的条件与自己承担的量。"""

        out = []
        rows = self.conn.execute(
            """SELECT DISTINCT o.* FROM orders o
               JOIN order_components oc ON oc.order_id = o.id
               WHERE oc.firm = ? ORDER BY o.created_at""",
            (firm,),
        ).fetchall()
        for o in rows:
            qw = self.conn.execute(
                "SELECT * FROM quote_windows WHERE quote = ? AND window = ?",
                (o["quote"], o["window"]),
            ).fetchone()
            mine = [
                {"item": r["item_id"], "kwh": r["kwh"]}
                for r in self.conn.execute(
                    "SELECT * FROM order_components WHERE order_id = ? AND firm = ?",
                    (o["id"], firm),
                )
            ]
            out.append({
                "order": o["id"],
                "quote": o["quote"],
                "outreach": self.conn.execute(
                    "SELECT outreach FROM quotes WHERE id = ?", (o["quote"],)
                ).fetchone()["outreach"],
                "window": o["window"],
                "round": o["round"],
                "unit_cents": qw["unit_cents"],
                "all_or_none_group": o["all_or_none_group"],
                "my_commitment": mine,
            })
        return out

    def deliverables_for_supplier(self, contact_id: str) -> dict[str, Any]:
        """供电方可查可交割总量，以及本轮仍能回应的时段。"""

        audience = self._audience_of_contact(contact_id)
        delivered = [
            {
                "order": r["order_id"],
                "window": r["window"],
                "round": r["round"],
                "total_kwh": r["kwh"],
            }
            for r in self.conn.execute(
                """SELECT oc.order_id, oc.window, o.round, SUM(oc.kwh) AS kwh
                   FROM order_components oc
                   JOIN orders o ON o.id = oc.order_id
                   JOIN quotes q ON q.id = o.quote
                   JOIN contacts c ON c.id = q.contact
                   WHERE c.audience = ?
                   GROUP BY oc.order_id""",
                (audience,),
            )
        ]
        open_windows = [
            {
                "outreach": r["id"],
                "round": r["round"],
                "windows": [
                    t["label"]
                    for t in self.conn.execute(
                        "SELECT label FROM totals WHERE outreach = ? AND label NOT LIKE 'round:%' ORDER BY label",
                        (r["id"],),
                    )
                ],
            }
            for r in self.conn.execute(
                """SELECT o.* FROM outreach o JOIN contacts c ON c.id = o.contact
                   WHERE c.audience = ? AND o.status = 'sent'""",
                (audience,),
            )
        ]
        return {"deliverable_orders": delivered, "open_outreach": open_windows}

    # ------------------------------------------------------------------ 轮次

    def open_round(self, round_: str) -> dict[str, Any]:
        self.conn.execute(
            "INSERT INTO round_state(round, status) VALUES (?, 'open') "
            "ON CONFLICT(round) DO UPDATE SET status = 'open'",
            (round_,),
        )
        self.conn.commit()
        return {"round": round_, "status": "open"}

    def close_round(self, round_: str) -> dict[str, Any]:
        """结束本轮对外询价；已成交范围的确认不受影响。"""

        state = self.conn.execute(
            "SELECT * FROM round_state WHERE round = ?", (round_,)
        ).fetchone()
        if state is None:
            raise NotFound(f"轮次 {round_} 不存在")
        self.conn.execute(
            "UPDATE round_state SET status = 'closed' WHERE round = ?", (round_,)
        )
        self.conn.commit()
        return {"round": round_, "status": "closed"}

    def rounds(self) -> list[dict[str, str]]:
        return [
            {"round": r["round"], "status": r["status"]}
            for r in self.conn.execute("SELECT * FROM round_state ORDER BY round")
        ]

    def close(self) -> None:
        self.conn.close()
