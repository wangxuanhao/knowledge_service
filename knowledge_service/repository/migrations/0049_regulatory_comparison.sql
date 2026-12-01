CREATE TABLE regulatory_match_runs (
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    id text NOT NULL,
    regulation_chunk_version text NOT NULL,
    platform text NOT NULL,
    requirement text NOT NULL,
    retrieval_complete boolean NOT NULL,
    candidate_count integer NOT NULL CHECK (candidate_count >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, id),
    FOREIGN KEY (project_id, regulation_chunk_version)
        REFERENCES record_versions(project_id, version_id) ON DELETE CASCADE
);

CREATE TABLE regulatory_comparisons (
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    id text NOT NULL,
    regulation_document_id text NOT NULL,
    regulation_chunk_version text NOT NULL,
    rule_document_id text,
    rule_chunk_version text,
    platform text NOT NULL,
    requirement text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirmed', 'rejected', 'not_found')),
    reason text NOT NULL DEFAULT '',
    reviewed_by text,
    reviewed_at timestamptz,
    match_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, id),
    FOREIGN KEY (project_id, regulation_chunk_version)
        REFERENCES record_versions(project_id, version_id) ON DELETE CASCADE,
    FOREIGN KEY (project_id, rule_chunk_version)
        REFERENCES record_versions(project_id, version_id) ON DELETE CASCADE,
    FOREIGN KEY (project_id, match_id) REFERENCES regulatory_match_runs(project_id, id) ON DELETE CASCADE,
    CHECK ((rule_document_id IS NULL) = (rule_chunk_version IS NULL)),
    CHECK ((status = 'not_found') = (rule_chunk_version IS NULL))
);

CREATE UNIQUE INDEX regulatory_comparison_unique_candidate
ON regulatory_comparisons (project_id, regulation_chunk_version,
    platform, md5(requirement), COALESCE(rule_chunk_version, ''));
CREATE INDEX regulatory_comparison_regulation ON regulatory_comparisons
    (project_id, regulation_document_id, status, created_at DESC, id);
CREATE INDEX regulatory_comparison_rule ON regulatory_comparisons
    (project_id, rule_document_id, status, created_at DESC, id);
CREATE INDEX regulatory_comparison_queue ON regulatory_comparisons
    (project_id, status, created_at DESC, id);

DO $$
DECLARE
    app_role text := COALESCE(NULLIF(current_setting('knowledge_service.app_role', true), ''), 'knowledge_app');
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON regulatory_comparisons, regulatory_match_runs TO %I', app_role);
    END IF;
END;
$$;
