# 园区联合询价与成交披露

采购窗口协调小工厂按时段联合询价。演练中的工厂、供电方、联系人和报量均为合成。

业务记录使用 [《联合询价披露约定》](docs/exchange.md) 的格式。`data/` 中含各参与方合成单据，可由 Python 3.11.2 读取，无需第三方包。SQLite 来自 Python 自带模块。

## 后端服务

`app/` 是办理实际询价的后端，替代采购员手工抄表：

- `app/disclosure.py`：披露约定的纯规则层（贡献方认定、合计相减、三家下限）；
- `app/db.py`：SQLite 结构与 `data/` 合成单据的幂等种子装载；
- `app/service.py`：登记、授权/撤权、询价、报价、接受、成单、轮次的领域服务；
- `app/api.py`：基于标准库 `http.server` 的 JSON 接口与角色隔离。

启动（数据库文件不存在时自动建库并装入种子）：

```sh
python3 -m app.api --db park.sqlite3 --port 8420
```

### 角色与令牌

所有接口要求 `Authorization: Bearer <token>`。种子数据生成的演示令牌：

| 角色 | 令牌 | 可见范围 |
| --- | --- | --- |
| 园区采购代理 | `agent-token` | 授权状态、等待范围、对外合计、报价与成单；**看不到单户电量** |
| 工厂（如企业 A） | `firm-A` … `firm-F` | 仅本企业报量、本户可签量、本户成交依据 |
| 供电方销售联系人 | `contact-CH-1` … `contact-CH-3` | 同受众已收到的合计、自己的报价、可交割总量；**看不到来源报量 ID** |

同受众换联系人（`CH-1`/`CH-2` 同属 `north-power`）不会从头计算披露历史。

### 接口一览

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/firms/demands` | 工厂 | 登记报量（时段、kwh/min、最高价、轮次，可 `revises` 修订） |
| POST | `/api/firms/revocations` | 工厂 | 撤授权（按报量或企业+时段；不影响已成交确认） |
| GET | `/api/firms/me/demands` | 工厂 | 回查本报量、修订链、被哪些询价使用、成交依据 |
| GET | `/api/firms/me/offers` | 工厂 | 本户可签量与接受期限（只含自己参与的范围） |
| POST | `/api/firms/me/acceptances` | 工厂 | 承诺窗口内接受自己的量 |
| GET | `/api/firms/me/orders` | 工厂 | 读回已成交范围与当时同意的条件 |
| GET | `/api/agent/waiting-ranges` | 代理 | 哪些时段还在等其他厂加入（纯聚合） |
| POST | `/api/agent/outreach` | 代理 | 组联合询价；先过披露闸门才发出 |
| POST | `/api/agent/outreach/{id}/void` | 代理 | 作废询价（历史披露仍参与相减） |
| POST | `/api/agent/outreach/{id}/close` | 代理 | 结束该部分询价，不牵连其他时段 |
| GET | `/api/agent/outreach` | 代理 | 询价与合计（无单户标识） |
| GET | `/api/agent/outreach/{id}/authorizations` | 代理 | 核查询价使用了哪些授权（企业/报量版本/状态，无电量） |
| GET | `/api/agent/quotes` | 代理 | 报价汇总 |
| POST | `/api/agent/orders` | 代理 | 按成团条件与披露边界交付可执行订单 |
| POST | `/api/agent/rounds/open` · `/close` | 代理 | 办理下一轮 |
| GET | `/api/rounds` | 代理/供电方 | 轮次状态 |
| GET | `/api/supplier/outreach` | 供电方 | 本受众收到的询价合计 |
| POST | `/api/supplier/quotes` | 供电方 | 报价（可只覆盖部分时间窗，不得超出询价范围） |
| GET | `/api/supplier/quotes` | 供电方 | 自己的报价 |
| GET | `/api/supplier/deliverables` | 供电方 | 可交割总量与本轮仍能回应的时段 |

业务规则拒绝返回 `400/403/404/422` 与 `{"error", "message"}`；披露闸门拒绝的错误码是 `disclosure_blocked`（HTTP 422）。

### 端到端示例

```sh
# 代理向无历史的 harbor-grid 发三厂联合询价
curl -s -X POST http://127.0.0.1:8420/api/agent/outreach \
  -H "Authorization: Bearer agent-token" -H "Content-Type: application/json" \
  -d '{"contact":"CH-3","round":"winter",
       "selections":[{"window":"Jan-N","items":["D-4","D-2","D-3"]}]}'
```

## 交换资料

在项目根目录启动本地资料源，可按 JSON 文件名访问记录。

```sh
python3 -m http.server --bind 127.0.0.1 --directory data 8411
```

## 资料校验

```sh
python3 -m unittest discover -s tests -v
```

测试共三层：`test_disclosure.py` 逐条对应披露约定；`test_service.py` 覆盖
撤权时序、披露闸门、报价范围、成团门槛、all_or_none 与角色隔离；
`test_api.py` 起真实 HTTP 服务验证认证与端到端工作流。
