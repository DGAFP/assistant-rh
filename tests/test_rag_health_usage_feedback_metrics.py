"""Tests for aggregated usage and feedback Prometheus metrics in rag_health_exporter."""

from __future__ import annotations

import pytest
from assistant_rh_data_engineering.jobs import rag_health_exporter as exporter


class _Cursor:
    def __init__(self, handler):
        self._handler = handler
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query: str, params=()):
        self._rows = self._handler(query, params)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Connection:
    def __init__(self, handler):
        self._handler = handler

    def cursor(self):
        return _Cursor(self._handler)


def _sample(samples: list[exporter.MetricSample], name: str, **labels: str) -> exporter.MetricSample:
    for sample in samples:
        if sample.name == name and all(sample.labels.get(k) == v for k, v in labels.items()):
            return sample
    raise AssertionError(f"Missing metric {name} with {labels}")


def test_usage_and_feedback_metrics_aggregate_without_pii_or_free_text() -> None:
    def handle(query: str, _params):
        if 'FROM "public"."chat_runs" r' in query and "COUNT(*)" in query and "selected_ministry" in query:
            if "24 hours" in query:
                return [("matte", 3), ("masa", 1)]
            return [("matte", 10), ("masa", 2), ("secret-unexpected", 1)]
        if 'COUNT(DISTINCT COALESCE' in query:
            return [(2 if "24 hours" in query else 5,)]
        if 'v3_detected_theme' in query:
            return [("conges", 4), ("secret-free-text-theme", 1)]
        if 'FROM "public"."chat_feedbacks" f' in query and "LEFT JOIN" in query:
            return [("matte", 2), ("masa", 1)]
        if '(f."stars" + 1)::int' in query:
            return [(5, 2), (1, 1)]
        if 'AVG(f."stars" + 1.0)' in query:
            return [(3.67,)]
        if 'INNER JOIN "public"."chat_feedbacks"' in query:
            return [(2 if "24 hours" in query else 3,)]
        if 'f."reasons_positive"' in query:
            return [("Clair; Utile;", 2), ("custom-free-text", 1)]
        if 'f."reasons_negative"' in query:
            return [("Incomplet", 1)]
        if 'f."error_category"' in query:
            return [("retrieval_issue", 1), ("unexpected_cat", 1)]
        return []

    collector = exporter.RagHealthCollector(env_label="production")
    columns = {
        "chat_runs": {"turn_id", "ts", "selected_ministry", "author_user_id", "api_session_hash", "v3_detected_theme"},
        "chat_feedbacks": {"id", "ts", "turn_id", "stars", "reasons_positive", "reasons_negative", "error_category"},
    }
    samples = collector._usage_and_feedback_metrics(_Connection(handle), columns)
    rendered = exporter.render_prometheus(samples)

    assert _sample(samples, "assistant_rh_usage_questions_total", window="24h", ministry="matte").value == 3
    assert _sample(samples, "assistant_rh_usage_questions_total", window="all", ministry="other").value == 1
    assert _sample(samples, "assistant_rh_usage_unique_users", window="24h").value == 2
    assert _sample(samples, "assistant_rh_usage_questions_by_theme", window="30d", theme="conges").value == 4
    assert _sample(samples, "assistant_rh_usage_questions_by_theme", window="30d", theme="other").value == 1
    assert _sample(samples, "assistant_rh_feedback_total", window="24h", ministry="matte").value == 2
    assert _sample(samples, "assistant_rh_feedback_stars_total", window="24h", stars="5").value == 2
    assert _sample(samples, "assistant_rh_feedback_stars_total", window="24h", stars="3").value == 0
    assert _sample(samples, "assistant_rh_feedback_stars_avg", window="24h").value == pytest.approx(3.67)
    assert _sample(samples, "assistant_rh_feedback_evaluation_rate_ratio", window="24h").value == pytest.approx(0.5)
    assert _sample(samples, "assistant_rh_feedback_reasons_total", window="30d", polarity="positive", reason="clair").value == 2
    assert _sample(samples, "assistant_rh_feedback_reasons_total", window="30d", polarity="positive", reason="other").value == 1
    assert _sample(samples, "assistant_rh_feedback_reasons_total", window="30d", polarity="negative", reason="incomplet").value == 1
    assert _sample(samples, "assistant_rh_feedback_error_categories_total", window="30d", category="retrieval_issue").value == 1
    assert _sample(samples, "assistant_rh_feedback_error_categories_total", window="30d", category="other").value == 1

    # Free-text / unexpected values are never exported as Prometheus label values.
    assert "secret-unexpected" not in rendered
    assert "secret-free-text-theme" not in rendered
    assert "custom-free-text" not in rendered
    assert "unexpected_cat" not in rendered
