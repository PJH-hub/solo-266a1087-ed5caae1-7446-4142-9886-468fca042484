"""SQLite 连接、建表与启动自愈。

并发模型：
- 写操作由 services 层的进程内 RLock 串行化；
- SQLite 开启 WAL + busy_timeout，配合 ``BEGIN IMMEDIATE`` 事务；
- 每次上传在同一个事务内完成“替换源数据 + 重算结论”，任何步骤失败整体
  ROLLBACK，旧数据与旧结论原样保留，绝不会出现源数据已换而结论仍旧的混版。

历史留存（训练样本回溯用）：
- ``plan_entry_versions`` / ``landing_entry_versions`` 按版号保留每次成功
  入库的全部行，旧版不删；训练样本按截点取“当时可见的末版”。
- ``ingest_logs`` 记录每次入库的 UTC 接收时刻（以开始入库为准）与收敛
  状态：只有 ``received_at < 截点`` 且已成功提交的版本才算数。
- ``sample_versions`` 固化每个计划日某截点的选版结果，截点后的修订不会
  改变该截点已选出的版本，重启后仍可复现样本。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import config
SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 每个 (kind, file_date) 保留所见的最新版号，文件按版号整体替换。
CREATE TABLE IF NOT EXISTS source_versions (
    kind        TEXT NOT NULL CHECK (kind IN ('plan', 'landing')),
    file_date   TEXT NOT NULL,
    version     INTEGER NOT NULL,
    uploaded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (kind, file_date)
);

CREATE TABLE IF NOT EXISTS plan_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date       TEXT NOT NULL,
    version         INTEGER NOT NULL,
    flight_no       TEXT NOT NULL,
    destination     TEXT NOT NULL,
    sched_arr_min   INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('normal', 'cancelled')),
    UNIQUE (plan_date, version, flight_no)
);

CREATE TABLE IF NOT EXISTS landing_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    landing_date    TEXT NOT NULL,
    plan_date       TEXT NOT NULL,
    version         INTEGER NOT NULL,
    flight_no       TEXT NOT NULL,
    actual_airport  TEXT NOT NULL,
    actual_arr_min  INTEGER NOT NULL
);

-- 不可变历史：每个成功入库的版号都整批留存，供训练样本回溯。
CREATE TABLE IF NOT EXISTS plan_entry_versions (
    plan_date       TEXT NOT NULL,
    version         INTEGER NOT NULL,
    flight_no       TEXT NOT NULL,
    destination     TEXT NOT NULL,
    sched_arr_min   INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('normal', 'cancelled')),
    PRIMARY KEY (plan_date, version, flight_no)
);

CREATE TABLE IF NOT EXISTS landing_entry_versions (
    landing_date    TEXT NOT NULL,
    plan_date       TEXT NOT NULL,
    version         INTEGER NOT NULL,
    flight_no       TEXT NOT NULL,
    actual_airport  TEXT NOT NULL,
    actual_arr_min  INTEGER NOT NULL
);

-- 每次入库一条：received_at 是开始入库的 UTC 时刻（算不算数只看它）；
-- completed_at 是成功提交的 UTC 时刻；拒绝/失败/进行中的入库没有 completed_at。
CREATE TABLE IF NOT EXISTS ingest_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL CHECK (kind IN ('plan', 'landing')),
    file_date     TEXT NOT NULL,
    version       INTEGER NOT NULL,
    received_at   TEXT NOT NULL,
    completed_at  TEXT,
    outcome       TEXT NOT NULL CHECK (outcome IN ('pending', 'ok', 'rejected')),
    detail        TEXT
);

-- 每个 (计划日, 截点类型) 固化的选版结果；一旦写入不再改变。
-- 只固化成功入库且接收时刻早于截点的版本；缺清单则不写行，由选版规则
-- 稳定地重新判定为缺失。
CREATE TABLE IF NOT EXISTS sample_versions (
    plan_date    TEXT NOT NULL,
    cutoff_kind  TEXT NOT NULL CHECK (cutoff_kind IN ('plan', 'landing')),
    kind         TEXT NOT NULL CHECK (kind IN ('plan', 'landing')),
    file_date    TEXT NOT NULL,
    version      INTEGER NOT NULL,
    reason       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (plan_date, cutoff_kind, kind, file_date)
);

CREATE INDEX IF NOT EXISTS idx_plan_lookup
    ON plan_entries (plan_date, flight_no);
CREATE INDEX IF NOT EXISTS idx_landing_plan_date
    ON landing_entries (plan_date, flight_no);
CREATE INDEX IF NOT EXISTS idx_landing_file_date
    ON landing_entries (landing_date);
CREATE INDEX IF NOT EXISTS idx_plan_hist
    ON plan_entry_versions (plan_date, version);
CREATE INDEX IF NOT EXISTS idx_landing_hist
    ON landing_entry_versions (plan_date, version);
-- 同一版文件内，航班 + 机场 + 到达分钟的落地记录本就唯一；唯一索引既防
-- 历史补登重复，也让 INSERT OR IGNORE 真正幂等。
CREATE UNIQUE INDEX IF NOT EXISTS uq_landing_hist_row
    ON landing_entry_versions
       (landing_date, version, flight_no, actual_airport, actual_arr_min);
CREATE INDEX IF NOT EXISTS idx_ingest_lookup
    ON ingest_logs (kind, file_date, received_at);

-- 每个 (计划起飞日, 航班) 一行结论；源清单不齐全时该日没有任何结论行。
-- source_versions 记录结论所用的三个版号，杜绝混版。
CREATE TABLE IF NOT EXISTS arrival_facts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date        TEXT NOT NULL,
    flight_no        TEXT NOT NULL,
    fact_type        TEXT NOT NULL CHECK (fact_type IN
                         ('arrived', 'cancelled', 'diverted', 'review')),
    sched_airport    TEXT,
    actual_airport   TEXT,
    delay_min        INTEGER,
    review_reasons   TEXT,          -- JSON 数组，仅 fact_type='review' 时有值
    landing_count    INTEGER NOT NULL DEFAULT 0,
    plan_version     INTEGER NOT NULL,
    landing_d0_ver   INTEGER NOT NULL,
    landing_d1_ver   INTEGER NOT NULL,
    UNIQUE (plan_date, flight_no)
);

-- 服务启用时刻：早于它的截点标为不可追溯。首次建库写入后不再变动。
INSERT OR IGNORE INTO app_meta (key, value) VALUES ('samples_enabled_at', '');
INSERT OR IGNORE INTO app_meta (key, value) VALUES ('samples_bootstrap_done', '0');
"""


