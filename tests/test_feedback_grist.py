"""#561: Grist protocol, source mapping and human annotation ownership."""

from copy import deepcopy
from itertools import product

import pandas as pd
import pytest
import requests
from assistant_rh_rag_pipeline.feedback_grist import (
    HUMAN_COLUMNS,
    FeedbackGristClient,
    FeedbackGristConfig,
    FeedbackGristError,
    build_feedback_records,
    build_question_records,
    feedback_columns,
    feedback_source_environment,
    question_columns,
)


def feedbacks():
    return pd.DataFrame(
        [
            {
                "id": 42,
                "turn_id": "turn-1",
                "ts": pd.Timestamp("2026-09-15T10:00:00+02:00"),
                "question": "Ma question",
                "answer": "Réponse complète. " * 1000,
                "stars": 0,
                "helpful": False,
                "reasons_positive": "claire;rapide",
                "reasons_negative": "incomplète",
                "comment": "À revoir",
                "selected_ministry": "MI",
                "user_group": "testers",
                "beta_scope": "Non",
                "error_category": "missing_document",
                "ai_reason": "Hypothèse automatique",
                "theme": "conges",
                "rag_version": "v3",
                "dist_after_rerank": {"MI": 2},
                # Even if present upstream, annotations must not be sent.
                "traite": True,
            },
            {"id": 43, "question": "Sans run ni analyse", "answer": "Réponse conservée"},
        ]
    )


class Response:
    def __init__(self, payload=None, status=200):
        self.payload = payload
        self.status_code = status

    def json(self):
        return deepcopy(self.payload)


class GristServer:
    """Stateful double of the documented Grist schema + require/fields upsert.

    Failures can occur AFTER a durable write, as with a dropped HTTP reply.
    """

    def __init__(self):
        self.tables = {}
        self.rows_by_table = {}
        self.calls = []
        self.fail_after = None
        self.fail_before = None
        self.put_count = 0

    @property
    def columns(self):
        return self.tables.get("Feedbacks")

    @columns.setter
    def columns(self, value):
        if value is None:
            self.tables.pop("Feedbacks", None)
        else:
            self.tables["Feedbacks"] = value

    @property
    def rows(self):
        return self.rows_by_table.setdefault("Feedbacks", {})

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, deepcopy(kwargs)))
        if self.fail_before == method:
            self.fail_before = None
            return Response(status=403)
        if method == "GET" and url.endswith("/tables"):
            return Response({"tables": [{"id": table_id} for table_id in self.tables]})
        if method == "POST":
            table = kwargs["json"]["tables"][0]
            table_id = table["id"]
            assert table_id not in self.tables, "Retry must discover the already-created table"
            self.tables[table_id] = table["columns"]
        elif method == "GET" and url.endswith("/columns"):
            table_id = url.rsplit("/tables/", 1)[1].split("/", 1)[0]
            return Response({"columns": self.tables[table_id]})
        elif method == "PUT":
            self.put_count += 1
            table_id = url.rsplit("/tables/", 1)[1].split("/", 1)[0]
            table_rows = self.rows_by_table.setdefault(table_id, {})
            id_key = "turn_id" if table_id == "Questions" else "feedback_id"
            defaults = {column: False for column in HUMAN_COLUMNS} if table_id == "Feedbacks" else {}
            assert kwargs["params"] == {"noparse": "true"}
            for record in kwargs["json"]["records"]:
                if table_id == "Feedbacks":
                    assert not set(HUMAN_COLUMNS).intersection(record["fields"])
                key = (record["require"]["environment"], record["require"][id_key])
                if key not in table_rows:
                    table_rows[key] = dict(defaults)
                table_rows[key].update(record["fields"])
            if self.fail_after == self.put_count:
                self.fail_after = None
                raise requests.Timeout("sensitive payload must never appear")
        else:
            raise AssertionError((method, url))
        if self.fail_after == method:
            self.fail_after = None
            raise requests.Timeout("sensitive payload must never appear")
        return Response()


@pytest.fixture
def grist(monkeypatch):
    server = GristServer()
    monkeypatch.setattr(requests, "request", server.request)
    config = FeedbackGristConfig("https://grist.example.test", "doc-id", "Feedbacks", "secret-key")
    return server, FeedbackGristClient(config)


