"""Build bounded, URL-redacted OTLP stage snapshots without mutating DB trace payloads."""

import math
from collections.abc import Mapping, Sequence

from assistant_rh_api.core.models.configuration import ConfigValues, JsonValue
from assistant_rh_api.core.models.context import AggregatedSection, ContextBuildResult, ContextItem, SectionAggregationResult
from assistant_rh_api.core.models.generation import GenerationResult
from assistant_rh_api.core.models.query_processing import QueryProcessing
from assistant_rh_api.core.models.retrieval import RetrievedChunk
from assistant_rh_api.core.models.selection import SelectionResult
from assistant_rh_api.core.models.tracing import EvidenceEntry, StageTraceExport
from assistant_rh_api.core.pipeline.steps.retrieval import RetrievalResult
from assistant_rh_api.core.sources import redact_private_urls
from assistant_rh_api.core.trace_values import PRIVATE_URL, trace_payload

DEFAULT_PREVIEW_CHARS = 500
BOUNDED_TEXT_CHARS = 2_000


def bounded_preview(value: object, max_chars: int = DEFAULT_PREVIEW_CHARS) -> str:
    safe = redact_private_urls(str(value or ""), replacement=PRIVATE_URL)
    collapsed = " ".join(safe.split())
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 3:
        return "." * max(max_chars, 0)
    return f"{collapsed[: max_chars - 3]}..."


def _first_meta(metadata: ConfigValues, *keys: str) -> str:
    for key in keys:
        value = metadata.get(key)
        if value:
            return str(value)
    return ""


def _chunk_heading(chunk: RetrievedChunk) -> str:
    return _first_meta(chunk.metadata, "heading", "matched_heading", "doc_title", "source_name", "full_title", "title", "number")


def _chunk_document_id(chunk: RetrievedChunk) -> str:
    return _first_meta(chunk.metadata, "source_document_id", "doc_id", "legacy_doc_id", "cid", "number")


def _section_document_id(section: AggregatedSection) -> str:
    if section.document_id:
        return str(section.document_id)
    doc_id = _first_meta(section.metadata, "doc_id", "source_document_id", "cid", "number")
    if doc_id:
        return doc_id
    for chunk in section.chunks:
        chunk_doc = _chunk_document_id(chunk)
        if chunk_doc:
            return chunk_doc
    return ""


def _item_document_id(item: ContextItem) -> str:
    return _first_meta(item.metadata, "doc_id", "source_document_id", "cid", "number")


def _safe_summary(value: JsonValue) -> JsonValue:
    return trace_payload(value)


