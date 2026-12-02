"""Fixed source versions preserve bytes, ownership and source spans."""
import pytest
from source_test_images import png
from knowledge_service.repository import Repository
from knowledge_service.repository.source_store import SourceStore
from knowledge_service.integrations.source_object_store import SourceObjectStore
from knowledge_service.services.source_documents import SourceDocumentService
from pg_support import target


def test_source_versions_assets_and_project_isolation(tmp_path):
    repo=Repository(target(tmp_path/'sources'))
    project=repo.create_project('Sources')
    other=repo.create_project('Other')
    service=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    version=service.persist(project['id'],'document',b'# Rule\n\n![asset](image.png)','rules.md',assets=[dict(kind='local',status='available',original_path='image.png',alt='asset',data=png(),source_start_line=3)])
    assert version['version']==1
    assert service.source(project['id'],version['id'])['data']==b'# Rule\n\n![asset](image.png)'
    rendered=service.rendered(project['id'],version['id'])['html']
    assert 'data-block-id=' in rendered
    assert f'/source-documents/{version["id"]}/assets/' in rendered
    asset=version['assets'][0]
    assert service.asset(project['id'],version['id'],asset['id'])['data']==png()
    with pytest.raises(KeyError): service.asset(other['id'],version['id'],asset['id'])
    newer=service.persist(project['id'],'document',b'# Changed','rules.md')
    assert newer['version']==2
    assert service.get(project['id'],version['id'])['source_text'].startswith('# Rule')
    assert service.locate(project['id'],version['id'],'legacy')['status']=='mapping_unavailable'
    repo.close()


def test_package_source_download_is_fixed_markdown(tmp_path):
    import io,zipfile
    repo=Repository(target(tmp_path/'package'))
    project=repo.create_project('Package')
    service=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,'w') as archive: archive.writestr('sub/rule.md','# Rule')
    versions=service.persist_package(project['id'],buffer.getvalue(),'rules.zip')
    result=service.source(project['id'],versions[0]['id'])
    assert result['data']==b'# Rule'
    assert result['package_data']==buffer.getvalue()
    assert result['original_name']=='sub/rule.md'
    repo.close()


def test_source_reads_load_only_the_data_each_view_uses(tmp_path, monkeypatch):
    repo = Repository(target(tmp_path / 'source-view-queries'))
    project = repo.create_project('Independent source reads')['id']
    service = SourceDocumentService(repo, SourceObjectStore(tmp_path / 'objects'))
    source = service.persist(project, 'doc', b'# Title\n\nRule', 'rule.md')
    chunk = repo.put_record(project, {'id': 'chunk', 'kind': 'chunk', 'text': 'Rule'})
    service.store.add_spans(project, source['id'], chunk['version_id'], [dict(
        block_id=source['blocks'][1]['block_id'], chunk_start_char=0, chunk_end_char=4,
        block_start_char=0, block_end_char=4)])
    calls = []
    connection_type = type(repo._db)
    execute = connection_type.execute

    def observe(connection, sql, params=(), *, binary=False):
        # The private reader begins its own transaction before the data queries.
        if not sql.lstrip().upper().startswith('BEGIN '):
            calls.append(sql)
        return execute(connection, sql, params, binary=binary)

    monkeypatch.setattr(connection_type, 'execute', observe)
    assert 'Rule' in service.rendered(project, source['id'])['html']
    assert all('chunk_source_spans' not in statement for statement in calls)

    calls.clear()
    assert service.source(project, source['id'])['data'] == b'# Title\n\nRule'
    assert len(calls) == 1

    calls.clear()
    assert service.get(project, source['id'])['chunks'][0]['version_id'] == chunk['version_id']
    assert any('chunk_source_spans' in statement for statement in calls)

    calls.clear()
    assert service.locate(project, source['id'], chunk['version_id'])['status'] == 'available'
    assert sum('chunk_source_spans' in statement for statement in calls) == 1

    calls.clear()
    assert service.pdf_attachments(project, source['id'])['attachments'] == []
    assert len(calls) == 1


