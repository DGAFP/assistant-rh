"""Shared source queries for the dashboard, admin export, and scheduled Grist reconciliation."""

_THEME_FALLBACK_SQL = """COALESCE(
        NULLIF(r.v3_detected_theme, ''),
        NULLIF(f.theme, ''),
        (
            SELECT e.output_ref->'result'->>'theme'
            FROM rag_trace_events e
            WHERE e.turn_id = r.turn_id AND e.stage = 'query-processor'
            ORDER BY e.event_index DESC
            LIMIT 1
        )
    )"""

FEEDBACK_SELECT = f"""
SELECT
    f.id,
    f.ts,
    f.turn_id,
    f.turn_idx,
    f.helpful,
    f.reasons,
    f.reasons_positive,
    f.reasons_negative,
    f.comment,
    f.stars,
    COALESCE(NULLIF(f.session_id, ''), NULLIF(r.conversation_id, ''), r.session_id) AS session_id,
    COALESCE(NULLIF(f.question, ''), r.question) AS question,
    COALESCE(NULLIF(f.answer, ''), r.answer) AS answer,
    f.error_category,
    f.ai_reason,
    f.ai_analyzed_at,
    f.beta_scope,
    {_THEME_FALLBACK_SQL} AS theme,
    r.user_group,
    r.selected_ministry,
    COALESCE(CAST(r.dist_after_rerank AS TEXT), CAST(r.retrieved AS TEXT)) AS dist_after_rerank,
    r.rag_version,
    r.chunk_selection_mode,
    r.total_time_ms
FROM chat_feedbacks f
LEFT JOIN chat_runs r ON f.turn_id = r.turn_id
"""

QUESTIONS_SELECT = f"""
SELECT
    r.ts,
    r.turn_id,
    COALESCE(NULLIF(r.conversation_id, ''), r.session_id) AS session_id,
    r.turn_index,
    r.user_group,
    r.selected_ministry,
    r.question,
    r.answer,
    {_THEME_FALLBACK_SQL} AS theme,
    r.rag_version,
    r.chunk_selection_mode,
    COALESCE(CAST(r.dist_after_rerank AS TEXT), CAST(r.retrieved AS TEXT)) AS dist_after_rerank,
    r.total_time_ms,
    f.id AS feedback_id,
    f.ts AS feedback_ts,
    f.stars AS feedback_stars,
    f.helpful AS feedback_helpful,
    f.reasons_positive AS feedback_reasons_positive,
    f.reasons_negative AS feedback_reasons_negative,
    f.comment AS feedback_comment,
    f.beta_scope AS feedback_beta_scope,
    f.error_category AS feedback_error_category,
    f.ai_reason AS feedback_ai_reason
FROM chat_runs r
LEFT JOIN (
    SELECT
        id, ts, turn_id, stars, helpful, reasons_positive, reasons_negative,
        comment, beta_scope, theme, error_category, ai_reason, ai_analyzed_at,
        ROW_NUMBER() OVER (PARTITION BY turn_id ORDER BY ts DESC NULLS LAST, id DESC) AS _rn
    FROM chat_feedbacks
    WHERE turn_id IS NOT NULL
) f ON f.turn_id = r.turn_id AND f._rn = 1
"""
