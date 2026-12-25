"""Compose the real C2–C5 stages without retaining request data on the pipeline."""

from assistant_rh_api.core.errors import InferenceFailure
from assistant_rh_api.core.models.chat import ChatInput, PipelineResult, RunContext
from assistant_rh_api.core.models.context import ContextBuildDiagnostics, ContextBuildResult
from assistant_rh_api.core.models.generation import GenerationResult
from assistant_rh_api.core.models.inference import TextDelta
from assistant_rh_api.core.models.rag_configuration import RAGConfig, SearchMode
from assistant_rh_api.core.pipeline.stage_metrics import (
    aggregation_metrics,
    context_metrics,
    generation_metrics,
    query_metrics,
    retrieval_metrics,
    selection_metrics,
)
from assistant_rh_api.core.pipeline.steps.aggregation import SectionAggregator
from assistant_rh_api.core.pipeline.steps.context_builder import ContextBuilder
from assistant_rh_api.core.pipeline.steps.context_selector import ContextSelector
from assistant_rh_api.core.pipeline.steps.generator import Generator
from assistant_rh_api.core.pipeline.steps.query_processor import QueryProcessor
from assistant_rh_api.core.pipeline.steps.retrieval import RetrievalResult, Retriever
from assistant_rh_api.core.pipeline.trace_export import (
    aggregation_export,
    context_export,
    generation_export,
    query_export,
    retrieval_export,
    selection_export,
)
from assistant_rh_api.core.pipeline.trace_projection import (
    aggregation_trace,
    context_trace,
    generation_trace,
    query_trace,
    retrieval_trace,
    selection_trace,
)
from assistant_rh_api.core.sources import AnswerStream, with_sources


class Pipeline:
    def __init__(
        self,
        config: RAGConfig,
        query: QueryProcessor,
        retriever: Retriever,
        aggregator: SectionAggregator,
        selector: ContextSelector,
        builder: ContextBuilder,
        generator: Generator,
    ) -> None:
        self._config = config
        self._query = query
        self._retriever = retriever
        self._aggregator = aggregator
        self._selector = selector
        self._builder = builder
        self._generator = generator

    async def run(self, request: ChatInput, ministry: str, context: RunContext, *, stream: bool = False) -> PipelineResult:
        history = tuple({"role": message.role, "content": message.content} for message in request.history)
        processing = await context.stage(
            "query-processor",
            lambda: self._query.process(request.question, history, ministry, today=context.today),
            project=query_trace,
            measure=query_metrics,
            export=lambda result: query_export(result, question=request.question),
        )
        query = processing.result
        if not query.should_proceed:
            if stream:
                await context.delta(with_sources(query.direct_response or "", ()))
            return PipelineResult(answer=query.direct_response or "")

        config = self._config.retrieval
        built, rejected = await self._retrieve_and_build(
            query.query_for_retrieval,
            ministry,
            context,
            attempt="initial",
            search_mode=config.search_mode,
            top_k=config.initial_top_k,
        )
        retry = not built.items and rejected and config.enable_selector_retry
        context.diagnostics["selector_retry_triggered"] = retry
        if retry:
            built, rejected = await self._retrieve_and_build(
                query.query_for_retrieval,
                ministry,
                context,
                attempt="selector_retry",
                search_mode=config.selector_retry_search_mode,
                top_k=config.selector_retry_top_k,
            )
            # A retry with no candidates preserves the initial explicit rejection.
            rejected = rejected or not built.items
            context.diagnostics["selector_retry_succeeded"] = bool(built.items) and not rejected
        context.diagnostics["selector_all_rejected"] = rejected

        async def generate() -> GenerationResult:
            context.generation_started()
            # No candidates or an empty build require no-answer in both transports.
            all_rejected = rejected or not built.items
            if not stream:
                generated = await self._generator.generate(
                    query.query_for_retrieval, built.items, ministry, today=context.today, all_rejected=all_rejected
                )
                # Without deltas, the whole answer is the first token.
                if generated.answer:
                    context.first_token()
                return generated
            # C1 keeps API generation inputs identical across transports.
            # C6 passes history only to the query processor.
            answer = AnswerStream()
            async with self._generator.stream(
                query.query_for_retrieval, built.items, ministry=ministry, today=context.today, all_rejected=all_rejected
            ) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        await context.delta(answer.feed(event.text))
                    else:
                        await context.delta(answer.feed("", final=True))
                        return event
            # Generator.stream() raises before exhausting; this guards a port that ends silently.
            raise InferenceFailure((), partial=bool(context.partial_answer))

        generated = await context.stage(
            "generator",
            generate,
            project=generation_trace,
            measure=generation_metrics,
            export=lambda result: generation_export(result, items=built.items),
        )
        outcome = generated.diagnostics.outcome
        if outcome is not None and outcome.usage is not None:
            return PipelineResult(answer=generated.answer, items=built.items, usage=outcome.usage)
        return PipelineResult(answer=generated.answer, items=built.items)

    async def _retrieve_and_build(
        self, query: str, ministry: str, context: RunContext, *, attempt: str, search_mode: SearchMode, top_k: int
    ) -> tuple[ContextBuildResult, bool]:
        retrieved = await context.stage(
            "retriever",
            lambda: self._retrieve(query, ministry, context, search_mode=search_mode, top_k=top_k),
            project=retrieval_trace,
            measure=retrieval_metrics,
            export=lambda result: retrieval_export(result, query=query, search_mode=search_mode.value, top_k=top_k),
            attempt=attempt,
        )
        aggregated = await context.stage(
            "section-aggregator",
            lambda: self._aggregator.aggregate_with_diagnostics(retrieved.chunks, query=query, ministry=ministry),
            project=aggregation_trace,
            measure=aggregation_metrics,
            export=aggregation_export,
            attempt=attempt,
        )
        selected = await context.stage(
            "context-selector",
            lambda: self._selector.select(query, aggregated.sections, ministry, today=context.today, strict=attempt == "selector_retry"),
            project=selection_trace,
            measure=selection_metrics,
            export=lambda result: selection_export(result, candidates=aggregated.sections),
            attempt=attempt,
        )
        # Only a valid new selection can overturn an explicit rejection.
        if attempt == "selector_retry" and selected.diagnostics.status != "selected":
            return ContextBuildResult(items=(), resolved_refs={}, diagnostics=ContextBuildDiagnostics()), True
        if selected.all_rejected and not selected.sections:
            return ContextBuildResult(items=(), resolved_refs={}, diagnostics=ContextBuildDiagnostics()), True
        built = await context.stage(
            "context-builder",
            lambda: self._builder.build(selected.sections, ministry=ministry),
            project=context_trace,
            measure=context_metrics,
            export=context_export,
            attempt=attempt,
        )
        return built, selected.all_rejected

    async def _retrieve(self, query: str, ministry: str, context: RunContext, *, search_mode: SearchMode, top_k: int) -> RetrievalResult:
        retrieved = await self._retriever.retrieve(query, self._config.retrieval, selected_ministry=ministry, search_mode=search_mode, top_k=top_k)
        if retrieved.embedding_failed:
            # A provider outage must fail the run, not generate an answer without context.
            context.diagnostics["embedding_failed"] = True
            raise InferenceFailure(retrieved.embedding_attempts)
        return retrieved
