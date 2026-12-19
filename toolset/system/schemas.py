"""Shared strict-field schemas and bounded executor limits."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SystemArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PathArgs(SystemArgs):
    path: str = Field(min_length=1, description="Absolute path, ~/path, or path relative to executor working_dir")


class PageArgs(SystemArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)


Collision = Literal["error", "skip", "rename", "overwrite"]


class SystemLimits(SystemArgs):
    max_read_bytes: int = Field(default=1_048_576, ge=1)
    max_write_bytes: int = Field(default=67_108_864, ge=1)
    max_entries: int = Field(default=10_000, ge=1)
    max_output_bytes: int = Field(default=1_048_576, ge=1024)
    max_archive_bytes: int = Field(default=1_073_741_824, ge=1)
    max_archive_members: int = Field(default=10_000, ge=1)
    max_timeout: float = Field(default=300, gt=0, le=86400)
