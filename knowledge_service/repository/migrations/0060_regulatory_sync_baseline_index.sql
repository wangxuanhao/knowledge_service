-- knowledge-service-migration: no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS regulatory_sync_baseline ON record_versions (project_id, version_id)
    WHERE read_kind = 'chunk' AND superseded_at IS NULL AND read_visible
      AND payload::jsonb#>>'{metadata,material_category}' = 'regulatory';
