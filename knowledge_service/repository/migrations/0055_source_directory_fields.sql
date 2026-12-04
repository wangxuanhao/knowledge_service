-- Bound the schema lock wait on a busy database.
SET LOCAL lock_timeout = '3s';

CREATE TABLE source_directory_fields (
    project_id text NOT NULL,
    version_id text NOT NULL,
    material_category jsonb,
    regulatory_type jsonb,
    regulatory_issuer jsonb,
    status jsonb,
    extraction_mode jsonb,
    source_format jsonb,
    source_file jsonb,
    title jsonb,
    original_zip_name jsonb,
    package_single_document jsonb,
    PRIMARY KEY (project_id, version_id),
    FOREIGN KEY (project_id, version_id) REFERENCES record_versions (project_id, version_id)
        ON DELETE CASCADE
);

-- SQL NULL represents a missing key. JSON null and other legacy scalar types
-- are preserved verbatim for the existing typed filter language.
CREATE FUNCTION extract_source_directory_fields(source_project text, source_version text, body text)
RETURNS source_directory_fields LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT source_project, source_version, meta->'material_category', meta->'regulatory_type',
           meta->'regulatory_issuer', meta->'status', meta->'extraction_mode', meta->'source_format',
           meta->'source_file', meta->'title', meta->'original_zip_name', meta->'package_single_document'
    FROM (SELECT body::jsonb->'metadata' AS meta OFFSET 0) AS parsed;
$$;

CREATE FUNCTION sync_source_directory_fields() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        DELETE FROM source_directory_fields WHERE project_id=OLD.project_id AND version_id=OLD.version_id;
    END IF;
    IF NEW.read_kind = 'document' THEN
        INSERT INTO source_directory_fields
        SELECT * FROM extract_source_directory_fields(NEW.project_id, NEW.version_id, NEW.payload);
    END IF;
    RETURN NULL;
END;
$$;

-- Historical rows are backfilled in separate short transactions after the
-- trigger starts covering new writes.
CREATE TRIGGER source_directory_fields_changed
    AFTER INSERT OR UPDATE OF payload ON record_versions
    FOR EACH ROW EXECUTE FUNCTION sync_source_directory_fields();

DO $$
DECLARE
    app_role text := COALESCE(NULLIF(current_setting('knowledge_service.app_role', true), ''), 'knowledge_app');
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        EXECUTE format('GRANT SELECT, INSERT, DELETE ON source_directory_fields TO %I', app_role);
    END IF;
END;
$$;
