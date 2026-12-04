-- knowledge-service-migration: no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunk_source_spans_project_chunk_version
    ON chunk_source_spans (project_id, chunk_version_id);
