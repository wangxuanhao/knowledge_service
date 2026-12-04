-- knowledge-service-migration: no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS versions_chunk_ingest_run
    ON record_versions (project_id, (payload::jsonb #>> '{metadata,run_id}'))
    INCLUDE (id, version)
    WHERE read_kind = 'chunk' AND (payload::jsonb #>> '{metadata,run_id}') IS NOT NULL;
