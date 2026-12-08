"""One-shot reconciliation for a scheduled Kubernetes/Scaleway Job, independent of Streamlit."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
from psycopg.rows import dict_row

from .db_helpers import get_dsn
from .feedback_grist import (
    FeedbackGristClient,
    FeedbackGristConfig,
    FeedbackGristError,
    build_feedback_records,
    build_question_records,
    feedback_columns,
    feedback_source_environment,
    question_columns,
)
from .feedback_source import FEEDBACK_SELECT, QUESTIONS_SELECT

# Session lock: released on disconnect, including a killed or timed-out job.
# Shared by scheduled invocations against the same source database.
SYNC_LOCK = 567561
DEFAULT_QUESTIONS_WINDOW_HOURS = 48


def parse_since(value: str) -> datetime:
    """Date-only boundaries mean midnight in Paris, just like the dashboard."""
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Date de début requise au format ISO (ex. 2026-08-21).") from None
    return instant if instant.tzinfo else instant.replace(tzinfo=ZoneInfo("Europe/Paris"))


def _default_questions_window_hours() -> int:
    raw = os.getenv("GRIST_QUESTIONS_WINDOW_HOURS", str(DEFAULT_QUESTIONS_WINDOW_HOURS)).strip()
    if not raw:
        return DEFAULT_QUESTIONS_WINDOW_HOURS
    try:
        hours = int(raw)
    except ValueError:
        raise FeedbackGristError("GRIST_QUESTIONS_WINDOW_HOURS doit être un entier positif ou nul.") from None
    if hours < 0:
        raise FeedbackGristError("GRIST_QUESTIONS_WINDOW_HOURS doit être positif ou nul.")
    return hours


def _is_questions_sync_enabled(connection: psycopg.Connection) -> bool:
    reg = connection.execute("SELECT to_regclass('public.reporting_settings') AS name").fetchone()
    if not reg or reg["name"] is None:
        return True
    row = connection.execute("SELECT grist_questions_sync_enabled FROM public.reporting_settings WHERE id = 1").fetchone()
    return True if row is None else bool(row["grist_questions_sync_enabled"])


def reconcile(
    since: datetime,
    *,
    dry_run: bool = False,
    questions_window_hours: int | None = None,
) -> dict:
    # Legacy feedback timestamps store UTC without a timezone. Bind the same
    # PostgreSQL type so the session TimeZone cannot shift the comparison.
    since = since if since.tzinfo else since.replace(tzinfo=ZoneInfo("Europe/Paris"))
    cutoff = since.astimezone(timezone.utc).replace(tzinfo=None)
    window_hours = _default_questions_window_hours() if questions_window_hours is None else questions_window_hours
    if window_hours < 0:
        raise FeedbackGristError("questions_window_hours doit être positif ou nul.")
    config = FeedbackGristConfig.from_env()
    environment = feedback_source_environment()
    with psycopg.connect(
        get_dsn(),
        connect_timeout=10,
        autocommit=True,
        options="-c default_transaction_read_only=on -c statement_timeout=30000",
        row_factory=dict_row,
    ) as connection:
        if not connection.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (SYNC_LOCK,)).fetchone()["acquired"]:
            return {
                "status": "already_running",
                "environment": environment,
                "questions_status": "skipped" if config.questions_table_id else "not_configured",
            }
        rows = connection.execute(FEEDBACK_SELECT + " WHERE f.ts >= %s ORDER BY f.ts, f.id", (cutoff,)).fetchall()
        data = pd.DataFrame(rows)
        # Validate even in dry-run mode, without contacting Grist.
        records = build_feedback_records(data, environment)

        questions_data = pd.DataFrame()
        questions_records: list[dict] = []
        questions_status = "not_configured"
        if config.questions_table_id:
            if not _is_questions_sync_enabled(connection):
                questions_status = "disabled_by_admin"
            else:
                if window_hours > 0:
                    window_cutoff_aware = datetime.now(timezone.utc) - timedelta(hours=window_hours)
                    window_cutoff = window_cutoff_aware.replace(tzinfo=None)
                    question_rows = connection.execute(
                        QUESTIONS_SELECT
                        + " WHERE r.ts >= %s AND (r.ts >= %s OR f.ts >= %s OR f.ai_analyzed_at >= %s) ORDER BY r.ts, r.turn_id",
                        (cutoff, window_cutoff, window_cutoff, window_cutoff_aware),
                    ).fetchall()
                else:
                    question_rows = connection.execute(
                        QUESTIONS_SELECT + " WHERE r.ts >= %s ORDER BY r.ts, r.turn_id",
                        (cutoff,),
                    ).fetchall()
                questions_data = pd.DataFrame(question_rows)
                questions_records = build_question_records(questions_data, environment)
                questions_status = "dry_run" if dry_run else "pending"

        report = {
            "environment": environment,
            "since": since.isoformat(),
            "total": len(records),
            "groups": data["user_group"].fillna("unknown").value_counts().to_dict() if rows else {},
            "questions_status": questions_status,
            "questions_total": len(questions_records),
            "questions_synced": 0,
        }
        if dry_run:
            return {**report, "status": "dry_run"}

        client = FeedbackGristClient(config)
        result = client.sync_records(
            records,
            table_id=config.table_id,
            expected_columns=feedback_columns(),
        )
        synced = result.synced
        errors: list[str] = [result.error] if result.error else []

        if questions_status == "pending":
            q_result = client.sync_records(
                questions_records,
                table_id=config.questions_table_id,
                expected_columns=question_columns(),
            )
            report["questions_synced"] = q_result.synced
            if q_result.error:
                report["questions_status"] = "error"
                report["questions_error"] = q_result.error
                errors.append(q_result.error)
            else:
                report["questions_status"] = "synced"

        status = "error" if errors else "synced"
        out = {**report, "status": status, "synced": synced}
        if errors:
            out["error"] = "; ".join(errors)
        return out


def _fallback_environment() -> str:
    try:
        return feedback_source_environment()
    except Exception:
        return "unknown"


def _safe_status_line(report: dict) -> str:
    env = report.get("environment") or _fallback_environment()
    questions_status = report.get("questions_status") or ("error" if report.get("status") == "error" else "not_configured")
    return (
        "feedback_grist_sync_finished"
        f" environment={env}"
        f" status={report.get('status', 'error')}"
        f" feedbacks_total={int(report.get('total', 0) or 0)}"
        f" feedbacks_synced={int(report.get('synced', 0) or 0)}"
        f" questions_status={questions_status}"
        f" questions_total={int(report.get('questions_total', 0) or 0)}"
        f" questions_synced={int(report.get('questions_synced', 0) or 0)}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Synchroniser tous les feedbacks du périmètre vers Grist, sans toucher aux annotations humaines.")
    parser.add_argument("--since", type=parse_since, default=os.getenv("GRIST_FEEDBACK_SINCE"), help="Date ISO inclusive ; ou GRIST_FEEDBACK_SINCE.")
    parser.add_argument("--dry-run", action="store_true", help="Lire et valider le périmètre sans contacter Grist.")
    parser.add_argument(
        "--questions-window-hours",
        type=int,
        default=None,
        help="Fenêtre incrémentale (heures) pour Questions ; 0 = tout depuis --since.",
    )
    args = parser.parse_args(argv)
    if args.since is None:
        parser.error("--since ou GRIST_FEEDBACK_SINCE est obligatoire : aucun élargissement implicite à tout l’historique.")
    try:
        report = reconcile(args.since, dry_run=args.dry_run, questions_window_hours=args.questions_window_hours)
    except FeedbackGristError as exc:
        report = {"status": "error", "environment": _fallback_environment(), "questions_status": "error", "error": str(exc)}
    except Exception as exc:
        # DB/provider exceptions can contain DSNs, queries or feedback content.
        report = {
            "status": "error",
            "environment": _fallback_environment(),
            "questions_status": "error",
            "error": f"Échec de synchronisation ({type(exc).__name__}).",
        }
    print(json.dumps(report, ensure_ascii=False))
    print(_safe_status_line(report))
    return 1 if report["status"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
