SET LOCAL lock_timeout = '2s';

ALTER TABLE ingest_batch_items
    ADD COLUMN result_attempt integer,
    ADD COLUMN result_document_id text,
    ADD COLUMN result_run_id text,
    ADD CONSTRAINT ingest_batch_items_result_attempt_fkey
        FOREIGN KEY (id, result_attempt) REFERENCES ingest_item_attempts (item_id, attempt)
        DEFERRABLE INITIALLY DEFERRED NOT VALID,
    ADD CONSTRAINT ingest_batch_items_single_result
        CHECK (result_attempt IS NULL OR result IS NULL) NOT VALID;
