-- knowledge-service-migration: no-transaction
CREATE OR REPLACE FUNCTION source_directory_name_bigrams(record_id text, record jsonb)
RETURNS text[]
LANGUAGE sql
IMMUTABLE PARALLEL SAFE
BEGIN ATOMIC
    SELECT ARRAY(
        SELECT DISTINCT gram
        FROM (
            VALUES (record_id), (record#>>'{metadata,title}'), (record#>>'{metadata,source_file}')
            UNION ALL
            SELECT alias
            FROM jsonb_array_elements_text(CASE
                WHEN jsonb_typeof(record#>'{metadata,aliases}')='array' THEN record#>'{metadata,aliases}'
                ELSE '[]'::jsonb
            END) AS aliases(alias)
        ) AS fields(value)
        CROSS JOIN LATERAL unnest(qa_text_bigrams(lower(fields.value))) AS pairs(gram)
    );
END;
-- knowledge-service-migration: statement-break
CREATE INDEX CONCURRENTLY IF NOT EXISTS versions_source_directory_name_bigrams
    ON record_versions USING gin (source_directory_name_bigrams(id, payload::jsonb))
    WHERE read_kind='document';
