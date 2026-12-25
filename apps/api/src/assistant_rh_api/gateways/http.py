"""Bounded HTTP cleanup plus I/O and retry policy for inference adapters."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import anyio
import httpx

from assistant_rh_api.core.errors import InferenceFailure
from assistant_rh_api.core.models.inference import Attempt, FailureKind
from assistant_rh_api.core.observability import Observation, observe
from assistant_rh_api.gateways.settings import Endpoint, RequestPolicy

T = TypeVar("T")


class WireFailure(Exception):
    def __init__(self, kind: FailureKind, status: int | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.status = status

    def attempt(self, endpoint: Endpoint) -> Attempt:
        return Attempt(endpoint.provider, endpoint.model, self.kind, self.status)


def invalid() -> WireFailure:
    return WireFailure("invalid_response")


def decode_json(raw: bytes | str) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise invalid() from None


logger = logging.getLogger(__name__)
_pending_cleanup: set[asyncio.Task[Any]] = set()


def _reap_cleanup(task: asyncio.Task[Any]) -> None:
    _pending_cleanup.discard(task)
    if not task.cancelled():
        task.exception()


async def drain_cleanup(timeout: float = 2.0) -> None:
    """Drain this event loop's late transport tasks before the clients shut down."""
    loop = asyncio.get_running_loop()
    tasks = {task for task in _pending_cleanup if task.get_loop() is loop and not task.done()}
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning("HTTP cleanup still pending at shutdown: %d", len(pending))
        for task in pending:
            task.cancel()
        await asyncio.wait(pending, timeout=0.2)


