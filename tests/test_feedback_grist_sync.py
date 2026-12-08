"""Scheduled reconciliation: scope, repeated updates, isolation, Questions 2A and failures."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import psycopg
import pytest
from assistant_rh_rag_pipeline import feedback_grist_sync as job
from test_feedback_grist import GristServer


@pytest.fixture
def source(monkeypatch):
    for key, value in {
        "GRIST_API_BASE_URL": "https://grist.example.test",
        "GRIST_FEEDBACK_DOC_ID": "feedback-doc",
        "GRIST_FEEDBACK_TABLE_ID": "Feedbacks",
        "GRIST_API_KEY": "secret-key",
        "APP_SCALEWAY_ENV": "production",
        "APP_DB_TARGET": "scaleway",
        "SCW_POSTGRES_DSN": "postgresql://secret-dsn",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GRIST_FEEDBACK_SINCE", raising=False)
    monkeypatch.delenv("GRIST_QUESTIONS_TABLE_ID", raising=False)
    monkeypatch.delenv("GRIST_QUESTIONS_WINDOW_HOURS", raising=False)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.create_function(
        "to_regclass",
        1,
        lambda name: name
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name.split(".")[-1],),
        ).fetchone()
        else None,
    )
    db.execute("""CREATE TABLE chat_feedbacks (
        id INTEGER, ts TEXT, turn_id TEXT, turn_idx INTEGER, helpful BOOLEAN, reasons TEXT,
        reasons_positive TEXT, reasons_negative TEXT, comment TEXT, stars INTEGER, session_id TEXT,
        question TEXT, answer TEXT, error_category TEXT, ai_reason TEXT, ai_analyzed_at TEXT,
        beta_scope TEXT, theme TEXT)""")
    db.execute("""CREATE TABLE chat_runs (
        turn_id TEXT, ts TEXT, session_id TEXT, conversation_id TEXT, turn_index INTEGER,
        question TEXT, answer TEXT, v3_detected_theme TEXT, user_group TEXT,
        selected_ministry TEXT, dist_after_rerank TEXT, retrieved TEXT, rag_version TEXT,
        chunk_selection_mode TEXT, total_time_ms INTEGER)""")
    db.execute("""CREATE TABLE rag_trace_events (
        turn_id TEXT, stage TEXT, event_index INTEGER, output_ref TEXT)""")
    db.execute("""CREATE TABLE reporting_settings (
        id INTEGER PRIMARY KEY, grist_questions_sync_enabled BOOLEAN)""")
    db.execute("INSERT INTO reporting_settings (id, grist_questions_sync_enabled) VALUES (1, 1)")
    db.execute(
        "INSERT INTO chat_runs (turn_id, ts, conversation_id, question, answer, user_group, retrieved) "
        "VALUES ('t1', '2026-08-21T08:00:00', 'conv-t1', 'Question', 'Réponse', 'new-group', '[]')"
    )
    db.execute(
        "INSERT INTO rag_trace_events (turn_id, stage, event_index, output_ref) "
        "VALUES ('t1', 'query-processor', 0, '{\"result\": {\"theme\": \"conges\"}}')"
    )
    db.executemany(
        "INSERT INTO chat_feedbacks (id, ts, turn_id) VALUES (?, ?, ?)",
        # Match the legacy PostgreSQL column: naive UTC timestamps.
        [(1, "2026-08-20T21:59:59", None), (2, "2026-08-20T22:00:00", "t1"), (3, "2026-09-21T10:00:00", None)],
    )
    server = GristServer()
    monkeypatch.setattr("requests.request", server.request)
    connection = Mock()

    def execute(query, params=()):
        if "pg_try_advisory_lock" in query:
            return Mock(fetchone=lambda: {"acquired": True})
        sqlite_params = tuple(p.isoformat() if isinstance(p, datetime) else p for p in params)
        cursor = db.execute(query.replace("public.", "").replace("%s", "?"), sqlite_params)
        return Mock(fetchone=lambda: (dict(row) if (row := cursor.fetchone()) else None), fetchall=lambda: [dict(row) for row in cursor.fetchall()])

    connection.execute.side_effect = execute

    @contextmanager
    def connect(*args, **kwargs):
        assert kwargs["autocommit"] is True
        assert "default_transaction_read_only=on" in kwargs["options"]
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(job.psycopg, "connect", connect)
    yield db, server, connection
    db.close()


def _parse_json_report(stdout: str) -> dict:
    return json.loads(stdout.splitlines()[0])


def test_new_groups_orphans_and_updates_are_reconciled_without_touching_annotations(source):
    db, server, connection = source
    since = job.parse_since("2026-08-21")
    first = job.reconcile(since)
    assert first["total"] == first["synced"] == 2
    assert first["groups"] == {"new-group": 1, "unknown": 1}
    assert first["questions_status"] == "not_configured"
    assert set(server.rows) == {("production", "2"), ("production", "3")}
    assert server.rows[("production", "2")]["question"] == "Question"
    assert server.rows[("production", "2")]["answer"] == "Réponse"
    assert server.rows[("production", "2")]["session_id"] == "conv-t1"
    assert server.rows[("production", "2")]["theme"] == "conges"
    server.rows[("production", "2")].update(traite=True, hors_champs=False, missing_document=True)
    db.execute("UPDATE chat_feedbacks SET ai_reason = 'Analyse corrigée' WHERE id = 2")
    job.reconcile(since)
    assert len(server.rows) == 2
    assert server.rows[("production", "2")]["ai_reason"] == "Analyse corrigée"
    assert server.rows[("production", "2")]["traite"] is True
    assert server.rows[("production", "2")]["hors_champs"] is False
    assert server.rows[("production", "2")]["missing_document"] is True
    assert connection.close.call_count == 2


def test_questions_2a_syncs_all_questions_and_respects_admin_toggle(source, monkeypatch):
    db, server, _ = source
    monkeypatch.setenv("GRIST_QUESTIONS_TABLE_ID", "Questions")
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    recent_ts = (now_naive - timedelta(hours=2)).isoformat()
    old_run_ts = "2026-09-01T10:00:00"
    db.execute(
        "INSERT INTO chat_runs (turn_id, ts, conversation_id, question, answer, user_group, selected_ministry) "
        "VALUES ('t-recent', ?, 'conv-2', 'Question récente sans feedback', 'Réponse récente', '@conversations', 'matte')",
        (recent_ts,),
    )
    db.execute(
        "INSERT INTO chat_runs (turn_id, ts, conversation_id, question, answer, user_group, selected_ministry) "
        "VALUES ('t-old-with-recent-fb', ?, 'conv-3', 'Ancienne question', 'Ancienne réponse', '@conversations', 'masa')",
        (old_run_ts,),
    )
    db.execute(
        "INSERT INTO chat_feedbacks (id, ts, turn_id, stars) VALUES (4, ?, 't-old-with-recent-fb', 4)",
        (recent_ts,),
    )
    since = job.parse_since("2026-08-21")
    report = job.reconcile(since, questions_window_hours=48)
    assert report["status"] == "synced"
    assert report["questions_status"] == "synced"
    assert report["questions_total"] == 2
    assert report["questions_synced"] == 2
    assert set(server.rows_by_table["Questions"]) == {
        ("production", "t-recent"),
        ("production", "t-old-with-recent-fb"),
    }
    assert server.rows_by_table["Questions"][("production", "t-old-with-recent-fb")]["feedback_stars"] == 5

    # Full backfill (window=0) picks up t1 as well.
    full_report = job.reconcile(since, questions_window_hours=0)
    assert full_report["questions_total"] == 3
    assert ("production", "t1") in server.rows_by_table["Questions"]

    # Admin toggle disables Questions 2A without affecting Feedbacks sync.
    db.execute("UPDATE reporting_settings SET grist_questions_sync_enabled = 0 WHERE id = 1")
    disabled_report = job.reconcile(since)
    assert disabled_report["status"] == "synced"
    assert disabled_report["questions_status"] == "disabled_by_admin"
    assert disabled_report["questions_synced"] == 0
    assert disabled_report["synced"] == 3


def test_dry_run_reads_scope_but_never_contacts_grist(source, capsys):
    _, server, _ = source
    assert job.main(["--since", "2026-08-21", "--dry-run"]) == 0
    out = capsys.readouterr().out
    report = _parse_json_report(out)
    assert report["total"] == 2
    assert report["status"] == "dry_run"
    assert "feedback_grist_sync_finished environment=production status=dry_run" in out
    assert not server.calls


def test_concurrent_job_skips_and_disconnects(source, monkeypatch, capsys):
    _, server, connection = source
    monkeypatch.setenv("GRIST_QUESTIONS_TABLE_ID", "Questions")
    connection.execute.side_effect = lambda *args: Mock(fetchone=lambda: {"acquired": False})
    assert job.main(["--since", "2026-08-21"]) == 0
    out = capsys.readouterr().out
    assert _parse_json_report(out)["status"] == "already_running"
    assert "feedback_grist_sync_finished environment=production status=already_running" in out
    assert "questions_status=skipped" in out
    assert not server.calls
    assert connection.execute.call_count == 1
    connection.close.assert_called_once()


def test_timeout_after_write_fails_then_retries_without_duplicates(source, capsys):
    _, server, _ = source
    server.fail_after = 1
    assert job.main(["--since", "2026-08-21"]) == 1
    assert _parse_json_report(capsys.readouterr().out)["status"] == "error"
    assert job.main(["--since", "2026-08-21"]) == 0
    assert len(server.rows) == 2


def test_database_failure_is_nonzero_without_leaking_credentials(source, capsys):
    _, _, connection = source
    connection.execute.side_effect = psycopg.OperationalError("postgresql://secret-dsn private feedback")
    assert job.main(["--since", "2026-08-21"]) == 1
    output = capsys.readouterr().out
    assert "OperationalError" in output
    assert "secret-dsn" not in output
    assert "private feedback" not in output
    assert "feedback_grist_sync_finished environment=production status=error" in output
    assert "questions_status=error" in output
    connection.close.assert_called_once()


def test_scope_is_required_before_database_access(source):
    _, _, connection = source
    with pytest.raises(SystemExit) as error:
        job.main([])
    assert error.value.code == 2
    connection.execute.assert_not_called()


def test_scope_can_be_configured_in_scaleway(source, monkeypatch, capsys):
    monkeypatch.setenv("GRIST_FEEDBACK_SINCE", "2026-08-21")
    assert job.main(["--dry-run"]) == 0
    assert _parse_json_report(capsys.readouterr().out)["since"] == "2026-08-21T00:00:00+02:00"


def test_empty_scope_does_not_create_grist_table(source, capsys):
    _, server, _ = source
    assert job.main(["--since", "2027-01-01"]) == 0
    assert _parse_json_report(capsys.readouterr().out)["total"] == 0
    assert not server.calls


def test_explicit_timezone_is_preserved():
    assert job.parse_since("2026-08-21T00:00:00Z") == datetime(2026, 8, 21, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-08-21", datetime(2026, 8, 20, 22)),
        ("2026-01-21", datetime(2026, 1, 20, 23)),
        ("2026-08-21T00:00:00Z", datetime(2026, 8, 21)),
        ("2026-08-21T00:00:00-04:00", datetime(2026, 8, 21, 4)),
    ],
)
def test_cutoff_binds_naive_utc_and_includes_exact_boundary(source, value, expected):
    db, _, connection = source
    db.execute("DELETE FROM chat_feedbacks")
    db.executemany(
        "INSERT INTO chat_feedbacks (id, ts) VALUES (?, ?)",
        [(1, (expected - timedelta(microseconds=1)).isoformat()), (2, expected.isoformat())],
    )
    report = job.reconcile(job.parse_since(value), dry_run=True)
    assert report["total"] == 1
    bound = connection.execute.call_args_list[-1].args[1][0]
    assert bound == expected and bound.tzinfo is None
    # psycopg must use timestamp, never timestamptz (which depends on TimeZone).
    from psycopg.adapt import PyFormat, Transformer

    assert Transformer().get_dumper(bound, PyFormat.AUTO).oid == 1114