def test_mapping_preserves_full_content_and_dashboard_conventions():
    records = build_feedback_records(feedbacks(), "production")
    first = records[0]
    assert first["require"] == {"environment": "production", "feedback_id": "42"}
    fields = first["fields"]
    assert fields["turn_id"] == "turn-1"
    assert fields["feedback_ts"] == "2026-09-15T08:00:00+00:00"
    assert fields["answer"] == "Réponse complète. " * 1000
    assert fields["stars"] == 1
    assert fields["helpful"] == "N"
    assert fields["reasons_positive"] == "claire;rapide"
    assert fields["reasons_negative"] == "incomplète"
    assert fields["comment"] == "À revoir"
    assert fields["beta_scope"] == "Non"
    assert fields["error_category"] == "missing_document"
    assert fields["ai_reason"] == "Hypothèse automatique"
    assert fields["rag_version"] == "v3"
    assert fields["dist_after_rerank"] == '{"MI": 2}'
    assert fields["ministry"] == "MI"
    assert not set(HUMAN_COLUMNS).intersection(fields)


def test_missing_run_analysis_and_nullable_values_are_exportable():
    data = pd.DataFrame([{"id": 9, "turn_id": pd.NA, "ai_reason": pd.NA, "ts": pd.NaT, "stars": float("nan")}])
    fields = build_feedback_records(data, "staging")[0]["fields"]
    assert fields["turn_id"] == fields["ai_reason"] == fields["feedback_ts"] == fields["helpful"] == ""
    assert fields["stars"] is None
    assert fields["ministry"] == "Non renseigné"


def test_multiple_feedbacks_for_same_turn_are_not_collapsed():
    data = pd.DataFrame([{"id": 1, "turn_id": "same"}, {"id": 2, "turn_id": "same"}])
    assert len(build_feedback_records(data, "staging")) == 2


def test_identical_join_duplicates_collapse_but_conflicting_rows_fail_before_network(grist):
    server, client = grist
    assert len(build_feedback_records(pd.concat([feedbacks(), feedbacks()]), "staging")) == 2
    bad = pd.DataFrame([{"id": 1, "answer": "A"}, {"id": 1, "answer": "B"}])
    with pytest.raises(FeedbackGristError, match="jointure"):
        client.sync(bad, "staging")
    assert not server.calls


@pytest.mark.parametrize("identifier", [None, pd.NA, float("nan"), "", True])
def test_missing_identity_fails_before_network(grist, identifier):
    server, client = grist
    with pytest.raises(FeedbackGristError, match="identifiant"):
        client.sync(pd.DataFrame([{"id": identifier}]), "staging")
    assert not server.calls


@pytest.mark.parametrize("annotations", list(product((True, False), repeat=3)))
def test_repeated_sync_preserves_checked_and_unchecked_human_annotations(grist, annotations):
    server, client = grist
    assert client.sync(feedbacks(), "production").synced == 2
    first = server.rows[("production", "42")]
    assert all(first[column] is False for column in HUMAN_COLUMNS)
    human = dict(zip(HUMAN_COLUMNS, annotations))
    first.update(human)
    changed = feedbacks()
    changed.loc[0, "comment"] = "Mis à jour"
    assert client.sync(changed, "production").error is None
    assert len(server.rows) == 2
    assert first["comment"] == "Mis à jour"
    assert {column: first[column] for column in HUMAN_COLUMNS} == human
    # Explicit manual unchecking must survive just as checking does.
    first.update({column: not value for column, value in human.items()})
    client.sync(changed, "production")
    assert {column: first[column] for column in HUMAN_COLUMNS} == {column: not value for column, value in human.items()}


def test_same_id_in_two_environments_stays_separate(grist):
    server, client = grist
    client.sync(feedbacks(), "staging")
    client.sync(feedbacks(), "production")
    assert len(server.rows) == 4


def test_partial_write_timeout_then_retry_does_not_duplicate_or_reset_annotations(grist):
    server, client = grist
    server.fail_after = 2
    result = client.sync(feedbacks(), "staging", batch_size=1)
    assert result.synced == 1 and result.total == 2 and result.error
    assert "sensitive" not in result.error
    assert len(server.rows) == 2  # failed response, but the write committed
    server.rows[("staging", "43")]["traite"] = True
    retry = client.sync(feedbacks(), "staging", batch_size=1)
    assert retry.synced == 2 and retry.error is None
    assert len(server.rows) == 2
    assert server.rows[("staging", "43")]["traite"] is True