async def _join_until(task: asyncio.Task[Any], deadline: float) -> None:
    # asyncio.wait does not wait for a cancelled task's own finally blocks.
    if not task.done():
        await asyncio.wait({task}, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
    if not task.done():
        _pending_cleanup.add(task)
        task.add_done_callback(_reap_cleanup)
        logger.warning("HTTP cleanup exceeded foreground deadline (pending=%d)", len(_pending_cleanup))
        raise TimeoutError


class CancellationSafeStream(httpx.AsyncByteStream):
    """Own reads and bounded cleanup, including HTTPX's automatic EOF close."""

    def __init__(self, stream: httpx.AsyncByteStream, timeout: float, *, deadline: float | None = None, pooled: bool = False) -> None:
        self._stream = stream
        self._timeout = timeout
        self._deadline = deadline
        self._pooled = pooled
        self._closing: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[bytes] | None = None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        iterator = self._stream.__aiter__()
        while True:
            # HTTPcore also closes internally on read errors/cancellation.
            # Own the read so caller cancellation cannot interrupt that cleanup.
            self._reading = asyncio.create_task(anext(iterator))
            try:
                chunk = await asyncio.shield(self._reading)
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                try:
                    await self.aclose()
                except (TimeoutError, httpx.HTTPError):
                    pass
                raise
            yield chunk

    async def _close(self) -> None:
        timeout = self._timeout
        if self._deadline is not None:
            remaining = max(0.0, self._deadline - asyncio.get_running_loop().time())
            timeout = min(timeout, 0.2, remaining + 0.15)
        deadline = asyncio.get_running_loop().time() + timeout
        close = asyncio.create_task(self._stream.aclose())
        try:
            try:
                await _join_until(close, deadline)
            except TimeoutError:
                # HTTPcore marks the stream closed before releasing the pool slot.
                # A cancelled close cannot be retried. Let the tracked task finish.
                if not self._pooled:
                    close.cancel()
                raise
            close.result()
        finally:
            # Give the transport first chance to close, then cancel its read.
            # Both operations share the same deadline, even on timeout.
            if self._reading is not None:
                if not self._reading.done():
                    self._reading.cancel()
                await _join_until(self._reading, deadline)
                if not self._reading.cancelled():
                    self._reading.exception()

    async def aclose(self) -> None:
        # AnyIO shielding alone cannot resist Task.cancel()/asyncio.timeout().
        # Keep ownership of a bounded child task until cleanup has finished.
        if self._closing is not None and self._closing.done():
            return
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        closing = self._closing
        cancelled = None
        with anyio.CancelScope(shield=True):
            while not closing.done():
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                except (TimeoutError, httpx.HTTPError):
                    break
        try:
            if cancelled is not None:
                # Retrieve a possible cleanup error before propagating cancellation.
                if not closing.cancelled():
                    closing.exception()
                raise cancelled
            closing.result()
        finally:
            # A cancellation first received inside the AnyIO shield was deferred.
            await anyio.lowlevel.checkpoint_if_cancelled()


class InferenceHTTP:
    """The caller owns the injected AsyncClient. No global clients or SDK retries."""

    def __init__(self, client: httpx.AsyncClient, policy: RequestPolicy) -> None:
        self.client = client
        self.policy = policy

    def deadline(self) -> float:
        return asyncio.get_running_loop().time() + self.policy.total_timeout

    def remaining(self, deadline: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise WireFailure("timeout")
        return min(remaining, self.policy.timeout)

    @asynccontextmanager
    async def open(self, endpoint: Endpoint, path: str, payload: dict[str, Any], deadline: float) -> AsyncIterator[httpx.Response]:
        response = None
        started = time.monotonic()
        outcome = "ok"
        try:
            request = self.client.build_request(
                "POST",
                endpoint.base_url.rstrip("/") + path,
                headers={"Authorization": f"Bearer {endpoint.api_key}"},
                json=payload,
                timeout=self.remaining(deadline),
            )
            async with asyncio.timeout(self.remaining(deadline)):
                response = await self.client.send(request, stream=True, follow_redirects=False)
            assert isinstance(response.stream, httpx.AsyncByteStream)
            # Leave a small grace for pool cleanup even at EOF on the deadline.
            # Never spend a second full provider timeout on a stalled close.
            response.stream = CancellationSafeStream(
                response.stream, self.policy.timeout, deadline=deadline, pooled="network_stream" in response.extensions
            )
            status = response.status_code
            if status == 429:
                raise WireFailure("rate_limited", status)
            if status in (408, 504):
                raise WireFailure("timeout", status)
            if status >= 500:
                raise WireFailure("unavailable", status)
            if not 200 <= status < 300:
                raise WireFailure("rejected", status)
            yield response
        except (TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
            raise WireFailure("timeout") from None
        except httpx.DecodingError:
            outcome = "invalid_response"
            raise invalid() from None
        except httpx.RequestError:
            outcome = "unavailable"
            raise WireFailure("unavailable") from None
        except WireFailure as exc:
            outcome = exc.kind
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            operation = {"/chat/completions": "chat", "/embeddings": "embeddings", "/rerank": "rerank"}.get(path, "other")
            observe(Observation("provider", operation, outcome, time.monotonic() - started, endpoint.provider, endpoint.model))
            if response is not None:
                try:
                    await response.aclose()
                except (TimeoutError, httpx.HTTPError):
                    pass

    async def chunks(self, response: httpx.Response, deadline: float) -> AsyncIterator[bytes]:
        size = 0
        iterator = response.aiter_bytes()
        while True:
            try:
                async with asyncio.timeout(self.remaining(deadline)):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            size += len(chunk)
            if size > self.policy.max_response_bytes:
                raise invalid()
            yield chunk

    async def retry(self, failure: WireFailure, number: int, deadline: float) -> bool:
        if failure.kind not in ("timeout", "unavailable", "rate_limited") or number >= self.policy.max_attempts:
            return False
        if asyncio.get_running_loop().time() + self.policy.retry_delay >= deadline:
            return False
        await asyncio.sleep(self.policy.retry_delay)
        return True

    async def json(
        self,
        endpoint: Endpoint,
        path: str,
        payload: dict[str, Any],
        decode: Callable[[Any], T],
        attempts: list[Attempt],
        deadline: float,
    ) -> T:
        for number in range(1, self.policy.max_attempts + 1):
            try:
                async with self.open(endpoint, path, payload, deadline) as response:
                    raw = bytearray()
                    async for chunk in self.chunks(response, deadline):
                        raw.extend(chunk)
                    value = decode(decode_json(bytes(raw)))
                attempts.append(Attempt(endpoint.provider, endpoint.model))
                return value
            except WireFailure as exc:
                attempts.append(exc.attempt(endpoint))
                if not await self.retry(exc, number, deadline):
                    break
        raise InferenceFailure(tuple(attempts)) from None
