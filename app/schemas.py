"""响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SourceVersionInfo(BaseModel):
    kind: Literal["plan", "landing"]
    file_date: str
    version: int
    uploaded_at: str


class UploadResponse(BaseModel):
    kind: Literal["plan", "landing"]
    file_date: str
    version: int
    replaced: bool
    row_count: int
    recomputed_dates: list[str]
    received_at: str


class FactOut(BaseModel):
    flight_no: str
    fact_type: Literal["arrived", "cancelled", "diverted", "review"]
    sched_airport: str | None = None
    actual_airport: str | None = None
    delay_min: int | None = None
    landing_count: int
    review_reasons: list[str] | None = None
    review_text: list[str] | None = None
    source_versions: dict[str, int]


class ReportResponse(BaseModel):
    plan_date: str
    status: Literal["complete", "incomplete"]
    missing_sources: list[str]
    source_versions: dict[str, int | None]
    facts: list[FactOut]


class ErrorBody(BaseModel):
    detail: str


class SourcesResponse(BaseModel):
    plan: list[SourceVersionInfo]
    landing: list[SourceVersionInfo]


class RepairResponse(BaseModel):
    checked_dates: list[str]
    results: list[dict] = Field(default_factory=list)


class SourceSelection(BaseModel):
    kind: Literal["plan", "landing"]
    file_date: str
    present: bool
    version: int | None = None


class TrainingSampleOut(BaseModel):
    flight_no: str
    plan_status: Literal["normal"]
    sched_airport: str
    sched_arr_min: int
    actual_airport: str
    actual_arr_min: int
    delay_min: int = Field(ge=0)
    source_versions: dict[str, int]


class SampleCutoffs(BaseModel):
    plan: str
    landing: str


class SamplesResponse(BaseModel):
    plan_date: str
    status: Literal["ok", "pending", "incomplete", "untraceable"]
    missing_sources: list[str] = Field(default_factory=list)
    unfinished_ingests: list[int] = Field(default_factory=list)
    cutoffs: SampleCutoffs
    selections: dict[str, SourceSelection]
    waited_for_ingests: list[int] = Field(default_factory=list)
    samples: list[TrainingSampleOut] = Field(default_factory=list)
