"""基于标准库 ``http.server`` 的 JSON 接口与角色隔离。

启动：

    python3 -m app.api --db park.sqlite3 --port 8420

认证使用 ``Authorization: Bearer <token>``。演示令牌在种子装载时生成：
工厂 ``firm-<企业>``、供电方 ``contact-<联系人>``、园区代理 ``agent-token``。
每个端点在服务层之外再做一次角色与属主校验，保证工厂互不可见、
代理拿不到单户报量、供电方拿不到来源 ID。
"""

from __future__ import annotations

import json
import re
from argparse import ArgumentParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .service import AuthError, Service, ServiceError

Route = tuple[str, re.Pattern[str], Callable[..., Any], set[str]]


class ApiHandler(BaseHTTPRequestHandler):
    service: Service

    def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
        return

    # ------------------------------------------------------------ 基础工具

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ServiceError("bad_input", f"请求体不是合法 JSON：{exc}")
        if not isinstance(data, dict):
            raise ServiceError("bad_input", "请求体必须是 JSON 对象")
        return data

    def _identity(self) -> dict[str, str]:
        header = self.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else None
        return self.service.authenticate(token)

    def _require_role(self, identity: dict[str, str], *roles: str) -> None:
        if identity["role"] not in roles:
            raise AuthError(f"该操作仅限角色 {', '.join(roles)}")

    def _require_firm_self(self, identity: dict[str, str], firm: str) -> None:
        if identity["role"] == "firm" and identity["subject"] != firm:
            raise AuthError("工厂只能访问本企业数据")
        if identity["role"] not in ("firm", "agent"):
            raise AuthError()

    # ------------------------------------------------------------ 路由分发

    def do_GET(self) -> None:  # noqa: N802 - 标准库命名
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            identity = self._identity()
            path = self.path.split("?", 1)[0]
            for m, pattern, handler, roles in ROUTES:
                if m != method:
                    continue
                match = pattern.fullmatch(path)
                if match is None:
                    continue
                if roles:
                    self._require_role(identity, *roles)
                payload = handler(self, identity, match.groupdict(), self._read_body() if method == "POST" else {})
                self._send(200, payload)
                return
            self._send(404, {"error": "not_found", "message": f"无此端点：{method} {path}"})
        except ServiceError as exc:
            self._send(exc.status, {"error": exc.code, "message": exc.message})
        except Exception as exc:  # pragma: no cover - 兜底
            self._send(500, {"error": "internal", "message": str(exc)})

    # ------------------------------------------------------------ 工厂端点

    def h_register_demand(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.register_demand(
            firm=identity["subject"],
            window=body["window"],
            kwh=body["kwh"],
            min_kwh=body["min"],
            max_price=body["max_price"],
            round_=body["round"],
            site=body.get("site", "未注明"),
            revises=body.get("revises"),
        )

    def h_revoke(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.revoke(
            firm=identity["subject"],
            item=body.get("item"),
            window=body.get("window"),
            at=body.get("at"),
        )

    def h_my_demands(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.my_demands(identity["subject"])

    def h_my_offers(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.offers_for_firm(identity["subject"])

    def h_accept(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.accept(
            firm=identity["subject"],
            quote_id=body["quote"],
            window=body["window"],
            item_id=body["item"],
            kwh=body["kwh"],
        )

    def h_my_orders(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "firm")
        return self.service.orders_for_firm(identity["subject"])

    # ------------------------------------------------------------ 代理端点

    def h_waiting(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.waiting_ranges()

    def h_send_outreach(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.send_outreach(
            contact_id=body["contact"],
            round_=body["round"],
            selections=body["selections"],
            at=body.get("at"),
        )

    def h_void_outreach(self, identity, params: dict, body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.void_outreach(params["outreach_id"], body.get("note"))

    def h_close_outreach(self, identity, params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.close_window_outreach(params["outreach_id"])

    def h_agent_outreach(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.list_outreach_for_agent()

    def h_agent_audit(self, identity, params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.audit_outreach_authorizations(params["outreach_id"])

    def h_agent_quotes(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.list_quotes_for_agent()

    def h_form_order(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.form_order(body["quote"])

    def h_open_round(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.open_round(body["round"])

    def h_close_round(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "agent")
        return self.service.close_round(body["round"])

    def h_rounds(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "agent", "supplier")
        return self.service.rounds()

    # ------------------------------------------------------------ 供电方端点

    def h_supplier_outreach(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "supplier")
        return self.service.list_outreach_for_supplier(identity["subject"])

    def h_submit_quote(self, identity, _params: dict, body: dict) -> Any:
        self._require_role(identity, "supplier")
        return self.service.submit_quote(
            contact_id=identity["subject"],
            outreach_id=body["outreach"],
            windows=body["windows"],
            expires=body["expires"],
            all_or_none=bool(body.get("all_or_none", False)),
        )

    def h_supplier_quotes(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "supplier")
        return self.service.list_quotes_for_supplier(identity["subject"])

    def h_supplier_deliverables(self, identity, _params: dict, _body: dict) -> Any:
        self._require_role(identity, "supplier")
        return self.service.deliverables_for_supplier(identity["subject"])


def _route(method: str, path: str, handler_name: str, *roles: str) -> Route:
    pattern = re.compile("^" + re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", path) + "$")
    return method, pattern, getattr(ApiHandler, handler_name), set(roles)


ROUTES: list[Route] = [
    # 工厂
    _route("POST", "/api/firms/demands", "h_register_demand"),
    _route("POST", "/api/firms/revocations", "h_revoke"),
    _route("GET", "/api/firms/me/demands", "h_my_demands"),
    _route("GET", "/api/firms/me/offers", "h_my_offers"),
    _route("POST", "/api/firms/me/acceptances", "h_accept"),
    _route("GET", "/api/firms/me/orders", "h_my_orders"),
    # 园区采购代理
    _route("GET", "/api/agent/waiting-ranges", "h_waiting"),
    _route("POST", "/api/agent/outreach", "h_send_outreach"),
    _route("POST", "/api/agent/outreach/{outreach_id}/void", "h_void_outreach"),
    _route("POST", "/api/agent/outreach/{outreach_id}/close", "h_close_outreach"),
    _route("GET", "/api/agent/outreach", "h_agent_outreach"),
    _route("GET", "/api/agent/outreach/{outreach_id}/authorizations", "h_agent_audit"),
    _route("GET", "/api/agent/quotes", "h_agent_quotes"),
    _route("POST", "/api/agent/orders", "h_form_order"),
    _route("POST", "/api/agent/rounds/open", "h_open_round"),
    _route("POST", "/api/agent/rounds/close", "h_close_round"),
    _route("GET", "/api/rounds", "h_rounds"),
    # 供电方
    _route("GET", "/api/supplier/outreach", "h_supplier_outreach"),
    _route("POST", "/api/supplier/quotes", "h_submit_quote"),
    _route("GET", "/api/supplier/quotes", "h_supplier_quotes"),
    _route("GET", "/api/supplier/deliverables", "h_supplier_deliverables"),
]


def build_server(db_path: str, port: int, clock=None) -> ThreadingHTTPServer:
    service = Service(db_path, clock=clock)

    class _Bound(ApiHandler):
        pass

    _Bound.service = service
    server = ThreadingHTTPServer(("127.0.0.1", port), _Bound)
    server.service = service  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = ArgumentParser(description="园区联合询价后端")
    parser.add_argument("--db", default="park.sqlite3")
    parser.add_argument("--port", type=int, default=8420)
    args = parser.parse_args()
    server = build_server(args.db, args.port)
    print(f"联合询价后端运行在 http://127.0.0.1:{args.port}（数据库 {args.db}）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.service.close()
        server.server_close()


if __name__ == "__main__":
    main()
