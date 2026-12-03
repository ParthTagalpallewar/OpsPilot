"""Values shared by the investigation store, worker, and API."""

from enum import StrEnum


class JobState(StrEnum):
    """State of a worker job in investigation_jobs."""

    READY = "ready"
    RUNNING = "running"
    RETRYABLE = "retryable"
    CANCEL_REQUESTED = "cancel_requested"
    COMPLETED = "completed"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"


class InvestigationStatus(StrEnum):
    """State of an investigation in investigation_runs and the API."""

    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    CANCEL_REQUESTED = "cancel_requested"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProgressStage(StrEnum):
    """Step recorded in a run_events entry."""

    CLAIM = "claim"
    PLAN = "plan"
    MODEL_PLAN = "model_plan"
    METRICS = "metrics"
    TRACES = "traces"
    LOGS = "logs"
    CHANGES = "changes"
    MODEL_REFINE = "model_refine"
    CORRELATE = "correlate"
    SYNTHESIS = "synthesis"
    GUARDRAIL = "guardrail"
    REPORT = "report"
    RETRY_WAIT = "retry_wait"
    WORKER = "worker"
    CANCEL = "cancel"
