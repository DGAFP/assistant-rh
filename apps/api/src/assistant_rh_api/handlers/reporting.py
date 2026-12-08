"""Admin reporting HTTP endpoints; requires signed reporting_admin delegation."""

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from assistant_rh_api.core.errors import DatabaseUnavailable
from assistant_rh_api.core.models.reporting import QuestionExportRow
from assistant_rh_api.core.reporting import DEFAULT_EXPORT_LIMIT, ReportingService
from assistant_rh_api.handlers.auth import Authenticated


def _plain_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _plain_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_json(item) for item in value]
    return value


def _serialize_row(row: QuestionExportRow) -> dict[str, object]:
    return {
        "ts": row.ts.isoformat() if row.ts else None,
        "turn_id": row.turn_id,
        "session_id": row.session_id,
        "turn_index": row.turn_index,
        "user_group": row.user_group,
        "selected_ministry": row.selected_ministry,
        "question": row.question,
        "answer": row.answer,
        "theme": row.theme,
        "rag_version": row.rag_version,
        "chunk_selection_mode": row.chunk_selection_mode,
        "dist_after_rerank": _plain_json(row.dist_after_rerank),
        "total_time_ms": row.total_time_ms,
        "feedback_id": row.feedback_id,
        "feedback_ts": row.feedback_ts.isoformat() if row.feedback_ts else None,
        "feedback_stars": row.feedback_stars,
        "feedback_helpful": row.feedback_helpful,
        "feedback_reasons_positive": row.feedback_reasons_positive,
        "feedback_reasons_negative": row.feedback_reasons_negative,
        "feedback_comment": row.feedback_comment,
        "feedback_beta_scope": row.feedback_beta_scope,
        "feedback_error_category": row.feedback_error_category,
        "feedback_ai_reason": row.feedback_ai_reason,
    }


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
        limit: int = DEFAULT_EXPORT_LIMIT,
    ) -> dict:
        page = await service.export_questions(context, since=since, until=until, ministry=ministry, limit=limit)
        response.headers["Cache-Control"] = "no-store"
        return {
            "rows": [_serialize_row(row) for row in page.rows],
            "count": len(page.rows),
            "truncated": page.truncated,
        }

    return router
