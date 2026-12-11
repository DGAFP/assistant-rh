"""Manual dashboard and scheduled Grist replication; Grist owns human annotations.

No database or Streamlit access here. Records use Grist's server-side upsert,
so an ambiguous timeout can be retried without inserting a record twice.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import pandas as pd
import requests

from .ministry_scope import resolve_ministry

# (dashboard field, Grist column, label, type). Keep #470's rating and ministry
# conventions, but retain EVERY feedback, including rows without a chat_run.
SOURCE_COLUMNS = (
    ("ts", "feedback_ts", "Date du feedback (UTC)", "Text"),
    ("turn_id", "turn_id", "turn_id", "Text"),
    ("turn_idx", "turn_idx", "Rang dans la conversation", "Int"),
    ("session_id", "session_id", "session_id", "Text"),
    ("question", "question", "Question", "Text"),
    ("answer", "answer", "Réponse complète", "Text"),
    ("stars", "stars", "Note (1-5)", "Int"),
    ("helpful", "helpful", "Utile (Y/N, vide si absent)", "Text"),
    ("reasons", "reasons", "Raisons historiques", "Text"),
    ("reasons_positive", "reasons_positive", "Raisons positives", "Text"),
    ("reasons_negative", "reasons_negative", "Raisons négatives", "Text"),
    ("comment", "comment", "Commentaire", "Text"),
    ("user_group", "user_group", "Groupe utilisateur", "Text"),
    ("selected_ministry", "selected_ministry", "Identifiant ministère", "Text"),
    ("theme", "theme", "Thème", "Text"),
    ("beta_scope", "beta_scope", "Périmètre bêta (source)", "Text"),
    ("error_category", "error_category", "Catégorie d’erreur (automatique)", "Text"),
    ("ai_reason", "ai_reason", "Justification de l’analyse automatique", "Text"),
    ("ai_analyzed_at", "ai_analyzed_at", "Date de l’analyse (UTC)", "Text"),
    ("rag_version", "rag_version", "Version RAG", "Text"),
    ("chunk_selection_mode", "chunk_selection_mode", "Mode de sélection", "Text"),
    ("dist_after_rerank", "dist_after_rerank", "Sources après reranking", "Text"),
    ("total_time_ms", "total_time_ms", "Durée du run (ms)", "Numeric"),
)

QUESTION_SOURCE_COLUMNS = (
    ("ts", "question_ts", "Date de la question (UTC)", "Text"),
    ("session_id", "session_id", "session_id", "Text"),
    ("turn_index", "turn_index", "Rang dans la conversation", "Int"),
    ("user_group", "user_group", "Groupe utilisateur", "Text"),
    ("selected_ministry", "selected_ministry", "Identifiant ministère", "Text"),
    ("question", "question", "Question", "Text"),
    ("answer", "answer", "Réponse complète", "Text"),
    ("theme", "theme", "Thème", "Text"),
    ("rag_version", "rag_version", "Version RAG", "Text"),
    ("chunk_selection_mode", "chunk_selection_mode", "Mode de sélection", "Text"),
    ("dist_after_rerank", "dist_after_rerank", "Sources après reranking", "Text"),
    ("total_time_ms", "total_time_ms", "Durée du run (ms)", "Numeric"),
    ("feedback_id", "feedback_id", "ID du feedback", "Text"),
    ("feedback_ts", "feedback_ts", "Date du feedback (UTC)", "Text"),
    ("feedback_stars", "feedback_stars", "Note (1-5)", "Int"),
    ("feedback_helpful", "feedback_helpful", "Utile (Y/N, vide si absent)", "Text"),
    ("feedback_reasons_positive", "feedback_reasons_positive", "Raisons positives", "Text"),
    ("feedback_reasons_negative", "feedback_reasons_negative", "Raisons négatives", "Text"),
    ("feedback_comment", "feedback_comment", "Commentaire", "Text"),
    ("feedback_beta_scope", "feedback_beta_scope", "Périmètre bêta (source)", "Text"),
    ("feedback_error_category", "feedback_error_category", "Catégorie d’erreur (automatique)", "Text"),
    ("feedback_ai_reason", "feedback_ai_reason", "Justification de l’analyse automatique", "Text"),
)

HUMAN_COLUMNS = {"hors_champs": "Hors-champs", "missing_document": "missing_document", "traite": "Traité"}
ENVIRONMENTS = {"local", "staging", "production"}
_TABLE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class FeedbackGristError(RuntimeError):
    """Operator-safe message: never include response bodies, feedbacks or keys."""


@dataclass(frozen=True)
class FeedbackGristConfig:
    base_url: str
    doc_id: str
    table_id: str
    api_key: str = field(repr=False)
    questions_table_id: str | None = None

    def __post_init__(self) -> None:
        url = urlsplit(self.base_url)
        if url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise FeedbackGristError("GRIST_API_BASE_URL doit être une URL HTTPS sans identifiants, paramètres ou fragment.")
        if not self.doc_id or not self.api_key:
            raise FeedbackGristError("Document et clé API Grist requis.")
        if not _TABLE_ID_RE.fullmatch(self.table_id):
            raise FeedbackGristError("GRIST_FEEDBACK_TABLE_ID doit être un identifiant de table Grist (lettres, chiffres, underscore).")
        if self.questions_table_id is not None:
            if not _TABLE_ID_RE.fullmatch(self.questions_table_id):
                raise FeedbackGristError("GRIST_QUESTIONS_TABLE_ID doit être un identifiant de table Grist (lettres, chiffres, underscore).")
            if self.questions_table_id == self.table_id:
                raise FeedbackGristError("GRIST_QUESTIONS_TABLE_ID doit être distinct de GRIST_FEEDBACK_TABLE_ID.")

    @classmethod
    def from_env(cls) -> FeedbackGristConfig:
        names = ("GRIST_API_BASE_URL", "GRIST_FEEDBACK_DOC_ID", "GRIST_FEEDBACK_TABLE_ID", "GRIST_API_KEY")
        values = [os.getenv(name, "").strip() for name in names]
        missing = [name for name, value in zip(names, values) if not value]
        if missing:
            raise FeedbackGristError("Configuration Grist manquante : " + ", ".join(missing))
        questions_table = os.getenv("GRIST_QUESTIONS_TABLE_ID", "").strip() or None
        config = cls(*values, questions_table_id=questions_table)
        manifest_doc = os.getenv("GRIST_DOC_ID", "").strip()
        manifest_table = os.getenv("GRIST_TABLE_ID", "").strip()
        if config.doc_id == manifest_doc and config.table_id == manifest_table:
            raise FeedbackGristError("Choisissez une table dédiée aux feedbacks, distincte du référentiel de sources.")
        if questions_table and config.doc_id == manifest_doc and questions_table == manifest_table:
            raise FeedbackGristError("Choisissez une table dédiée aux questions, distincte du référentiel de sources.")
        return config

    @property
    def document_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/doc/{quote(self.doc_id, safe='')}"


def feedback_source_environment() -> str:
    """Use the database deployment environment, including local staging tunnels."""
    environment = (os.getenv("APP_SCALEWAY_ENV") or os.getenv("APP_ENV") or "").strip().lower()
    if environment not in ENVIRONMENTS:
        raise FeedbackGristError("Définissez APP_SCALEWAY_ENV (local, staging ou production) selon la base lue par le dashboard.")
    return environment


def _column_specs(definitions: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    # Bool's native empty/default value is False. No default/trigger formula:
    # even new records never need annotation fields in the upsert payload.
    return [{"id": column, "fields": {"label": label, "type": kind, "isFormula": False, "formula": ""}} for column, label, kind in definitions]


def feedback_columns() -> list[dict[str, Any]]:
    definitions = [
        ("environment", "Environnement", "Text"),
        ("feedback_id", "ID du feedback", "Text"),
        *[(column, label, kind) for _, column, label, kind in SOURCE_COLUMNS],
        ("ministry", "Ministère", "Text"),
        *[(column, label, "Bool") for column, label in HUMAN_COLUMNS.items()],
    ]
    return _column_specs(definitions)


def question_columns() -> list[dict[str, Any]]:
    definitions = [
        ("environment", "Environnement", "Text"),
        ("turn_id", "turn_id", "Text"),
        *[(column, label, kind) for _, column, label, kind in QUESTION_SOURCE_COLUMNS],
        ("ministry", "Ministère", "Text"),
    ]
    return _column_specs(definitions)


def _missing(value: Any) -> bool:
    return not isinstance(value, (list, dict, tuple)) and bool(pd.isna(value))


def _text(value: Any) -> str:
    if _missing(value):
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _normalize_id(identifier: Any, error_message: str) -> str:
    if _missing(identifier) or isinstance(identifier, bool):
        raise FeedbackGristError(error_message)
    # A nullable pandas integer column may arrive as 42.0.
    normalized = str(int(identifier)) if isinstance(identifier, (int, float)) and int(identifier) == identifier else str(identifier).strip()
    if not normalized:
        raise FeedbackGristError(error_message)
    return normalized


def _build_records(
    frame: pd.DataFrame,
    environment: str,
    *,
    id_source: str,
    id_column: str,
    missing_id_error: str,
    columns: tuple[tuple[str, str, str, str], ...],
    timestamp_sources: set[str],
    helpful_source: str,
    stars_source: str,
    text_id_sources: Collection[str] = (),
) -> list[dict[str, Any]]:
    if environment not in ENVIRONMENTS:
        raise FeedbackGristError("Environnement source invalide.")
    records: dict[str, dict[str, Any]] = {}
    for row in frame.to_dict(orient="records"):
        record_id = _normalize_id(row.get(id_source), missing_id_error)
        fields: dict[str, Any] = {}
        for source, column, _, kind in columns:
            value = row.get(source)
            if source in timestamp_sources:
                timestamp = pd.to_datetime(value, utc=True, errors="coerce")
                fields[column] = "" if pd.isna(timestamp) else timestamp.isoformat()
            elif source == helpful_source:
                fields[column] = "" if _missing(value) else ("Y" if value else "N")
            elif source in text_id_sources:
                if _missing(value) or isinstance(value, bool):
                    fields[column] = ""
                elif isinstance(value, (int, float)) and int(value) == value:
                    fields[column] = str(int(value))
                else:
                    fields[column] = str(value).strip()
            elif kind in {"Int", "Numeric"}:
                number = pd.to_numeric(value, errors="coerce")
                fields[column] = None if pd.isna(number) else float(number)
                if source == stars_source and fields[column] is not None:
                    fields[column] += 1
            else:
                fields[column] = _text(value)
        ministry_id = fields["selected_ministry"].strip()
        ministry = resolve_ministry(ministry_id)
        fields["ministry"] = ministry.label if ministry else (ministry_id or "Non renseigné")
        record = {"require": {"environment": environment, id_column: record_id}, "fields": fields}
        if record_id in records and records[record_id] != record:
            raise FeedbackGristError(f"Plusieurs lignes sources différentes pour un même identifiant ({id_column}) : vérifiez la jointure source.")
        records[record_id] = record
    return list(records.values())


def build_feedback_records(feedbacks: pd.DataFrame, environment: str) -> list[dict[str, Any]]:
    """Map dashboard rows to source-only upserts, validating before any I/O."""
    return _build_records(
        feedbacks,
        environment,
        id_source="id",
        id_column="feedback_id",
        missing_id_error="Feedback sans identifiant stable : synchronisation annulée.",
        columns=SOURCE_COLUMNS,
        timestamp_sources={"ts", "ai_analyzed_at"},
        helpful_source="helpful",
        stars_source="stars",
    )


def build_question_records(questions: pd.DataFrame, environment: str) -> list[dict[str, Any]]:
    """Map unified chat_runs + latest feedback rows to Grist Questions upserts."""
    return _build_records(
        questions,
        environment,
        id_source="turn_id",
        id_column="turn_id",
        missing_id_error="Question sans turn_id stable : synchronisation annulée.",
        columns=QUESTION_SOURCE_COLUMNS,
        timestamp_sources={"ts", "feedback_ts"},
        helpful_source="feedback_helpful",
        stars_source="feedback_stars",
        text_id_sources={"feedback_id"},
    )


def _grist_question_timestamp(value: str, column_type: str) -> float | None:
    if not value:
        return None
    instant = pd.Timestamp(value)
    if column_type == "Date":
        instant = instant.normalize()
    return instant.timestamp()


@dataclass(frozen=True)
class FeedbackSyncResult:
    total: int
    synced: int
    error: str | None = None


class FeedbackGristClient:
    def __init__(self, config: FeedbackGristConfig):
        self.config = config

    def _request(self, method: str, resource: str, *, payload: dict | None = None, params: dict | None = None) -> Any:
        url = f"{self.config.base_url.rstrip('/')}/api/docs/{quote(self.config.doc_id, safe='')}/{resource}"
        try:
            response = requests.request(
                method,
                url,
                headers={"Authorization": f"Bearer {self.config.api_key}"},
                json=payload,
                params=params,
                timeout=(5, 30),
                allow_redirects=False,
            )
        except requests.RequestException:
            raise FeedbackGristError("Grist injoignable ou délai dépassé. Relancez la synchronisation.") from None
        if not 200 <= response.status_code < 300:
            raise FeedbackGristError(f"Grist : HTTP {response.status_code}. Vérifiez la destination et les droits, puis relancez.")
        if method != "GET":
            return None
        try:
            return response.json()
        except ValueError:
            raise FeedbackGristError("Réponse Grist invalide. Relancez la synchronisation.") from None

    def ensure_table(self, table_id: str | None = None, expected_columns: list[dict[str, Any]] | None = None) -> dict[str, str]:
        """Create the dedicated table once and return its validated column types."""
        target_table = table_id or self.config.table_id
        schema_columns = feedback_columns() if expected_columns is None else expected_columns
        payload = self._request("GET", "tables")
        tables = payload.get("tables") if isinstance(payload, dict) else None
        if not isinstance(tables, list) or any(not isinstance(table, dict) or not table.get("id") for table in tables):
            raise FeedbackGristError("Réponse Grist invalide : liste des tables absente ou malformée.")
        if target_table not in {table["id"] for table in tables}:
            # Do not automatically retry POST: a timeout may have created it.
            # A manual retry first lists tables again.
            self._request("POST", "tables", payload={"tables": [{"id": target_table, "columns": schema_columns}]})
        payload = self._request("GET", f"tables/{target_table}/columns")
        columns = payload.get("columns") if isinstance(payload, dict) else None
        if not isinstance(columns, list) or any(not isinstance(col, dict) or not isinstance(col.get("fields"), dict) for col in columns):
            raise FeedbackGristError("Réponse Grist invalide : colonnes absentes ou malformées.")
        actual = {column.get("id"): column["fields"] for column in columns}
        column_types: dict[str, str] = {}
        for expected in schema_columns:
            column_id = expected["id"]
            expected_type = expected["fields"]["type"]
            column = actual.get(column_id, {})
            actual_type = column.get("type")
            accepts_date = column_id == "question_ts" and expected_type == "Text"
            compatible_date = accepts_date and isinstance(actual_type, str) and (
                actual_type == "Date" or actual_type.partition(":")[0] == "DateTime"
            )
            if (actual_type != expected_type and not compatible_date) or column.get("isFormula") is not False or column.get("formula"):
                accepted_types = "Text, Date ou DateTime" if accepts_date else expected_type
                raise FeedbackGristError(f"Colonne Grist incompatible : {column_id}. Type attendu : {accepted_types}, sans formule.")
            column_types[column_id] = actual_type
        return column_types

    def sync_records(
        self,
        records: list[dict[str, Any]],
        *,
        table_id: str,
        expected_columns: list[dict[str, Any]],
        batch_size: int = 100,
    ) -> FeedbackSyncResult:
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if not records:
            return FeedbackSyncResult(total=0, synced=0)
        synced = 0
        try:
            column_types = self.ensure_table(table_id, expected_columns)
            question_ts_type = column_types.get("question_ts", "Text")
            for start in range(0, len(records), batch_size):
                batch = records[start : start + batch_size]
                if question_ts_type != "Text":
                    # Grist expects epoch seconds for native dates with noparse enabled.
                    batch = [
                        {
                            **record,
                            "fields": {
                                **record["fields"],
                                "question_ts": _grist_question_timestamp(record["fields"]["question_ts"], question_ts_type),
                            },
                        }
                        for record in batch
                    ]
                self._request(
                    "PUT",
                    f"tables/{table_id}/records",
                    payload={"records": batch},
                    params={"noparse": "true"},
                )
                synced += len(batch)
        except FeedbackGristError as exc:
            return FeedbackSyncResult(total=len(records), synced=synced, error=str(exc))
        return FeedbackSyncResult(total=len(records), synced=synced)

    def sync(self, feedbacks: pd.DataFrame, environment: str, *, batch_size: int = 100) -> FeedbackSyncResult:
        records = build_feedback_records(feedbacks, environment)
        return self.sync_records(
            records,
            table_id=self.config.table_id,
            expected_columns=feedback_columns(),
            batch_size=batch_size,
        )

    def sync_questions(
        self,
        questions: pd.DataFrame,
        environment: str,
        *,
        table_id: str | None = None,
        batch_size: int = 100,
    ) -> FeedbackSyncResult:
        target_table = table_id or self.config.questions_table_id
        if not target_table:
            raise FeedbackGristError("GRIST_QUESTIONS_TABLE_ID non configuré.")
        records = build_question_records(questions, environment)
        return self.sync_records(
            records,
            table_id=target_table,
            expected_columns=question_columns(),
            batch_size=batch_size,
        )
