"""Full PG qualification with bounded Milvus ranking state, never local vectors."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from math import isfinite

from ..domain.search_projection import SOURCE_CHUNK_VERSION_BATCH_SIZE
from ..repository.material_contexts import MaterialContexts, context_key
from ..repository.scoped_reads import ScopedReads


_directory_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='directory-lexical')


def _channel_hits(search, modes, parallel):
    if not parallel or len(modes) == 1:
        return [(mode, search(mode)) for mode in modes]
    # Only the two independent Milvus calls overlap. Keep all database reads,
    # result checks and global fusion on the caller's snapshot and in order.
    dense, lexical = modes
    future = _directory_workers.submit(copy_context().run, search, lexical)
    try:
        dense_hits = search(dense)
    except BaseException:
        future.cancel()
        raise
    return [(dense, dense_hits), (lexical, future.result())]


def _best(rows, limit):
    by_version = {}
    for row in rows:
        score = float(row.get('score') or 0)
        if not isfinite(score):
            raise RuntimeError('Milvus 返回无效的排名分数')
        previous = by_version.get(row['version_id'])
        if previous is None or score > previous['score']:
            by_version[row['version_id']] = {**row, 'score': score}
    return sorted(by_version.values(), key=lambda row: (
        -row['score'], row['record_id'], row['version_id']))[:limit]


def _material_matches(merged, rankings, proofs):
    evidence = {key: {name: value for name, value in proof.items() if name != 'target_record_id'}
                for key, proof in proofs.items()}
    ranked = {backend: {hit['record_id']: hit for hit in hits} for backend, hits in rankings.items()}
    for hit in merged:
        if hit.get('kind') == 'chunk':
            continue
        ranks = hit.get('backend_ranks')
        if ranks:
            representative = ranked[min(ranks, key=ranks.get)][hit['record_id']]
            for key in ('version_id', 'support_context_id', 'support_context_version',
                        'window_start', 'window_end', 'window_index'):
                if key in representative:
                    hit[key] = representative[key]
            hit['matched_source_contexts'] = {backend: evidence[context_key(ranked[backend][hit['record_id']])]
                                              for backend in ranks}
        else:
            hit['matched_source_contexts'] = {backend: evidence[context_key(hit)]
                for backend in (hit.get('match_channels') or tuple(rankings))}


# PostgreSQL 先按完整业务范围产生合格候选，Milvus 只对这些候选进行有界排序。
def rank_qualified(engine, project, query, mode, kinds, target, native_scope,
                   pg_scope, platform_match, index, catalog, vector):
    """Rank every qualified ID batch, then merge globally comparable backends.

    A batch-local hybrid rank is deliberately forbidden: local rank positions
    cannot be merged into a global RRF. Dense/BM25 scores each retain top-L over
    the entire qualified corpus before the single global fusion.
    """
    from .retrieval import rrf_fuse
    if not target:
        return [], 0, True
    depth = min(1000, max(50, target * 5))
    rerank = mode == 'hybrid' and native_scope.get('hybrid_strategy') == 'keyword_rerank'
    modes = ('semantic', 'keyword') if mode == 'hybrid' and not rerank else (mode,)
    rankings = {backend: [] for backend in modes}
    readers = ScopedReads(engine.repository)
    authoritative_scope = {**pg_scope, '_platform_match': platform_match}
    material_scope = bool(authoritative_scope.get('source_material'))
    fact_kinds = [kind for kind in kinds if kind != 'chunk'] if material_scope else []
    groups = [(kinds, False)]
    if material_scope:
        # Chunks inherit the matching document by record version. Facts require
        # the exact accepted source context before they can compete for rank.
        groups = [(fact_kinds, True), (['chunk'] if 'chunk' in kinds else [], False)]
    material = MaterialContexts(engine.repository) if fact_kinds else None
    search_options = {}
    batch_size = 1000
    source_headers = False
    if pg_scope.get('_source_document_scope') is not None:
        # The directory hydrates the authoritative text after ranking.
        source_headers = kinds == ['chunk'] and getattr(engine.repository, '_is_read_view', False)
        search_options['lexical_outputs'] = {
            'record_id', 'version_id', 'kind', 'support_context_id', 'support_context_version',
        }
        batch_size = SOURCE_CHUNK_VERSION_BATCH_SIZE
    page = (getattr(engine, 'directory_ranking', None)
            if source_headers and rerank and not index.get('index_pending') else None)
    candidates = 0
    complete = True
    for ranked_kinds, exact in groups:
        if not ranked_kinds:
            continue
        batches = (material.batches(project, authoritative_scope, ranked_kinds) if exact else
                   readers.version_id_batches(project, authoritative_scope, kinds=ranked_kinds,
                       batch_size=batch_size, **({'source_headers': True} if source_headers else {})))
        for batch in batches:
            if not batch:
                continue
            candidates += len(batch)
            if source_headers:
                headers = {row['version_id']: row for row in batch}
                batch = list(headers)
            eligible = set(batch)
            if page is not None:
                page.observe(batch)
            gate = {'eligible_source_contexts' if exact else 'eligible_version_ids': batch}
            def search_channel(backend):
                if page is not None and page.previous is not None:
                    return page.hits(eligible)
                return engine.milvus.search(project, query, retrieval_mode=backend,
                    query_vector=vector if backend != 'keyword' else None, kinds=ranked_kinds,
                    k=depth, scope=native_scope, index_version=index['index_version'],
                    catalog=catalog, platform_match=platform_match, **gate, **search_options)
            for backend, hits in _channel_hits(search_channel, modes, bool(search_options)):
                if any((context_key(hit) if exact else hit.get('version_id')) not in eligible
                       or not hit.get('record_id') for hit in hits):
                    raise RuntimeError('Milvus 返回了资格门禁以外的记录版本或来源上下文')
                if index.get('index_pending'):
                    received = len(hits)
                    hits = engine.repository.projections.confirm_published_search_rows(
                        project, engine.schema_version, index, hits, require_vector=True)
                    if material_scope and len(hits) != received:
                        complete = False
                if source_headers:
                    hits = [{**hit, '_source_header': headers[hit['version_id']]} for hit in hits]
                rankings[backend] = _best([*rankings[backend], *hits], depth)

    if page is not None:
        page.verify()

    def assemble(reader):
        nonlocal complete
        proofs = None
        if material:
            keys = {context_key(hit) for hits in rankings.values() for hit in hits if hit.get('kind') != 'chunk'}
            proofs = MaterialContexts(reader).confirm(project, authoritative_scope, fact_kinds, keys)
            for backend, hits in rankings.items():
                verified = [hit for hit in hits if hit.get('kind') == 'chunk' or
                            proofs.get(context_key(hit), {}).get('target_record_id') == hit['record_id']]
                complete = complete and len(verified) == len(hits)
                rankings[backend] = verified
        if mode == 'hybrid' and not rerank:
            merged = rrf_fuse({backend: [{**hit, 'id': hit['record_id']} for hit in hits]
                               for backend, hits in rankings.items()}, depth * 2)
        else:
            merged = rankings[mode]
        if proofs is not None:
            _material_matches(merged, rankings, proofs)
        # The source header already passed the full eligibility query in this
        # snapshot. Exact context proofs still need the full record.
        ids = list(dict.fromkeys(hit['record_id'] for hit in merged
            if not source_headers or hit.get('support_context_id')))
        rows = ScopedReads(reader).by_ids(project, authoritative_scope, ids, kinds=kinds) if ids else []
        if source_headers:
            full_ids = set(ids)
            rows.extend(hit['_source_header'] for hit in merged if hit['record_id'] not in full_ids)
        from .retrieval_hits import qualified_hits
        result = qualified_hits(reader, project, authoritative_scope, rows, merged, material_proofs=proofs)
        return result, len(result) == len(merged)

    if material:
        with engine.repository.independent_read_view() as reader:
            result, same_versions = assemble(reader)
    else:
        result, same_versions = assemble(engine.repository)
    if mode=='keyword':result=[{**row,'keyword_score':row['score']} for row in result]
    return result[:target], candidates, complete and same_versions


def ontology_type_rows(repository, project, scope, type_iris, limit, platform_match):
    """A business type channel, ordered by ID, independent of lexical matches."""
    if not type_iris or not limit:
        return []
    selected = {**scope, '_platform_match': platform_match, '_type_iris': sorted(set(type_iris))}
    result = ScopedReads(repository).page(project, selected,
        kinds=['entity'], limit=limit, include_total=False)
    rows = [{key: value for key, value in row.items() if key != 'embedding'} for row in result['records']]
    return attach_material_representatives(repository, project, selected, ['entity'], rows, 'ontology')


def attach_material_representatives(repository, project, scope, kinds, rows, channel):
    if not rows or not scope.get('source_material'):
        return rows
    facts = [row['version_id'] for row in rows if row['kind'] != 'chunk']
    if not facts:
        return rows
    fact_kinds = [kind for kind in kinds if kind != 'chunk']
    proofs = MaterialContexts(repository).representatives(project, scope, fact_kinds, facts)
    return [row if row['kind'] == 'chunk' else
            {**row, 'matched_source_context': proof, 'matched_source_contexts': {channel: proof}}
            for row in rows if row['kind'] == 'chunk' or (proof := proofs.get(row['version_id'])) is not None]
