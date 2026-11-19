"""核心业务：按版号替换源文件、重算到达事实、查询与启动自愈。

待核原因（review_reasons）代码：
- CANCELLED_BUT_LANDED   取消却落地
- NORMAL_MISSING_LANDING 正常却缺落地
- ORPHAN_LANDING         有落地清单但计划清单中无对应航班
- MULTIPLE_LANDINGS      同航班多次落地

训练样本取数以“开始入库的 UTC 时刻”为准：只有成功入库的版本才算数，
被拒/失败/仍在进行的入库不会进入任何截点。
"""

from __future__ import annotations

import datetime as _dt
import threading
from typing import Any

from . import config, csv_parser, db
from .csv_parser import LandingRow, PlanRow, add_days

# 进程内串行化所有写操作；RLock 允许启动修复与上传路径复用同一把锁。
_WRITE_LOCK = threading.RLock()


def _as_utc(value: _dt.datetime) -> _dt.datetime:
    return config.as_utc(value)


def _begin_ingest(
    kind: str,
    file_date: str,
    version: int,
    received_at: str,
    db_file: str | None,
) -> int:
    """在任何锁之外登记“开始入库”，供并发取样感知未完成的处理。"""
    conn = db.connect(db_file)
    try:
        return db.insert_ingest_start(conn, kind, file_date, version, received_at)
    finally:
        conn.close()


REASON_CANCELLED_BUT_LANDED = "CANCELLED_BUT_LANDED"
REASON_NORMAL_MISSING = "NORMAL_MISSING_LANDING"
REASON_ORPHAN = "ORPHAN_LANDING"
REASON_MULTIPLE = "MULTIPLE_LANDINGS"

REASON_TEXT = {
    REASON_CANCELLED_BUT_LANDED: "取消却落地",
    REASON_NORMAL_MISSING: "正常却缺落地",
    REASON_ORPHAN: "落地清单中存在但计划清单无对应航班",
    REASON_MULTIPLE: "同航班多次落地",
}


class VersionConflictError(Exception):
    """新版号不大于已存版号。"""

    def __init__(self, kind: str, file_date: str, old: int, new: int):
        self.kind = kind
        self.file_date = file_date
        self.old = old
        self.new = new
        super().__init__(
            f"{kind} 文件日期 {file_date} 已存在版号 {old}，版号 {new} 不更新（须严格递增）"
        )


def upload_plan(
    plan_date: str,
    version: int,
    rows: list[PlanRow],
    db_file: str | None = None,
    received_at: _dt.datetime | None = None,
) -> dict[str, Any]:
    """整批替换某计划起飞日的计划清单，并重算该日结论。

    ``received_at`` 是开始入库的 UTC 时刻，可显式注入用于测试；缺省取当前
    UTC 时间。只有成功提交的版本会写入 ``completed_at`` 并进入样本截点。
    """
    received_dt = _as_utc(received_at or config.now_utc())
    received = config.utc_timestamp(received_dt)
    # 先登记“开始入库”，且不持写锁：并发取样要能看到正在排队的入库。
    ingest_id = _begin_ingest("plan", plan_date, version, received, db_file)
    with _WRITE_LOCK:
        conn = db.connect(db_file)
        try:
            try:
                with db.immediate_tx(conn):
                    old = db.get_version(conn, "plan", plan_date)
                    if old is not None and version <= old:
                        raise VersionConflictError("plan", plan_date, old, version)

                    conn.execute(
                        "DELETE FROM plan_entries WHERE plan_date=?", (plan_date,)
                    )
                    db.insert_plan_rows(
                        conn, plan_date, version, csv_parser.rows_to_dicts(rows)
                    )
                    db.replace_source_version(conn, "plan", plan_date, version)
                    # 计划只服务于本计划日。
                    recompute_facts(conn, plan_date)
                    db.complete_ingest(
                        conn, ingest_id, config.utc_timestamp(config.now_utc())
                    )
            except Exception as exc:
                db.reject_ingest(conn, ingest_id, str(exc))
                raise
            return {
                "kind": "plan",
                "file_date": plan_date,
                "version": version,
                "replaced": old is not None,
                "row_count": len(rows),
                "recomputed_dates": [plan_date],
                "received_at": received,
            }
        finally:
            conn.close()


