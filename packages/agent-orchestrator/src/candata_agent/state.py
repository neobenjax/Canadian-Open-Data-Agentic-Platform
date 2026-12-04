"""Typed Pydantic v2 AgentState schema for LangGraph 0.2+ multi-agent orchestration.

Provides state channels for multi-agent messages, supervisor query plans, exact DuckDB
SQL mathematical artifacts, Two-Tier Citation Envelopes, OpenTelemetry distributed trace
lineage, and Human-in-the-Loop interruption payloads.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from candata_mcp.citation import CitationEnvelope


class MessageRole(StrEnum):
    """Roles for multi-agent conversation messages."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class AgentMessage(BaseModel):
    """Structured message exchanged between supervisor, analyst, and verifier agents."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:12]}")
    role: MessageRole
    content: str
    name: str | None = None
    tool_calls: tuple[dict[str, Any], ...] = Field(default_factory=tuple)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


def add_messages(
    existing: Sequence[AgentMessage],
    incoming: Sequence[AgentMessage] | AgentMessage,
) -> tuple[AgentMessage, ...]:
    """Append-only message channel reducer with ID-based deduplication and replacement."""
    indexed: dict[str, AgentMessage] = {m.id: m for m in existing}
    new_items = (incoming,) if isinstance(incoming, AgentMessage) else incoming
    for item in new_items:
        indexed[item.id] = item
    return tuple(indexed.values())


class StepStatus(StrEnum):
    """Lifecycle status for a supervisor plan step."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class PlanStep(BaseModel):
    """Deterministic step created by the Query Planner node."""

    model_config = ConfigDict(frozen=True)

    step_id: int
    description: str
    assigned_agent: str
    status: StepStatus = StepStatus.PENDING
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    result_summary: str | None = None
    error: str | None = None


class QueryPlan(BaseModel):
    """Supervisor decomposition plan for multi-agent execution."""

    model_config = ConfigDict(frozen=True)

    plan_id: str = Field(default_factory=lambda: f"plan_{uuid.uuid4().hex[:8]}")
    objective: str
    steps: tuple[PlanStep, ...] = Field(default_factory=tuple)
    active_step_id: int | None = None
    completed: bool = False


