"""Best-effort trace export boundary; failures must never break chat execution."""

from typing import Protocol

from assistant_rh_api.core.models.tracing import RunTraceExport


class TraceExporterPort(Protocol):
    def export(self, trace: RunTraceExport) -> None: ...