def upload_landing(
    landing_date: str,
    version: int,
    rows: list[LandingRow],
    db_file: str | None = None,
    received_at: _dt.datetime | None = None,
) -> dict[str, Any]:
    """整批替换某落地日的落地清单。

    落地日 L 的报文可同时包含计划日 L 与 L-1 的航班，因此受影响的两个
    计划日结论必须在同一事务内一起重算。
    """
    received_dt = _as_utc(received_at or config.now_utc())
    received = config.utc_timestamp(received_dt)
    ingest_id = _begin_ingest("landing", landing_date, version, received, db_file)
    with _WRITE_LOCK:
        conn = db.connect(db_file)
        try:
            try:
                with db.immediate_tx(conn):
                    old = db.get_version(conn, "landing", landing_date)
                    if old is not None and version <= old:
                        raise VersionConflictError(
                            "landing", landing_date, old, version
                        )

                    conn.execute(
                        "DELETE FROM landing_entries WHERE landing_date=?",
                        (landing_date,),
                    )
                    db.insert_landing_rows(conn, version, rows)
                    db.replace_source_version(conn, "landing", landing_date, version)

                    affected = sorted({add_days(landing_date, -1), landing_date})
                    for plan_date in affected:
                        recompute_facts(conn, plan_date)
                    db.complete_ingest(
                        conn, ingest_id, config.utc_timestamp(config.now_utc())
                    )
            except Exception as exc:
                db.reject_ingest(conn, ingest_id, str(exc))
                raise
            return {
                "kind": "landing",
                "file_date": landing_date,
                "version": version,
                "replaced": old is not None,
                "row_count": len(rows),
                "recomputed_dates": affected,
                "received_at": received,
            }
        finally:
            conn.close()


def recompute_facts(conn, plan_date: str) -> dict[str, Any]:
    """按当前库内三清单重算一个计划起飞日的全部结论。

    清单不齐全（计划日清单、当日落地清单、次日落地清单缺一）时删除旧结论
    且不产出新结论——缺清单时绝不判定取消或正常到达。
    """
    plan_ver = db.get_version(conn, "plan", plan_date)
    d0_ver = db.get_version(conn, "landing", plan_date)
    d1_date = add_days(plan_date, 1)
    d1_ver = db.get_version(conn, "landing", d1_date)

    conn.execute("DELETE FROM arrival_facts WHERE plan_date=?", (plan_date,))
    if plan_ver is None or d0_ver is None or d1_ver is None:
        return {"plan_date": plan_date, "complete": False, "facts": 0}

    plan_rows = conn.execute(
        "SELECT flight_no, destination, sched_arr_min, status "
        "FROM plan_entries WHERE plan_date=? ORDER BY flight_no",
        (plan_date,),
    ).fetchall()

    landing_rows = conn.execute(
        "SELECT flight_no, actual_airport, actual_arr_min, plan_date, landing_date "
        "FROM landing_entries WHERE plan_date=? ORDER BY flight_no, actual_arr_min",
        (plan_date,),
    ).fetchall()

    landings: dict[str, list[Any]] = {}
    for lr in landing_rows:
        landings.setdefault(lr["flight_no"], []).append(lr)

    planned = {r["flight_no"]: r for r in plan_rows}
    facts: list[dict[str, Any]] = []

    for flight_no, plan in planned.items():
        hits = landings.get(flight_no, [])
        base = {
            "plan_date": plan_date,
            "flight_no": flight_no,
            "sched_airport": plan["destination"],
            "plan_version": plan_ver,
            "landing_d0_ver": d0_ver,
            "landing_d1_ver": d1_ver,
        }
        if not hits:
            if plan["status"] == "cancelled":
                facts.append(
                    {
                        **base,
                        **_fact(
                            "cancelled",
                            actual_airport=None,
                            delay_min=None,
                            reasons=None,
                            landing_count=0,
                        ),
                    }
                )
            else:
                facts.append(
                    {
                        **base,
                        **_fact(
                            "review",
                            actual_airport=None,
                            delay_min=None,
                            reasons=[REASON_NORMAL_MISSING],
                            landing_count=0,
                        ),
                    }
                )
            continue

        if len(hits) > 1:
            facts.append(
                {
                    **base,
                    **_fact(
                        "review",
                        actual_airport=hits[0]["actual_airport"],
                        delay_min=None,
                        reasons=_multi_reasons(plan["status"]),
                        landing_count=len(hits),
                    ),
                }
            )
            continue

        landing = hits[0]
        if plan["status"] == "cancelled":
            facts.append(
                {
                    **base,
                    **_fact(
                        "review",
                        actual_airport=landing["actual_airport"],
                        delay_min=None,
                        reasons=[REASON_CANCELLED_BUT_LANDED],
                        landing_count=1,
                    ),
                }
            )
            continue

        if landing["actual_airport"] != plan["destination"]:
            # 备降：记录实际机场，不计算原目的地延误。
            facts.append(
                {
                    **base,
                    **_fact(
                        "diverted",
                        actual_airport=landing["actual_airport"],
                        delay_min=None,
                        reasons=None,
                        landing_count=1,
                    ),
                }
            )
            continue

        delay = max(0, landing["actual_arr_min"] - plan["sched_arr_min"])
        facts.append(
            {
                **base,
                **_fact(
                    "arrived",
                    actual_airport=landing["actual_airport"],
                    delay_min=delay,
                    reasons=None,
                    landing_count=1,
                ),
            }
        )

    # 孤儿落地：落地清单里有、计划清单里没有的航班。
    for flight_no, hits in landings.items():
        if flight_no in planned:
            continue
        sample = hits[0]
        facts.append(
            {
                "plan_date": plan_date,
                "flight_no": flight_no,
                "sched_airport": None,
                "plan_version": plan_ver,
                "landing_d0_ver": d0_ver,
                "landing_d1_ver": d1_ver,
                **_fact(
                    "review",
                    actual_airport=sample["actual_airport"],
                    delay_min=None,
                    reasons=[REASON_ORPHAN],
                    landing_count=len(hits),
                ),
            }
        )

    for fact in facts:
        db.upsert_fact(conn, fact)
    return {"plan_date": plan_date, "complete": True, "facts": len(facts)}