def connect(db_file: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_file) if db_file is not None else config.db_path()
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(db_file: Path | str | None = None) -> None:
    conn = connect(db_file)
    try:
        conn.executescript(SCHEMA_SQL)
        _seed_enabled_at(conn)
        with immediate_tx(conn):
            bootstrap_history(conn)
            # 单进程部署下，重启时仍为 pending 的入库必然是被中断的旧请求，
            # 永远等不到完成；标记为 rejected，避免样本截点被永久拖住。
            conn.execute(
                "UPDATE ingest_logs SET outcome='rejected', detail='interrupted' "
                "WHERE outcome='pending'"
            )
    finally:
        conn.close()


def _seed_enabled_at(conn: sqlite3.Connection) -> None:
    """首次建库时固化启用时刻；显式配置优先，否则取本次初始化的 UTC 时刻。"""
    row = conn.execute(
        "SELECT value FROM app_meta WHERE key='samples_enabled_at'"
    ).fetchone()
    if row is not None and row["value"]:
        return
    configured = config.samples_enabled_at()
    value = config.iso_utc(configured if configured is not None else config.now_utc())
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES ('samples_enabled_at', ?) "
        "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
        (value,),
    )


def samples_enabled_at(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM app_meta WHERE key='samples_enabled_at'"
    ).fetchone()
    if row is None or not row["value"]:
        raise RuntimeError("samples_enabled_at 未初始化，请先执行 init_db()")
    return row["value"]


