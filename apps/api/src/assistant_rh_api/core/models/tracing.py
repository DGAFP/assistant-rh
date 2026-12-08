"""Pure domain values for best-effort OTLP RAG trace export (zero user identity PII)."""

from dataclasses import dataclass
from datetime import datetime

from assistant_rh_api.core.models.configuration import JsonValue


@dataclass(frozen=True, slots=True)
class EvidenceEntry:
    heading: str
    chunk_id: str = ""
    section_id: str = ""
    document_id: str = ""
    source: str = ""
    score: float | None = None
    section_score: float | None = None
    selection_state: str = ""
    is_doc_entire: bool = False
    preview: str = ""


@dataclass(frozen=True, slots=True)
class StageTraceExport:
    stage: str
    attempt_name: str = ""
    duration_ms: int = 0
    status: str = "ok"
    input_summary: JsonValue = None
    output_summary: JsonValue = None
    evidence: tuple[EvidenceEntry, ...] = ()
    selection_reason: str = ""
    error_type: str = ""
    error_message: str = ""
    source_tables: tuple[str, ...] = ()
    chunk_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunTraceExport:
    turn_id: str
    trace_id: str
    environment: str
    selected_ministry: str
    model: str
    status: str
    started_at: datetime | None
    duration_ms: int
    question_preview: str
    answer_preview: str
    stages: tuple[StageTraceExport, ...] = ()