def _fact(
    fact_type: str,
    *,
    actual_airport: str | None,
    delay_min: int | None,
    reasons: list[str] | None,
    landing_count: int,
) -> dict[str, Any]:
    return {
        "fact_type": fact_type,
        "actual_airport": actual_airport,
        "delay_min": delay_min,
        "review_reasons": reasons,
        "landing_count": landing_count,
    }


def _multi_reasons(plan_status: str) -> list[str]:
    reasons = [REASON_MULTIPLE]
    if plan_status == "cancelled":
        reasons.append(REASON_CANCELLED_BUT_LANDED)
    return reasons


def get_report(plan_date: str, db_file: str | None = None) -> dict[str, Any]:
    """查询某日结论；缺清单时返回缺失项，不返回事实。"""
    conn = db.connect(db_file)
    try:
        plan_ver = db.get_version(conn, "plan", plan_date)
        d0_ver = db.get_version(conn, "landing", plan_date)
        d1_date = add_days(plan_date, 1)
        d1_ver = db.get_version(conn, "landing", d1_date)

        missing: list[str] = []
        if plan_ver is None:
            missing.append(f"plan:{plan_date}")
        if d0_ver is None:
            missing.append(f"landing:{plan_date}")
        if d1_ver is None:
            missing.append(f"landing:{d1_date}")

        rows = conn.execute(
            "SELECT * FROM arrival_facts WHERE plan_date=? "
            "ORDER BY flight_no",
            (plan_date,),
        ).fetchall()
        facts = [_fact_to_output(r) for r in rows]
        return {
            "plan_date": plan_date,
            "status": "complete" if not missing else "incomplete",
            "missing_sources": missing,
            "source_versions": {
                "plan": plan_ver,
                f"landing_{plan_date}": d0_ver,
                f"landing_{d1_date}": d1_ver,
            },
            "facts": facts,
        }
    finally:
        conn.close()


