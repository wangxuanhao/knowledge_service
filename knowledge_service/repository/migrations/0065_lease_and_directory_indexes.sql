-- knowledge-service-migration: no-transaction
-- Lease probes need only runnable tasks and expired or competing leases.
-- Eligibility and SKIP LOCKED remain in the claim transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS artifacts_lease_candidates
    ON artifacts (kind, id)
    WHERE payload::jsonb->>'status' IN ('pending', 'queued', 'retry_wait', 'running');
-- knowledge-service-migration: statement-break
-- Keep directory tag lookups separate from the much larger set of chunks
-- inheriting the same tags. Either column can be queried independently.
CREATE INDEX CONCURRENTLY IF NOT EXISTS versions_visible_document_tags
    ON record_versions USING gin (business_values, audience_values)
    WHERE read_kind = 'document' AND superseded_at IS NULL AND read_visible AND NOT read_quarantined;
