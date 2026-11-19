"""训练样本按截点回溯取数的端到端测试。

测试用 ``config.now_utc`` 与 ``services.upload_*`` 的 ``received_at`` 注入
可控时钟，复现“截点前/后接收”的全部时序。
"""

from __future__ import annotations

import datetime as _dt

import pytest

from app import config, db, services
from app.csv_parser import parse_landing_csv, parse_plan_csv
from tests.conftest import csv_bytes, upload

D = "2026-11-18"
D1 = "2026-11-19"

PLAN_V1 = """航班号,目的地,计划到达UTC分钟,状态
CA101,PEK,600,正常
CA102,PVG,660,正常
CA103,CAN,720,取消
CA104,SZX,780,正常
CA105,CTU,840,正常
CA106,HGH,900,正常
CA107,KMG,960,正常
CA108,XIY,1000,正常
CA109,TSN,1010,正常
"""

# 计划截点前接收的末版：CA108 目的地改为 XIA。
PLAN_V2 = """航班号,目的地,计划到达UTC分钟,状态
CA101,PEK,600,正常
CA102,PVG,660,正常
CA103,CAN,720,取消
CA104,SZX,780,正常
CA105,CTU,840,正常
CA106,HGH,900,正常
CA107,KMG,960,正常
CA108,XIA,1000,正常
CA109,TSN,1010,正常
"""

LAND_D0_V1 = """计划起飞日,航班号,实际机场,实际到达UTC分钟
2026-11-18,CA101,PEK,590
2026-11-18,CA102,PVG,700
2026-11-18,CA103,CAN,730
2026-11-18,CA105,CTU,850
2026-11-18,CA106,SZX,910
2026-11-18,CA999,PEK,1000
"""

# 生效的 D0 落地末版：补 CA107（当日落地），删掉 CA106。
LAND_D0_V2 = """计划起飞日,航班号,实际机场,实际到达UTC分钟
2026-11-18,CA101,PEK,590
2026-11-18,CA102,PVG,700
2026-11-18,CA103,CAN,730
2026-11-18,CA105,CTU,850
2026-11-18,CA107,KMG,980
2026-11-18,CA999,PEK,1000
"""

# CA108 只有 D1 落地（跨午夜）；机场 XIA 与截点版计划一致。
LAND_D1_V1 = """计划起飞日,航班号,实际机场,实际到达UTC分钟
2026-11-18,CA104,SZX,1500
2026-11-18,CA108,XIA,1490
"""

# 截点后才接收的 D1 落地版：CA108 备降 PVG，且 CA104 延误变大。
LAND_D1_REVISED = """计划起飞日,航班号,实际机场,实际到达UTC分钟
2026-11-18,CA104,SZX,1600
2026-11-18,CA108,PVG,1490
"""


def utc(raw: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(raw).replace(tzinfo=_dt.timezone.utc)


@pytest.fixture()
def clock(client, monkeypatch):
    """可拨动的服务时钟；默认停在落地截点之后。

    同时把“启用时刻”钉在测试数据之前——启用时刻在首次建库时取“当前时间”，
    client 夹具已按真实时钟建过库，这里改库内值以保证截点可追溯。
    """
    monkeypatch.setattr(config, "now_utc", lambda: utc("2026-11-21T12:00:00"))
    _set_enabled_at("2026-11-16T00:00:00")

    state = {"now": utc("2026-11-21T12:00:00")}

    def set_now(raw: str) -> None:
        state["now"] = utc(raw)

    # 每次拨钟都同步库内启用时刻，避免真实建库时间参与判定。
    monkeypatch.setattr(config, "now_utc", lambda: state["now"])
    _set_enabled_at("2026-11-16T00:00:00")
    return set_now


def _set_enabled_at(raw: str) -> None:
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE app_meta SET value=? WHERE key='samples_enabled_at'",
            (config.utc_timestamp(utc(raw)),),
        )
    finally:
        conn.close()