def bootstrap_history(conn: sqlite3.Connection) -> dict[str, int]:
    """把旧库中“启用时已存在”的当前版补登为历史留存与成功入库记录。

    启用时刻之前无法复原逐版历史，所以只把**启用时现存**的清单当作此后
    截点可用的基线；已存在的历史行与入库记录不会被覆盖。重复执行幂等。
    """
    done = conn.execute(
        "SELECT value FROM app_meta WHERE key='samples_bootstrap_done'"
    ).fetchone()
    if done is not None and done["value"] == "1":
        return {"plan_versions": 0, "landing_versions": 0, "ingest_logs": 0}

    plan_n = conn.execute(
        """
        INSERT OR IGNORE INTO plan_entry_versions
            (plan_date, version, flight_no, destination, sched_arr_min, status)
        SELECT plan_date, version, flight_no, destination, sched_arr_min, status
        FROM plan_entries
        """
    ).rowcount
    landing_n = conn.execute(
        """
        INSERT OR IGNORE INTO landing_entry_versions
            (landing_date, plan_date, version, flight_no,
             actual_airport, actual_arr_min)
        SELECT landing_date, plan_date, version, flight_no,
               actual_airport, actual_arr_min
        FROM landing_entries
        """
    ).rowcount

    ingest_n = 0
    for row in conn.execute(
        "SELECT kind, file_date, version, uploaded_at FROM source_versions"
    ).fetchall():
        exists = find_ingest(conn, row["kind"], row["file_date"], row["version"])
        if exists is not None:
            continue
        # 现存版本视为启用前已接收。uploaded_at 由 SQLite 生成（3 位小数），
        # 统一规整为服务使用的 6 位微秒格式，避免与截点比较时因格式差异错序。
        stamp = config.utc_timestamp(config.parse_iso_utc(row["uploaded_at"]))
        conn.execute(
            """
            INSERT INTO ingest_logs
                (kind, file_date, version, received_at, completed_at, outcome)
            VALUES (?, ?, ?, ?, ?, 'ok')
            """,
            (
                row["kind"],
                row["file_date"],
                row["version"],
                stamp,
                stamp,
            ),
        )
        ingest_n += 1
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES ('samples_bootstrap_done', '1') "
        "ON CONFLICT (key) DO UPDATE SET value='1'"
    )
    return {
        "plan_versions": plan_n,
        "landing_versions": landing_n,
        "ingest_logs": ingest_n,
    }


