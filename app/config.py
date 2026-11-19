"""运行配置。数据库路径通过环境变量 AIRPORT_DB_PATH 注入，便于测试与容器挂载。"""

from __future__ import annotations

import datetime as _dt
import os
from pathlib import Path


def db_path() -> Path:
    raw = os.environ.get("AIRPORT_DB_PATH", "data/airport.db")
    p = Path(raw)
    # 目录提前创建，保证 SQLite WAL 模式可写旁路线程文件。
    if p.parent and str(p.parent) not in ("", "."):
        p.parent.mkdir(parents=True, exist_ok=True)
    return p


# 单个上传文件大小上限（字节）。
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# UTC 分钟合法区间（单日报文）。
MIN_UTC_MINUTES = 0
MAX_UTC_MINUTES = 24 * 60 - 1


def now_utc() -> _dt.datetime:
    """服务当前 UTC 时刻。

    训练样本以“开始入库”的接收时刻为准，测试可通过 monkeypatch 本函数
    注入可控时钟；生产环境始终使用真实 UTC 时间。
    """
    return _dt.datetime.now(_dt.timezone.utc)


def as_utc(value: _dt.datetime) -> _dt.datetime:
    """把带时区/不带时区的时间统一为 UTC（不带时区按 UTC 解释）。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=_dt.timezone.utc)
    return value.astimezone(_dt.timezone.utc)


def iso_utc(value: _dt.datetime) -> str:
    """固定宽度、可按字符串排序的 UTC 时间戳。"""
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso_utc(value: str) -> _dt.datetime:
    raw = (value or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    return as_utc(_dt.datetime.fromisoformat(raw))


def utc_timestamp(value: _dt.datetime) -> str:
    """固定 6 位微秒、统一 Z 后缀，保证字符串比较与时间比较一致。"""
    return iso_utc(value)


def cutoff_day_utc(iso_date: str) -> _dt.datetime:
    """计划日当天 UTC 零点。

    刻意不用 ``date.fromisoformat`` 之外的时区换算，并逐字段构造 UTC 时刻，
    避免本地时区把“UTC 零点”漂移成别的时刻。
    """
    return _dt.datetime(
        int(iso_date[0:4]),
        int(iso_date[5:7]),
        int(iso_date[8:10]),
        tzinfo=_dt.timezone.utc,
    )


def samples_enabled_at() -> _dt.datetime | None:
    """可选覆盖：训练样本可追溯性启用时刻（UTC）。

    未设置时，取数据库首次初始化的时刻并持久化到 app_meta。
    """
    raw = os.environ.get("AIRPORT_SAMPLES_ENABLED_AT", "").strip()
    if not raw:
        return None
    try:
        return parse_iso_utc(raw)
    except ValueError as exc:
        raise RuntimeError(
            "AIRPORT_SAMPLES_ENABLED_AT 必须是 ISO-8601 UTC 时间，"
            f"实际为 {raw!r}"
        ) from exc