class SQLArtifact(BaseModel):
    """Deterministic SQL calculation output produced by the Data Analyst agent."""

    model_config = ConfigDict(frozen=True)

    artifact_id: str = Field(default_factory=lambda: f"sql_{uuid.uuid4().hex[:8]}")
    source_series_id: str
    sql_query: str
    row_count: int
    rows: tuple[dict[str, Any], ...] = Field(default_factory=tuple)
    citation: CitationEnvelope | None = None
    citations: tuple[CitationEnvelope, ...] = Field(default_factory=tuple)
    warnings: tuple[str, ...] = Field(default_factory=tuple)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="before")
    @classmethod
    def _sync_citations_and_data(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d: dict[str, Any] = dict(cast(dict[Any, Any], data))
            if "data" in d and "rows" not in d:
                raw_data: Any = d.pop("data")
                d["rows"] = tuple(cast(Sequence[Any], raw_data)) if raw_data is not None else ()
            cits: Any = d.get("citations")
            cit: Any = d.get("citation")
            if cits:
                cits_tuple: tuple[Any, ...] = tuple(cast(Sequence[Any], cits))
                d["citations"] = cits_tuple
                if cit is None and len(cits_tuple) > 0:
                    d["citation"] = cits_tuple[0]
            elif cit is not None:
                d["citations"] = (cit,)
            return d
        return data

    @property
    def data(self) -> list[dict[str, Any]]:
        return list(self.rows)

    def __iter__(self) -> Any:
        return iter((list(self.rows), self.sql_query))

    def __getitem__(self, idx: int | slice) -> Any:
        return (list(self.rows), self.sql_query)[idx]

    def __len__(self) -> int:
        return 2


def merge_citations(
    existing: Sequence[CitationEnvelope],
    incoming: Sequence[CitationEnvelope] | CitationEnvelope,
) -> tuple[CitationEnvelope, ...]:
    """Deterministic deduplication reducer matching on Core Verification Tuple.

    Prevents duplicate citations when multiple agents cite the same official table,
    vector ID, and reference period.
    """
    merged: dict[tuple[str, str, str | None], CitationEnvelope] = {}
    for cit in existing:
        key = (cit.core.table_id, cit.core.vector_id, cit.core.reference_period)
        merged[key] = cit
    inc_list = (incoming,) if isinstance(incoming, CitationEnvelope) else incoming
    for cit in inc_list:
        key = (cit.core.table_id, cit.core.vector_id, cit.core.reference_period)
        merged[key] = cit
    return tuple(merged.values())


def add_warnings(
    existing: Sequence[str],
    incoming: Sequence[str] | str,
) -> tuple[str, ...]:
    """Append-only warnings reducer with deduplication."""
    inc = (incoming,) if isinstance(incoming, str) else tuple(incoming)
    return tuple(dict.fromkeys((*existing, *inc)))


class InterruptType(StrEnum):
    """Categorization for Human-in-the-Loop interruptions."""

    AMBIGUOUS_MEMBER = "ambiguous_member"
    CONFIDENTIALITY_SUPPRESSED = "confidentiality_suppressed"
    POLICY_EXCEPTION = "policy_exception"
    USER_CONFIRMATION = "user_confirmation"


class HITLInterrupt(BaseModel):
    """Human-in-the-Loop breakpoint payload when statistical ambiguities arise."""

    model_config = ConfigDict(frozen=True)

    interrupt_id: str = Field(default_factory=lambda: f"hitl_{uuid.uuid4().hex[:8]}")
    interrupt_type: InterruptType
    reason: str
    details: dict[str, Any] = Field(default_factory=dict)
    suggested_options: tuple[str, ...] = Field(default_factory=tuple)
    resolved: bool = False
    resolution: str | None = None
    resolved_at: datetime | None = None


class TraceContext(BaseModel):
    """Distributed tracing context carrier matching W3C TraceContext standards."""

    model_config = ConfigDict(frozen=True)

    traceparent: str | None = None
    tracestate: str | None = None
    span_id: str | None = None
    parent_span_id: str | None = None


class TokenBudget(BaseModel):
    """Token consumption and context-window monitoring per sub-agent run.

    Under Anthropic prompt caching, ``usage.input_tokens`` counts only uncached prompt
    tokens; cache writes (``cache_creation_input_tokens``) and cache reads
    (``cache_read_input_tokens``) are reported separately and stored in
    ``cache_creation_tokens_used`` and ``cache_read_tokens_used``.

    Accordingly, ``total_tokens_used`` (``prompt_tokens_used + completion_tokens_used``)
    tracks billed-equivalent uncached input + output tokens rather than total raw tokens
    processed. ``max_budget`` and ``remaining_tokens`` intentionally stay on this
    billed-equivalent basis so cached prompt reuse does not exhaust the budget; use
    ``raw_input_tokens_processed`` and ``raw_tokens_processed`` for total raw token volume.

    Note that excluding cache writes (~1.25x base input, 5-min TTL) means the budget
    (and ``TokenPricing.cost`` / ``candata.cost_usd``) understates real spend when
    cache writes are large; cache reads (~0.1x base input) are minor to exclude.
    """

    model_config = ConfigDict(frozen=True)

    max_budget: int = Field(
        default=128000,
        ge=1,
        description="Maximum billed-equivalent token budget (uncached input + output).",
    )
    prompt_tokens_used: int = Field(
        default=0,
        ge=0,
        description="Cumulative uncached prompt tokens (excludes cache writes and cache reads).",
    )
    completion_tokens_used: int = Field(
        default=0,
        ge=0,
        description="Cumulative completion/output tokens.",
    )
    total_tokens_used: int = Field(
        default=0,
        ge=0,
        description=(
            "Billed-equivalent tokens used (prompt_tokens_used + completion_tokens_used); "
            "excludes cache_creation_tokens_used and cache_read_tokens_used."
        ),
    )
    cache_creation_tokens_used: int = Field(
        default=0,
        ge=0,
        description="Cumulative prompt tokens written into the Anthropic prompt cache.",
    )
    cache_read_tokens_used: int = Field(
        default=0,
        ge=0,
        description="Cumulative prompt tokens served from the Anthropic prompt cache.",
    )

    @model_validator(mode="after")
    def validate_or_compute_total_tokens(self) -> Self:
        """Keep ``total_tokens_used`` synchronized with uncached prompt + completion counts."""
        computed = self.prompt_tokens_used + self.completion_tokens_used
        if self.total_tokens_used == 0 and computed > 0:
            object.__setattr__(self, "total_tokens_used", computed)
        elif computed > 0 and self.total_tokens_used != computed:
            object.__setattr__(self, "total_tokens_used", computed)
        return self

    @property
    def remaining_tokens(self) -> int:
        """Remaining billed-equivalent budget (``max(0, max_budget - total_tokens_used)``).

        Cache creation and cache read tokens are tracked separately and are not deducted
        from ``max_budget``.
        """
        return max(0, self.max_budget - self.total_tokens_used)

    @property
    def raw_input_tokens_processed(self) -> int:
        """Total raw input tokens processed, including uncached, cache-write, and cache-read."""
        return (
            self.prompt_tokens_used + self.cache_creation_tokens_used + self.cache_read_tokens_used
        )

    @property
    def raw_tokens_processed(self) -> int:
        """Total raw tokens processed (all input tokens including cache, plus completion)."""
        return self.raw_input_tokens_processed + self.completion_tokens_used

    @property
    def cache_savings_rate(self) -> float:
        """Ratio of input tokens served from cache vs total raw input tokens processed."""
        total_input = self.raw_input_tokens_processed
        if total_input == 0:
            return 0.0
        return round(self.cache_read_tokens_used / total_input, 4)


class AgentState(BaseModel):
    """Top-level immutable state container for LangGraph multi-agent execution."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    schema_version: int = Field(
        default=1,
        description="Schema version number for checkpoint migration resilience",
    )
    session_id: str
    thread_id: str
    run_id: str = Field(default_factory=lambda: f"run_{uuid.uuid4().hex[:8]}")

    # Conversation history with append-only reducer
    messages: Annotated[tuple[AgentMessage, ...], add_messages] = Field(default_factory=tuple)

    # Supervisor query planning
    plan: QueryPlan | None = None

    # Analytical SQL executions
    sql_artifacts: tuple[SQLArtifact, ...] = Field(default_factory=tuple)

    # Official citations with deduplication reducer
    citations: Annotated[tuple[CitationEnvelope, ...], merge_citations] = Field(
        default_factory=tuple
    )

    # Warnings emitted by nodes
    warnings: Annotated[tuple[str, ...], add_warnings] = Field(default_factory=tuple)

    # Active HITL breakpoint
    active_interrupt: HITLInterrupt | None = None

    # Citation Verifier report for the latest question (VerificationReport.to_dict())
    verification: dict[str, Any] | None = None

    # Observability & token tracking
    trace_context: TraceContext = Field(default_factory=TraceContext)
    token_budget: TokenBudget = Field(default_factory=TokenBudget)

    # Working memory
    scratchpad: dict[str, Any] = Field(default_factory=dict)
