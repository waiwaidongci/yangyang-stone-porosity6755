"""残签瓶片交班接口的请求/响应结构。"""
import re
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ID_PATTERN = r"^[A-Za-z0-9._-]{1,48}$"
_ID_RE = re.compile(_ID_PATTERN)


def _validate_ids(values: list[str]) -> list[str]:
    cleaned = []
    for value in values:
        item = value.strip()
        if not _ID_RE.match(item):
            raise ValueError(f"片号格式不合法: {value!r}")
        cleaned.append(item)
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("同一事件内片号不得重复。")
    return cleaned


class BottleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=_ID_PATTERN)
    measured: float = Field(ge=-1000, le=1000)  # 瓶上实测值（孔隙率量级）


class SliceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=_ID_PATTERN)
    estimate: float = Field(ge=-1000, le=1000)  # 获批堆叠模型估值


class _EventConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    event_id: str | None = Field(default=None, min_length=1, max_length=96,
                                 pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    confirmed_at: datetime | None = None
    seq: int | None = Field(default=None, ge=1, le=10**9)
    note: str | None = Field(default=None, max_length=300)


class RecognitionInput(_EventConfirm):
    bottle_id: str = Field(min_length=1, max_length=48, pattern=_ID_PATTERN)
    candidates: list[str] = Field(min_length=1, max_length=64)

    @field_validator("candidates")
    @classmethod
    def _check_candidates(cls, value: list[str]) -> list[str]:
        return _validate_ids(value)


class SignOffInput(_EventConfirm):
    slice_ids: list[str] = Field(min_length=1, max_length=64)

    @field_validator("slice_ids")
    @classmethod
    def _check_slice_ids(cls, value: list[str]) -> list[str]:
        return _validate_ids(value)


class BottleBagCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    threshold: float = Field(default=3.5, ge=0.01, le=100)
    bottles: list[BottleInput] = Field(min_length=1, max_length=24)
    slices: list[SliceInput] = Field(min_length=1, max_length=24)
    labels: dict[str, list[str]] = Field(default_factory=dict)
    description: str | None = Field(default=None, max_length=500)


class BottleBagItem(BaseModel):
    id: UUID
    name: str
    threshold: float
    status: str
    version: int = 0
    selected_count: int = 0
    created_at: datetime
    updated_at: datetime


class BottleBagDetail(BottleBagItem):
    description: str | None = None
    bottles: list[dict[str, Any]]
    slices: list[dict[str, Any]]
    labels: dict[str, list[str]]
    handoff: dict[str, Any]
