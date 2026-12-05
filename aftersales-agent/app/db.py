"""SQLite 数据层。约 1000 台设备、每月几单报修的规模，SQLite 完全够用，
备份只需要复制 data/ 目录。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterable, Iterator

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL,                -- admin / aftersales / design / sales
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 设备台账：以铭牌编号为主键串起全生命周期
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_no TEXT NOT NULL UNIQUE,    -- 铭牌数字编号
    customer TEXT,
    model TEXT,                        -- 设备型号
    process TEXT,                      -- 工序：充磁 / 测试 / 组装
    project TEXT,
    delivery_date TEXT,
    location TEXT,
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,         -- 工单号 SH-2026-0001
    source TEXT NOT NULL DEFAULT 'live',  -- live 实时报修 / history 历史补录
    channel TEXT NOT NULL,             -- 微信 / 电话 / 邮件 / 其他
    reporter_name TEXT,
    reporter_contact TEXT,
    customer TEXT,
    raw_text TEXT,                     -- 客户原始文字
    transcript TEXT,                   -- 录音转写
    -- AI 提取 + 人工确认的结构化字段
    device_no_reported TEXT,           -- 客户报出 / 识别出的编号
    device_id INTEGER REFERENCES devices(id),
    device_confirmed INTEGER NOT NULL DEFAULT 0,
    phenomenon TEXT,                   -- 故障现象
    part TEXT,                         -- 问题部位：模块/部件
    part_confirmed INTEGER NOT NULL DEFAULT 0,
    severity TEXT NOT NULL DEFAULT '一般',  -- 一般 / 紧急 / 停线
    is_down INTEGER,                   -- 是否停机：1/0/NULL未知
    missing_info TEXT,                 -- JSON 列表：缺失信息
    followup_question TEXT,            -- 给客户的追问话术
    ai_summary TEXT,
    ai_suggestion TEXT,                -- JSON 列表：排查方向建议
    ai_raw TEXT,                       -- 模型原始输出，便于追查
    status TEXT NOT NULL DEFAULT '待确认',
    assignee_id INTEGER REFERENCES users(id),
    reopen_count INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER REFERENCES users(id),
    reported_at TEXT NOT NULL,         -- 客户报修时间
    assigned_at TEXT,
    repaired_at TEXT,
    closed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
CREATE INDEX IF NOT EXISTS idx_tickets_device ON tickets(device_id);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    kind TEXT NOT NULL,                -- image / audio / document / other
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    mime TEXT,
    size INTEGER,
    created_at TEXT NOT NULL
);

-- 维修记录：一个工单可以有多次维修（重开后再修）
CREATE TABLE IF NOT EXISTS repairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    cause TEXT NOT NULL,               -- 实际原因
    action TEXT NOT NULL,              -- 处理方式
    parts_replaced TEXT,               -- 更换备件
    hours REAL,                        -- 耗时（小时）
    onsite INTEGER NOT NULL DEFAULT 0, -- 是否上门
    engineer_id INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

-- 回访
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    resolved TEXT NOT NULL,            -- 已解决 / 部分解决 / 未解决
    score INTEGER,                     -- 1-5
    reasons TEXT,                      -- JSON 列表：问题依然存在 / 处理时间过长 / 人员态度与专业度
    comment TEXT,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

-- 操作日志：记录每一次 AI 判断与人工修正，作为后续优化模型的样本
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER REFERENCES tickets(id),
    actor_id INTEGER REFERENCES users(id),
    actor_kind TEXT NOT NULL DEFAULT 'user',  -- user / ai / system
    action TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ticket ON events(ticket_id);

-- 客户来访分流：操作咨询 / 其他 不进入报修工单，由客服直接回复
CREATE TABLE IF NOT EXISTS inquiries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,         -- ZX-2026-0001
    channel TEXT NOT NULL,
    customer TEXT,
    reporter_name TEXT,
    reporter_contact TEXT,
    raw_text TEXT,
    category TEXT NOT NULL,            -- 操作咨询 / 其他
    confidence REAL,
    reason TEXT,                       -- AI 判断依据
    guide_id TEXT,                     -- 匹配的操作指导
    reply TEXT,                        -- AI 生成、客服可修改的回复
    ai_source TEXT,                    -- llm / rules
    status TEXT NOT NULL DEFAULT '待回复',  -- 待回复 / 已回复 / 已转报修
    ticket_id INTEGER REFERENCES tickets(id),
    created_by INTEGER REFERENCES users(id),
    replied_by INTEGER REFERENCES users(id),
    reported_at TEXT NOT NULL,
    replied_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inquiries_status ON inquiries(status);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with session() as conn:
        conn.executescript(SCHEMA)


def row(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> dict | None:
    r = conn.execute(sql, tuple(params)).fetchone()
    return dict(r) if r else None


def rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def insert(conn: sqlite3.Connection, table: str, data: dict) -> int:
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    cur = conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(data.values()))
    return int(cur.lastrowid)


def update(conn: sqlite3.Connection, table: str, row_id: int, data: dict) -> None:
    if not data:
        return
    sets = ", ".join(f"{k} = ?" for k in data)
    conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*data.values(), row_id))


def log_event(conn: sqlite3.Connection, ticket_id: int | None, action: str,
              detail: Any = None, actor_id: int | None = None, actor_kind: str = "user") -> None:
    if detail is not None and not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False)
    insert(conn, "events", {
        "ticket_id": ticket_id, "actor_id": actor_id, "actor_kind": actor_kind,
        "action": action, "detail": detail, "created_at": now(),
    })


def jload(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