def _plan(version: int, text: str, received: str) -> None:
    services.upload_plan(
        D, version, parse_plan_csv(csv_bytes(text)), received_at=utc(received)
    )


def _land(date: str, version: int, text: str, received: str) -> None:
    services.upload_landing(
        date,
        version,
        parse_landing_csv(csv_bytes(text), date),
        received_at=utc(received),
    )


def _seed(client, clock) -> None:
    # 计划：v1 在计划日零点前，v2 也在零点前（23:59），v3 在零点后。
    _plan(1, PLAN_V1, "2026-11-17T09:00:00")
    _plan(2, PLAN_V2, "2026-11-17T23:59:00")
    _plan(3, PLAN_V2, "2026-11-18T06:00:00")
    # D0 落地：v1 在截点前，v2 也在截点前；v3 在截点之后。
    _land(D, 1, LAND_D0_V1, "2026-11-19T08:00:00")
    _land(D, 2, LAND_D0_V2, "2026-11-20T23:59:00")
    _land(D, 3, LAND_D0_V1, "2026-11-21T00:00:01")
    # D1 落地：v1 在截点前，v2 在截点后（备降改写）。
    _land(D1, 1, LAND_D1_V1, "2026-11-20T09:00:00")
    _land(D1, 2, LAND_D1_REVISED, "2026-11-21T03:00:00")


def _samples(report: dict) -> dict:
    return {s["flight_no"]: s for s in report["samples"]}


def test_samples_pick_last_versions_received_before_cutoffs(client, clock):
    _seed(client, clock)
    rep = client.get(f"/api/samples/{D}").json()

    assert rep["status"] == "ok"
    assert rep["cutoffs"] == {
        "plan": "2026-11-18T00:00:00.000000Z",
        "landing": "2026-11-21T00:00:00.000000Z",
    }
    # 计划取零点前末版 v2，D0 落地取截点前末版 v2，D1 取截点前末版 v1。
    assert {k: v["version"] for k, v in rep["selections"].items()} == {
        f"plan:{D}": 2,
        f"landing:{D}": 2,
        f"landing:{D1}": 1,
    }

    s = _samples(rep)
    # 提前到达记零。
    assert s["CA101"]["delay_min"] == 0
    # 跨午夜：1500 - 780 = 720。
    assert s["CA104"]["delay_min"] == 720
    # 跨午夜的“当时计划”：v2 把目的地改为 XIY，v1 落地 XIY 与之一致 -> 入样。
    # 后用 v3 计划（不存在）也不会影响，因为截点前末版就是 v2。
    assert s["CA108"]["sched_airport"] == "XIA"
    # 每条样本带三个源版号：计划 v2、D0 落地 v2、D1 落地 v1。
    assert s["CA104"]["source_versions"] == {
        "plan": 2,
        "landing_d0": 2,
        "landing_d1": 1,
    }


def test_only_normal_single_landing_same_airport_becomes_sample(client, clock):
    _seed(client, clock)
    s = _samples(client.get(f"/api/samples/{D}").json())
    assert set(s) == {"CA101", "CA102", "CA104", "CA105", "CA107", "CA108"}
    # 取消的航班不产样本。
    assert "CA103" not in s
    # 备降（CA106 -> SZX，计划 HGH）不产样本。
    assert "CA106" not in s
    # 计划有但两份清单都没有落地：不产样本。
    assert "CA109" not in s
    # 孤儿落地（CA999）不产样本。
    assert "CA999" not in s


def test_cutoff_after_revision_does_not_change_selected_versions(client, clock):
    _seed(client, clock)
    first = client.get(f"/api/samples/{D}").json()
    assert first["status"] == "ok"

    # 截点之后继续修订：D0 落地下一次大改，样本仍须复现首次选出的版本。
    _land(D, 4, "计划起飞日,航班号,实际机场,实际到达UTC分钟\n", "2026-11-21T05:00:00")
    _plan(4, "航班号,目的地,计划到达UTC分钟,状态\nCA101,PEK,600,正常\n", "2026-11-21T05:00:00")

    again = client.get(f"/api/samples/{D}").json()
    assert again["selections"] == first["selections"]
    assert again["samples"] == first["samples"]

    # 日报仍照常随最新版更新，与样本互不影响。
    report = client.get(f"/api/reports/{D}").json()
    assert report["source_versions"]["plan"] == 4
    assert report["source_versions"][f"landing_{D}"] == 4


