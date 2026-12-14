"""Request/response models for runs (SPEC 8.4). Validation lives here."""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from saferun import limits
from saferun.sandbox.files import UnsafePathError, validate_relative_path

SESSION_FIXED_FIELDS = frozenset({"memory_mb", "cpus", "pids", "network"})


class InputFile(BaseModel):
    """A file placed in /workspace before the code runs."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="Relative path, e.g. 'data.csv' or 'inputs/a.json'.")
    content_b64: str = Field(description="File content, base64-encoded.")

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str) -> str:
        try:
            validate_relative_path(v)
        except UnsafePathError as exc:
            raise ValueError(str(exc)) from None
        if v == limits.MAIN_FILE:
            raise ValueError("'main.py' is reserved for the submitted code")
        return v


class RunCreate(BaseModel):
    """Body of ``POST /v1/runs``."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "language": "python",
                "code": "import pandas as pd\nprint(pd.read_csv('data.csv').describe())",
                "files": [{"path": "data.csv", "content_b64": "YSxiCjEsMgo="}],
                "timeout_s": 10,
                "wait": True,
            }
        },
    )

    language: Literal["python"] = "python"
    code: str = Field(min_length=1, description="Python source. Save result files to out/.")
    files: list[InputFile] = Field(default_factory=list, max_length=limits.INPUT_FILES_MAX_COUNT)
    timeout_s: int = Field(
        limits.TIMEOUT_S_DEFAULT, ge=limits.TIMEOUT_S_MIN, le=limits.TIMEOUT_S_MAX
    )
    memory_mb: int = Field(
        limits.MEMORY_MB_DEFAULT, ge=limits.MEMORY_MB_MIN, le=limits.MEMORY_MB_MAX
    )
    cpus: float = Field(limits.CPUS_DEFAULT, ge=limits.CPUS_MIN, le=limits.CPUS_MAX)
    pids: int = Field(limits.PIDS_DEFAULT, ge=limits.PIDS_MIN, le=limits.PIDS_MAX)
    network: Literal["none", "allowlist"] = "none"
    session_id: uuid.UUID | None = None
    wait: bool = Field(False, description="Wait for the result (up to timeout_s + 15 s).")

    _decoded: dict[str, bytes] = PrivateAttr(default_factory=dict)

    @field_validator("code")
    @classmethod
    def _check_code(cls, v: str) -> str:
        if len(v.encode("utf-8")) > limits.CODE_MAX_BYTES:
            raise ValueError(f"code is larger than {limits.CODE_MAX_BYTES // 1024} KB")
        if "\x00" in v:
            raise ValueError("code must not contain NUL characters")
        return v

    @field_validator("cpus")
    @classmethod
    def _round_cpus(cls, v: float) -> float:
        return round(v, 2)  # stored as NUMERIC(4,2)

    @model_validator(mode="after")
    def _check_files_and_session(self) -> RunCreate:
        total = 0
        decoded: dict[str, bytes] = {}
        for f in self.files:
            if f.path in decoded:
                raise ValueError(f"duplicate file path: {f.path}")
            try:
                content = base64.b64decode(f.content_b64, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError(f"file {f.path}: content_b64 is not valid base64") from None
            total += len(content)
            if total > limits.INPUT_FILES_MAX_BYTES:
                raise ValueError(
                    f"input files exceed {limits.INPUT_FILES_MAX_BYTES // limits.MiB} MB in total"
                )
            decoded[f.path] = content
        self._decoded = decoded

        if self.session_id is not None:
            fixed = SESSION_FIXED_FIELDS & self.model_fields_set
            if fixed:
                raise ValueError(
                    f"{sorted(fixed)} are fixed when the session is created; "
                    "omit them for session runs"
                )
        return self

    @property
    def decoded_files(self) -> dict[str, bytes]:
        """Input files as path -> bytes (decoded once during validation)."""
        return self._decoded

    @property
    def is_default_profile(self) -> bool:
        """True if a warm-pool sandbox (default limits, no network) can serve this run."""
        return (
            self.session_id is None
            and self.network == "none"
            and self.memory_mb == limits.MEMORY_MB_DEFAULT
            and self.cpus == limits.CPUS_DEFAULT
            and self.pids == limits.PIDS_DEFAULT
        )


class OutputFileOut(BaseModel):
    path: str
    size_bytes: int
    sha256: str


class TimingsOut(BaseModel):
    queue_wait: int | None = None
    sandbox_start: int | None = None
    exec: int | None = None
    total: int | None = None


class RunOut(BaseModel):
    """Full representation of a run (``GET /v1/runs/{id}``)."""

    run_id: uuid.UUID
    status: str
    exit_code: int | None
    stdout: str | None
    stderr: str | None
    output_truncated: bool
    output_files: list[OutputFileOut]
    timings_ms: TimingsOut
    start_kind: str | None
    runtime: str
    network: str
    session_id: uuid.UUID | None
    error_reason: str | None
    attempt: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunAccepted(BaseModel):
    """Returned with 202 while a run is queued or running."""

    run_id: uuid.UUID
    status: str
