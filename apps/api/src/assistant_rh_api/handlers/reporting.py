"""Admin reporting HTTP endpoints; requires signed reporting_admin delegation."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from assistant_rh_api.core.errors import DatabaseUnavailable
from assistant_rh_api.core.reporting import MAX_EXPORT_LIMIT, ReportingService
from assistant_rh_api.db.run_store import json_data
from assistant_rh_api.handlers.auth import Authenticated


class ReportingSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    grist_questions_sync_enabled: bool


def get_reporting_service(request: Request) -> ReportingService:
    service = request.app.state.reporting_service
    if service is None:
        raise DatabaseUnavailable()
    return service


ReportingServiceDependency = Annotated[ReportingService, Depends(get_reporting_service)]


def create_reporting_router() -> APIRouter:
    router = APIRouter(prefix="/v1/admin/reporting")

    @router.get("/settings")
    async def get_settings(context: Authenticated, service: ReportingServiceDependency, response: Response) -> dict:
        settings = await service.get_settings(context)
        response.headers["Cache-Control"] = "no-store"
        return {
            "grist_questions_sync_enabled": settings.grist_questions_sync_enabled,
            "updated_at": settings.updated_at.isoformat() if settings.updated_at else None,
        }

    @router.patch("/settings")
    async def patch_settings(
        body: ReportingSettingsPatch,
        context: Authenticated,
        service: ReportingServiceDependency,
        response: Response,
    ) -> dict:
        settings = await service.set_questions_sync_enabled(body.grist_questions_sync_enabled, context)
        response.headers["Cache-Control"] = "no-store"
        return {
            "grist_questions_sync_enabled": settings.grist_questions_sync_enabled,
            "updated_at": settings.updated_at.isoformat() if settings.updated_at else None,
        }

    @router.get("/export")
    async def export_questions(
        context: Authenticated,
        service: ReportingServiceDependency,
        response: Response,
        since: datetime | None = None,
        until: datetime | None = None,
        ministry: str | None = None,
        limit: int = MAX_EXPORT_LIMIT,
    ) -> dict:
        page = await service.export_questions(context, since=since, until=until, ministry=ministry, limit=limit)
        response.headers["Cache-Control"] = "no-store"
        return {
            "rows": [json_data(row) for row in page.rows],
            "count": len(page.rows),
            "truncated": page.truncated,
        }

    return router
