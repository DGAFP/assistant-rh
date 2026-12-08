"""OTLP/HTTP JSON RAG trace exporter tests: schema, bounds, PII absence, and non-blocking errors."""

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from assistant_rh_api.core.models.tracing import EvidenceEntry, RunTraceExport, StageTraceExport
from assistant_rh_api.gateways.otlp import MAX_OTEL_JSON_CHARS, OtlpHttpTraceExporter, OtlpTraceSettings, build_otlp_payload

pytestmark = pytest.mark.anyio


def _attrs_dict(span: dict) -> dict[str, object]:
    out: dict[str, object] = {}
    for item in span["attributes"]:
        val = item["value"]
        if "stringValue" in val:
            out[item["key"]] = val["stringValue"]
        elif "intValue" in val:
            out[item["key"]] = int(val["intValue"])
        elif "doubleValue" in val:
            out[item["key"]] = val["doubleValue"]
        elif "boolValue" in val:
            out[item["key"]] = val["boolValue"]
    return out


def test_otlp_settings_resolve_cockpit_and_alloy_endpoints() -> None:
    cockpit = OtlpTraceSettings.from_environment(
        {
            "RAG_TRACING_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://abc.traces.cockpit.fr-par.scw.cloud",
            "OTEL_EXPORTER_OTLP_HEADERS": "X-Token=secret-tok",
            "APP_ENV": "production",
        }
    )
    assert cockpit.enabled is True
    assert cockpit.endpoint == "https://abc.traces.cockpit.fr-par.scw.cloud/otlp/v1/traces"
    assert cockpit.headers["X-Token"] == "secret-tok"
    assert cockpit.service_name == "assistant-rh"
    assert cockpit.environment == "prod"
    assert "secret-tok" not in repr(cockpit)

    alloy = OtlpTraceSettings.from_environment(
        {
            "RAG_TRACING_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://assistant-rh-collector.monitoring.svc.cluster.local:4318/v1/traces",
        }
    )
    assert alloy.endpoint == "http://assistant-rh-collector.monitoring.svc.cluster.local:4318/v1/traces"


def test_build_otlp_payload_matches_dashboard_contract_and_bounds_evidence() -> None:
    long_evidence = tuple(
        EvidenceEntry(
            heading=f"Section {i}",
            chunk_id=f"c-{i}",
            section_id=f"s-{i}",
            document_id=f"d-{i}",
            source="matte",
            score=0.9,
            selection_state="kept" if i == 0 else "removed",
            preview="mot " * 120,
        )
        for i in range(60)
    )
    trace = RunTraceExport(
        turn_id="a" * 32,
        trace_id="b" * 32,
        environment="prod",
        selected_ministry="matte",
        model="assistant-rh-matte",
        status="completed",
        started_at=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
        duration_ms=420,
        question_preview="Combien de jours de congés ?",
        answer_preview="25 jours.",
        stages=(
            StageTraceExport(
                stage="context-selector",
                attempt_name="initial",
                duration_ms=180,
                status="ok",
                input_summary={"candidate_count": 60},
                output_summary={"selected_count": 1},
                evidence=long_evidence,
                selection_reason="Section 0 répond directement à la question.",
                source_tables=("matte",),
            ),
        ),
    )
    payload = build_otlp_payload(trace, service_name="assistant-rh", environment="prod")
    resource_attrs = _attrs_dict(payload["resourceSpans"][0]["resource"])
    assert resource_attrs["service.name"] == "assistant-rh"
    assert resource_attrs["deployment.environment"] == "prod"

    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 2
    root_attrs = _attrs_dict(spans[0])
    assert root_attrs["rag.turn_id"] == "a" * 32
    assert root_attrs["rag.trace_id"] == "b" * 32

    stage_attrs = _attrs_dict(spans[1])
    assert stage_attrs["openinference.span.kind"] == "CHAIN"
    assert stage_attrs["rag.stage"] == "context-selector"
    assert stage_attrs["rag.attempt_name"] == "initial"
    assert stage_attrs["rag.status"] == "ok"
    assert stage_attrs["rag.evidence.total"] == 60
    assert stage_attrs["rag.evidence.truncated"] is True
    assert stage_attrs["rag.evidence.shown"] < 60
    assert len(str(stage_attrs["rag.evidence"]).encode("utf-8")) <= MAX_OTEL_JSON_CHARS
    assert "Affichage limité" in str(stage_attrs["rag.evidence"])
    assert "Retenu" in str(stage_attrs["rag.evidence"])
    assert "Écarté" in str(stage_attrs["rag.evidence"])
    assert stage_attrs["rag.selection.reason"] == "Section 0 répond directement à la question."


