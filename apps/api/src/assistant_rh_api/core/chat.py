"""Authorized chat execution and atomic finalization before any success terminal."""

import asyncio
import logging
from asyncio import timeout
from collections.abc import Callable
from datetime import timezone
from typing import Literal
from zoneinfo import ZoneInfo

from assistant_rh_api.core.auth import AuthContext
from assistant_rh_api.core.catalog import ModelService
from assistant_rh_api.core.errors import ApplicationError, DatabaseUnavailable, InferenceFailure
from assistant_rh_api.core.models.chat import Cancellation, CancellationPort, ChatInput, EventSinkPort, PipelineResult, RunContext
from assistant_rh_api.core.models.conversations import ChatRun, RunSource
from assistant_rh_api.core.models.rag_configuration import RAGConfig
from assistant_rh_api.core.models.tracing import RunTraceExport
from assistant_rh_api.core.pipeline.pipeline import Pipeline
from assistant_rh_api.core.pipeline.trace_export import BOUNDED_TEXT_CHARS, bounded_preview
from assistant_rh_api.core.pipeline.trace_projection import configuration_trace
from assistant_rh_api.core.ports.conversations import ChatRunStorePort
from assistant_rh_api.core.ports.system import ClockPort, IdGeneratorPort
from assistant_rh_api.core.ports.tracing import TraceExporterPort
from assistant_rh_api.core.rag_configuration import RAGConfigurationService
from assistant_rh_api.core.sources import final_sources, with_sources
from assistant_rh_api.core.trace_values import attempt_trace, trace_payload

logger = logging.getLogger(__name__)
FIRST_TEXT_SECONDS = 25.0


class FinalizationTimeout(Exception):
    """The finalize transaction outran its deadline; its commit state is unknown."""


