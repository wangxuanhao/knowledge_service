"""Compare every authority window/context with receipts before native auditing."""
# 先把源数据对应的投影窗口与已登记回执逐项比对，再核验 Milvus 中的实际行。
from itertools import islice
from time import monotonic, sleep


class IndexChangedDuringAudit(RuntimeError):
    pass


def audit_milvus_authority(repository,project,state,catalog,adapter,lease_is_current,*,after=None,previous_count=0,max_records=None,max_vectors=4096):
    from ..repository.projection_inputs import ProjectionInputs
    from ..domain.search_projection import build_generation_projections, projection_fingerprint, supports_material_incident_contexts
    generation=state['index_version'];count=previous_count;visited=0;last=after
    native_page_size = 256
    native_page = {}

    def validate_native_page():
        nonlocal native_page
        if not native_page:
            return True
        if not lease_is_current():
            return False
        result = adapter.validate_subset(project, state, catalog, expected=native_page)
        if not lease_is_current():
            return False
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise RuntimeError('来源上下文原生索引分页对账失败，需要重新向量化')
        native_page = {}
        return True

    with repository.independent_read_view() as reader:
        inputs = ProjectionInputs(reader, material_incident_contexts=supports_material_incident_contexts(state))
        for batch in inputs.batches(project,batch_size=32,after=after):
            if not lease_is_current():return None
            for value in batch:
                rows=iter(build_generation_projections(value, catalog, state))
                while True:
                    page=list(islice(rows,native_page_size))
                    if not page:break
                    expected={row['vector_id']:{'version_id':row['version_id'],'fingerprint':projection_fingerprint(row)} for row in page}
                    actual=reader.projections.receipts.for_vector_ids(project,generation,list(expected))
                    if expected!=actual:
                        missing = expected.keys() - actual.keys()
                        rejected = (reader.projections.encoding_failures.versions(project, generation, missing)
                                    if missing else {})
                        if expected != actual | rejected:
                            if not lease_is_current():return None
                            raise RuntimeError('来源上下文与属性窗口 authority 对账不一致，需要重新向量化')
                        expected = actual
                    if max_records is not None and expected:
                        if len(native_page) + len(expected) > native_page_size and not validate_native_page():
                            return None
                        native_page.update(expected)
                    count+=len(expected)
                visited+=1;last=value.record['id']
                if max_records is not None and (visited>=max_records or count-previous_count>=max_vectors):
                    if not validate_native_page():
                        return None
                    return {'ok':True,'complete':False,'after':last,'authority_vectors':count}
        if not validate_native_page():
            return None
        receipts=reader.projections.receipts.manifest(project,generation)
        if len(receipts)!=count:
            if not lease_is_current():return None
            raise RuntimeError('来源上下文投影对账数量不一致，需要重新向量化')
        if not lease_is_current():return None
        # Bounded background passes have already compared every expected native
        # payload. Only check for extra/missing rows at the terminal boundary.
        result=(adapter.validate_count(project,state,catalog,expected_count=count)
                if max_records is not None else adapter.validate(project,state,catalog,expected=receipts))
        if not lease_is_current():return None
        if not isinstance(result,dict) or result.get('ok') is not True:
            raise RuntimeError('来源上下文原生索引对账失败，需要重新向量化')
        return {**result,'complete':True,'after':None,'authority_vectors':count}


def milvus_record_differences(expected, receipts, actual):
    by_record = {}
    for vector_id in dict.fromkeys((*expected, *receipts, *actual)):
        wanted, receipt, stored = (rows.get(vector_id) for rows in (expected, receipts, actual))
        if wanted == receipt == stored:
            continue
        row = wanted or receipt or stored
        diff = by_record.setdefault(row['record_id'], {
            'record_id': row['record_id'], 'version_id': row['version_id'],
            'missing': 0, 'extra': 0, 'different': 0})
        if wanted is None:
            diff['extra'] += 1
        elif receipt is None or stored is None:
            diff['missing'] += 1
        else:
            diff['different'] += 1
    return list(by_record.values())


def _inspect_milvus_records(repository, project, catalog, index, record_ids, adapter):
    from ..repository.projection_inputs import ProjectionInputs
    from ..domain.search_projection import build_generation_projections, projection_fingerprint, supports_material_incident_contexts

    collector = ProjectionInputs(repository, material_incident_contexts=supports_material_incident_contexts(index))
    inputs = collector.collect(project, record_ids, limit=128)
    expected = {
        row['vector_id']: {'record_id': row['record_id'], 'version_id': row['version_id'],
                           'fingerprint': projection_fingerprint(row)}
        for value in inputs for row in build_generation_projections(value, catalog, index)
    }
    generation = index['index_version']
    receipts = repository.projections.receipts.vectors_for_records(
        project, generation, record_ids, include_record_id=True)
    actual = adapter.read_records(project, generation, catalog, record_ids)
    return milvus_record_differences(expected, receipts, actual), {value.record['id']: value.record for value in inputs}