async def test_otlp_exporter_posts_non_blocking_and_swallows_endpoint_failures() -> None:
    received: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fail":
            return httpx.Response(503)
        received.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    trace = RunTraceExport(
        turn_id="c" * 32,
        trace_id="d" * 32,
        environment="staging",
        selected_ministry="mi",
        model="assistant-rh-mi",
        status="completed",
        started_at=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
        duration_ms=50,
        question_preview="Question",
        answer_preview="Réponse",
        stages=(),
    )
    async with httpx.AsyncClient(transport=transport) as client:
        ok_exporter = OtlpHttpTraceExporter(
            client,
            OtlpTraceSettings(enabled=True, endpoint="http://collector.test/v1/traces"),
        )
        ok_exporter.export(trace)
        await ok_exporter.aclose()
        assert len(received) == 1

        fail_exporter = OtlpHttpTraceExporter(
            client,
            OtlpTraceSettings(enabled=True, endpoint="http://collector.test/fail"),
        )
        fail_exporter.export(trace)
        await asyncio.sleep(0)
        await fail_exporter.aclose()

        # Late export after aclose() must be ignored.
        ok_exporter.export(trace)
        assert len(ok_exporter._in_flight) == 0


def test_build_otlp_payload_serializes_mapping_proxy_as_json_respects_started_at_cancelled_and_content_toggle() -> None:
    from types import MappingProxyType

    started = datetime(2026, 12, 3, 12, 0, 0, 500_000, tzinfo=timezone.utc)
    trace = RunTraceExport(
        turn_id="e" * 32,
        trace_id="f" * 32,
        environment="prod",
        selected_ministry="matte",
        model="assistant-rh-matte",
        status="cancelled",
        started_at=started,
        duration_ms=250,
        question_preview="Question confidentielle",
        answer_preview="Réponse confidentielle",
        stages=(
            StageTraceExport(
                stage="query-processor",
                duration_ms=100,
                status="cancelled",
                input_summary=MappingProxyType({"question": "Question confidentielle", "nested": MappingProxyType({"k": 1})}),
                output_summary=MappingProxyType({"processed_query": "Requête", "theme": "conges", "score": float("nan")}),
            ),
        ),
    )
    payload = build_otlp_payload(trace, include_content=False)
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    expected_start = str(int(started.timestamp()) * 1_000_000_000 + started.microsecond * 1_000)
    assert spans[0]["startTimeUnixNano"] == expected_start
    assert spans[0]["status"]["code"] == 0
    assert spans[1]["status"]["code"] == 0

    root_attrs = _attrs_dict(spans[0])
    assert json.loads(str(root_attrs["input.value"])) == {"question": "[redacted]"}
    assert json.loads(str(root_attrs["output.value"])) == {"answer": "[redacted]"}

    stage_attrs = _attrs_dict(spans[1])
    parsed_in = json.loads(str(stage_attrs["input.value"]))
    parsed_out = json.loads(str(stage_attrs["output.value"]))
    assert isinstance(parsed_in, dict) and parsed_in == {"nested": {"k": 1}, "question": "[redacted]"}
    assert isinstance(parsed_out, dict) and parsed_out == {"processed_query": "[redacted]", "score": None, "theme": "conges"}
