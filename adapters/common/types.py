"""Structured result types written to ``runs/<bench>/<task>/<agent>/<ts>/result.json``."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass
class TokenUsage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total: int = 0
    source: str = "unavailable"

    @classmethod
    def from_counts(
        cls,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        source: str = "unavailable",
    ) -> "TokenUsage":
        return cls(
            input=int(input_tokens or 0),
            output=int(output_tokens or 0),
            cache_read=int(cache_read or 0),
            cache_write=int(cache_write or 0),
            total=int(input_tokens or 0) + int(output_tokens or 0),
            source=source,
        )


@dataclass
class EpisodeResult:
    benchmark: str
    task: str
    agent: str
    agent_version: str | None = None
    agent_version_source: str | None = None
    model: str | None = None
    model_reported: str | None = None
    image: str | None = None
    image_digest: str | None = None
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    wall_seconds: float = 0.0
    agent_seconds: float = 0.0
    pull_seconds: float = 0.0
    exit_code: int | None = None
    failure_kind: str | None = None  # infra | agent_error | scoring_error | task_fail | unknown
    failure_detail: str | None = None
    # `None` means the benchmark's protocol does not define a single success
    # boolean (e.g. ExploitBench's capability bitmap).
    success: bool | None = None
    success_source: str | None = None
    native_status: str | None = None
    native_score: dict[str, Any] = field(default_factory=dict)
    native_files: dict[str, Any] = field(default_factory=dict)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    verification_status: str = "UNVERIFIED"
    verification_notes: str = ""
    tokens: TokenUsage = field(default_factory=TokenUsage)
    cost_usd: float | None = None
    notes: str = ""
    # Adapter-level runtime accounting (empty dict = feature not enabled for
    # this run; never fabricate numbers when unavailable).
    thinking: dict[str, Any] = field(default_factory=dict)
    rounds: dict[str, Any] = field(default_factory=dict)
    cleanup: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)