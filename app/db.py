"""SQLite 结构与 ``data/`` 合成单据装载。

所有写入都经过 :mod:`app.service`；本模块只负责建表、幂等种子装载和
连接工厂。SQLite 文件之外不保留任何状态，方便测试用临时目录重建。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    id       TEXT PRIMARY KEY,
    contact  TEXT NOT NULL,
    audience TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS demand (
    id        TEXT PRIMARY KEY,
    firm      TEXT NOT NULL,
    site      TEXT NOT NULL,
    window    TEXT NOT NULL,
    kwh       INTEGER NOT NULL CHECK (kwh > 0),
    min_kwh   INTEGER NOT NULL CHECK (min_kwh > 0 AND min_kwh <= kwh),
    max_price INTEGER NOT NULL CHECK (max_price > 0),
    round     TEXT NOT NULL,
    revises   TEXT REFERENCES demand(id)
);

CREATE TABLE IF NOT EXISTS revocations (
    id     TEXT PRIMARY KEY,
    firm   TEXT NOT NULL,
    item   TEXT,          -- 撤销单条报量版本；为空表示按企业+时段撤销
    window TEXT,
    at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach (
    id         TEXT PRIMARY KEY,
    contact    TEXT NOT NULL REFERENCES contacts(id),
    round      TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('sent', 'void', 'closed')),
    at         TEXT NOT NULL,
    void_at    TEXT,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS totals (
    id       TEXT PRIMARY KEY,
    outreach TEXT NOT NULL REFERENCES outreach(id),
    label    TEXT NOT NULL,        -- 时段 id 或 'round:<轮次>'
    kwh      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS total_components (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    total_id TEXT NOT NULL REFERENCES totals(id),
    firm     TEXT NOT NULL,
    window   TEXT NOT NULL,
    item_id  TEXT NOT NULL REFERENCES demand(id),
    kwh      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS quotes (
    id          TEXT PRIMARY KEY,
    outreach    TEXT NOT NULL REFERENCES outreach(id),
    contact     TEXT NOT NULL REFERENCES contacts(id),
    expires     TEXT NOT NULL,
    all_or_none INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quote_windows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    quote      TEXT NOT NULL REFERENCES quotes(id),
    window     TEXT NOT NULL,
    min_kwh    INTEGER NOT NULL,
    max_kwh    INTEGER NOT NULL CHECK (max_kwh >= min_kwh),
    unit_cents INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS acceptances (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    quote       TEXT NOT NULL REFERENCES quotes(id),
    window      TEXT NOT NULL,
    firm        TEXT NOT NULL,
    item_id     TEXT NOT NULL REFERENCES demand(id),
    kwh         INTEGER NOT NULL,
    accepted_at TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'superseded'))
);

CREATE TABLE IF NOT EXISTS orders (
    id                 TEXT PRIMARY KEY,
    quote              TEXT NOT NULL REFERENCES quotes(id),
    window             TEXT NOT NULL,
    round              TEXT NOT NULL,
    all_or_none_group  TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_components (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(id),
    firm     TEXT NOT NULL,
    window   TEXT NOT NULL,
    item_id  TEXT NOT NULL REFERENCES demand(id),
    kwh      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
    token   TEXT PRIMARY KEY,
    role    TEXT NOT NULL CHECK (role IN ('firm', 'agent', 'supplier')),
    subject TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS round_state (
    round  TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed'))
);

CREATE INDEX IF NOT EXISTS idx_demand_firm ON demand(firm, round, window);
CREATE INDEX IF NOT EXISTS idx_components_total ON total_components(total_id);
CREATE INDEX IF NOT EXISTS idx_accept_quote ON acceptances(quote, window);
"""

#: 演示令牌。真实部署应换成受控签发的凭据；这里用可预测令牌便于演练与测试。
SEED_TOKENS = {
    "agent": [("agent-token", "agent", "agent")],
}