def test_ocr_receipt_reuse_failure_and_ignore(tmp_path):
    from knowledge_service.integrations.image_ocr import OCRError
    class Adapter:
        engine='test';languages='ch';configuration_fingerprint='config'
        calls=0; low=False
        def recognize(self,data):
            self.calls+=1
            return dict(engine_version='1',preprocess_fingerprint='pre',width=100,height=50,
                blocks=[dict(text='安全规则',normalized_text='安全规则',confidence=.2 if self.low else .95,x=.1,y=.2,width=.5,height=.3,page_or_frame=1)])
    repo=Repository(target(tmp_path/'ocr'))
    project=repo.create_project('OCR')
    adapter=Adapter()
    service=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'),adapter)
    version=service.persist(project['id'],'doc',b'![x](x.png)','a.md',assets=[dict(kind='local',status='available',original_path='x.png',alt='x',data=png())])
    asset=version['assets'][0]
    one=service.image_ocr.process_asset(project['id'],version['id'],asset['id'])
    two=service.image_ocr.process_asset(project['id'],version['id'],asset['id'])
    assert one['id']==two['id'] and one['blocks'][0]['id']==two['blocks'][0]['id']
    assert adapter.calls==1
    adapter.low=True
    with pytest.raises(OCRError,match='可靠文字') as error:
        service.image_ocr.process_asset(project['id'],version['id'],asset['id'],retry=True)
    assert error.value.code=='ocr_low_confidence'
    runs=service.store.ocr_runs(project['id'],version['id'],asset['id'])
    assert len(runs)==2 and runs[-1]['error_code']=='ocr_low_confidence'
    ignored=service.image_ocr.ignore(project['id'],version['id'],asset['id'],'actor','no knowledge')
    assert ignored['ignored_by']=='actor' and ignored['ignore_reason']=='no knowledge'
    assert service.image_ocr.process_asset(project['id'],version['id'],asset['id'])['status']=='ignored'
    repo.close()

def test_source_spans_are_project_scoped_and_immutable(tmp_path):
    repo=Repository(target(tmp_path/'spans'))
    project=repo.create_project('Spans'); other=repo.create_project('Other')
    service=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    version=service.persist(project['id'],'doc',b'# Rule\n\nRequirement','rule.md')
    chunk=repo.put_record(project['id'],{'id':'chunk','kind':'chunk','text':'Requirement'})
    span=dict(block_id=version['blocks'][1]['block_id'],chunk_start_char=0,chunk_end_char=11,block_start_char=0,block_end_char=11)
    service.store.add_spans(project['id'],version['id'],chunk['version_id'],[span])
    service.store.add_spans(project['id'],version['id'],chunk['version_id'],[span])
    location=service.locate(project['id'],version['id'],chunk['version_id'])
    assert location['block_id']==span['block_id'] and len(location['spans'])==1
    current=repo.put_record(project['id'],{'id':'chunk','kind':'chunk','text':'Revised current text'})
    assert current['version_id']!=chunk['version_id']
    fixed=service.get(project['id'],version['id'])['chunks']
    assert len(fixed)==1 and fixed[0]['version_id']==chunk['version_id']
    assert fixed[0]['text']=='Requirement' and fixed[0]['spans'][0]['block_id']==span['block_id']
    with pytest.raises(ValueError,match='conflict'):
        service.store.add_spans(project['id'],version['id'],chunk['version_id'],[dict(span,chunk_end_char=10)])
    foreign=repo.put_record(other['id'],{'id':'chunk','kind':'chunk','text':'Other'})
    with pytest.raises(Exception): service.store.add_spans(project['id'],version['id'],foreign['version_id'],[span])
    assert service.collect_unreferenced_objects()==[]
    repo.close()