def _safe_score(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return round(numeric, 4)


def query_export(processing: QueryProcessing, *, question: str) -> StageTraceExport:
    result = processing.result
    status = "ok" if processing.diagnostics.classification_status != "degraded" else "degraded"
    return StageTraceExport(
        stage="query-processor",
        status=status,
        input_summary=_safe_summary({"question": bounded_preview(question, BOUNDED_TEXT_CHARS)}),
        output_summary=_safe_summary(
            {
                "processed_query": bounded_preview(result.processed_query, BOUNDED_TEXT_CHARS),
                "enriched_query": bounded_preview(result.enriched_query, BOUNDED_TEXT_CHARS),
                "intent": result.intent.value,
                "intent_confidence": result.intent_confidence,
                "should_proceed": result.should_proceed,
                "needs_legal_search": result.needs_legal_search,
                "theme": result.theme,
            }
        ),
    )


def retrieval_export(result: RetrievalResult, *, query: str, search_mode: str, top_k: int) -> StageTraceExport:
    entries = tuple(
        EvidenceEntry(
            heading=bounded_preview(_chunk_heading(chunk), 180),
            chunk_id=str(chunk.chunk_id or ""),
            section_id=str(chunk.section_id or ""),
            document_id=_chunk_document_id(chunk),
            source=str(chunk.table_source or ""),
            score=_safe_score(chunk.score),
            preview=bounded_preview(chunk.text, DEFAULT_PREVIEW_CHARS),
        )
        for chunk in result.chunks
    )
    chunk_ids = tuple(sorted({entry.chunk_id for entry in entries if entry.chunk_id}))
    tables = tuple(sorted({str(s) for s in result.sources if s} | {entry.source for entry in entries if entry.source}))
    status = "failed" if result.embedding_failed else ("ok" if entries else "empty")
    return StageTraceExport(
        stage="retriever",
        status=status,
        input_summary=_safe_summary(
            {
                "query": bounded_preview(query, BOUNDED_TEXT_CHARS),
                "search_mode": search_mode,
                "top_k": top_k,
                "tables_searched": list(result.sources),
            }
        ),
        output_summary=_safe_summary(
            {
                "chunk_count": len(result.chunks),
                "failed_lanes_count": len(result.failures),
                "embedding_model": result.embedding.model if result.embedding else None,
            }
        ),
        evidence=entries,
        source_tables=tables,
        chunk_ids=chunk_ids,
    )


def aggregation_export(result: SectionAggregationResult) -> StageTraceExport:
    entries: list[EvidenceEntry] = []
    chunk_ids: set[str] = set()
    tables: set[str] = set()
    for section in result.sections:
        sec_doc = _section_document_id(section)
        sec_score = _safe_score(section.score)
        if section.chunks:
            for chunk in section.chunks:
                cid = str(chunk.chunk_id or "")
                if cid:
                    chunk_ids.add(cid)
                src = str(chunk.table_source or section.publisher or "")
                if src:
                    tables.add(src)
                entries.append(
                    EvidenceEntry(
                        heading=bounded_preview(section.heading or _chunk_heading(chunk), 180),
                        chunk_id=cid,
                        section_id=str(section.section_id or chunk.section_id or ""),
                        document_id=_chunk_document_id(chunk) or sec_doc,
                        source=src,
                        score=_safe_score(chunk.score),
                        section_score=sec_score,
                        preview=bounded_preview(chunk.text, DEFAULT_PREVIEW_CHARS),
                    )
                )
        else:
            if section.publisher:
                tables.add(str(section.publisher))
            entries.append(
                EvidenceEntry(
                    heading=bounded_preview(section.heading, 180),
                    section_id=str(section.section_id or ""),
                    document_id=sec_doc,
                    source=str(section.publisher or ""),
                    score=sec_score,
                    preview=bounded_preview(section.markdown, DEFAULT_PREVIEW_CHARS),
                )
            )
    diag = result.diagnostics
    return StageTraceExport(
        stage="section-aggregator",
        status="ok" if result.sections else "empty",
        output_summary=_safe_summary(
            {
                "sections_before_rerank": diag.sections_before_rerank,
                "sections_after_rerank": diag.sections_after_rerank,
                "reranker_status": diag.reranker_status,
                "reranker_fallback": diag.reranker_fallback,
            }
        ),
        evidence=tuple(entries),
        source_tables=tuple(sorted(tables)),
        chunk_ids=tuple(sorted(chunk_ids)),
    )


def selection_export(result: SelectionResult, *, candidates: Sequence[AggregatedSection]) -> StageTraceExport:
    diag = result.diagnostics
    kept_section_ids = {str(s.section_id) for s in result.sections if s.section_id}
    kept_headings = {s.heading for s in result.sections if s.heading}
    decisions = diag.decisions if isinstance(diag.decisions, Mapping) else {}
    kept_indices = {d.get("idx") for d in decisions.get("kept", []) if isinstance(d, Mapping)} if decisions else None
    is_disabled = diag.status == "disabled"

    entries: list[EvidenceEntry] = []
    tables: set[str] = set()
    for idx, section in enumerate(candidates):
        if section.publisher:
            tables.add(str(section.publisher))
        if is_disabled:
            state = ""
        elif kept_indices is not None and (kept_indices or decisions.get("removed")):
            state = "kept" if idx in kept_indices else "removed"
        else:
            is_kept = (section.section_id and str(section.section_id) in kept_section_ids) or (section.heading in kept_headings)
            state = "kept" if is_kept else "removed"
        entries.append(
            EvidenceEntry(
                heading=bounded_preview(section.heading, 180),
                section_id=str(section.section_id or ""),
                document_id=_section_document_id(section),
                source=str(section.publisher or ""),
                score=_safe_score(section.score),
                selection_state=state,
                preview=bounded_preview(section.markdown, DEFAULT_PREVIEW_CHARS),
            )
        )

    status_map = {
        "selected": "ok",
        "disabled": "disabled",
        "empty": "empty",
        "all_rejected": "all_rejected",
        "parse_failure": "failed",
        "provider_failure": "failed",
        "invalid_response": "failed",
    }
    return StageTraceExport(
        stage="context-selector",
        status=status_map.get(diag.status, "ok"),
        input_summary=_safe_summary({"candidate_count": len(candidates)}),
        output_summary=_safe_summary(
            {
                "selection_status": diag.status,
                "selected_count": len(result.sections),
                "decisions": diag.decisions,
            }
        ),
        evidence=tuple(entries),
        selection_reason=bounded_preview(diag.reason, BOUNDED_TEXT_CHARS),
        source_tables=tuple(sorted(tables)),
    )


def context_export(result: ContextBuildResult) -> StageTraceExport:
    entries: list[EvidenceEntry] = []
    tables: set[str] = set()
    for item in result.items:
        if item.publisher:
            tables.add(str(item.publisher))
        entries.append(
            EvidenceEntry(
                heading=bounded_preview(item.heading or item.document_title, 180),
                section_id=str(item.section_id or ""),
                document_id=_item_document_id(item),
                source=str(item.publisher or ""),
                score=_safe_score(item.score),
                is_doc_entire=bool(item.metadata.get("is_doc_entire", False)),
                preview=bounded_preview(item.content, DEFAULT_PREVIEW_CHARS),
            )
        )
    diag = result.diagnostics
    return StageTraceExport(
        stage="context-builder",
        status="ok" if entries else "empty",
        output_summary=_safe_summary(
            {
                "context_items_count": len(result.items),
                "tokens_used": diag.tokens_used,
                "token_budget": diag.token_budget,
                "full_doc_count": diag.full_doc_count,
            }
        ),
        evidence=tuple(entries),
        source_tables=tuple(sorted(tables)),
    )


def generation_export(result: GenerationResult, *, items: Sequence[ContextItem]) -> StageTraceExport:
    entries: list[EvidenceEntry] = []
    tables: set[str] = set()
    for item in items:
        if item.publisher:
            tables.add(str(item.publisher))
        entries.append(
            EvidenceEntry(
                heading=bounded_preview(item.heading or item.document_title, 180),
                section_id=str(item.section_id or ""),
                document_id=_item_document_id(item),
                source=str(item.publisher or ""),
                score=_safe_score(item.score),
                is_doc_entire=bool(item.metadata.get("is_doc_entire", False)),
                preview=bounded_preview(item.content, DEFAULT_PREVIEW_CHARS),
            )
        )
    diag = result.diagnostics
    outcome = diag.outcome
    usage = outcome.usage if outcome else None
    return StageTraceExport(
        stage="generator",
        status="ok" if diag.status == "completed" else "empty",
        input_summary=_safe_summary({"context_items_count": len(items)}),
        output_summary=_safe_summary(
            {
                "generation_status": diag.status,
                "provider": outcome.provider if outcome else None,
                "model": outcome.model if outcome else None,
                "answer_preview": bounded_preview(result.answer, BOUNDED_TEXT_CHARS),
                "usage": None
                if usage is None
                else {
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "total_tokens": usage.total_tokens,
                },
            }
        ),
        evidence=tuple(entries),
        source_tables=tuple(sorted(tables)),
    )
