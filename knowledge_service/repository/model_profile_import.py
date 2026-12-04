"""Storage operations for the one-time migration from platform model settings."""


class ModelProfileImportStore:
    def __init__(self, repository):
        self._db = repository._db

    def target_ids(self, name):
        rows = self._db.execute('SELECT id FROM projects WHERE name=? FOR UPDATE', (name,)).fetchall()
        return [row['id'] for row in rows]

    def claim(self, source):
        row = self._db.execute('''
            INSERT INTO model_profile_imports(source) VALUES (?) ON CONFLICT DO NOTHING RETURNING source
        ''', (source,)).fetchone()
        return row is not None

    def has_receipt(self, source):
        return self._db.execute('SELECT 1 FROM model_profile_imports WHERE source=?', (source,)).fetchone() is not None

    def legacy_project_ids(self, target, migration_version):
        rows = self._db.execute('''
            SELECT p.id FROM projects p CROSS JOIN schema_migrations migration
            WHERE migration.version=? AND (p.created_at < migration.applied_at OR p.id=?)
            ORDER BY p.id
        ''', (migration_version, target)).fetchall()
        return [row['id'] for row in rows]

    def lock_legacy_llms(self):
        settings = self._db.execute('SELECT active_id FROM llm_model_settings FOR UPDATE').fetchone()
        count = self._db.execute('SELECT count(*) FROM llm_models').fetchone()[0]
        return (settings['active_id'] if settings else None), count

    def copy_legacy_llms(self):
        self._db.execute('''
            INSERT INTO model_profiles (id,family_id,revision,kind,backend,name,base_url,model,api_key_encrypted)
            SELECT id,id,1,'llm','api',name,base_url,model,api_key_encrypted FROM llm_models
        ''')

    def legacy_llms_match_catalog(self):
        self._db.execute('LOCK TABLE llm_models IN SHARE ROW EXCLUSIVE MODE')
        changed = self._db.execute('''
            SELECT EXISTS(
                SELECT 1 FROM llm_models legacy
                LEFT JOIN model_profiles copied ON copied.id=legacy.id AND copied.kind='llm'
                WHERE copied.id IS NULL OR
                    (copied.name,copied.base_url,copied.model,copied.api_key_encrypted)
                    IS DISTINCT FROM (legacy.name,legacy.base_url,legacy.model,legacy.api_key_encrypted)
            ) AS changed
        ''').fetchone()
        return not changed['changed']

    def remove_copied_llms(self):
        self._db.execute('UPDATE llm_model_settings SET active_id=NULL')
        self._db.execute('DELETE FROM llm_models')