def test_source_lists_only_latest_successful_fragment_per_record(tmp_path):
    repo = Repository(target(tmp_path / 'published-spans'))
    project_id = repo.create_project('Published spans')['id']
    service = SourceDocumentService(repo, SourceObjectStore(tmp_path / 'objects'))
    source = service.persist(project_id, 'doc', b'Requirement', 'rule.md')
    document = repo.put_record(project_id, {'id': 'doc', 'kind': 'document', 'text': 'Requirement'})
    span = dict(block_id=source['blocks'][0]['block_id'], chunk_start_char=0,
                chunk_end_char=11, block_start_char=0, block_end_char=11)

    def save_chunk(status):
        run = repo.create_ingest_run(project_id, document['id'], document['version_id'])
        run = repo.update_ingest_run(project_id, run['id'], run['version'], status='running')
        chunk = repo.put_record(project_id, {'id': 'chunk', 'kind': 'chunk', 'text': 'Requirement',
                                           'source_id': 'doc', 'metadata': {'run_id': run['id']}})
        service.store.add_spans(project_id, source['id'], chunk['version_id'], [span])
        repo.update_ingest_run(project_id, run['id'], run['version'], status=status)
        return chunk['version_id']

    save_chunk('failed')
    assert service.get(project_id, source['id'])['chunks'] == []
    earlier_success = save_chunk('completed')
    latest_success = save_chunk('completed')
    save_chunk('failed')
    assert [chunk['version_id'] for chunk in service.get(project_id, source['id'])['chunks']] == [latest_success]
    pinned = service.get(project_id, source['id'], chunk_version_id=earlier_success)
    assert [chunk['version_id'] for chunk in pinned['chunks']] == [earlier_success]
    assert service.locate(project_id, source['id'], earlier_success)['block_id'] == span['block_id']
    repo.close()


def test_source_lists_extraction_chunks_in_numeric_order_with_stable_spans(tmp_path):
    repo = Repository(target(tmp_path / 'numbered-chunks'))
    project = repo.create_project('Numbered chunks')['id']
    service = SourceDocumentService(repo, SourceObjectStore(tmp_path / 'objects'))
    document_id = 'platform:rule:12'
    source = service.persist(project, document_id, b'Rule text', 'rule.md')
    spans = [dict(block_id=source['blocks'][0]['block_id'], chunk_start_char=start,
                  chunk_end_char=end, block_start_char=start, block_end_char=end)
             for start, end in ((0, 4), (4, 9))]
    expected = [f'{document_id}:chunk:{index}' for index in (0, 1, 2, 3, 10, 11)]
    legacy_id = 'legacy-fragment'
    for identifier in reversed([legacy_id, *expected]):
        chunk = repo.put_record(project, {'id': identifier, 'kind': 'chunk', 'text': 'Rule text'})
        service.store.add_spans(project, source['id'], chunk['version_id'], spans)

    chunks = service.get(project, source['id'])['chunks']
    assert [chunk['id'] for chunk in chunks] == [legacy_id, *expected]
    assert all([span['chunk_start_char'] for span in chunk['spans']] == [0, 4] for chunk in chunks)
    repo.close()


def test_docx_zip_signature_keeps_original_download_bytes(tmp_path):
    import io,zipfile
    repo=Repository(target(tmp_path/'docx-source'))
    project=repo.create_project('Word source')
    service=SourceDocumentService(repo,SourceObjectStore(tmp_path/'objects'))
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,'w') as archive:
        archive.writestr('[Content_Types].xml','<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>')
    payload=buffer.getvalue()
    version=service.persist(project['id'],'word',payload,'rules.docx',text='Parsed Word text')
    result=service.source(project['id'],version['id'])
    assert version['format']=='docx' and version['chunks']==[]
    assert result['data']==payload and result['text']=='Parsed Word text'
    assert result['mime_type']=='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    assert 'package_data' not in result
    repo.close()
