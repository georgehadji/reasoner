"""
Reasoner - Domain Events for Event Sourcing

All events are immutable (frozen dataclasses) and represent
something that happened in the domain.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any


class PipelineEventType(str, Enum):
    """Pipeline lifecycle and method events."""
    PIPELINE_STARTED = "pipeline_started"
    PHASE_STARTED = "phase_started"
    PHASE_COMPLETED = "phase_completed"
    PHASE_FAILED = "phase_failed"
    PHASE_QUALITY_CHECKED = "phase_quality_checked"
    PHASE_RETRIED = "phase_retried"
    PIPELINE_COMPLETED = "pipeline_completed"
    PIPELINE_FAILED = "pipeline_failed"
    PIPELINE_CANCELLED = "pipeline_cancelled"
    PERSPECTIVE_GENERATED = "perspective_generated"
    CANDIDATE_SCORED = "candidate_scored"
    STRESS_TEST_COMPLETED = "stress_test_completed"
    RETRY_ATTEMPTED = "retry_attempted"
    CONTEXT_FETCHED = "context_fetched"
    CONTEXT_VETTED = "context_vetted"
    SOURCE_ADDED = "source_added"
    PREMISES_AUDITED = "premises_audited"
    ERROR_OCCURRED = "error_occurred"
    LLM_GENERATION_COMPLETED = "llm_generation_completed"
    RESEARCH_STEP_EMITTED = "research_step_emitted"
    RESEARCH_CITATIONS_READY = "research_citations_ready"
    CODE_EXECUTION_REQUESTED = "code_execution_requested"
    CODE_EXECUTION_COMPLETED = "code_execution_completed"
    CODE_EXECUTION_REJECTED = "code_execution_rejected"
    HARNESS_MUTATION_PROPOSED = "harness_mutation_proposed"
    HARNESS_MUTATION_EVALUATED = "harness_mutation_evaluated"
    HARNESS_MUTATION_PROMOTED = "harness_mutation_promoted"


class WidgetEventType(str, Enum):
    """Widget lifecycle events."""
    WIDGET_DETECTED = "widget_detected"
    WIDGET_EXECUTED = "widget_executed"
    WIDGET_FAILED = "widget_failed"


class MemoryEventType(str, Enum):
    """Neuro memory events."""
    MEMORY_STORED = "memory_stored"
    MEMORY_RECALLED = "memory_recalled"


class SaaSEventType(str, Enum):
    """SaaS / billing events."""
    USER_REGISTERED = "user_registered"
    USER_LOGGED_IN = "user_logged_in"
    SUBSCRIPTION_CREATED = "subscription_created"
    SUBSCRIPTION_UPDATED = "subscription_updated"
    SUBSCRIPTION_CANCELLED = "subscription_cancelled"
    QUOTA_EXCEEDED = "quota_exceeded"
    QUOTA_RESET = "quota_reset"
    QUERY_LOGGED = "query_logged"
    PAYMENT_FAILED = "payment_failed"
    PAYMENT_SUCCEEDED = "payment_succeeded"
    WEBHOOK_PROCESSING_FAILED = "webhook_processing_failed"
    SPEND_CAP_EXCEEDED = "spend_cap_exceeded"


# Union type for backward compatibility
_AllEventType = PipelineEventType | WidgetEventType | MemoryEventType | SaaSEventType

# Old import path still resolves
EventType = PipelineEventType

# For consumers that need to handle all types:
ALL_EVENT_TYPES: dict[str, _AllEventType] = {
    e.value: e for e in (
        list(PipelineEventType) + list(WidgetEventType) +
        list(MemoryEventType) + list(SaaSEventType)
    )
}


@dataclass(frozen=True)
class DomainEvent:
    """
    Base class for all domain events.
    
    All events are immutable and contain:
    - event_id: Unique identifier
    - event_type: Type of event
    - timestamp: When it happened
    - aggregate_id: ID of the aggregate this event belongs to
    - version: Event version for optimistic concurrency
    """
    event_id: str
    event_type: _AllEventType
    timestamp: float
    aggregate_id: str
    version: int
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_critical(self) -> bool:
        """Determines if the event is critical for business logic or state consistency."""
        return self.event_type in (
            PipelineEventType.PIPELINE_STARTED,
            PipelineEventType.PHASE_STARTED,
            PipelineEventType.PHASE_COMPLETED,
            PipelineEventType.PHASE_FAILED,
            PipelineEventType.PIPELINE_COMPLETED,
            PipelineEventType.PIPELINE_FAILED,
            PipelineEventType.PIPELINE_CANCELLED,
            SaaSEventType.PAYMENT_SUCCEEDED,
            SaaSEventType.PAYMENT_FAILED,
            SaaSEventType.SUBSCRIPTION_CREATED,
            SaaSEventType.SUBSCRIPTION_UPDATED,
            SaaSEventType.SUBSCRIPTION_CANCELLED,
            SaaSEventType.WEBHOOK_PROCESSING_FAILED,
            SaaSEventType.SPEND_CAP_EXCEEDED,
            PipelineEventType.ERROR_OCCURRED,
            PipelineEventType.CODE_EXECUTION_REQUESTED,
            PipelineEventType.CODE_EXECUTION_COMPLETED,
            PipelineEventType.CODE_EXECUTION_REJECTED,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize event to dictionary for storage."""
        from dataclasses import asdict
        return {
            **asdict(self),
            'event_type': self.event_type.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DomainEvent:
        """Deserialize event from dictionary."""
        return cls(**data)


# ─────────────────────────────────────────────────────────────────────
# PIPELINE EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PipelineStarted(DomainEvent):
    """Pipeline execution started."""
    problem: str = ""
    preset: str = ""
    method: str = ""
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PhaseStarted(DomainEvent):
    """Phase execution started."""
    phase_name: str = ""
    # Ordering key, and a float because flows insert half-steps (2.5, 3.5).
    # Both runners pass it; without the field they raised TypeError, which
    # EventEmissionService caught and reported as a degradation on every phase.
    phase_number: float = 0.0
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PhaseCompleted(DomainEvent):
    """Phase execution completed successfully."""
    phase_name: str = ""
    result: Any = None
    tokens: dict[str, int] = field(default_factory=dict)
    model_used: str = ""
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class PhaseFailed(DomainEvent):
    """Phase execution failed."""
    phase_name: str = ""
    error: str = ""
    retry_count: int = 0
    # Whether the failure ends the run. A critical phase, an unretryable error
    # and a run-fatal one (empty credits, rejected key) all stop it; a
    # non-critical phase failing lets the run synthesise over the gap.
    is_fatal: bool = False


@dataclass(frozen=True)
class PhaseQualityChecked(DomainEvent):
    """A phase's output was scored by the quality monitor."""
    phase_name: str = ""
    score: float | None = None  # None: checked, not graded (see quality.criteria)
    passed: bool = False
    reason: str = ""


@dataclass(frozen=True)
class PhaseRetried(DomainEvent):
    """A phase is being re-run because its output failed the quality gate.

    Distinct from RETRY_ATTEMPTED, which covers transport-level retries against
    a provider. This one is about the answer, not the connection.
    """
    phase_name: str = ""
    attempt: int = 0
    reason: str = ""


@dataclass(frozen=True)
class PipelineCompleted(DomainEvent):
    """Pipeline execution completed successfully."""
    solution: dict[str, Any] = field(default_factory=dict)
    total_tokens: dict[str, int] = field(default_factory=dict)
    total_duration_seconds: float = 0.0
    phases_completed: int = 0


@dataclass(frozen=True)
class PipelineFailed(DomainEvent):
    """Pipeline execution failed."""
    error: str = ""
    phase_at_failure: str = ""
    phases_completed: int = 0


@dataclass(frozen=True)
class PipelineCancelled(DomainEvent):
    """The run was stopped from outside: the user pressed stop, the client hung
    up, or the absolute timeout fired. Not a failure of the run itself.

    Before this event existed both were stored as PIPELINE_FAILED with a
    "cancelled:" / "client_disconnected:" prefix on `error`; the aggregate still
    reads those prefixes as cancelled when it replays an old stream.
    """
    reason: str = ""
    phase_at_cancel: str = ""
    phases_completed: int = 0


@dataclass(frozen=True)
class LLMGenerationCompleted(DomainEvent):
    """LLM generation completed for a specific phase/role."""
    model_name: str = ""
    system_prompt: str = ""
    user_prompt: str = ""
    raw_response: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    duration_seconds: float = 0.0
    pipeline_id: str = ""  # Redundant but useful for tracing
    phase_name: str = ""  # Redundant but useful for tracing


# ─────────────────────────────────────────────────────────────────────
# CONTEXT EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ContextFetched(DomainEvent):
    """Context fetched from external source."""
    source_type: str = ""
    query: str = ""
    result_count: int = 0


@dataclass(frozen=True)
class ContextVetted(DomainEvent):
    """Context vetting completed."""
    sources_vetted: int = 0
    flags: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class SourceAdded(DomainEvent):
    """New source added to context."""
    url: str = ""
    title: str = ""
    source_type: str = ""
    relevance_score: float = 0.0


@dataclass(frozen=True)
class PremisesAudited(DomainEvent):
    """W2 premise audit (docs/plans/sycophancy-mitigation.md) completed for Phase 1.

    Counts, not content — the premise text itself lives on the decomposition
    payload already carried in phase output; this event is what lets a
    replayed PipelineAggregate answer "how many premises did this run take on
    trust?" without re-deriving it from the raw assumptions list.
    """
    total: int = 0
    user_origin: int = 0
    load_bearing: int = 0
    unverifiable_by_search: int = 0


@dataclass(frozen=True)
class ResearchStepEmitted(DomainEvent):
    """Single iteration progress event from PrismResearcher loop."""
    step_type: str = ""       # "searching" | "reasoning" | "reading"
    queries: tuple[str, ...] = field(default_factory=tuple)
    plan: str = ""
    urls: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ResearchCitationsReady(DomainEvent):
    """Emitted once when PrismResearcher completes and citations are stored."""
    citation_count: int = 0


# ─────────────────────────────────────────────────────────────────────
# METHOD-SPECIFIC EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PerspectiveGenerated(DomainEvent):
    """Perspective solution generated."""
    perspective_type: str = ""
    model_used: str = ""
    confidence: float = 0.0


@dataclass(frozen=True)
class CandidateScored(DomainEvent):
    """Candidate solution scored."""
    candidate_id: str = ""
    scores: dict[str, float] = field(default_factory=dict)
    total_score: float = 0.0
    flags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StressTestCompleted(DomainEvent):
    """Stress test completed for a candidate."""
    candidate_id: str = ""
    scenario: str = ""
    survival_rate: float = 0.0
    failure_mode: str = ""


@dataclass(frozen=True)
class CodeExecutionRequested(DomainEvent):
    """A code execution attempt was dispatched to the configured executor.

    Emitted before the executor runs so the audit trail records the attempt
    even if the process hangs or the host is killed before completion."""
    phase_name: str = ""
    language: str = "python"


@dataclass(frozen=True)
class CodeExecutionCompleted(DomainEvent):
    """A code execution ran to completion (success or runtime failure)."""
    phase_name: str = ""
    exit_code: int = -1
    success: bool = False
    duration_ms: int = 0
    policy_version: str = ""


@dataclass(frozen=True)
class CodeExecutionRejected(DomainEvent):
    """A code execution attempt was refused before/without running —
    AST guard rejection, disabled sandbox, or an unhealthy isolation
    boundary. Never contains code or output, only the reason."""
    phase_name: str = ""
    blocked_reason: str = ""


# ─────────────────────────────────────────────────────────────────────
# WIDGET EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class WidgetDetected(DomainEvent):
    """Widget auto-detected from query."""
    widget_type: str = ""
    trigger_pattern: str = ""
    confidence: float = 0.0


@dataclass(frozen=True)
class WidgetExecuted(DomainEvent):
    """Widget executed successfully."""
    widget_type: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class WidgetFailed(DomainEvent):
    """Widget execution failed."""
    widget_type: str = ""
    error: str = ""


# ─────────────────────────────────────────────────────────────────────
# MEMORY EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class MemoryStored(DomainEvent):
    """Memory stored in Neuro system."""
    session_id: str = ""
    entry_id: int = 0
    compressed: bool = False


@dataclass(frozen=True)
class MemoryRecalled(DomainEvent):
    """Memory recalled from Neuro system."""
    query: str = ""
    chunks_found: int = 0
    latency_ms: float = 0.0


# ─────────────────────────────────────────────────────────────────────
# ERROR EVENTS
# ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ErrorOccurred(DomainEvent):
    """Error occurred during execution."""
    error_type: str = ""
    error_message: str = ""
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetryAttempted(DomainEvent):
    """Retry attempt for failed operation."""
    operation: str = ""
    attempt: int = 0
    max_retries: int = 0
    delay_seconds: float = 0.0


# ─────────────────────────────────────────────────────────────────────
# EVENT FACTORY
# ─────────────────────────────────────────────────────────────────────

import time
import uuid


def make_event(
    event_type: _AllEventType,
    aggregate_id: str,
    version: int,
    **kwargs: Any
) -> DomainEvent:
    """
    Factory function to create domain events.
    
    Automatically sets:
    - event_id: UUID
    - timestamp: Current time
    """
    event_class = EVENT_CLASSES.get(event_type, DomainEvent)

    return event_class(
        event_id=str(uuid.uuid4()),
        event_type=event_type,
        timestamp=time.time(),
        aggregate_id=aggregate_id,
        version=version,
        **kwargs
    )


# Split registries for type-safe subscriptions
PIPELINE_EVENT_CLASSES: dict[PipelineEventType, type[DomainEvent]] = {
    PipelineEventType.PIPELINE_STARTED: PipelineStarted,
    PipelineEventType.PHASE_STARTED: PhaseStarted,
    PipelineEventType.PHASE_COMPLETED: PhaseCompleted,
    PipelineEventType.PHASE_FAILED: PhaseFailed,
    PipelineEventType.PHASE_QUALITY_CHECKED: PhaseQualityChecked,
    PipelineEventType.PHASE_RETRIED: PhaseRetried,
    PipelineEventType.PIPELINE_COMPLETED: PipelineCompleted,
    PipelineEventType.PIPELINE_FAILED: PipelineFailed,
    PipelineEventType.PIPELINE_CANCELLED: PipelineCancelled,
    PipelineEventType.CONTEXT_FETCHED: ContextFetched,
    PipelineEventType.CONTEXT_VETTED: ContextVetted,
    PipelineEventType.SOURCE_ADDED: SourceAdded,
    PipelineEventType.PREMISES_AUDITED: PremisesAudited,
    PipelineEventType.PERSPECTIVE_GENERATED: PerspectiveGenerated,
    PipelineEventType.CANDIDATE_SCORED: CandidateScored,
    PipelineEventType.STRESS_TEST_COMPLETED: StressTestCompleted,
    PipelineEventType.ERROR_OCCURRED: ErrorOccurred,
    PipelineEventType.RETRY_ATTEMPTED: RetryAttempted,
    PipelineEventType.LLM_GENERATION_COMPLETED: LLMGenerationCompleted,
    PipelineEventType.RESEARCH_STEP_EMITTED: ResearchStepEmitted,
    PipelineEventType.RESEARCH_CITATIONS_READY: ResearchCitationsReady,
    PipelineEventType.CODE_EXECUTION_REQUESTED: CodeExecutionRequested,
    PipelineEventType.CODE_EXECUTION_COMPLETED: CodeExecutionCompleted,
    PipelineEventType.CODE_EXECUTION_REJECTED: CodeExecutionRejected,
    PipelineEventType.HARNESS_MUTATION_PROPOSED: DomainEvent,
    PipelineEventType.HARNESS_MUTATION_EVALUATED: DomainEvent,
    PipelineEventType.HARNESS_MUTATION_PROMOTED: DomainEvent,
}

WIDGET_EVENT_CLASSES: dict[WidgetEventType, type[DomainEvent]] = {
    WidgetEventType.WIDGET_DETECTED: WidgetDetected,
    WidgetEventType.WIDGET_EXECUTED: WidgetExecuted,
    WidgetEventType.WIDGET_FAILED: WidgetFailed,
}

MEMORY_EVENT_CLASSES: dict[MemoryEventType, type[DomainEvent]] = {
    MemoryEventType.MEMORY_STORED: MemoryStored,
    MemoryEventType.MEMORY_RECALLED: MemoryRecalled,
}

SAAS_EVENT_CLASSES: dict[SaaSEventType, type[DomainEvent]] = {
    SaaSEventType.USER_REGISTERED: DomainEvent,
    SaaSEventType.USER_LOGGED_IN: DomainEvent,
    SaaSEventType.SUBSCRIPTION_CREATED: DomainEvent,
    SaaSEventType.SUBSCRIPTION_UPDATED: DomainEvent,
    SaaSEventType.SUBSCRIPTION_CANCELLED: DomainEvent,
    SaaSEventType.QUOTA_EXCEEDED: DomainEvent,
    SaaSEventType.QUOTA_RESET: DomainEvent,
    SaaSEventType.QUERY_LOGGED: DomainEvent,
    SaaSEventType.PAYMENT_FAILED: DomainEvent,
    SaaSEventType.PAYMENT_SUCCEEDED: DomainEvent,
    SaaSEventType.WEBHOOK_PROCESSING_FAILED: DomainEvent,
    SaaSEventType.SPEND_CAP_EXCEEDED: DomainEvent,
}

# Shorthand backward compat
# Built by iteration rather than ** unpacking: dict is invariant in its key
# type, so unpacking dict[PipelineEventType, ...] into a dict keyed by the
# wider _AllEventType union does not type-check.
EVENT_CLASSES: dict[_AllEventType, type[DomainEvent]] = {
    event_type: event_cls
    for group in (
        PIPELINE_EVENT_CLASSES,
        WIDGET_EVENT_CLASSES,
        MEMORY_EVENT_CLASSES,
        SAAS_EVENT_CLASSES,
    )
    for event_type, event_cls in group.items()
}


_SET_BY_MAKE_EVENT = frozenset({"event_id", "event_type", "timestamp", "aggregate_id", "version"})


def event_from_payload(
    event_type: _AllEventType, aggregate_id: str, version: int, payload: dict[str, Any]
) -> DomainEvent:
    """Rebuild a stored event, dropping payload keys its class no longer declares.

    A field renamed or removed after the event was written made make_event raise
    TypeError, which failed replay of the whole aggregate. Every subclass field
    has a default, so a dropped key leaves that field at its default.
    """
    known = {f.name for f in fields(EVENT_CLASSES.get(event_type, DomainEvent))}
    kept = {k: v for k, v in payload.items() if k in known and k not in _SET_BY_MAKE_EVENT}
    return make_event(event_type, aggregate_id=aggregate_id, version=version, **kept)
