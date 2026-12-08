"""Admin reporting use cases; requires signed reporting_admin delegation."""

from datetime import datetime

from assistant_rh_api.core.auth import AuthContext
from assistant_rh_api.core.errors import AdminForbidden, ReportingQueryInvalid
from assistant_rh_api.core.ministry_policy import MINISTRIES
from assistant_rh_api.core.models.reporting import QuestionExportPage, ReportingSettings
from assistant_rh_api.core.ports.reporting import ReportingStorePort
from assistant_rh_api.core.ports.system import ClockPort

DEFAULT_EXPORT_LIMIT = 5_000
MAX_EXPORT_LIMIT = 10_000
REPORTING_ADMIN_SCOPE = "reporting_admin"


class ReportingService:
    def __init__(self, store: ReportingStorePort, clock: ClockPort) -> None:
        self._store = store
        self._clock = clock

    @staticmethod
    def _require_reporting_admin(auth: AuthContext) -> None:
        if auth.delegation is None or REPORTING_ADMIN_SCOPE not in auth.delegation.scopes:
            raise AdminForbidden()

    async def get_settings(self, auth: AuthContext) -> ReportingSettings:
        self._require_reporting_admin(auth)
        return await self._store.get_settings()

    async def set_questions_sync_enabled(self, enabled: bool, auth: AuthContext) -> ReportingSettings:
        self._require_reporting_admin(auth)
        assert auth.delegation is not None
        return await self._store.set_questions_sync_enabled(enabled, auth.delegation.user_id, self._clock.now())

    async def export_questions(
        self,
        auth: AuthContext,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        ministry: str | None = None,
        limit: int = DEFAULT_EXPORT_LIMIT,
    ) -> QuestionExportPage:
        self._require_reporting_admin(auth)
        normalized_ministry = ministry.strip().lower() if isinstance(ministry, str) and ministry.strip() else None
        if normalized_ministry is not None and normalized_ministry not in MINISTRIES:
            raise ReportingQueryInvalid()
        if (since is not None and since.tzinfo is None) or (until is not None and until.tzinfo is None):
            raise ReportingQueryInvalid()
        if since is not None and until is not None and since > until:
            raise ReportingQueryInvalid()
        if not 1 <= limit <= MAX_EXPORT_LIMIT:
            raise ReportingQueryInvalid()
        return await self._store.export_questions(since=since, until=until, ministry=normalized_ministry, limit=limit)
