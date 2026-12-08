"""Atomic finalization of a completed run, its served sources and stage events."""

import json
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import datetime, timezone
from uuid import UUID

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from assistant_rh_api.core.errors import DatabaseUnavailable
from assistant_rh_api.core.models.conversations import ChatRun, RunMetrics, RunSource, TraceEvent
from assistant_rh_api.core.ports.conversations import ChatRunStorePort
from assistant_rh_api.db.pool import Database
from assistant_rh_api.db.revisions import freeze_json
from assistant_rh_api.db.run_summary import legacy_summary


def run_access(individual_schema: bool) -> sql.Composed:
    """Named parameters and one fail-closed policy for feedback and source reads.

    Individual runs: author + current ministry right, whatever the current group (DAT v0.4).
    Collective runs: no author, same group + current ministry right.
    """
    return sql.SQL("""
        r.turn_id = %(turn_id)s
        AND {author} IS NOT DISTINCT FROM %(user_id)s::uuid
        AND ({author} IS NOT NULL OR r.user_group = %(group_slug)s)
        AND r.selected_ministry = ANY(%(ministries)s::text[])
    """).format(author=sql.SQL("r.author_user_id" if individual_schema else "NULL::uuid"))


def json_data(value: object) -> object:
    """Detach domain values for JSONB without accepting arbitrary SQL columns."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: json_data(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {key: json_data(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_data(item) for item in value]
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def as_jsonb(value: object) -> Jsonb:
    payload = json_data(value)
    json.dumps(payload, allow_nan=False)
    return Jsonb(payload)


def aware(timestamp: datetime | None) -> datetime | None:
    # Historical chat timestamps are naive UTC; new records require aware UTC.
    if timestamp is None:
        return None
    return timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp


def run_metrics(value: object) -> RunMetrics | None:
    # Ignore keys written by newer releases instead of failing every read of the run.
    if not isinstance(value, Mapping):
        return None
    return RunMetrics(**{f.name: value[f.name] for f in fields(RunMetrics) if f.name in value})


def trace_event(row: dict) -> TraceEvent:
    return TraceEvent(
        row["stage"],
        row["duration_ms"],
        row["status"],
        row["attempt_name"],
        freeze_json(row["input_ref"]),
        freeze_json(row["output_ref"]),
        freeze_json(row["metrics"]),
        row["error_type"],
        row["error_message"],
    )


class ChatRunStore(ChatRunStorePort):
    def __init__(self, database: Database, *, environment: str = "") -> None:
        self._database = database
        # Same label as the legacy logger's _env_label, so both runtimes share rag_trace_events.env.
        label = environment.strip().lower()
        self._environment = "prod" if label == "production" else label

    async def require_individual_schema(self) -> None:
        if not await self._database.individual_feedback_schema():
            raise DatabaseUnavailable()

    async def finalize(self, run: ChatRun) -> None:
        if not re.fullmatch(r"(?:chatcmpl-)?[0-9a-f]{32}", run.turn_id):
            raise ValueError("new completion IDs must contain a full UUID")
        if run.status not in ("completed", "failed", "cancelled") or (run.status != "completed" and run.sources):
            raise ValueError("only completed runs may grant source authority")
        if run.timestamp is None or run.timestamp.tzinfo is None:
            raise ValueError("run timestamp must be timezone aware")
        if run.author_user_id is not None:
            await self.require_individual_schema()
        async with self._database.transaction() as connection:
            # INSERT deliberately refuses collisions; it never overwrites a run
            # or changes the ownership/source authority of an existing answer.
            row = {
                "turn_id": run.turn_id,
                "trace_id": run.trace_id,
                "ts": run.timestamp.astimezone(timezone.utc).replace(tzinfo=None),
                "user_group": run.group_slug,
                "api_session_hash": run.session_hash,
                "conversation_id": run.conversation_id,
                "question": run.question,
                "answer": run.answer,
                "selected_ministry": run.selected_ministry,
                "retrieved": as_jsonb([{"id": s.doc_ref, "source": s.title, "doc_title": s.title, "url": s.url} for s in run.sources]),
                "api_record": as_jsonb(run),
                **legacy_summary(run),
            }
            if row.get("dist_after_rerank") is not None:
                row["dist_after_rerank"] = as_jsonb(row["dist_after_rerank"])
            if run.author_user_id is not None:
                row["author_user_id"] = run.author_user_id
            await connection.execute(
                sql.SQL("INSERT INTO public.chat_runs ({}) VALUES ({})").format(
                    sql.SQL(", ").join(map(sql.Identifier, row)), sql.SQL(", ").join(sql.Placeholder() for _ in row)
                ),
                tuple(row.values()),
            )
            for ordinal, source in enumerate(run.sources):
                await connection.execute(
                    """
                    INSERT INTO public.chat_run_sources (turn_id, ordinal, doc_ref, document_id, title, url)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """,
                    (run.turn_id, ordinal, source.doc_ref, source.document_id, source.title, source.url),
                )
            for index, event in enumerate(run.events):
                await connection.execute(
                    """
                    INSERT INTO public.rag_trace_events
                        (turn_id, trace_id, env, event_index, stage, duration_ms, status, attempt_name,
                         input_ref, output_ref, metrics, error_type, error_message)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    (
                        run.turn_id,
                        run.trace_id,
                        self._environment,
                        index,
                        event.stage,
                        event.duration_ms,
                        event.status,
                        event.attempt_name,
                        as_jsonb(event.input_ref),
                        as_jsonb(event.output_ref),
                        as_jsonb(event.metrics),
                        event.error_type,
                        event.error_message,
                    ),
                )

    async def get(self, turn_id: str) -> ChatRun | None:
        async with self._database.transaction(read_only=True) as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT * FROM public.chat_runs WHERE turn_id = %s", (turn_id,))
                row = await cursor.fetchone()
                if row is None:
                    return None
                await cursor.execute(
                    """
                    SELECT doc_ref, title, url, document_id FROM public.chat_run_sources WHERE turn_id = %s ORDER BY ordinal
                """,
                    (turn_id,),
                )
                records = (row.get("api_record") or {}).get("sources", [])
                source_metadata = {source["doc_ref"]: source for source in records}
                sources = tuple(
                    RunSource(
                        **r,
                        publisher=source_metadata.get(r["doc_ref"], {}).get("publisher", ""),
                        access=source_metadata.get(r["doc_ref"], {}).get("access", "authenticated"),
                    )
                    for r in await cursor.fetchall()
                )
                await cursor.execute(
                    """
                    SELECT stage, duration_ms, status, attempt_name, input_ref, output_ref, metrics, error_type, error_message
                    FROM public.rag_trace_events WHERE turn_id = %s ORDER BY event_index, id
                """,
                    (turn_id,),
                )
                events = tuple(trace_event(row) for row in await cursor.fetchall())
        record = row.get("api_record") or {}
        return ChatRun(
            row["turn_id"],
            row.get("trace_id") or "",
            aware(row["ts"]),
            row.get("user_group") or "",
            row.get("api_session_hash") or "",
            row.get("conversation_id") or "",
            row.get("question") or "",
            row.get("answer") or "",
            row.get("selected_ministry") or "",
            record.get("model", row.get("model")) or "",
            sources,
            events,
            freeze_json(record.get("diagnostics")),
            record.get("status", "completed"),
            run_metrics(record.get("metrics")),
            row.get("author_user_id"),
        )

    async def sources(self, turn_id: str, group_slug: str, *, ministries: tuple[str, ...], user_id: UUID | None = None) -> tuple[RunSource, ...]:
        individual_schema = await self._database.individual_feedback_schema()
        async with self._database.transaction(read_only=True) as connection:
            rows = await (
                await connection.execute(
                    sql.SQL("""
                SELECT s.doc_ref, s.title, s.url, s.document_id, r.api_record FROM public.chat_run_sources s
                JOIN public.chat_runs r ON r.turn_id = s.turn_id
                WHERE {} ORDER BY s.ordinal
            """).format(run_access(individual_schema)),
                    {"turn_id": turn_id, "group_slug": group_slug, "user_id": user_id, "ministries": list(ministries)},
                )
            ).fetchall()
        sources = []
        for row in rows:
            metadata: dict = next((s for s in (row[4] or {}).get("sources", []) if s["doc_ref"] == row[0]), {})
            sources.append(RunSource(row[0], row[1], row[2], row[3], metadata.get("publisher", ""), metadata.get("access", "authenticated")))
        return tuple(sources)

    async def document_source(self, turn_id: str, doc_ref: str, *, ministries: tuple[str, ...], user_id: UUID) -> tuple[str, str] | None:
        await self.require_individual_schema()
        async with self._database.transaction(read_only=True) as connection:
            row = await (
                await connection.execute(
                    sql.SQL("""
                        SELECT s.document_id, r.selected_ministry
                        FROM public.chat_run_sources s JOIN public.chat_runs r ON r.turn_id = s.turn_id
                        WHERE {} AND s.doc_ref = %(doc_ref)s AND s.document_id IS NOT NULL
                    """).format(run_access(True)),
                    {"turn_id": turn_id, "doc_ref": doc_ref, "group_slug": "", "user_id": user_id, "ministries": list(ministries)},
                )
            ).fetchone()
        return row
