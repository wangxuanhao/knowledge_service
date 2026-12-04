CREATE TABLE model_profiles (
    id text PRIMARY KEY,
    family_id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    kind text NOT NULL CHECK (kind IN ('llm', 'ocr', 'embedding', 'asr')),
    backend text NOT NULL CHECK (backend IN ('local', 'api')),
    name text NOT NULL,
    base_url text NOT NULL DEFAULT '',
    model text NOT NULL DEFAULT '',
    api_key_encrypted text NOT NULL DEFAULT '',
    dimension integer CHECK (dimension BETWEEN 1 AND 65536),
    protocol text NOT NULL DEFAULT '',
    settings jsonb NOT NULL DEFAULT '{}',
    builtin boolean NOT NULL DEFAULT false,
    enabled boolean NOT NULL DEFAULT true,
    latest boolean NOT NULL DEFAULT true,
    UNIQUE (family_id, revision),
    UNIQUE (id, kind)
);
CREATE UNIQUE INDEX model_profiles_one_latest ON model_profiles(family_id) WHERE latest;

CREATE TABLE project_model_bindings (
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind text NOT NULL,
    model_id text NOT NULL,
    pending_model_id text,
    PRIMARY KEY (project_id, kind),
    FOREIGN KEY (model_id, kind) REFERENCES model_profiles(id, kind),
    FOREIGN KEY (pending_model_id, kind) REFERENCES model_profiles(id, kind),
    CHECK (pending_model_id IS NULL OR kind = 'embedding')
);
CREATE INDEX project_model_bindings_model ON project_model_bindings(model_id);
CREATE INDEX project_model_bindings_pending ON project_model_bindings(pending_model_id)
    WHERE pending_model_id IS NOT NULL;

CREATE TABLE model_profile_revoked_tasks (
    task_id text PRIMARY KEY
);

CREATE TABLE model_profile_imports (
    source text PRIMARY KEY,
    imported_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION ensure_builtin_model_profiles() RETURNS void LANGUAGE sql AS $$
    INSERT INTO model_profiles(id, family_id, revision, kind, backend, name, model, dimension, builtin)
    VALUES
        ('local-ocr', 'local-ocr', 1, 'ocr', 'local', '本地 RapidOCR', 'PP-OCRv6 Small', NULL, true),
        ('local-embedding', 'local-embedding', 1, 'embedding', 'local', '本地 BGE-M3', 'BGE-M3', 1024, true),
        ('local-asr', 'local-asr', 1, 'asr', 'local', '本地 FunASR', 'SenseVoiceSmall', NULL, true)
    ON CONFLICT (id) DO NOTHING;
$$;

SELECT ensure_builtin_model_profiles();

INSERT INTO project_model_bindings(project_id, kind, model_id)
SELECT p.id, m.kind, m.id FROM projects p CROSS JOIN model_profiles m WHERE m.builtin;

CREATE FUNCTION initialize_project_model_bindings() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM model_profiles WHERE id = 'local-embedding') THEN
        PERFORM ensure_builtin_model_profiles();
    END IF;
    INSERT INTO project_model_bindings(project_id, kind, model_id)
    SELECT NEW.id, kind, id FROM model_profiles WHERE builtin;
    RETURN NEW;
END;
$$;

CREATE TRIGGER projects_initialize_models
AFTER INSERT ON projects FOR EACH ROW EXECUTE FUNCTION initialize_project_model_bindings();
