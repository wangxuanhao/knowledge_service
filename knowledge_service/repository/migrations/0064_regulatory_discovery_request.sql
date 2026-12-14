-- Existing jobs keep their receipts. A new discovery run needs an explicit request.
ALTER TABLE regulatory_sync
    ADD COLUMN requested_seq bigint CHECK (requested_seq >= 0);