def test_table_creation_timeout_is_discovered_on_retry(grist):
    server, client = grist
    server.fail_after = "POST"
    assert client.sync(feedbacks(), "staging").error
    assert client.sync(feedbacks(), "staging").synced == 2
    assert sum(method == "POST" for method, _, _ in server.calls) == 1


def test_auth_error_reports_zero_then_can_be_retried(grist):
    server, client = grist
    server.fail_before = "GET"
    result = client.sync(feedbacks(), "staging")
    assert result.synced == 0 and "403" in result.error
    assert "secret-key" not in result.error
    assert client.sync(feedbacks(), "staging").error is None


@pytest.mark.parametrize("change", [{"type": "Text"}, {"isFormula": True}, {"formula": "True"}])
def test_incompatible_annotation_schema_is_rejected_without_writes(grist, change):
    server, client = grist
    server.columns = feedback_columns()
    next(column for column in server.columns if column["id"] == "traite")["fields"].update(change)
    result = client.sync(feedbacks(), "staging")
    assert result.synced == 0 and "traite" in result.error
    assert not server.rows


def test_table_schema_creates_editable_bool_columns(grist):
    server, client = grist
    client.sync(feedbacks(), "staging")
    for column in server.columns:
        if column["id"] in HUMAN_COLUMNS:
            assert column["fields"] == {"label": HUMAN_COLUMNS[column["id"]], "type": "Bool", "isFormula": False, "formula": ""}


@pytest.mark.parametrize("payload", [{}, {"tables": None}, {"tables": [None]}, []])
def test_invalid_table_response_does_not_trigger_creation(grist, monkeypatch, payload):
    server, client = grist
    monkeypatch.setattr(client, "_request", lambda *args, **kwargs: payload)
    assert client.sync(feedbacks(), "staging").error
    assert not server.rows


def test_empty_selection_does_not_touch_grist(grist):
    server, client = grist
    assert client.sync(pd.DataFrame(), "staging").synced == 0
    assert not server.calls


