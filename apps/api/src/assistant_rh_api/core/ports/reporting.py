"""Reporting persistence boundary."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from assistant_rh_api.core.models.reporting import QuestionExportPage, ReportingSettings


class ReportingStorePort(Protocol):
    async def get_settings(self) -> ReportingSettings: ...

    async def set_questions_sync_enabled(self, enabled: bool, actor_user_id: UUID, now: datetime) -> ReportingSettings: ...

    async def export_questions(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        ministry: str | None = None,
        limit: int = 50_000,
    ) -> QuestionExportPage: ...
