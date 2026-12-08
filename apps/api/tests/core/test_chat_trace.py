import json
from dataclasses import replace

import pytest
from assistant_rh_api.core.errors import ApplicationError
from assistant_rh_api.core.models.chat import ChatInput
from assistant_rh_api.core.trace_values import MAX_TRACE_BYTES, MAX_TRACE_ITEMS, MAX_TRACE_TEXT, PRIVATE_URL, TRUNCATED, trace_payload
from assistant_rh_api.db.run_store import json_data

from apps.api.tests.auth_fakes import service
from apps.api.tests.chat_fakes import Runtime

SIGNED_URL = "https://storage.invalid/guide?X-Amz-Signature=synthetic-secret"
PUBLIC_URL = "https://www.service-public.gouv.fr/particuliers/vosdroits/F1"


@pytest.mark.anyio
@pytest.mark.parametrize("fail_generation", [False, True])
@pytest.mark.parametrize("url", [SIGNED_URL, "s3://private/synthetic-secret", "//storage.invalid/synthetic-secret", SIGNED_URL.removeprefix("https://")])
async def test_persisted_run_redacts_urls_without_changing_provider_input(fail_generation, url):
    runtime = Runtime()
    search = runtime.search.search
    complete = runtime.llm.complete
    content = f"Texte du guide : [document]({url})\n" + "x" * 10_000 + " FIN_DU_DOCUMENT"

    async def documents(request):
        chunks = await search(request)
        return tuple(
            replace(chunk, text=content, metadata={**chunk.metadata, "doc_url": url, "future_secret": "DO_NOT_CAPTURE"}) for chunk in chunks
        )

    async def generate(request):
        if fail_generation and request.messages[0].content.startswith("GENERATE"):
            raise RuntimeError("provider details must not be logged")
        result = await complete(request)
        return replace(result, text=f"Consulter {url}.") if request.messages[0].content.startswith("GENERATE") else result

    runtime.search.search = documents
    runtime.llm.complete = generate
    auth = (await service().login("beta", "password", "local")).context
    if fail_generation:
        with pytest.raises(ApplicationError):
            await runtime.service.complete(ChatInput("assistant-rh", "Question"), auth)
    else:
        await runtime.service.complete(ChatInput("assistant-rh", "Question"), auth)
        generation_prompt = runtime.llm.calls[-1].messages[-1].content
        assert url in generation_prompt and "FIN_DU_DOCUMENT" in generation_prompt

    run = next(iter(runtime.runs.rows.values()))
    persisted = json.dumps(json_data(run))
    assert "synthetic-secret" not in persisted and "X-Amz-Signature" not in persisted
    assert "DO_NOT_CAPTURE" not in persisted and "provider details" not in persisted
    assert PRIVATE_URL in persisted and TRUNCATED in persisted
    for event in run.events:
        assert len(json.dumps(json_data(event.output_ref)).encode()) <= MAX_TRACE_BYTES


@pytest.mark.parametrize("url", [SIGNED_URL, "https://user:synthetic-secret@example.org/file", PUBLIC_URL + "?token=synthetic-secret"])
def test_trace_redacts_private_urls_in_nested_text_and_preserves_canonical_links(url):
    original = {"content": f"Lien {url}", "nested": ({"public": PUBLIC_URL, "metadata": {"doc_url": url}},)}
    trace = trace_payload(original)
    assert trace["nested"][0]["public"] == PUBLIC_URL
    assert trace["nested"][0]["metadata"]["doc_url"] == PRIVATE_URL
    assert "synthetic-secret" not in json.dumps(json_data(trace))
    assert original["nested"][0]["metadata"]["doc_url"] == url


def test_trace_limits_utf8_size_collections_and_depth_with_visible_truncation():
    text = trace_payload("é" * (MAX_TRACE_TEXT + 1))
    assert text.endswith(TRUNCATED)
    many = trace_payload(tuple(range(MAX_TRACE_ITEMS + 1)))
    assert many[-1] == TRUNCATED
    large = trace_payload({str(index): "é" * MAX_TRACE_TEXT for index in range(MAX_TRACE_ITEMS)})
    assert large["truncated"] is True and large["reason"] == "trace_size_limit"
    assert len(json.dumps(json_data(large)).encode()) <= MAX_TRACE_BYTES
    nested = "leaf"
    for _ in range(20):
        nested = {"child": nested}
    assert TRUNCATED in json.dumps(json_data(trace_payload(nested)))


@pytest.mark.anyio
async def test_run_traces_keep_provider_diagnostics_without_embedding_vectors_or_duplicate_documents():
    runtime = Runtime()
    auth = (await service().login("beta", "password", "local")).context
    run, _ = await runtime.service.complete(ChatInput("assistant-rh", "Question"), auth)
    retrieval = next(e.output_ref for e in run.events if e.stage == "retriever")
    assert retrieval["embedding"]["dimensions"] == 1
    assert "vector" not in retrieval["embedding"]
    assert retrieval["chunks"][0]["chunk_id"] == "matte-chunk"
    assert "text" not in retrieval["chunks"][0]
    generation = run.events[-1].output_ref["diagnostics"]
    assert generation["outcome"]["provider"] == "albert"
    assert generation["outcome"]["usage"]["total_tokens"] == 14
    assert generation["request"]["messages"][-1]["role"] == "user"