def _fact_to_output(row) -> dict[str, Any]:
    import json

    reasons = json.loads(row["review_reasons"]) if row["review_reasons"] else None
    return {
        "flight_no": row["flight_no"],
        "fact_type": row["fact_type"],
        "sched_airport": row["sched_airport"],
        "actual_airport": row["actual_airport"],
        "delay_min": row["delay_min"],
        "landing_count": row["landing_count"],
        "review_reasons": reasons,
        "review_text": [REASON_TEXT[r] for r in reasons] if reasons else None,
        "source_versions": {
            "plan": row["plan_version"],
            "landing_d0": row["landing_d0_ver"],
            "landing_d1": row["landing_d1_ver"],
        },
    }


def list_sources(db_file: str | None = None) -> dict[str, list[dict[str, Any]]]:
    conn = db.connect(db_file)
    try:
        out: dict[str, list[dict[str, Any]]] = {"plan": [], "landing": []}
        for kind in ("plan", "landing"):
            out[kind] = [
                dict(r)
                for r in conn.execute(
                    "SELECT kind, file_date, version, uploaded_at "
                    "FROM source_versions WHERE kind=? ORDER BY file_date",
                    (kind,),
                ).fetchall()
            ]
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 训练样本：按截点回溯取数
# ---------------------------------------------------------------------------
#
# 两个截点（均以 UTC 零点为界）：
#   plan    计划截点 = 计划起飞日 D 的 UTC 零点。取“当日 UTC 零点前接收的末版”
#           计划清单。
#   landing 落地截点 = D+3 的 UTC 零点。D 与 D+1 两份落地清单各取“截点前接收
#           的末版”。
#
# “接收”以开始入库的 UTC 时刻为准；只有成功入库的版本才算数。落地截点前
# 不供数；到点后若仍有截点前开始、尚未提交的入库，就等它们处理完再取样，
# 否则同一次取样会随并发时序漂移。缺清单时指出缺哪一份，不产出样本。

SAMPLE_STATUS_OK = "ok"
SAMPLE_STATUS_PENDING = "pending"
SAMPLE_STATUS_INCOMPLETE = "incomplete"
SAMPLE_STATUS_UNTRACEABLE = "untraceable"

CUTOFF_PLAN = "plan"
CUTOFF_LANDING = "landing"

# 截点前开始的入库最多等待的秒数（测试可注入更短的值）。
INGEST_WAIT_SECONDS = 30.0
INGEST_POLL_SECONDS = 0.05

_CUTOFF_OFFSET_DAYS = {CUTOFF_PLAN: 0, CUTOFF_LANDING: 3}


def _sample_cutoff_ts(plan_date: str, kind: str) -> _dt.datetime:
    """计划截点 = D 的 UTC 零点；落地截点 = D+3 的 UTC 零点。"""
    base = config.cutoff_day_utc(plan_date)
    return base + _dt.timedelta(days=_CUTOFF_OFFSET_DAYS[kind])


def _version_pick(
    conn,
    kind: str,
    file_date: str,
    cutoff_ts: _dt.datetime,
) -> dict[str, Any]:
    """在截点时刻按历史留存选出该文件的末版。

    只认成功入库（``completed_at`` 非空）且 ``received_at < 截点`` 的版本。
    版号严格递增，故“截点前收到的最晚成功版”等价于其中版号最大者。
    """
    row = conn.execute(
        """
        SELECT version
        FROM ingest_logs
        WHERE kind=? AND file_date=? AND outcome='ok'
          AND received_at < ?
        ORDER BY version DESC
        LIMIT 1
        """,
        (kind, file_date, config.utc_timestamp(cutoff_ts)),
    ).fetchone()
    if row is not None:
        return {"present": True, "version": row["version"]}
    return {"present": False, "version": None}