def reconcile_milvus_index(repository, sync, project, request, progress, *, nudge=None,
                           require_complete_index=False):
    from ..domain.search_filter_catalog import FilterCatalog

    store = repository.projections
    adapter = sync.adapters.get('milvus')
    if adapter is None:
        raise RuntimeError('当前项目未配置 Milvus 检索索引')
    version = sync.schema_for('milvus')
    scope = request['scope']
    selected = scope in {'document', 'batch'} and not (request.get('repair') or require_complete_index)
    index = (store.published_search_index(project, version) if selected
             else store.search_index(project, version))
    generation = index['index_version']
    watermark = index['applied_seq'] if selected else index['watermark']
    catalog = FilterCatalog.from_dict(index['catalog'])

    def current():
        if selected:
            return store.milvus_record_audit_is_current(project, version, index, record_ids)
        return store.search_index_is_current(project, generation, version, watermark)

    def verify_view():
        if not current():
            if selected:
                raise IndexChangedDuringAudit('目标资料仍在同步或在校验期间有更新，请重试')
            raise IndexChangedDuringAudit('项目索引在校验期间有更新，校验未完成，请重试')

    if scope == 'full' and not request.get('record_ids'):
        progress('正在全量校验检索索引', 10)
        summary = audit_milvus_authority(repository, project, index, catalog, adapter, current)
        verify_view()
        if summary is None:
            raise RuntimeError('全量校验未完成，请重试')
        difference_count, differences = store.encoding_failures.summary(project, generation)
        verify_view()
        return {'scope': scope, 'generation': generation, 'watermark': watermark,
                'checked_vectors': summary['authority_vectors'], 'difference_count': difference_count,
                'differences': [dict(diff, extra=0, different=0) for diff in differences]}

    record_ids = request.get('record_ids')
    if record_ids is None:
        record_ids = store.reconciliation_record_ids(project, scope, request.get('identifier'), watermark)
    if selected:
        verify_view()
    differences, records = [], {}
    for offset in range(0, len(record_ids), 128):
        if not selected:
            verify_view()
        progress(f'核对检索记录 {offset}/{len(record_ids)} 条', 10 + 65 * offset // len(record_ids))
        found, authorities = _inspect_milvus_records(
            repository, project, catalog, index, record_ids[offset:offset + 128], adapter)
        differences.extend(found)
        if request.get('repair'):
            records.update(authorities)
    verify_view()
    if selected and request.get('record_ids') is None:
        if record_ids != store.reconciliation_record_ids(project, scope, request.get('identifier'), watermark):
            raise IndexChangedDuringAudit('对账资料范围在校验期间有变化，请重试')

    result = {'scope': scope, 'generation': generation, 'watermark': watermark,
              'checked_records': len(record_ids), 'difference_count': len(differences),
              'differences': differences[:20]}
    if not request.get('repair') or not differences:
        return result
    events = []
    for diff in differences:
        record_id = diff['record_id']
        record = records.get(record_id)
        if record is None:
            events.append(('tombstone', diff['version_id'], {'record_id': record_id, '_milvus_repair': True}))
        else:
            events.append(('upsert', record['version_id'], {'id': record_id, '_milvus_repair': True}))
    through = store.enqueue_milvus_repairs(project, version, generation, watermark, events)
    if nudge:
        nudge(project)

    progress(f'已安排补齐 {len(events)} 条记录，等待索引写入和复核', 85)
    deadline = monotonic() + 90
    while monotonic() < deadline:
        cursor = store.cursor(project, 'milvus') or {}
        if (cursor.get('rebuild_state') or {}).get('index_version') != generation:
            break
        if cursor.get('applied_seq', 0) >= through:
            try:
                return {**reconcile_milvus_index(repository, sync, project,
                    {'scope': scope, 'record_ids': record_ids}, lambda stage, _: progress(stage, 92),
                    require_complete_index=True), 'repair_through': through,
                    'repair_pending': False}
            except RuntimeError as exc:
                # The writes may be complete while a concurrent update supersedes
                # this read. Leave the queued receipt visible and retry the check.
                if not isinstance(exc, IndexChangedDuringAudit) and getattr(exc, 'state', None) not in {
                        'catching_up', 'leased', 'building'}:
                    raise
        sleep(1)
    return {**result, 'repair_through': through, 'repair_pending': True}
