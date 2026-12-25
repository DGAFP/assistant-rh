"""Request-owned execution state and values shared by non-stream and streaming execution."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal, Protocol

from assistant_rh_api.core.errors import InferenceFailure
from assistant_rh_api.core.models.configuration import JsonValue
from assistant_rh_api.core.models.context import ContextItem
from assistant_rh_api.core.models.conversations import RunMetrics, TraceEvent
from assistant_rh_api.core.models.inference import Message, TokenUsage
from assistant_rh_api.core.models.tracing import StageTraceExport
from assistant_rh_api.core.observability import Observation, capture_chat_attempts, observe
from assistant_rh_api.core.ports.system import ClockPort
from assistant_rh_api.core.trace_values import attempt_trace, trace_payload

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChatInput:
    model: str
    question: str
    history: tuple[Message, ...] = ()
    conversation_id: str = ""


@dataclass(frozen=True, slots=True)
class PipelineEvent:
    turn_id: str
    stage: str
    phase: Literal["started", "completed", "failed", "cancelled", "delta"]
    attempt_name: str = ""
    text: str = ""


class EventSinkPort(Protocol):
    async def publish(self, event: PipelineEvent) -> None:
        """Observe progress with backpressure; the transport sink owns its bounded queue."""
        ...


class CancellationPort(Protocol):
    def checkpoint(self) -> None:
        """Raise asyncio.CancelledError when cooperative cancellation is requested."""
        ...


class Cancellation:
    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def checkpoint(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError()


@dataclass(slots=True)
class RunContext:
    turn_id: str
    trace_id: str
    created: datetime
    today: str
    clock: ClockPort
    cancellation: CancellationPort = field(default_factory=Cancellation)
    sink: EventSinkPort | None = None
    trace_export_enabled: bool = False
    events: list[TraceEvent] = field(default_factory=list)
    export_stages: list[StageTraceExport] = field(default_factory=list)
    diagnostics: dict[str, JsonValue] = field(default_factory=dict)
    partial_answer: str = ""
    first_text_deadline: asyncio.Timeout | None = field(default=None, init=False, repr=False)
    started_at: float = field(init=False)
    first_token_at: float | None = None
    generation_started_at: float | None = None

    def __post_init__(self) -> None:
        self.started_at = self.clock.monotonic()

    def metrics(self, *, stream: bool) -> RunMetrics:
        first = self.first_token_at
        generation = self.generation_started_at
        return RunMetrics(
            elapsed_ms=max(0, int((self.clock.monotonic() - self.started_at) * 1000)),
            stream=stream,
            first_token_ms=max(0, int((first - self.started_at) * 1000)) if first is not None else None,
            generation_first_token_ms=max(0, int((first - generation) * 1000)) if first is not None and generation is not None else None,
        )

    async def publish(self, stage: str, phase: Literal["started", "completed", "failed", "cancelled", "delta"], attempt: str = "") -> None:
        if self.sink is not None:
            await self.sink.publish(PipelineEvent(self.turn_id, stage, phase, attempt))

    def generation_started(self) -> None:
        self.generation_started_at = self.clock.monotonic()

    def first_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = self.clock.monotonic()
            if self.first_text_deadline is not None and not self.first_text_deadline.expired():
                self.first_text_deadline.reschedule(None)

    async def delta(self, text: str) -> None:
        self.cancellation.checkpoint()
        if text:
            self.first_token()
        self.partial_answer += text
        if self.sink is not None and text:
            await self.sink.publish(PipelineEvent(self.turn_id, "generator", "delta", text=text))

    async def stage[T](
        self,
        name: str,
        operation: Callable[[], Awaitable[T]],
        *,
        project: Callable[[T], JsonValue],
        measure: Callable[[T], JsonValue] | None = None,
        export: Callable[[T], StageTraceExport] | None = None,
        attempt: str = "",
    ) -> T:
        self.cancellation.checkpoint()
        start = self.clock.monotonic()
        attempts = []
        try:
            await self.publish(name, "started", attempt)
            with capture_chat_attempts() as attempts:
                result = await operation()
            self.cancellation.checkpoint()
            output = trace_payload(project(result))
        except (Exception, asyncio.CancelledError) as exc:
            elapsed_ms = max(0, int((self.clock.monotonic() - start) * 1000))
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            metrics = None
            if isinstance(exc, InferenceFailure):
                metrics = trace_payload({"inference_attempts": attempt_trace(exc.attempts)})
            elif isinstance(exc, asyncio.CancelledError) and attempts:
                expired = self.first_text_deadline is not None and self.first_text_deadline.expired()
                metrics = trace_payload(
                    {
                        "interruption": "first_text_timeout" if expired else "cancelled",
                        "inference_attempts": tuple(
                            {
                                "provider": item.provider,
                                "model": item.model,
                                "error": item.outcome,
                                "fallback": i > 0 and item.provider != attempts[i - 1].provider,
                            }
                            for i, item in enumerate(attempts)
                        ),
                    }
                )
            self.events.append(
                TraceEvent(
                    stage=name,
                    duration_ms=elapsed_ms,
                    status=status,
                    attempt_name=attempt,
                    metrics=metrics,
                    error_type="cancelled" if status == "cancelled" else "stage_failed",
                )
            )
            if export is not None and self.trace_export_enabled:
                self.export_stages.append(
                    StageTraceExport(
                        stage=name,
                        attempt_name=attempt,
                        duration_ms=elapsed_ms,
                        status=status,
                        error_type="cancelled" if status == "cancelled" else "stage_failed",
                    )
                )
            observe(Observation("stage", name, status, max(0, self.clock.monotonic() - start)))
            try:
                await self.publish(name, "cancelled" if status == "cancelled" else "failed", attempt)
            except (Exception, asyncio.CancelledError):
                # A disconnected observer must not replace the stage's failure.
                pass
            raise
        elapsed_ms = max(0, int((self.clock.monotonic() - start) * 1000))
        self.events.append(
            TraceEvent(
                stage=name,
                duration_ms=elapsed_ms,
                status="ok",
                attempt_name=attempt,
                output_ref=output,
                metrics=trace_payload(measure(result)) if measure is not None else None,
            )
        )
        if export is not None and self.trace_export_enabled:
            try:
                self.export_stages.append(replace(export(result), duration_ms=elapsed_ms, attempt_name=attempt))
            except Exception as exc:
                logger.warning("RAG stage trace export skipped (stage=%s, error=%s)", name, type(exc).__name__)
        observe(Observation("stage", name, "ok", max(0, self.clock.monotonic() - start)))
        await self.publish(name, "completed", attempt)
        return result


@dataclass(frozen=True, slots=True)
class PipelineResult:
    answer: str
    items: tuple[ContextItem, ...] = ()
    usage: TokenUsage = TokenUsage(0, 0, 0)