def _choose_for_cutoff(
    conn,
    plan_date: str,
    cutoff_kind: str,
) -> dict[str, Any]:
    """为某截点确定三份清单（计划 + D/D+1 落地）各自的版本。

    - 截点早于服务启用时刻：不可追溯，不选版。
    - 落地截点未到：``pending``，不供数。
    - 已固化的选版直接复用，截点后的修订无法改变它。
    """
    enabled_raw = db.samples_enabled_at(conn)
    enabled_ts = config.parse_iso_utc(enabled_raw)
    cutoff_ts = _sample_cutoff_ts(plan_date, cutoff_kind)

    if cutoff_ts < enabled_ts:
        return {
            "status": SAMPLE_STATUS_UNTRACEABLE,
            "selections": {},
        }

    now = config.now_utc()
    # 截点未到不能给定论：计划截点前还可能收到新计划，落地截点前不供数。
    if now < cutoff_ts:
        return {"status": SAMPLE_STATUS_PENDING, "selections": {}}

    # 每个截点只负责自己那份清单：计划截点定计划，落地截点定 D/D+1 落地。
    if cutoff_kind == CUTOFF_PLAN:
        targets = [("plan", plan_date)]
    else:
        targets = [("landing", plan_date), ("landing", add_days(plan_date, 1))]

    # 已固化的选择优先：同一 (计划日, 截点类型) 只固化一次。
    frozen = {
        (r["kind"], r["file_date"]): r
        for r in conn.execute(
            "SELECT kind, file_date, version FROM sample_versions "
            "WHERE plan_date=? AND cutoff_kind=?",
            (plan_date, cutoff_kind),
        ).fetchall()
    }

    selections: dict[str, dict[str, Any]] = {}
    for kind, file_date in targets:
        key = f"{kind}:{file_date}"
        hit = frozen.get((kind, file_date))
        if hit is not None:
            selections[key] = {
                "kind": kind,
                "file_date": file_date,
                "present": True,
                "version": hit["version"],
            }
            continue
        pick = _version_pick(conn, kind, file_date, cutoff_ts)
        selections[key] = {
            "kind": kind,
            "file_date": file_date,
            "present": pick["present"],
            "version": pick["version"],
        }
        if pick["present"]:
            conn.execute(
                """
                INSERT OR IGNORE INTO sample_versions
                    (plan_date, cutoff_kind, kind, file_date, version, reason, created_at)
                VALUES (?, ?, ?, ?, ?, 'cutoff', ?)
                """,
                (
                    plan_date,
                    cutoff_kind,
                    kind,
                    file_date,
                    pick["version"],
                    config.utc_timestamp(now),
                ),
            )

    return {"status": SAMPLE_STATUS_OK, "selections": selections}


def _open_ingests_before(
    conn,
    cutoff_ts: _dt.datetime,
    *,
    kind: str | None = None,
    file_dates: list[str] | None = None,
) -> list[dict[str, Any]]:
    """截点前开始、但尚未提交的入库（``outcome='pending'``）。"""
    sql = (
        "SELECT id, kind, file_date, version, received_at FROM ingest_logs "
        "WHERE outcome='pending' AND received_at < ?"
    )
    params: list[Any] = [config.utc_timestamp(cutoff_ts)]
    if kind is not None:
        sql += " AND kind=?"
        params.append(kind)
    if file_dates:
        sql += " AND file_date IN (%s)" % ",".join("?" for _ in file_dates)
        params.extend(file_dates)
    return [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]


def _sample_facts(
    conn,
    plan_date: str,
    plan_version: int,
    d0_version: int,
    d1_version: int,
) -> list[dict[str, Any]]:
    """按选定的三个历史版号还原当时的计划与落地，产出正样本。

    只保留：计划状态为正常、D/D+1 两份清单中恰有一次落地、落地机场与当时
    计划目的地一致。其余（取消、缺落地、多次落地、备降）不生成样本。
    """
    plan_rows = conn.execute(
        "SELECT flight_no, destination, sched_arr_min, status "
        "FROM plan_entry_versions WHERE plan_date=? AND version=? ORDER BY flight_no",
        (plan_date, plan_version),
    ).fetchall()
    landing_rows = conn.execute(
        "SELECT flight_no, actual_airport, actual_arr_min "
        "FROM landing_entry_versions WHERE plan_date=? AND ("
        "  (landing_date=? AND version=?) OR (landing_date=? AND version=?)"
        ")",
        (
            plan_date,
            plan_date,
            d0_version,
            add_days(plan_date, 1),
            d1_version,
        ),
    ).fetchall()

    landings: dict[str, list[Any]] = {}
    for lr in landing_rows:
        landings.setdefault(lr["flight_no"], []).append(lr)

    samples: list[dict[str, Any]] = []
    for plan in plan_rows:
        if plan["status"] != "normal":
            continue
        hits = landings.get(plan["flight_no"], [])
        if len(hits) != 1:
            continue
        landing = hits[0]
        if landing["actual_airport"] != plan["destination"]:
            continue
        samples.append(
            {
                "flight_no": plan["flight_no"],
                "plan_status": plan["status"],
                "sched_airport": plan["destination"],
                "sched_arr_min": plan["sched_arr_min"],
                "actual_airport": landing["actual_airport"],
                "actual_arr_min": landing["actual_arr_min"],
                # 提前到达记零；延误可能跨午夜（次日分钟直接减当日分钟）。
                "delay_min": max(
                    0, landing["actual_arr_min"] - plan["sched_arr_min"]
                ),
                "source_versions": {
                    "plan": plan_version,
                    "landing_d0": d0_version,
                    "landing_d1": d1_version,
                },
            }
        )
    return samples


