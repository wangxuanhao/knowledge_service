CREATE TABLE regulatory_sync (
    project_id text PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    processed_seq bigint NOT NULL CHECK (processed_seq >= 0),
    baseline_after text NOT NULL DEFAULT '',
    baseline_done boolean NOT NULL DEFAULT false,
    job_id text,
    checked_chunks bigint NOT NULL DEFAULT 0,
    created_candidates bigint NOT NULL DEFAULT 0
);

DO $$
DECLARE
    app_role text := COALESCE(NULLIF(current_setting('knowledge_service.app_role', true), ''), 'knowledge_app');
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE ON regulatory_sync TO %I', app_role);
    END IF;
END;
$$;