def test_destination_is_explicit_and_separate_from_manifest(monkeypatch):
    for name, value in {
        "GRIST_API_BASE_URL": "https://grist.example.test",
        "GRIST_API_KEY": "secret-key",
        "GRIST_DOC_ID": "manifest",
        "GRIST_TABLE_ID": "Sources",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GRIST_FEEDBACK_DOC_ID", raising=False)
    monkeypatch.delenv("GRIST_FEEDBACK_TABLE_ID", raising=False)
    with pytest.raises(FeedbackGristError, match="GRIST_FEEDBACK_DOC_ID"):
        FeedbackGristConfig.from_env()
    monkeypatch.setenv("GRIST_FEEDBACK_DOC_ID", "manifest")
    monkeypatch.setenv("GRIST_FEEDBACK_TABLE_ID", "Sources")
    with pytest.raises(FeedbackGristError, match="dédiée"):
        FeedbackGristConfig.from_env()
    monkeypatch.setenv("GRIST_FEEDBACK_TABLE_ID", "Feedbacks")
    assert "secret-key" not in repr(FeedbackGristConfig.from_env())


def test_source_environment_uses_database_environment_over_local_app(monkeypatch):
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("APP_SCALEWAY_ENV", "production")
    assert feedback_source_environment() == "production"
    monkeypatch.delenv("APP_SCALEWAY_ENV")
    monkeypatch.delenv("APP_ENV")
    with pytest.raises(FeedbackGristError, match="APP_SCALEWAY_ENV"):
        feedback_source_environment()


def test_questions_mapping_and_sync_include_runs_without_feedback(monkeypatch):
    server = GristServer()
    monkeypatch.setattr(requests, "request", server.request)
    config = FeedbackGristConfig("https://grist.example.test", "doc-id", "Feedbacks", "secret-key", questions_table_id="Questions")
    client = FeedbackGristClient(config)
    questions = pd.DataFrame(
        [
            {
                "turn_id": "t-no-fb",
                "ts": pd.Timestamp("2026-12-01T10:00:00Z"),
                "session_id": "conv-1",
                "turn_index": 0,
                "user_group": "@conversations",
                "selected_ministry": "matte",
                "question": "Question sans feedback",
                "answer": "Réponse",
                "theme": "conges",
                "rag_version": "v3",
                "chunk_selection_mode": "llm_selector",
                "dist_after_rerank": {"MATTE": 2},
                "total_time_ms": 1200,
                "feedback_id": pd.NA,
                "feedback_ts": pd.NaT,
                "feedback_stars": float("nan"),
                "feedback_helpful": pd.NA,
            },
            {
                "turn_id": "t-with-fb",
                "ts": pd.Timestamp("2026-12-01T11:00:00Z"),
                "session_id": "conv-2",
                "turn_index": 1,
                "user_group": "@conversations",
                "selected_ministry": "masa",
                "question": "Question avec feedback",
                "answer": "Réponse 2",
                "theme": "formation",
                "rag_version": "v3",
                "chunk_selection_mode": "score_top_k",
                "dist_after_rerank": {"MASA": 1},
                "total_time_ms": 950,
                "feedback_id": 77,
                "feedback_ts": pd.Timestamp("2026-12-01T11:05:00Z"),
                "feedback_stars": 4,
                "feedback_helpful": True,
                "feedback_reasons_positive": "Clair",
                "feedback_comment": "Parfait",
            },
        ]
    )
    records = build_question_records(questions, "production")
    assert len(records) == 2
    assert records[0]["require"] == {"environment": "production", "turn_id": "t-no-fb"}
    assert records[0]["fields"]["feedback_id"] == ""
    assert records[0]["fields"]["feedback_stars"] is None
    assert records[0]["fields"]["ministry"] == "MATTE"
    assert records[1]["fields"]["feedback_id"] == "77"
    assert records[1]["fields"]["feedback_stars"] == 5
    assert records[1]["fields"]["feedback_helpful"] == "Y"

    result = client.sync_questions(questions, "production")
    assert result.synced == 2 and result.error is None
    assert len(server.tables["Questions"]) == len(question_columns())
    assert set(server.rows_by_table["Questions"]) == {("production", "t-no-fb"), ("production", "t-with-fb")}

    with pytest.raises(FeedbackGristError, match="distinct"):
        FeedbackGristConfig("https://grist.example.test", "doc-id", "Feedbacks", "secret-key", questions_table_id="Feedbacks")


@pytest.mark.parametrize(
    ("column_type", "expected", "empty"),
    [
        ("Text", "2026-11-30T22:15:30.125000+00:00", ""),
        ("Date", pd.Timestamp("2026-11-30T00:00:00Z").timestamp(), None),
        ("DateTime:Europe/Paris", pd.Timestamp("2026-11-30T22:15:30.125Z").timestamp(), None),
    ],
)
def test_questions_export_uses_the_existing_grist_timestamp_type(grist, column_type, expected, empty):
    server, client = grist
    server.tables["Questions"] = question_columns()
    timestamp_column = next(column for column in server.tables["Questions"] if column["id"] == "question_ts")
    timestamp_column["fields"]["type"] = column_type
    questions = pd.DataFrame([
        {"turn_id": "timed", "ts": pd.Timestamp("2026-12-01T00:15:30.125+02:00"), "feedback_ts": pd.Timestamp("2026-12-01T01:00Z")},
        {"turn_id": "undated", "ts": pd.NaT},
    ])
    records = build_question_records(questions, "production")
    original_records = deepcopy(records)
    for _ in range(2):
        result = client.sync_records(records, table_id="Questions", expected_columns=question_columns(), batch_size=1)
        assert result.error is None and result.synced == 2
    rows = server.rows_by_table["Questions"]
    assert len(rows) == 2
    assert rows[("production", "timed")]["question_ts"] == expected
    assert rows[("production", "timed")]["feedback_ts"] == "2026-12-01T01:00:00+00:00"
    assert rows[("production", "undated")]["question_ts"] == empty
    assert records == original_records
    assert timestamp_column["fields"]["type"] == column_type
    assert {method for method, _, _ in server.calls} == {"GET", "PUT"}


@pytest.mark.parametrize(
    ("column_id", "change"),
    [("question_ts", {"type": "Numeric"}), ("question_ts", {"type": "Date", "isFormula": True}), ("feedback_ts", {"type": "Date"})],
)
def test_questions_other_incompatible_schema_is_still_rejected(grist, column_id, change):
    server, client = grist
    server.tables["Questions"] = question_columns()
    next(column for column in server.tables["Questions"] if column["id"] == column_id)["fields"].update(change)
    result = client.sync_questions(pd.DataFrame([{"turn_id": "timed"}]), "production", table_id="Questions")
    assert result.synced == 0 and column_id in result.error
    assert server.put_count == 0