def test_samples_survive_restart(client, clock, tmp_path):
    _seed(client, clock)
    before = client.get(f"/api/samples/{D}").json()
    assert before["status"] == "ok"

    # 重启：重新 init_db（触发启动自愈），再取仍一致。
    from app import db as db_mod

    db_mod.init_db()
    services.repair_on_startup()
    after = client.get(f"/api/samples/{D}").json()
    assert after == before


def test_landing_cutoff_not_reached_yet_is_pending(client, clock):
    _seed(client, clock)
    clock("2026-11-20T23:59:59")
    rep = client.get(f"/api/samples/{D}").json()
    assert rep["status"] == "pending"
    assert rep["samples"] == []

    # 到点即供数。
    clock("2026-11-21T00:00:00")
    rep = client.get(f"/api/samples/{D}").json()
    assert rep["status"] == "ok"
    assert rep["samples"]


def test_missing_sources_are_named(client, clock, tmp_path, monkeypatch):
    _seed(client, clock)
    # 换一个全新库：只放计划与 D0 落地，D1 落地在截点前从未收到。
    monkeypatch.setenv("AIRPORT_DB_PATH", str(tmp_path / "missing.db"))
    db.init_db()
    _set_enabled_at("2026-11-16T00:00:00")
    services.upload_plan(
        D, 1, parse_plan_csv(csv_bytes(PLAN_V1)), received_at=utc("2026-11-17T09:00:00")
    )
    services.upload_landing(
        D,
        1,
        parse_landing_csv(csv_bytes(LAND_D0_V1), D),
        received_at=utc("2026-11-19T08:00:00"),
    )
    rep = services.get_training_samples(D)
    assert rep["status"] == "incomplete"
    assert rep["missing_sources"] == [f"landing:{D1}"]
    assert rep["samples"] == []


def test_untraceable_cutoff_before_enablement(client, clock, tmp_path, monkeypatch):
    # 新库：启用时刻固定为“现在”，更早的截点不可追溯。
    monkeypatch.setenv("AIRPORT_DB_PATH", str(tmp_path / "late.db"))
    monkeypatch.setenv("AIRPORT_SAMPLES_ENABLED_AT", "2026-11-21T00:00:00Z")
    from app import db as db_mod

    db_mod.init_db()
    services.upload_plan(D, 1, parse_plan_csv(csv_bytes(PLAN_V1)), received_at=utc("2026-11-17T09:00:00"))
    services.upload_landing(
        D, 1, parse_landing_csv(csv_bytes(LAND_D0_V1), D), received_at=utc("2026-11-19T08:00:00")
    )
    services.upload_landing(
        D1, 1, parse_landing_csv(csv_bytes(LAND_D1_V1), D1), received_at=utc("2026-11-20T08:00:00")
    )
    rep = services.get_training_samples(D)
    assert rep["status"] == "untraceable"
    assert rep["samples"] == []


