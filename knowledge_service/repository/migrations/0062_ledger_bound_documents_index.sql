-- knowledge-service-migration: no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS versions_current_bound_documents
    ON record_versions (project_id, id)
    WHERE superseded_at IS NULL AND read_kind IN ('document', 'chunk')
      AND payload::jsonb->>'ontology_id' IS NOT NULL;
