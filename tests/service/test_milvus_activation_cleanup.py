"""Publication and maintenance use separate PostgreSQL transactions."""
from contextlib import closing

from knowledge_service.repository import Repository
from knowledge_service.services.projection_runtime import MilvusProjectionAdapter
from knowledge_service.services.projection_sync import ProjectionSync
from test_projection_sync import Encoder, MemoryMilvus


def test_milvus_activation_ignores_locked_snapshot_then_cleans_bounded_pages(tmp_path, monkeypatch):
    db = tmp_path / 'snapshot-cleanup'
    with closing(Repository(db)) as repo, closing(Repository(db)) as holder:
        ready = repo.create_project('待发布索引')['id']
        building = repo.create_project('正在构建索引')['id']
        for project in (ready, building):
            for record in ('a', 'b', 'c'):
                repo.put_record(project, {'id': record, 'kind': 'chunk', 'text': record})

        native = MemoryMilvus()
        adapter = MilvusProjectionAdapter(native, encoder=Encoder())
        sync = ProjectionSync(repo.projections, {'milvus': adapter}, schema_version=3)
        repo.projections.begin_rebuild(building, 'milvus', 3, sync.owner,
                                       lease_guard=sync._rebuild_lease_guard,
                                       **adapter.index_configuration())

        def captured(project):
            return repo._db.execute('''SELECT count(*) AS total FROM projection_rebuild_snapshots
                WHERE project_id=? AND target='milvus' ''', (project,)).fetchone()['total']

        assert captured(building) == 3
        original = native.validate_projection

        def validate_and_pin_snapshot(*args, **kwargs):
            report = original(*args, **kwargs)
            holder._db.execute('''SELECT version_id FROM projection_rebuild_snapshots
                WHERE project_id=? AND target='milvus' AND ordinal=0 FOR UPDATE''', (ready,))
            return report

        monkeypatch.setattr(native, 'validate_projection', validate_and_pin_snapshot)
        repo._db.execute("SET lock_timeout = '250ms'")
        with holder._transaction():
            result = sync.rebuild(ready, 'milvus')
            assert result['ready']
            assert repo.projections.search_index(ready, 3)['index_version'] == result['index_version']
            assert captured(ready) == 3

            assert repo.projections.cleanup_ready_milvus_snapshots(limit=1) == 1
            assert captured(ready) == 2
            assert sync.maintain_milvus_snapshots() == 1
            assert captured(ready) == 1
            assert sync.maintain_milvus_snapshots() == 0
            assert captured(building) == 3

        assert sync.maintain_milvus_snapshots() == 1
        assert captured(ready) == 0
        assert captured(building) == 3
        assert repo.projections.receipts.count(ready, result['index_version']) == 3