def test_pre_enablement_lists_are_usable_for_later_cutoffs(client, clock, tmp_path, monkeypatch):
    """启用时现存清单可作为启用后截点的基线（旧库只留当前版）。"""
    monkeypatch.setenv("AIRPORT_DB_PATH", str(tmp_path / "bootstrap.db"))
    monkeypatch.setenv("AIRPORT_SAMPLES_ENABLED_AT", "2026-11-17T00:00:00Z")
    from app import db as db_mod

    db_mod.init_db()
    # 模拟“启用前就已入库”的既有数据：直接写当前版表，不带历史/入库记录。
    conn = db_mod.connect()
    conn.execute(
        "INSERT INTO source_versions (kind, file_date, version, uploaded_at) "
        "VALUES ('plan', ?, 7, '2026-11-17T00:00:00.000000Z')",
        (D,),
    )
    conn.execute(
        "INSERT INTO plan_entries (plan_date, version, flight_no, destination, "
        "sched_arr_min, status) VALUES (?, 7, 'CA101', 'PEK', 600, 'normal')",
        (D,),
    )
    conn.execute(
        "INSERT INTO source_versions (kind, file_date, version, uploaded_at) "
        "VALUES ('landing', ?, 8, '2026-11-19T00:00:00.000000Z')",
        (D,),
    )
    conn.execute(
        "INSERT INTO landing_entries (landing_date, plan_date, version, flight_no, "
        "actual_airport, actual_arr_min) VALUES (?, ?, 8, 'CA101', 'PEK', 620)",
        (D, D),
    )
    conn.execute(
        "INSERT INTO source_versions (kind, file_date, version, uploaded_at) "
        "VALUES ('landing', ?, 9, '2026-11-20T00:00:00.000000Z')",
        (D1,),
    )
    # 模拟“升级后首次启动”：允许补登再跑一次。
    conn.execute(
        "UPDATE app_meta SET value='0' WHERE key='samples_bootstrap_done'"
    )
    conn.close()

    db_mod.init_db()  # 二次初始化触发历史补登（幂等）。
    rep = services.get_training_samples(D)
    assert rep["status"] == "ok"
    assert {k: v["version"] for k, v in rep["selections"].items()} == {
        f"plan:{D}": 7,
        f"landing:{D}": 8,
        f"landing:{D1}": 9,
    }
    # D1 落地清单为空：CA101 仅当日一次落地，正常入样，延误 20 分钟。
    assert rep["samples"] == [
        {
            "flight_no": "CA101",
            "plan_status": "normal",
            "sched_airport": "PEK",
            "sched_arr_min": 600,
            "actual_airport": "PEK",
            "actual_arr_min": 620,
            "delay_min": 20,
            "source_versions": {"plan": 7, "landing_d0": 8, "landing_d1": 9},
        }
    ]


def test_waits_for_ingest_started_before_cutoff(client, clock, monkeypatch):
    """到点时仍有截点前开始的入库：等其完成后再取样，并把它算进去。"""
    import threading

    _seed(client, clock)
    # 直接在库里插入一条“截点前开始、仍在处理”的 D0 落地入库 v5，
    # 其历史数据已在另一个线程里补齐（模拟耗时的提交）。
    received = "2026-11-20T23:59:30"
    conn = db.connect()
    ingest_id = db.insert_ingest_start(conn, "landing", D, 5, received)
    conn.close()

    finished = threading.Event()

    def finish_ingest():
        c = db.connect()
        try:
            c.executemany(
                "INSERT INTO landing_entry_versions (landing_date, plan_date, version, "
                "flight_no, actual_airport, actual_arr_min) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (D, D, 5, "CA101", "PEK", 555),
                    (D, D, 5, "CA102", "PVG", 700),
                    (D, D, 5, "CA103", "CAN", 730),
                    (D, D, 5, "CA105", "CTU", 850),
                    (D, D, 5, "CA107", "KMG", 980),
                ],
            )
            db.complete_ingest(c, ingest_id, "2026-11-21T00:00:02.000000Z")
        finally:
            c.close()
        finished.set()

    worker = threading.Thread(target=finish_ingest)
    monkeypatch.setattr(services, "INGEST_POLL_SECONDS", 0.01)
    worker.start()
    try:
        rep = services.get_training_samples(D, wait_seconds=5)
    finally:
        worker.join()

    assert finished.is_set()
    assert rep["status"] == "ok"
    assert ingest_id in rep["waited_for_ingests"]
    # 截点前开始的 v5 被算作末版：CA101 落地 555 -> 提前到达记 0。
    assert rep["selections"][f"landing:{D}"]["version"] == 5
    assert _samples(rep)["CA101"] == {
        "flight_no": "CA101",
        "plan_status": "normal",
        "sched_airport": "PEK",
        "sched_arr_min": 600,
        "actual_airport": "PEK",
        "actual_arr_min": 555,
        "delay_min": 0,
        "source_versions": {"plan": 2, "landing_d0": 5, "landing_d1": 1},
    }


