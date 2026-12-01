-- Grounding providers may report positions without confidence probabilities.
ALTER TABLE source_asset_ocr_blocks ALTER COLUMN confidence DROP NOT NULL;
