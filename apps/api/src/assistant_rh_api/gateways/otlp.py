"""Non-blocking, best-effort OTLP/HTTP JSON trace exporter for RAG turns."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from assistant_rh_api.core.models.tracing import RunTraceExport, StageTraceExport
from assistant_rh_api.core.ports.tracing import TraceExporterPort

logger = logging.getLogger(__name__)

MAX_OTEL_JSON_CHARS = 16_000

OPENINFERENCE_SPAN_KIND_BY_STAGE = {
    "query-processor": "CHAIN",
    "retriever": "RETRIEVER",
    "section-aggregator": "RERANKER",
    "context-selector": "CHAIN",
    "context-builder": "CHAIN",
    "generator": "LLM",
}


def normalize_trace_id(value: str | None = None) -> str:
    raw = (value or "").strip().lower().replace("-", "")
    if len(raw) == 32 and all(ch in "0123456789abcdef" for ch in raw) and raw != "0" * 32:
        return raw
    return hashlib.sha256((raw or "missing").encode("utf-8")).hexdigest()[:32]


def _span_id(trace_id: str, seed: str) -> str:
    return hashlib.sha256(f"{trace_id}:{seed}".encode("utf-8")).hexdigest()[:16]


def _resolve_otlp_traces_endpoint(environ: Mapping[str, str]) -> str:
    explicit = (environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or "").strip()
    if explicit:
        return explicit
    base = (environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith(("/v1/traces", "/otlp/v1/traces")):
        return base
    parsed = urlparse(base)
    if ".traces.cockpit." in parsed.netloc:
        if parsed.path.rstrip("/").endswith("/otlp"):
            return f"{base}/v1/traces"
        return f"{base}/otlp/v1/traces"
    return f"{base}/v1/traces"


def _parse_headers(raw: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    for part in raw.split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            headers[key] = value.strip()
    return headers


@dataclass(frozen=True, slots=True)
class OtlpTraceSettings:
    enabled: bool = False
    endpoint: str = ""
    headers: dict[str, str] = field(default_factory=lambda: {"Content-Type": "application/json"}, repr=False)
    service_name: str = "assistant-rh"
    environment: str = ""

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> OtlpTraceSettings:
        enabled = (environ.get("RAG_TRACING_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
        endpoint = _resolve_otlp_traces_endpoint(environ)
        headers = _parse_headers((environ.get("OTEL_EXPORTER_OTLP_HEADERS") or "").strip())
        service_name = (environ.get("OTEL_SERVICE_NAME") or "").strip() or "assistant-rh"
        raw_env = (environ.get("APP_ENV") or environ.get("APP_SCALEWAY_ENV") or "").strip().lower()
        environment = "prod" if raw_env == "production" else raw_env
        return cls(enabled=enabled, endpoint=endpoint, headers=headers, service_name=service_name, environment=environment)


def _otlp_value(value: object) -> dict[str, object]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attrs(values: Mapping[str, object]) -> list[dict[str, object]]:
    return [{"key": key, "value": _otlp_value(value)} for key, value in values.items() if value is not None]


def _safe_json(value: object) -> str:
    text = json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True, default=str)
    if len(text) <= MAX_OTEL_JSON_CHARS:
        return text
    return text[: MAX_OTEL_JSON_CHARS - 3] + "..."


def _evidence_attributes(stage: StageTraceExport) -> dict[str, object]:
    if not stage.evidence and stage.stage not in {"retriever", "section-aggregator", "context-selector", "context-builder", "generator"}:
        return {}
    entries: list[str] = []
    for index, item in enumerate(stage.evidence, 1):
        fields: list[str] = []
        if item.chunk_id:
            fields.append(f"Chunk : {item.chunk_id}")
        if item.section_id:
            fields.append(f"Section : {item.section_id}")
        if item.document_id:
            fields.append(f"Document : {item.document_id}")
        if item.source:
            fields.append(f"Source : {item.source}")
        if item.score is not None:
            score_label = "Score chunk" if item.chunk_id else "Score section/contexte"
            fields.append(f"{score_label} : {item.score}")
        if item.chunk_id and item.section_score is not None:
            fields.append(f"Score section : {item.section_score}")
        decision = {"kept": "Retenu", "removed": "Écarté"}.get(item.selection_state)
        if decision:
            fields.append(f"Sélection : {decision}")
        if item.is_doc_entire:
            fields.append("Contexte : document entier")
        preview = item.preview or "Extrait indisponible"
        entries.append(f"{index}. {item.heading}\n{' · '.join(fields)}\n{preview}")

    visible: list[str] = []
    used_bytes = 0
    for entry in entries:
        size = len(entry.encode("utf-8")) + 2
        if used_bytes + size > MAX_OTEL_JSON_CHARS - 200:
            break
        visible.append(entry)
        used_bytes += size
    omitted = len(entries) - len(visible)
    summary = "\n\n".join(visible) or "Aucun élément documentaire à cette étape."
    if omitted:
        summary += f"\n\nAffichage limité : {omitted} élément(s) supplémentaire(s) non exporté(s)."
    attrs: dict[str, object] = {
        "rag.evidence": summary,
        "rag.evidence.total": len(entries),
        "rag.evidence.shown": len(visible),
        "rag.evidence.truncated": bool(omitted),
    }
    if stage.selection_reason:
        attrs["rag.selection.reason"] = stage.selection_reason
    return attrs


def build_otlp_payload(trace: RunTraceExport, *, service_name: str = "assistant-rh", environment: str = "") -> dict[str, object]:
    trace_id = normalize_trace_id(trace.trace_id or trace.turn_id)
    now_ns = int(time.time() * 1_000_000_000)
    total_duration_ns = max(
        trace.duration_ms * 1_000_000,
        sum(max(0, stage.duration_ms) for stage in trace.stages) * 1_000_000,
    )
    cursor_ns = now_ns - total_duration_ns
    root_span_id = _span_id(trace_id, "root")

    spans: list[dict[str, object]] = [
        {
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": "rag.pipeline",
            "kind": 1,
            "startTimeUnixNano": str(cursor_ns),
            "endTimeUnixNano": str(max(now_ns, cursor_ns + 1)),
            "attributes": _attrs(
                {
                    "openinference.span.kind": "CHAIN",
                    "rag.turn_id": trace.turn_id,
                    "rag.trace_id": trace_id,
                    "rag.ministry": trace.selected_ministry,
                    "rag.model": trace.model,
                    "rag.status": trace.status,
                    "rag.event_count": len(trace.stages),
                    "input.value": _safe_json({"question": trace.question_preview}),
                    "output.value": _safe_json({"answer": trace.answer_preview}),
                    "input.mime_type": "application/json",
                    "output.mime_type": "application/json",
                }
            ),
            "status": {"code": 2 if trace.status == "failed" else 1},
        }
    ]

    event_cursor = cursor_ns
    for index, stage in enumerate(trace.stages):
        duration_ns = max(0, stage.duration_ms) * 1_000_000
        end_ns = event_cursor + duration_ns
        attrs: dict[str, object] = {
            "openinference.span.kind": OPENINFERENCE_SPAN_KIND_BY_STAGE.get(stage.stage, "CHAIN"),
            "rag.turn_id": trace.turn_id,
            "rag.trace_id": trace_id,
            "rag.stage": stage.stage,
            "rag.attempt_name": stage.attempt_name,
            "rag.status": stage.status,
            "rag.duration_ms": stage.duration_ms,
            "rag.ministry": trace.selected_ministry,
            "rag.chunk_ids": ",".join(stage.chunk_ids),
            "rag.source_tables": ",".join(stage.source_tables),
            "input.value": _safe_json(stage.input_summary),
            "output.value": _safe_json(stage.output_summary),
            "input.mime_type": "application/json",
            "output.mime_type": "application/json",
            **_evidence_attributes(stage),
        }
        if stage.error_message:
            attrs["error.message"] = stage.error_message
        if stage.error_type:
            attrs["error.type"] = stage.error_type
        spans.append(
            {
                "traceId": trace_id,
                "spanId": _span_id(trace_id, str(index)),
                "parentSpanId": root_span_id,
                "name": f"rag.{stage.stage}",
                "kind": 1,
                "startTimeUnixNano": str(event_cursor),
                "endTimeUnixNano": str(max(end_ns, event_cursor + 1)),
                "attributes": _attrs(attrs),
                "status": {"code": 2 if stage.status in {"failed", "error"} else 1, "message": stage.error_message},
            }
        )
        event_cursor = end_ns

    env_value = trace.environment or environment
    resource_attrs = {"service.name": service_name}
    if env_value:
        resource_attrs["deployment.environment"] = env_value

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attrs(resource_attrs)},
                "scopeSpans": [{"scope": {"name": "assistant-rh-api"}, "spans": spans}],
            }
        ]
    }


class OtlpHttpTraceExporter(TraceExporterPort):
    """Async fire-and-forget OTLP/HTTP JSON exporter with bounded concurrency."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: OtlpTraceSettings,
        *,
        max_in_flight: int = 32,
        timeout_seconds: float = 3.0,
    ) -> None:
        self._client = client
        self._settings = settings
        self._max_in_flight = max_in_flight
        self._timeout_seconds = timeout_seconds
        self._in_flight: set[asyncio.Task[None]] = set()

    def export(self, trace: RunTraceExport) -> None:
        if not self._settings.enabled:
            return
        if not self._settings.endpoint:
            logger.warning("RAG tracing enabled but no OTLP endpoint is configured")
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if len(self._in_flight) >= self._max_in_flight:
            logger.warning("RAG trace OTLP export dropped: in-flight queue full")
            return
        payload = build_otlp_payload(
            trace,
            service_name=self._settings.service_name,
            environment=self._settings.environment,
        )
        task = loop.create_task(self._send(payload), name="rag-otlp-export-" + trace.turn_id)
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _send(self, payload: dict[str, object]) -> None:
        try:
            response = await self._client.post(
                self._settings.endpoint,
                headers=self._settings.headers,
                content=json.dumps(payload, ensure_ascii=False),
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
        except Exception as exc:
            logger.warning("RAG trace OTLP export failed (%s)", type(exc).__name__)

    async def aclose(self) -> None:
        if not self._in_flight:
            return
        pending = list(self._in_flight)
        _, still_pending = await asyncio.wait(pending, timeout=self._timeout_seconds)
        for task in still_pending:
            task.cancel()
        if still_pending:
            await asyncio.gather(*still_pending, return_exceptions=True)
