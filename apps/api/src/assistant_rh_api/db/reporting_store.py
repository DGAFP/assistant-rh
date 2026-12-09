"""PostgreSQL adapter for admin reporting settings and unified question+feedback export."""

import json
from datetime import datetime, timezone
from uuid import UUID

from psycopg.rows import dict_row

from assistant_rh_api.core.models.reporting import QuestionExportPage, QuestionExportRow, ReportingSettings
from assistant_rh_api.core.ports.reporting import ReportingStorePort
from assistant_rh_api.db.pool import Database
from assistant_rh_api.db.revisions import freeze_json
from assistant_rh_api.db.run_store import aware

_UNIFIED_QUESTIONS_SQL = """
SELECT
    r.ts,
    r.turn_id,
    COALESCE(NULLIF(r.conversation_id, ''), r.session_id, '') AS session_id,
    r.turn_index,
    COALESCE(r.user_group, '') AS user_group,
    COALESCE(r.selected_ministry, '') AS selected_ministry,
    COALESCE(r.question, '') AS question,
    COALESCE(r.answer, '') AS answer,
    COALESCE(
        NULLIF(r.v3_detected_theme, ''),
        NULLIF(f.theme, ''),
        (
            SELECT e.output_ref->'result'->>'theme'
            FROM public.rag_trace_events e
            WHERE e.turn_id = r.turn_id AND e.stage = 'query-processor'
            ORDER BY e.event_index DESC
            LIMIT 1
        ),
        ''
    ) AS theme,
    COALESCE(r.rag_version, '') AS rag_version,
    COALESCE(r.chunk_selection_mode, '') AS chunk_selection_mode,
    COALESCE(CAST(r.dist_after_rerank AS TEXT), CAST(r.retrieved AS TEXT)) AS dist_after_rerank,
    r.total_time_ms,
    f.id AS feedback_id,
    f.ts AS feedback_ts,
    f.stars AS feedback_stars,
    f.helpful AS feedback_helpful,
    COALESCE(f.reasons_positive, '') AS feedback_reasons_positive,
    COALESCE(f.reasons_negative, '') AS feedback_reasons_negative,
    COALESCE(f.comment, '') AS feedback_comment,
    COALESCE(f.beta_scope, '') AS feedback_beta_scope,
    COALESCE(f.error_category, '') AS feedback_error_category,
    COALESCE(f.ai_reason, '') AS feedback_ai_reason
FROM public.chat_runs r
LEFT JOIN LATERAL (
    SELECT
        cf.id, cf.ts, cf.stars, cf.helpful, cf.reasons_positive, cf.reasons_negative,
        cf.comment, cf.beta_scope, cf.theme, cf.error_category, cf.ai_reason
    FROM public.chat_feedbacks cf
    WHERE cf.turn_id = r.turn_id
    ORDER BY cf.ts DESC NULLS LAST, cf.id DESC
    LIMIT 1
) f ON TRUE
"""


def _parse_json_or_text(value: object) -> object:
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return value
        return None
    return value


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


class ReportingStore(ReportingStorePort):
    def __init__(self, database: Database) -> None:
        self._database = database

    async def get_settings(self) -> ReportingSettings:
        async with self._database.transaction(read_only=True) as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT grist_questions_sync_enabled, updated_at FROM public.reporting_settings WHERE id = 1")
                row = await cursor.fetchone()
        if row is None:
            return ReportingSettings(grist_questions_sync_enabled=True, updated_at=None)
        return ReportingSettings(bool(row["grist_questions_sync_enabled"]), aware(row["updated_at"]))

    async def set_questions_sync_enabled(self, enabled: bool, actor_user_id: UUID, now: datetime) -> ReportingSettings:
        if now.tzinfo is None:
            raise ValueError("reporting settings timestamp must be timezone aware")
        async with self._database.transaction() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO public.reporting_settings (id, grist_questions_sync_enabled, updated_at, updated_by_user_id)
                    VALUES (1, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        grist_questions_sync_enabled = EXCLUDED.grist_questions_sync_enabled,
                        updated_at = EXCLUDED.updated_at,
                        updated_by_user_id = EXCLUDED.updated_by_user_id
                    RETURNING grist_questions_sync_enabled, updated_at
                    """,
                    (enabled, now, actor_user_id),
                )
                row = await cursor.fetchone()
        assert row is not None
        return ReportingSettings(bool(row["grist_questions_sync_enabled"]), aware(row["updated_at"]))

    async def export_questions(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        ministry: str | None = None,
        limit: int = 50_000,
    ) -> QuestionExportPage:
        clauses: list[str] = []
        params: list[object] = []
        if since is not None:
            clauses.append("r.ts >= %s")
            params.append(_naive_utc(since))
        if until is not None:
            clauses.append("r.ts <= %s")
            params.append(_naive_utc(until))
        if ministry is not None:
            clauses.append("r.selected_ministry = %s")
            params.append(ministry)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        query = f"{_UNIFIED_QUESTIONS_SQL}{where_sql} ORDER BY r.ts DESC NULLS LAST, r.turn_id DESC LIMIT %s"
        params.append(limit + 1)

        async with self._database.transaction(read_only=True) as connection:
            await connection.execute("SET LOCAL statement_timeout = '20s'")
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, tuple(params))
                fetched = await cursor.fetchall()

        truncated = len(fetched) > limit
        rows = tuple(
            QuestionExportRow(
                ts=aware(row["ts"]),
                turn_id=row["turn_id"],
                session_id=row["session_id"],
                turn_index=row["turn_index"],
                user_group=row["user_group"],
                selected_ministry=row["selected_ministry"],
                question=row["question"],
                answer=row["answer"],
                theme=row["theme"],
                rag_version=row["rag_version"],
                chunk_selection_mode=row["chunk_selection_mode"],
                dist_after_rerank=freeze_json(_parse_json_or_text(row["dist_after_rerank"])),
                total_time_ms=row["total_time_ms"],
                feedback_id=row["feedback_id"],
                feedback_ts=aware(row["feedback_ts"]),
                feedback_stars=(row["feedback_stars"] + 1) if row["feedback_stars"] is not None else None,
                feedback_helpful=row["feedback_helpful"],
                feedback_reasons_positive=row["feedback_reasons_positive"],
                feedback_reasons_negative=row["feedback_reasons_negative"],
                feedback_comment=row["feedback_comment"],
                feedback_beta_scope=row["feedback_beta_scope"],
                feedback_error_category=row["feedback_error_category"],
                feedback_ai_reason=row["feedback_ai_reason"],
            )
            for row in fetched[:limit]
        )
        return QuestionExportPage(rows=rows, truncated=truncated)