def get_training_samples(
    plan_date: str,
    db_file: str | None = None,
    *,
    wait_seconds: float = INGEST_WAIT_SECONDS,
) -> dict[str, Any]:
    """按两个截点为某计划起飞日回溯训练样本。

    返回结构：
    - ``status``：``ok`` / ``pending``（落地截点未到，或截点前的入库仍未
      完成）/ ``incomplete``（缺清单）/ ``untraceable``（该截点早于服务启用，
      不能复原当时可见的版本）。
    - 缺清单时 ``missing_sources`` 指出缺哪一份。
    - ``selections`` 给出三份清单各自选中的源版号（缺清单时 version 为 null）。
    """
    plan_cutoff_ts = _sample_cutoff_ts(plan_date, CUTOFF_PLAN)
    landing_cutoff_ts = _sample_cutoff_ts(plan_date, CUTOFF_LANDING)

    # 等待期间不能持有写锁，否则“入库完成”本身也被锁挡住，永远等不到。
    # 只等待截点前开始的入库；截止时间到仍未完成的，照实返回 pending。
    waited: list[int] = []
    deadline = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(
        seconds=max(0.0, wait_seconds)
    )
    while True:
        # 入库登记发生在写锁之外，因此“已开始、等锁”的请求也能被看到。
        conn = db.connect(db_file)
        try:
            result = _decide_samples(
                conn, plan_date, plan_cutoff_ts, landing_cutoff_ts, waited
            )
        finally:
            conn.close()
        if result is not None:
            return result
        if _dt.datetime.now(_dt.timezone.utc) >= deadline:
            conn = db.connect(db_file)
            try:
                return _decide_samples(
                    conn,
                    plan_date,
                    plan_cutoff_ts,
                    landing_cutoff_ts,
                    waited,
                    allow_unfinished=True,
                )
            finally:
                conn.close()
        threading.Event().wait(INGEST_POLL_SECONDS)


def _decide_samples(
    conn,
    plan_date: str,
    plan_cutoff_ts: _dt.datetime,
    landing_cutoff_ts: _dt.datetime,
    waited: list[int],
    *,
    allow_unfinished: bool = False,
):
    """在写锁内完成判定。

    仍有截点前开始、未完成的入库时：默认返回 None 继续等待；``allow_unfinished``
    为真时直接报 ``pending``。两种情况都不固化选版，避免把半程状态写死。
    """
    with _WRITE_LOCK:
        leftover = [
            r["id"]
            for r in _open_ingests_before_by_cutoff(
                conn, plan_date, plan_cutoff_ts, landing_cutoff_ts
            )
        ]
        for ingest_id in leftover:
            if ingest_id not in waited:
                waited.append(ingest_id)
        if leftover:
            if not allow_unfinished:
                return None
            return {
                "plan_date": plan_date,
                "status": SAMPLE_STATUS_PENDING,
                "missing_sources": [],
                "unfinished_ingests": leftover,
                "cutoffs": _cutoff_output(plan_cutoff_ts, landing_cutoff_ts),
                "selections": {},
                "waited_for_ingests": waited,
                "samples": [],
            }

        plan_pick = _choose_for_cutoff(conn, plan_date, CUTOFF_PLAN)
        landing_pick = _choose_for_cutoff(conn, plan_date, CUTOFF_LANDING)

        if (
            plan_pick["status"] == SAMPLE_STATUS_UNTRACEABLE
            or landing_pick["status"] == SAMPLE_STATUS_UNTRACEABLE
        ):
            return _sample_error(
                plan_date,
                SAMPLE_STATUS_UNTRACEABLE,
                plan_cutoff_ts,
                landing_cutoff_ts,
                plan_pick,
                landing_pick,
                waited,
                [],
            )

        if (
            plan_pick["status"] == SAMPLE_STATUS_PENDING
            or landing_pick["status"] == SAMPLE_STATUS_PENDING
        ):
            return _sample_error(
                plan_date,
                SAMPLE_STATUS_PENDING,
                plan_cutoff_ts,
                landing_cutoff_ts,
                plan_pick,
                landing_pick,
                waited,
                [],
            )

        # 三份清单必须齐全才供数。
        selections = {**plan_pick["selections"], **landing_pick["selections"]}
        missing = [
            f"{sel['kind']}:{sel['file_date']}"
            for sel in selections.values()
            if not sel["present"]
        ]
        base = {
            "plan_date": plan_date,
            "cutoffs": _cutoff_output(plan_cutoff_ts, landing_cutoff_ts),
            "selections": selections,
            "waited_for_ingests": waited,
            "unfinished_ingests": [],
        }
        if missing:
            return {
                **base,
                "status": SAMPLE_STATUS_INCOMPLETE,
                "missing_sources": missing,
                "samples": [],
            }

        plan_sel = selections[f"plan:{plan_date}"]
        d0_sel = selections[f"landing:{plan_date}"]
        d1_sel = selections[f"landing:{add_days(plan_date, 1)}"]
        samples = _sample_facts(
            conn,
            plan_date,
            plan_sel["version"],
            d0_sel["version"],
            d1_sel["version"],
        )
        return {
            **base,
            "status": SAMPLE_STATUS_OK,
            "missing_sources": [],
            "samples": samples,
        }