class ChatService:
    def __init__(
        self,
        configurations: RAGConfigurationService,
        pipeline_factory: Callable[[RAGConfig], Pipeline],
        runs: ChatRunStorePort,
        clock: ClockPort,
        ids: IdGeneratorPort,
        models: ModelService | None = None,
        trace_exporter: TraceExporterPort | None = None,
        environment: str = "",
        *,
        finalization_timeout: float = 10,
    ) -> None:
        self._configurations = configurations
        self._pipeline_factory = pipeline_factory
        self._runs = runs
        self._clock = clock
        self._ids = ids
        self._models = models or ModelService()
        self._trace_exporter = trace_exporter
        label = environment.strip().lower()
        self._environment = "prod" if label == "production" else label
        self._finalization_timeout = finalization_timeout

    def new_context(self, *, sink: EventSinkPort | None = None, cancellation: CancellationPort | None = None) -> RunContext:
        created = self._clock.now().astimezone(timezone.utc)
        trace_export_enabled = self._trace_exporter is not None and getattr(self._trace_exporter, "enabled", True)
        return RunContext(
            turn_id=self._ids.new_id(),
            trace_id=self._ids.new_id(),
            created=created,
            today=created.astimezone(ZoneInfo("Europe/Paris")).date().isoformat(),
            clock=self._clock,
            cancellation=cancellation or Cancellation(),
            sink=sink,
            trace_export_enabled=trace_export_enabled,
        )

    async def _persist(self, run: ChatRun) -> None:
        # Once finalization starts, finish that transaction even on disconnect.
        # A committed completed run must never be replaced with a cancelled run.
        async def persist() -> None:
            try:
                async with timeout(self._finalization_timeout):
                    await self._runs.finalize(run)
            except TimeoutError:
                raise FinalizationTimeout() from None

        saving = asyncio.create_task(persist(), name="chat-finalize-" + run.turn_id)
        while not saving.done():
            try:
                await asyncio.shield(saving)
            except asyncio.CancelledError:
                continue
        saving.result()

    def _export_trace(self, run: ChatRun, context: RunContext) -> None:
        if self._trace_exporter is None or not getattr(self._trace_exporter, "enabled", True):
            return
        try:
            elapsed_ms = run.metrics.elapsed_ms if run.metrics else 0
            self._trace_exporter.export(
                RunTraceExport(
                    turn_id=run.turn_id,
                    trace_id=run.trace_id,
                    environment=self._environment,
                    selected_ministry=run.selected_ministry,
                    model=run.model,
                    status=run.status,
                    started_at=run.timestamp,
                    duration_ms=elapsed_ms,
                    question_preview=bounded_preview(run.question, BOUNDED_TEXT_CHARS),
                    answer_preview=bounded_preview(run.answer, BOUNDED_TEXT_CHARS),
                    stages=tuple(context.export_stages),
                )
            )
        except Exception:
            logger.warning("RAG trace export failed (turn_id=%s)", run.turn_id)

    async def require_individual_storage(self, auth: AuthContext) -> None:
        if auth.user_id is not None:
            await self._runs.require_individual_schema()

    async def complete(
        self,
        request: ChatInput,
        auth: AuthContext,
        *,
        sink: EventSinkPort | None = None,
        cancellation: CancellationPort | None = None,
        context: RunContext | None = None,
        stream: bool = False,
    ) -> tuple[ChatRun, PipelineResult]:
        model = self._models.resolve(request.model, auth.principal)
        await self.require_individual_storage(auth)
        context = context or self.new_context(sink=sink, cancellation=cancellation)
        created = context.created

        def record(status: Literal["completed", "failed", "cancelled"], answer: str = "", sources: tuple[RunSource, ...] = ()) -> ChatRun:
            return ChatRun(
                turn_id=context.turn_id,
                trace_id=context.trace_id,
                timestamp=created,
                group_slug=auth.group_slug,
                session_hash=auth.audit_session_hash,
                conversation_id=request.conversation_id,
                question=request.question,
                answer=answer,
                selected_ministry=model.ministry,
                model=model.id,
                sources=sources,
                events=tuple(context.events),
                diagnostics=trace_payload(context.diagnostics),
                status=status,
                metrics=context.metrics(stream=stream),
                author_user_id=auth.user_id,
            )

        try:
            async with asyncio.timeout(FIRST_TEXT_SECONDS if stream else None) as budget:
                context.first_text_deadline = budget
                try:
                    configuration = await context.stage("configuration", self._configurations.load, project=configuration_trace)
                    context.diagnostics["configuration_revision"] = configuration.config.revision
                    context.diagnostics["configuration_fallback"] = configuration.fallback
                    pipeline = self._pipeline_factory(configuration.config.value)
                    result = await pipeline.run(request, model.ministry, context, stream=stream)
                finally:
                    context.first_text_deadline = None
                    if budget.expired():
                        context.diagnostics["first_text_timeout_seconds"] = FIRST_TEXT_SECONDS
            sources = final_sources(result.items, answer=result.answer)
            run = record("completed", with_sources(result.answer, sources), sources)
            context.cancellation.checkpoint()
            await self._persist(run)
            self._export_trace(run, context)
            return run, result
        except asyncio.CancelledError:
            # A cancelled run never grants access to candidate documents.
            context.diagnostics["partial"] = bool(context.partial_answer)
            context.diagnostics.setdefault("cancellation", "requested")
            try:
                cancelled_run = record("cancelled", context.partial_answer)
                await self._persist(cancelled_run)
            except Exception:
                logger.error("Chat cancellation finalization failed (turn_id=%s)", context.turn_id)
                raise ApplicationError() from None
            self._export_trace(cancelled_run, context)
            raise
        except FinalizationTimeout:
            # The completed run may already be committed: a second record would
            # collide with it or shadow a delivered answer. Report, never retry.
            logger.error("Chat finalization timed out (turn_id=%s)", context.turn_id)
            raise ApplicationError() from None
        except Exception as exc:
            context.diagnostics["error"] = "execution_failed"
            context.diagnostics["partial"] = bool(context.partial_answer)
            if isinstance(exc, InferenceFailure):
                context.diagnostics["inference_attempts"] = attempt_trace(exc.attempts)
                context.diagnostics["partial"] = exc.partial
            try:
                failed_run = record("failed", context.partial_answer)
                await self._persist(failed_run)
            except Exception as finalization_error:
                logger.error("Chat finalization failed (turn_id=%s)", context.turn_id)
                if isinstance(finalization_error, DatabaseUnavailable):
                    raise DatabaseUnavailable() from None
                raise ApplicationError() from None
            self._export_trace(failed_run, context)
            logger.error("Chat execution failed (turn_id=%s)", context.turn_id)
            if isinstance(exc, ApplicationError):
                raise
            raise ApplicationError() from None
