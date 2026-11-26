"""园区联合询价后端。

仅依赖 Python 标准库（含 sqlite3）。模块划分：

- ``app.disclosure``：《联合询价披露约定》的纯函数规则层；
- ``app.db``：SQLite 结构与 ``data/`` 合成单据装载；
- ``app.service``：办理登记、授权、询价、报价、接受、成单、轮次的领域服务；
- ``app.api``：基于 ``http.server`` 的 JSON 接口与角色隔离。
"""