def _open_ingests_before_by_cutoff(
    conn,
    plan_date: str,
    plan_cutoff_ts: _dt.datetime,
    landing_cutoff_ts: _dt.datetime,
) -> list[dict[str, Any]]:
    """仍未提交、且接收时刻早于**已到**截点的入库。

    未到截点的范围不参与等待：那些入库本来就还没资格算数，等到它们也无意义。
    """
    now = config.now_utc()
    found: list[dict[str, Any]] = []
    if now >= plan_cutoff_ts:
        found += _open_ingests_before(
            conn,
            plan_cutoff_ts,
            kind="plan",
            file_dates=[plan_date],
        )
    if now >= landing_cutoff_ts:
        found += _open_ingests_before(
            conn,
            landing_cutoff_ts,
            kind="landing",
            file_dates=[plan_date, add_days(plan_date, 1)],
        )
    return found


def _cutoff_output(
    plan_cutoff_ts: _dt.datetime,
    landing_cutoff_ts: _dt.datetime,
) -> dict[str, str]:
    return {
        "plan": config.utc_timestamp(plan_cutoff_ts),
        "landing": config.utc_timestamp(landing_cutoff_ts),
    }


def _sample_error(
    plan_date: str,
    status: str,
    plan_cutoff_ts: _dt.datetime,
    landing_cutoff_ts: _dt.datetime,
    plan_pick: dict[str, Any],
    landing_pick: dict[str, Any] | None,
    waited: list[int],
    missing: list[str],
) -> dict[str, Any]:
    return {
        "plan_date": plan_date,
        "status": status,
        "missing_sources": missing,
        "cutoffs": _cutoff_output(plan_cutoff_ts, landing_cutoff_ts),
        "selections": {
            **(plan_pick.get("selections") or {}),
            **((landing_pick or {}).get("selections") or {}),
        },
        "waited_for_ingests": waited,
        "unfinished_ingests": [],
        "samples": [],
    }


def repair_on_startup(db_file: str | None = None) -> dict[str, Any]:
    """启动自愈：对每个有计划清单的日期按当前源版号重算。

    正常运行下结论与源在同一事务内提交，本步骤只是幂等兜底，保证重启后
    不会留下任何混版结论。
    """
    with _WRITE_LOCK:
        conn = db.connect(db_file)
        try:
            plan_dates = db.list_plan_dates(conn)
            repaired: list[dict[str, Any]] = []
            for plan_date in plan_dates:
                with db.immediate_tx(conn):
                    repaired.append(recompute_facts(conn, plan_date))
            return {"checked_dates": plan_dates, "results": repaired}
        finally:
            conn.close()
