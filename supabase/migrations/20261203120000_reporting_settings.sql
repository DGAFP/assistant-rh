-- #675/#676: admin-controlled reporting settings and legacy chat_runs summary parity.

CREATE TABLE IF NOT EXISTS public.reporting_settings (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    grist_questions_sync_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by_user_id UUID
);

INSERT INTO public.reporting_settings (id, grist_questions_sync_enabled)
VALUES (1, TRUE)
ON CONFLICT (id) DO NOTHING;

DO $$
BEGIN
    IF to_regclass('public.chat_runs') IS NOT NULL THEN
        ALTER TABLE public.chat_runs
            ADD COLUMN IF NOT EXISTS v3_detected_theme TEXT,
            ADD COLUMN IF NOT EXISTS dist_after_rerank JSONB,
            ADD COLUMN IF NOT EXISTS chunk_selection_mode TEXT,
            ADD COLUMN IF NOT EXISTS turn_index INTEGER;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'arh_api') THEN
        GRANT SELECT, INSERT, UPDATE ON public.reporting_settings TO arh_api;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'assistant_rh_observability') THEN
        GRANT SELECT ON public.reporting_settings TO assistant_rh_observability;
    END IF;
END
$$;