@pytest.mark.anyio
async def test_chat_service_exports_bounded_redacted_otlp_trace_without_pii():
    from assistant_rh_api.core.chat import ChatService
    from assistant_rh_api.core.rag_configuration import RAGConfigurationService

    exported = []

    class RecordingExporter:
        def export(self, trace):
            exported.append(trace)

    runtime = Runtime()
    svc = ChatService(
        configurations=RAGConfigurationService(runtime.config),
        pipeline_factory=runtime.service._pipeline_factory,
        runs=runtime.runs,
        clock=runtime.clock,
        ids=runtime.ids if hasattr(runtime, "ids") else runtime.service._ids,
        trace_exporter=RecordingExporter(),
        environment="production",
    )
    auth = (await service().login("beta", "password", "local")).context
    run, _ = await svc.complete(ChatInput("assistant-rh", "Question"), auth)

    assert len(exported) == 1
    trace = exported[0]
    assert trace.turn_id == run.turn_id
    assert trace.trace_id == run.trace_id
    assert trace.environment == "prod"
    stages = {s.stage: s for s in trace.stages}
    assert {"query-processor", "retriever", "section-aggregator", "context-selector", "context-builder", "generator"} <= set(stages)
    assert "SECRET" not in json.dumps([s.evidence[0].preview for s in stages.values() if s.evidence])
    assert stages["retriever"].evidence[0].preview
    assert stages["context-selector"].evidence[0].selection_state == "kept"
    assert stages["context-selector"].selection_reason == "synthetic"
    # DB trace remains lightweight without chunk text.
    retrieval = next(e.output_ref for e in run.events if e.stage == "retriever")
    assert "text" not in retrieval["chunks"][0]


@pytest.mark.anyio
async def test_failing_trace_exporter_never_breaks_chat_completion():
    from assistant_rh_api.core.chat import ChatService
    from assistant_rh_api.core.rag_configuration import RAGConfigurationService

    class BrokenExporter:
        def export(self, trace):
            raise RuntimeError("collector down")

    runtime = Runtime()
    svc = ChatService(
        configurations=RAGConfigurationService(runtime.config),
        pipeline_factory=runtime.service._pipeline_factory,
        runs=runtime.runs,
        clock=runtime.clock,
        ids=runtime.service._ids,
        trace_exporter=BrokenExporter(),
        environment="staging",
    )
    auth = (await service().login("beta", "password", "local")).context
    run, result = await svc.complete(ChatInput("assistant-rh", "Question"), auth)
    assert run.status == "completed" and result.answer


@pytest.mark.anyio
async def test_otlp_end_to_end_stage_summaries_are_valid_json_objects_and_selection_decisions_use_indices():
    from assistant_rh_api.core.chat import ChatService
    from assistant_rh_api.core.models.context import AggregatedSection
    from assistant_rh_api.core.models.selection import SelectionDiagnostics, SelectionResult
    from assistant_rh_api.core.pipeline.trace_export import selection_export
    from assistant_rh_api.core.rag_configuration import RAGConfigurationService
    from assistant_rh_api.gateways.otlp import build_otlp_payload

    exported = []

    class RecordingExporter:
        def export(self, trace):
            exported.append(trace)

    runtime = Runtime()
    svc = ChatService(
        configurations=RAGConfigurationService(runtime.config),
        pipeline_factory=runtime.service._pipeline_factory,
        runs=runtime.runs,
        clock=runtime.clock,
        ids=runtime.ids if hasattr(runtime, "ids") else runtime.service._ids,
        trace_exporter=RecordingExporter(),
        environment="production",
    )
    auth = (await service().login("beta", "password", "local")).context
    await svc.complete(ChatInput("assistant-rh", "Question"), auth)
    payload = build_otlp_payload(exported[0])
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for span in spans[1:]:
        attrs = {a["key"]: a["value"].get("stringValue") for a in span["attributes"]}
        assert isinstance(json.loads(attrs["input.value"]), dict)
        assert isinstance(json.loads(attrs["output.value"]), dict)

    # Duplicate headings must be distinguished by exact decision index even when decisions is frozen.
    c0 = AggregatedSection(section_id="", document_id="d1", heading="Introduction", markdown="A", score=0.9, chunks=(), publisher="matte")
    c1 = AggregatedSection(section_id="", document_id="d2", heading="Introduction", markdown="B", score=0.8, chunks=(), publisher="matte")
    sel = SelectionResult(
        sections=(c0,),
        diagnostics=SelectionDiagnostics(status="selected", reason="keep first", decisions={"kept": [{"idx": 0}], "removed": [{"idx": 1}]}),
    )
    stage = selection_export(sel, candidates=(c0, c1))
    assert [e.selection_state for e in stage.evidence] == ["kept", "removed"]

