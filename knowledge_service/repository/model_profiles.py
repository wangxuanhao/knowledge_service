"""PostgreSQL model catalog, versioned project selections, and deletion guards."""
import json


class ModelConflict(RuntimeError):
    pass


class ModelProfileStore:
    def __init__(self, repository, *, initialize=True):
        self.repo = repository
        self.db = repository._db
        if initialize:
            with repository._transaction():
                if not self.db.execute("SELECT 1 FROM model_profiles WHERE id='local-embedding'").fetchone():
                    self.db.execute('SELECT ensure_builtin_model_profiles()')

    def row(self, ident, *, lock=False):
        with self.repo._lock:
            sql = 'SELECT * FROM model_profiles WHERE id=?' + (' FOR UPDATE' if lock else '')
            row = self.db.execute(sql, (ident,)).fetchone()
        if row is None:
            raise KeyError(ident)
        return dict(row)

    def list(self):
        with self.repo._lock:
            return [dict(row) for row in self.db.execute(
                'SELECT * FROM model_profiles WHERE latest ORDER BY kind,builtin DESC,name,id').fetchall()]

    def references(self, family_id):
        with self.repo._lock:
            rows = self.db.execute('''
                SELECT DISTINCT p.id,p.name FROM projects p
                JOIN project_model_bindings b ON p.id=b.project_id
                JOIN model_profiles m ON m.id IN (b.model_id,b.pending_model_id)
                WHERE m.family_id=? ORDER BY p.name,p.id''', (family_id,)).fetchall()
        return [dict(row) for row in rows]

    def binding(self, project_id, kind, *, lock=False):
        with self.repo._lock:
            sql = 'SELECT model_id,pending_model_id FROM project_model_bindings WHERE project_id=? AND kind=?'
            return self.db.execute(sql + (' FOR UPDATE' if lock else ''), (project_id, kind)).fetchone()

    def bindings(self, project_id):
        with self.repo._lock:
            return {row['kind']: dict(row) for row in self.db.execute('''
                SELECT kind,model_id,pending_model_id FROM project_model_bindings WHERE project_id=?''',
                (project_id,)).fetchall()}

    def insert(self, profile):
        keys = ('id', 'family_id', 'revision', 'kind', 'backend', 'name', 'base_url', 'model',
                'api_key_encrypted', 'dimension', 'protocol', 'settings', 'enabled')
        self.db.execute('''
            INSERT INTO model_profiles(id,family_id,revision,kind,backend,name,base_url,model,
                api_key_encrypted,dimension,protocol,settings,enabled)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?::jsonb,?)''',
            tuple(json.dumps(profile[key]) if key == 'settings' else profile[key] for key in keys))
        return self.row(profile['id'])

    def select(self, project_id, kind, ident, *, pending=False):
        if ident is None:
            self.db.execute('DELETE FROM project_model_bindings WHERE project_id=? AND kind=?',
                            (project_id, kind))
        elif pending:
            self.db.execute('''UPDATE project_model_bindings
                SET pending_model_id=CASE WHEN model_id=? THEN NULL ELSE ? END
                WHERE project_id=? AND kind=?''', (ident, ident, project_id, kind))
        else:
            self.db.execute('''INSERT INTO project_model_bindings(project_id,kind,model_id)
                VALUES (?,?,?) ON CONFLICT(project_id,kind) DO UPDATE
                SET model_id=excluded.model_id,pending_model_id=NULL''', (project_id, kind, ident))

    def apply_llm_revision(self, ident, *, same_connection=False):
        return self.db.execute('''
            UPDATE project_model_bindings b
               SET model_id=?, pending_model_id=NULL
              FROM model_profiles active, model_profiles target
             WHERE b.kind='llm' AND b.model_id=active.id
               AND target.id=? AND active.family_id=target.family_id AND b.model_id<>target.id
               AND (NOT ? OR (active.base_url, active.model, active.protocol, active.api_key_encrypted)
                           = (target.base_url, target.model, target.protocol, target.api_key_encrypted))
        ''', (ident, ident, same_connection)).rowcount

    def promote_embedding(self, project_id, ident):
        with self.repo._transaction():
            self.row(ident, lock=True)
            row = self.binding(project_id, 'embedding', lock=True)
            if row is None or (row['pending_model_id'] or row['model_id']) != ident:
                raise ModelConflict('项目的待启用向量模型已变更')
            self.select(project_id, 'embedding', ident)

    def in_durable_use(self, ids):
        row = self.db.execute('''
            SELECT EXISTS(
                SELECT 1 FROM preparation_tasks p
                WHERE p.status IN ('queued','running','cancelling')
                  AND EXISTS (SELECT 1 FROM jsonb_each_text(p.options->'_media_profile_ids') v
                              WHERE v.value=ANY(?))
                UNION ALL
                SELECT 1 FROM llm_task_snapshots s
                LEFT JOIN artifacts a ON (a.kind='job' AND s.task_id='job:'||a.id)
                    OR (a.kind='retrieval-experiment' AND s.task_id='experiment:'||a.id)
                LEFT JOIN ingest_batch_items i
                    ON s.task_id='document:'||i.id||':'||i.document_generation
                LEFT JOIN ingest_batches b ON s.task_id='ingest-batch:'||b.id
                WHERE s.identity::jsonb->>'profile_id'=ANY(?)
                  AND (a.payload::jsonb->>'status' IN ('queued','running','retry_wait','cancelling')
                    OR i.status IN ('pending','running','retry_wait','interrupted')
                    OR b.status IN ('running','paused'))
            ) AS in_use''', (ids, ids)).fetchone()
        return row['in_use']

    def delete(self, family_id, in_memory):
        rows = self.db.execute(
            'SELECT id FROM model_profiles WHERE family_id=? ORDER BY id FOR UPDATE', (family_id,)).fetchall()
        ids = [row['id'] for row in rows]
        if self.db.execute('SELECT 1 FROM llm_models WHERE id=ANY(?) LIMIT 1', (ids,)).fetchone():
            raise ModelConflict('旧模型仍在旧版服务中使用，请先完成模型迁移')
        if self.references(family_id):
            raise ModelConflict('模型仍被项目引用，请先更换或解除绑定')
        if set(ids).intersection(in_memory) or self.in_durable_use(ids):
            raise ModelConflict('模型仍被任务使用，请等待任务完成或取消后再删除')
        self.db.execute('''
            WITH removed AS (
                DELETE FROM llm_task_snapshots WHERE identity::jsonb->>'profile_id'=ANY(?)
                RETURNING task_id
            )
            INSERT INTO model_profile_revoked_tasks(task_id) SELECT task_id FROM removed
            ON CONFLICT DO NOTHING''', (ids,))
        self.db.execute('DELETE FROM model_profiles WHERE family_id=?', (family_id,))