def test_rejected_or_late_ingest_never_counts(client, clock, tmp_path, monkeypatch):
    """被拒入库与截点后开始的入库都不参与选版。"""
    # 换全新库，先从“启用前既有数据”补登一份成功入库 v10，再让清理后的
    # 同名版本被拒：被拒者绝不能顶替成功版本入样。
    monkeypatch.setenv("AIRPORT_DB_PATH", str(tmp_path / "reject.db"))
    db.init_db()
    _set_enabled_at("2026-11-16T00:00:00")
    _plan(10, PLAN_V1, "2026-11-17T09:00:00")
    _plan(11, PLAN_V2, "2026-11-17T23:59:00")
    _land(D, 10, LAND_D0_V1, "2026-11-19T08:00:00")
    _land(D1, 10, LAND_D1_V1, "2026-11-20T09:00:00")

    # 截点后开始的版本不得入选。
    _land(D, 12, LAND_D0_V2, "2026-11-21T00:00:01")
    # 接收在截点前、但被版号检查拒绝的版本同样不得入选。
    with pytest.raises(services.VersionConflictError):
        _plan(5, PLAN_V1, "2026-11-17T12:00:00")

    rep = services.get_training_samples(D)
    assert rep["status"] == "ok"
    assert rep["selections"][f"plan:{D}"]["version"] == 11
    assert rep["selections"][f"landing:{D}"]["version"] == 10
    assert rep["selections"][f"landing:{D1}"]["version"] == 10

    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT outcome FROM ingest_logs WHERE kind='plan' AND version=5"
        ).fetchone()
    finally:
        conn.close()
    assert row["outcome"] == "rejected"


def test_sample_delay_uses_plan_at_cutoff_not_current(client, clock):
    """延误按“当时的计划”计算，而不是按现在的最新计划。"""
    _seed(client, clock)
    # 截点后把计划到达时间推迟到 700：样本仍按截点版 v2 的 660 计算。
    revised = PLAN_V2.replace("CA102,PVG,660,正常", "CA102,PVG,900,正常")
    _plan(5, revised, "2026-11-21T04:00:00")

    rep = client.get(f"/api/samples/{D}").json()
    assert _samples(rep)["CA102"]["sched_arr_min"] == 660
    assert _samples(rep)["CA102"]["delay_min"] == 40


def test_upload_endpoint_records_received_at(client):
    """上传接口默认以当前 UTC 时刻记录接收时间。"""
    r = upload(client, "plans", D, 1, csv_bytes(PLAN_V1))
    assert r.status_code == 200
    body = r.json()
    assert body["received_at"].endswith("Z")

    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT received_at, completed_at, outcome FROM ingest_logs "
            "WHERE kind='plan' AND file_date=? AND version=1",
            (D,),
        ).fetchone()
    finally:
        conn.close()
    assert row["outcome"] == "ok"
    assert row["received_at"] == body["received_at"]
    assert row["completed_at"] is not None


def test_conflict_is_logged_as_rejected(client, clock):
    _seed(client, clock)
    r = upload(client, "plans", D, 2, csv_bytes(PLAN_V1))
    assert r.status_code == 409
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT outcome, completed_at FROM ingest_logs "
            "WHERE kind='plan' AND file_date=? AND version=2 ORDER BY id DESC",
            (D,),
        ).fetchone()
    finally:
        conn.close()
    assert row["outcome"] == "rejected"
    assert row["completed_at"] is None


def test_malformed_date_rejected(client):
    assert client.get("/api/samples/2026-13-01").status_code == 400