@contextmanager
def immediate_tx(conn: sqlite3.Connection):
    """立即拿写锁的事务，失败自动回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_version(conn: sqlite3.Connection, kind: str, file_date: str) -> int | None:
    row = conn.execute(
        "SELECT version FROM source_versions WHERE kind=? AND file_date=?",
        (kind, file_date),
    ).fetchone()
    return None if row is None else row["version"]


def replace_source_version(
    conn: sqlite3.Connection,
    kind: str,
    file_date: str,
    version: int,
) -> None:
    conn.execute(
        """
        INSERT INTO source_versions (kind, file_date, version)
        VALUES (?, ?, ?)
        ON CONFLICT (kind, file_date) DO UPDATE SET
            version=excluded.version,
            uploaded_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        """,
        (kind, file_date, version),
    )


def insert_plan_rows(
    conn: sqlite3.Connection,
    plan_date: str,
    version: int,
    rows: Iterable[dict[str, Any]],
) -> None:
    rows = list(rows)
    conn.executemany(
        """
        INSERT INTO plan_entries
            (plan_date, version, flight_no, destination, sched_arr_min, status)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                plan_date,
                version,
                r["flight_no"],
                r["destination"],
                r["sched_arr_min"],
                r["status"],
            )
            for r in rows
        ],
    )
    conn.executemany(
        """
        INSERT INTO plan_entry_versions
            (plan_date, version, flight_no, destination, sched_arr_min, status)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                plan_date,
                version,
                r["flight_no"],
                r["destination"],
                r["sched_arr_min"],
                r["status"],
            )
            for r in rows
        ],
    )


def insert_landing_rows(
    conn: sqlite3.Connection,
    version: int,
    rows: Iterable[Any],
) -> None:
    rows = list(rows)
    conn.executemany(
        """
        INSERT INTO landing_entries
            (landing_date, plan_date, version, flight_no,
             actual_airport, actual_arr_min)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r.landing_date,
                r.plan_date,
                version,
                r.flight_no,
                r.actual_airport,
                r.actual_arr_min,
            )
            for r in rows
        ],
    )
    conn.executemany(
        """
        INSERT INTO landing_entry_versions
            (landing_date, plan_date, version, flight_no,
             actual_airport, actual_arr_min)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r.landing_date,
                r.plan_date,
                version,
                r.flight_no,
                r.actual_airport,
                r.actual_arr_min,
            )
            for r in rows
        ],
    )


def list_plan_dates(conn: sqlite3.Connection) -> list[str]:
    return [
        r["file_date"]
        for r in conn.execute(
            "SELECT file_date FROM source_versions WHERE kind='plan' ORDER BY 1"
        )
    ]


def insert_ingest_start(
    conn: sqlite3.Connection,
    kind: str,
    file_date: str,
    version: int,
    received_at: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO ingest_logs (kind, file_date, version, received_at, outcome)
        VALUES (?, ?, ?, ?, 'pending')
        """,
        (kind, file_date, version, received_at),
    )
    return int(cur.lastrowid)


def complete_ingest(
    conn: sqlite3.Connection,
    ingest_id: int,
    completed_at: str,
) -> None:
    conn.execute(
        "UPDATE ingest_logs SET completed_at=?, outcome='ok' WHERE id=?",
        (completed_at, ingest_id),
    )


def reject_ingest(conn: sqlite3.Connection, ingest_id: int, detail: str) -> None:
    conn.execute(
        "UPDATE ingest_logs SET outcome='rejected', detail=? WHERE id=?",
        (detail, ingest_id),
    )


def find_ingest(
    conn: sqlite3.Connection,
    kind: str,
    file_date: str,
    version: int,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ingest_logs WHERE kind=? AND file_date=? AND version=? "
        "ORDER BY id DESC LIMIT 1",
        (kind, file_date, version),
    ).fetchone()


def upsert_fact(conn: sqlite3.Connection, fact: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO arrival_facts (
            plan_date, flight_no, fact_type, sched_airport, actual_airport,
            delay_min, review_reasons, landing_count,
            plan_version, landing_d0_ver, landing_d1_ver)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (plan_date, flight_no) DO UPDATE SET
            flight_no=excluded.flight_no,
            fact_type=excluded.fact_type,
            sched_airport=excluded.sched_airport,
            actual_airport=excluded.actual_airport,
            delay_min=excluded.delay_min,
            review_reasons=excluded.review_reasons,
            landing_count=excluded.landing_count,
            plan_version=excluded.plan_version,
            landing_d0_ver=excluded.landing_d0_ver,
            landing_d1_ver=excluded.landing_d1_ver
        """,
        (
            fact["plan_date"],
            fact["flight_no"],
            fact["fact_type"],
            fact["sched_airport"],
            fact["actual_airport"],
            fact["delay_min"],
            json.dumps(fact["review_reasons"], ensure_ascii=False)
            if fact["review_reasons"] is not None
            else None,
            fact["landing_count"],
            fact["plan_version"],
            fact["landing_d0_ver"],
            fact["landing_d1_ver"],
        ),
    )
