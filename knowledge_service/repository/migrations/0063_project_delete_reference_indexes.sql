-- knowledge-service-migration: no-transaction
-- Project deletion cascades through these tables. Index the referencing keys
-- so each deleted parent can find its children without scanning other projects.
CREATE INDEX CONCURRENTLY IF NOT EXISTS assertion_events_assertion_fk
    ON assertion_events (assertion_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS source_context_support_assertion_fk
    ON source_context_support (assertion_id)
    WHERE assertion_id IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_runs_retry_of_fk
    ON ingest_runs (retry_of)
    WHERE retry_of IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_batch_items_batch_fk
    ON ingest_batch_items (project_id, batch_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_chunk_checkpoints_batch_item_fk
    ON ingest_chunk_checkpoints (batch_item_id)
    WHERE batch_item_id IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS ingest_stage_outputs_project_fk
    ON ingest_stage_outputs (project_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS regulatory_comparisons_match_fk
    ON regulatory_comparisons (project_id, match_id)
    WHERE match_id IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS regulatory_comparisons_rule_version_fk
    ON regulatory_comparisons (project_id, rule_chunk_version)
    WHERE rule_chunk_version IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS source_asset_ocr_runs_asset_fk
    ON source_asset_ocr_runs (project_id, document_version_id, asset_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS source_asset_ocr_blocks_run_fk
    ON source_asset_ocr_blocks (project_id, document_version_id, ocr_run_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS source_asset_asr_runs_asset_fk
    ON source_asset_asr_runs (project_id, document_version_id, asset_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS source_asset_asr_segments_run_fk
    ON source_asset_asr_segments (project_id, document_version_id, asr_run_id);
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunk_source_spans_block_fk
    ON chunk_source_spans (project_id, document_version_id, block_id)
    WHERE block_id IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunk_source_spans_ocr_block_fk
    ON chunk_source_spans (project_id, document_version_id, ocr_block_id)
    WHERE ocr_block_id IS NOT NULL;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunk_source_spans_asr_segment_fk
    ON chunk_source_spans (project_id, document_version_id, asr_segment_id)
    WHERE asr_segment_id IS NOT NULL;