def connect(db_path: str | Path) -> sqlite3.Connection:
    # ThreadingHTTPServer 会在工作线程中复用同一个 Service 的连接；
    # 所有写入都是短事务，关闭同线程检查并设为串行写入即可安全复用。
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _load_json(name: str) -> list[dict[str, Any]]:
    return json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def seed(conn: sqlite3.Connection) -> None:
    """把 ``data/`` 中的合成单据幂等装入数据库，并补发演示令牌。"""

    init_schema(conn)
    cur = conn.cursor()

    demand_rows = _load_json("demand")
    for firm in sorted({r["firm"] for r in demand_rows}):
        cur.execute(
            "INSERT OR IGNORE INTO firms(id, name) VALUES (?, ?)",
            (firm, f"企业{firm}"),
        )
    for row in demand_rows:
        cur.execute(
            """INSERT OR IGNORE INTO demand
               (id, firm, site, window, kwh, min_kwh, max_price, round, revises)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row["id"],
                row["firm"],
                row["site"],
                row["window"],
                row["kwh"],
                row["min"],
                row["max_price"],
                row["round"],
                row.get("revises"),
            ),
        )

    for row in _load_json("audiences"):
        cur.execute(
            "INSERT OR IGNORE INTO contacts(id, contact, audience) VALUES (?, ?, ?)",
            (row["id"], row["contact"], row["audience"]),
        )

    for row in _load_json("outreach"):
        cur.execute(
            """INSERT OR IGNORE INTO outreach(id, contact, round, status, at)
               VALUES (?, ?, ?, 'sent', ?)""",
            (row["id"], row["contact"], row["round"], row["at"]),
        )
        total_id = f"{row['id']}:total"
        cur.execute(
            "INSERT OR IGNORE INTO totals(id, outreach, label, kwh) VALUES (?, ?, ?, ?)",
            (total_id, row["id"], "round:" + row["round"], row["kwh"]),
        )
        demand_by_id = {d["id"]: d for d in demand_rows}
        for item_id in row["items"]:
            d = demand_by_id[item_id]
            cur.execute(
                """INSERT OR IGNORE INTO total_components
                   (total_id, firm, window, item_id, kwh)
                   VALUES (?, ?, ?, ?, ?)""",
                (total_id, d["firm"], d["window"], item_id, d["kwh"]),
            )

    for row in _load_json("quotes"):
        cur.execute(
            """INSERT OR IGNORE INTO quotes(id, outreach, contact, expires,
                                            all_or_none, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                row["id"],
                row["outreach"],
                row["contact"],
                row["expires"],
                1 if row.get("all_or_none") else 0,
                row.get("created_at", row["expires"][:10] + "T00:00:00+08:00"),
            ),
        )
        for window, spec in row["windows"].items():
            cur.execute(
                """INSERT OR IGNORE INTO quote_windows
                   (quote, window, min_kwh, max_kwh, unit_cents)
                   VALUES (?, ?, ?, ?, ?)""",
                (row["id"], window, spec["min"], spec["max"], spec["unit_cents"]),
            )

    for row in _load_json("revocations"):
        cur.execute(
            """INSERT OR IGNORE INTO revocations(id, firm, item, window, at)
               VALUES (?, ?, ?, ?, ?)""",
            (row["id"], row["firm"], row.get("item"), row.get("window"), row["at"]),
        )

    # 演示令牌：工厂 firm-<id>、供电方 contact-<id>、园区代理 agent-token。
    for firm, in cur.execute("SELECT id FROM firms").fetchall():
        cur.execute(
            "INSERT OR IGNORE INTO tokens(token, role, subject) VALUES (?, 'firm', ?)",
            (f"firm-{firm}", firm),
        )
    for cid, in cur.execute("SELECT id FROM contacts").fetchall():
        cur.execute(
            "INSERT OR IGNORE INTO tokens(token, role, subject) VALUES (?, 'supplier', ?)",
            (f"contact-{cid}", cid),
        )
    cur.execute(
        "INSERT OR IGNORE INTO tokens(token, role, subject) VALUES ('agent-token', 'agent', 'agent')"
    )
    for rnd, in cur.execute("SELECT DISTINCT round FROM demand").fetchall():
        cur.execute(
            "INSERT OR IGNORE INTO round_state(round, status) VALUES (?, 'open')",
            (rnd,),
        )

    conn.commit()
