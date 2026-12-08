"""Immutable reporting settings and unified question+feedback export rows."""

from dataclasses import dataclass
from datetime import datetime

from assistant_rh_api.core.models.configuration import JsonValue


@dataclass(frozen=True, slots=True)
class ReportingSettings:
    grist_questions_sync_enabled: bool
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class QuestionExportRow:
    ts: datetime | None
    turn_id: str
    session_id: str
    turn_index: int | None
    user_group: str
    selected_ministry: str
    question: str
    answer: str
    theme: str
    rag_version: str
    chunk_selection_mode: str
    dist_after_rerank: JsonValue
    total_time_ms: int | None
    feedback_id: int | None
    feedback_ts: datetime | None
    feedback_stars: int | None
    feedback_helpful: bool | None
    feedback_reasons_positive: str
    feedback_reasons_negative: str
    feedback_comment: str
    feedback_beta_scope: str
    feedback_error_category: str
    feedback_ai_reason: str


@dataclass(frozen=True, slots=True)
class QuestionExportPage:
    rows: tuple[QuestionExportRow, ...]
    truncated: bool = False
