"""Retrieve platform evidence for a regulation and preserve reviewed decisions."""
# 先从平台资料中查找与监管要求相关的证据，再保留审核人的确认与未找到裁决。
import logging
from dataclasses import dataclass

from ..core.logging import failure_location
from ..domain.applicability import comparison_scope_conflict, normalize_applicability
from ..repository.regulatory_comparison import RegulatoryComparisonStore
from ..repository.scoped_reads import ScopedReads
from ..utils.filters import matches_filter
from .regulatory_evidence import citation_queries, controls, match_basis
from .regulatory_obligations import specific_duties


LOG = logging.getLogger(__name__)
QUERY_TEXT_LIMIT = 10_000
AUTOMATIC_CANDIDATE_LIMIT = 3
MATERIAL_FIELD = 'metadata.material_category'
REGULATORY_MATERIALS = {'field': MATERIAL_FIELD, 'op': 'eq', 'value': 'regulatory'}
PLATFORM_MATERIALS = {'or': [
    {'field': MATERIAL_FIELD, 'op': 'eq', 'value': 'platform_rule'},
    {'field': MATERIAL_FIELD, 'op': 'exists', 'value': False},
]}
MATERIALS = {'regulation': REGULATORY_MATERIALS, 'rule': PLATFORM_MATERIALS}


def _rankable_material_scope(document_ids, reverse):
    if document_ids is None:
        return REGULATORY_MATERIALS if reverse else PLATFORM_MATERIALS
    if reverse:
        return {'field': 'source_id', 'op': 'in', 'value': document_ids}
    # Milvus already indexes source_id. Excluding the regulator documents here
    # avoids running a Milvus search for every PG-qualified block of rule IDs.
    if not document_ids:
        return PLATFORM_MATERIALS
    return {'and': [{'and': [{'field': 'source_id', 'op': 'ne', 'value': identifier}
                             for identifier in document_ids[start:start + 80]]}
                    for start in range(0, len(document_ids), 80)]}


def _platform_scope(row):
    return normalize_applicability(row.get('metadata', {}).get('applicability'))['platforms']


def _pair_platform(rule):
    platforms = _platform_scope(rule)
    return platforms['values'][0] if platforms['mode'] == 'specific' and len(platforms['values']) == 1 else ''


def _pair_scope_matches(law, rule):
    return comparison_scope_conflict(law, rule, _platform_scope(law), _platform_scope(rule)) is None


def _compatible_search_scope(anchor, materials):
    platforms = _platform_scope(anchor)
    applicability = {}
    if platforms['mode'] == 'specific':
        applicability['platforms'] = {'mode': 'specific_or_unknown', 'values': sorted(platforms['values'])}
    filters = [materials]
    for field, op, value in (('valid_until', 'gt', anchor.get('valid_from')), ('valid_from', 'lt', anchor.get('valid_until'))):
        if value:
            filters.append({'or': [{'field': field, 'op': op, 'value': value},
                                   {'field': field, 'op': 'eq', 'value': None},
                                   {'field': field, 'op': 'exists', 'value': False}]})
    return applicability, {'and': filters} if len(filters) > 1 else materials


def synchronized_scope_key(anchor, side):
    anchor = anchor or {}
    platforms = _platform_scope(anchor)
    values = tuple(sorted(platforms['values'])) if platforms['mode'] == 'specific' else ()
    return side, anchor.get('valid_from') or '', anchor.get('valid_until') or '', values


class ComparisonConflict(ValueError):
    pass


@dataclass
class SemanticSupplement:
    rows: list


class RegulatoryComparison:
    def __init__(self, service):
        self.service = service
        self.repo = service.repository
        self.store = RegulatoryComparisonStore(self.repo)

    def articles(self, project, document_id):
        return self.chunks(project, document_id, 'regulation')

    def chunks(self, project, document_id, side):
        with self.repo.independent_read_view() as reader:
            doc = reader.get_record(project, document_id)
            self._check_document(doc, side)
            rows = reader.document_chunks(project, document_id)
        rows.sort(key=lambda row: (row.get('metadata', {}).get('start_char', 0), row['id']))
        return [self.evidence(row) for row in rows]

    @staticmethod
    def _check_document(document, side):
        if document['kind'] != 'document' or not matches_filter(document, MATERIALS[side]):
            raise KeyError(document['id'])
        if document.get('metadata', {}).get('status') != 'ready':
            raise ComparisonConflict('请等待资料入库完成后再关联。')

    def _regulation(self, project, version):
        return self._chunk(project, version, 'regulation')

    def _chunk(self, project, version, side):
        row = self.repo.get_record_version(project, version)
        self._check_chunk(row, side)
        self._check_document(self.repo.get_record(project, row['source_id']), side)
        return row

    @staticmethod
    def _check_chunk(row, side):
        if row['kind'] != 'chunk' or not row.get('source_id') or not matches_filter(row, MATERIALS[side]):
            raise KeyError(row['version_id'])
        if row.get('superseded_at') or row.get('metadata', {}).get('_deleted'):
            raise ComparisonConflict('原文片段已更新，请重新打开资料并选择当前版本。')

    @staticmethod
    def evidence(row):
        meta = row.get('metadata', {})
        return {
            'document_id': row.get('source_id'),
            'document_title': meta.get('title') or '资料原文',
            'article_number': meta.get('article_number'),
            'source_version_id': meta.get('source_document_version_id'),
            'chunk_version_id': row['version_id'],
            'text': row['text'],
            'valid_from': row.get('valid_from'),
            'valid_until': row.get('valid_until'),
            'platforms': (meta.get('applicability') or {}).get('platforms'),
            'stale': bool(row.get('superseded_at') or meta.get('_deleted')),
        }

    def match(self, project, version, platform, requirement, side='regulation'):
        anchor = self._chunk(project, version, side)
        reverse = side == 'rule'
        documents = self.store.regulatory_document_ids(project)
        candidates, complete = self.find_candidates(project, anchor, platform, requirement, side, documents)
        match_id = None
        if reverse:
            saved = self.store.add_reverse(project, anchor, platform, requirement, candidates, complete)
        else:
            match_id = self.store.add(project, anchor, platform, requirement, candidates, complete)
            saved = match_id is not None
        if not saved:
            raise ComparisonConflict('原文片段已更新，请选择当前版本并重新匹配。')
        return {'candidate_count': len(candidates), 'complete': complete, 'match_id': match_id}

    def find_candidates(self, project, anchor, platform, requirement, side, documents, *,
                        compatible_only=False, query_embedding=None, native_batch=None, retrieval_mode='hybrid',
                        watermark=None):
        reverse = side == 'rule'
        materials = REGULATORY_MATERIALS if reverse else PLATFORM_MATERIALS
        filters = _rankable_material_scope(documents, reverse)
        scope = {'platforms': {'mode': 'specific', 'values': [platform]}} if platform and not reverse else None
        if compatible_only:
            scope, filters = _compatible_search_scope(anchor, filters)
        request = {
            'query': (requirement or anchor['text'])[:QUERY_TEXT_LIMIT],
            'kinds': ['chunk'], 'k': 12, 'k_chunks': 12, 'k_per_platform': 12,
            **({'k_unknown': 12} if compatible_only else {}),
            'applicability': scope, 'filters': filters,
            'retrieval_mode': retrieval_mode, 'hybrid_strategy': 'fusion',
        }
        search_options = ({'include_presentation': False, 'query_embedding': query_embedding,
                           'native_batch': native_batch}
                          if compatible_only else {})
        result = self.service.search(project, request, **search_options)
        candidates = {row['version_id']: row for row in result['hits']
                      if row.get('kind') == 'chunk' and row.get('source_id')
                      and row['source_id'] != anchor['source_id'] and matches_filter(row, materials)}
        complete = result.get('complete', True)
        if not complete and watermark is not None and result.get('incomplete_reason') == 'index_catching_up':
            applied = (result.get('index_coverage') or {}).get('applied_seq')
            complete = type(applied) is int and applied >= watermark
        return list(candidates.values()), complete

    def synchronized_anchors(self, project, rows):
        with self.repo.independent_read_view() as reader:
            chunks = {c['version_id']: c for c in reader.records_by_version_ids(
                project, [r['version_id'] for r in rows])}
            sources = {c['source_id'] for c in chunks.values() if c.get('source_id')}
            docs = {d['id']: d for d in ScopedReads(reader).by_ids(
                project, {'_identity_read': True}, sources, kinds=['document'])}
            store = RegulatoryComparisonStore(reader)
            numbered = {}

            def resolve(row):
                version, side = row['version_id'], row['side']
                try:
                    anchor = chunks[version]
                    self._check_chunk(anchor, side)
                    source = anchor['source_id']
                    self._check_document(docs[source], side)
                except (KeyError, ComparisonConflict):
                    return None
                if not anchor['text'].strip():
                    return None
                if side == 'regulation' and not anchor.get('metadata', {}).get('article_number'):
                    if source not in numbered:
                        numbered[source] = store.has_numbered_articles(project, source)
                    if numbered[source]:
                        return None
                return anchor
            return [resolve(row) for row in rows]

    def synchronized_anchor(self, project, version, side):
        return self.synchronized_anchors(project, [{'version_id': version, 'side': side}])[0]

    def synchronized_query_embeddings(self, project, anchors):
        queries = list(dict.fromkeys(anchor['text'][:QUERY_TEXT_LIMIT] for anchor in anchors
                                    if anchor is not None and controls(anchor['text'])))
        if not queries:
            return {}
        # Handle rejected inputs individually so one bad query cannot select a
        # fallback model for the entire batch.
        encoder = self.service.embedding_for(project, allow_fallback=False)
        if not getattr(encoder, 'semantic', False):
            return {}
        try:
            vectors = encoder.encode(queries)
            return {query: (encoder.identity, vector) for query, vector in zip(queries, vectors, strict=True)}
        except (RuntimeError, ValueError) as exc:
            LOG.warning('法规批量查询向量生成失败，将逐条编码 · %s', failure_location(exc))
            return {}

    def synchronized_pairs(self, project, anchor, side, documents, embeddings, native_batch=None, *,
                           cited_rows=None, watermark=None, phase='both', seed_rows=()):
        """Carry partial evidence into the semantic pass without repeating keyword I/O."""
        if anchor is None:
            return []
        forward = side == 'regulation'
        duties = specific_duties(anchor['text'])
        targeted = bool(duties)
        limit = 2 * AUTOMATIC_CANDIDATE_LIMIT if targeted else AUTOMATIC_CANDIDATE_LIMIT
        eligible = {}

        def add_rows(rows, minimum_basis=1):
            for row in rows:
                law, rule = (anchor, row) if forward else (row, anchor)
                if (not matches_filter(law, REGULATORY_MATERIALS) or not matches_filter(rule, PLATFORM_MATERIALS)
                        or not _pair_scope_matches(law, rule)):
                    continue
                basis = match_basis(law, rule)
                if basis >= minimum_basis:
                    # Reserve extra slots for a shared specific duty or a verified citation.
                    # Broad matches cannot crowd out a more relevant semantic hit.
                    priority = 3 if basis == 2 else (2 if duties and duties.intersection(
                        specific_duties(row.get('text', ''))) else 1)
                    meta = row.get('metadata', {})
                    # Several overlapping fragments of the same article should not fill the queue.
                    key = row['source_id'], meta.get('article_number') or ''
                    existing = eligible.get(key)
                    if existing is None or priority > existing[0]:
                        eligible[key] = (priority, law, rule)

        def search(mode, query='', embedding=None):
            rows, complete = self.find_candidates(project, anchor, '', query, side, documents,
                                                  compatible_only=True, retrieval_mode=mode,
                                                  query_embedding=embedding, native_batch=native_batch,
                                                  watermark=watermark)
            if not complete:
                raise RuntimeError('当前片段检索尚未完成，请在索引可用后重试。')
            return rows

        needs_semantic = phase == 'semantic'
        if not needs_semantic:
            if cited_rows is not None:
                add_rows(cited_rows, minimum_basis=2)
            else:
                for query in citation_queries(anchor, forward):
                    add_rows(search('keyword', query), minimum_basis=2)

            if len(eligible) < limit and controls(anchor['text']):
                add_rows(search('keyword'))
                priorities = [item[0] for item in eligible.values()]
                needs_semantic = not eligible or (targeted and 3 not in priorities
                                                   and priorities.count(2) < limit)
                if needs_semantic and phase == 'keyword':
                    return SemanticSupplement([rule if forward else law for _, law, rule in eligible.values()])
        if needs_semantic:
            add_rows(seed_rows)
            query_embedding = embeddings.get(anchor['text'][:QUERY_TEXT_LIMIT])
            add_rows(search('semantic', embedding=query_embedding))

        ordered = sorted(eligible.values(), key=lambda item: -item[0])
        if targeted:
            focused = [item for item in ordered if item[0] > 1]
            broad = [item for item in ordered if item[0] == 1]
            ordered = focused + broad[:AUTOMATIC_CANDIDATE_LIMIT]
        return [(law, rule, _pair_platform(rule)) for _, law, rule in ordered[:limit]]

    def link(self, project, regulation_version, rule_version, platform, reason, actor):
        regulation = self._regulation(project, regulation_version)
        rule = self._chunk(project, rule_version, 'rule')
        if not self.store.link(project, regulation, rule, platform, reason, actor,
                               inferred_platform=_pair_platform(rule)):
            raise ComparisonConflict('对应候选已拒绝或原文片段已更新，请重新核对。')
        return {'status': 'confirmed'}

    def replace(self, project, identifier, regulation_version, rule_version, platform, reason, actor):
        regulation = self._regulation(project, regulation_version)
        rule = self._chunk(project, rule_version, 'rule')
        if not self.store.replace(project, identifier, regulation, rule, platform, reason or '更正关联', actor,
                                  inferred_platform=_pair_platform(rule)):
            raise ComparisonConflict('请选择不同的当前片段。若关联已变更或目标已驳回，请刷新核对。')
        return {'status': 'confirmed'}

    def mark_not_found(self, project, version, platform, requirement, match_id, reason, actor):
        regulation = self._regulation(project, version)
        if not self.store.mark_not_found(project, regulation, platform, requirement, match_id, reason, actor):
            raise ComparisonConflict('请完成当前平台的匹配并处理待审候选；已有确认结果或已保存的核查结果时无需重复记录。')
        return {'status': 'not_found'}

    def listing(self, project, document=None, status=None, source_version=None, offset=0, *,
                regulation_chunk_version=None, rule_chunk_version=None, platform=None, requirement=None):
        with self.repo.independent_read_view() as reader:
            reader.get_project(project)
            rows = RegulatoryComparisonStore(reader).listing(
                project, document=document, status=status, source_version=source_version, offset=offset, limit=51,
                regulation_chunk_version=regulation_chunk_version, rule_chunk_version=rule_chunk_version,
                platform=platform, requirement=requirement)
            items = rows[:50]
            versions = list(dict.fromkeys(version for row in items
                        for version in (row['regulation_chunk_version'], row['rule_chunk_version']) if version))
            records = reader.records_by_version_ids(project, versions) if versions else []
            if status == 'pending' and items:
                from ..repository.regulatory_llm import RegulatoryReviewStore
                RegulatoryReviewStore(reader).attach(project, items)
        evidence = {row['version_id']: self.evidence(row) for row in records}
        for row in items:
            row['regulation'] = evidence.get(row['regulation_chunk_version'])
            row['rule'] = evidence.get(row['rule_chunk_version'])
            if row['status'] == 'confirmed':
                row['can_replace'] = bool(row['regulation'] and row['rule'])
            if status is None:
                row.pop('reviewed_by', None)
                if row.get('scope_review'):
                    row['scope_review'].pop('actor', None)
                    row['scope_review'].pop('reviewed_by', None)
        return {'items': items, 'next_offset': offset + 50 if len(rows) > 50 else None}

    def finish_scope_review(self, project, identifier, expected_document_version_id, reason, actor):
        result = self.store.finish_scope_review(project, identifier, expected_document_version_id,
                                                reason, actor)
        if result is None:
            raise ComparisonConflict('本次范围复核已处理或依据的资料范围已更新，请刷新。')
        return {'scope_review': result}

    def decide(self, project, identifier, status, reason, actor):
        if not self.store.decide(project, identifier, status, reason, actor):
            raise ComparisonConflict('候选已处理或原文版本已更新，请刷新审核列表。')
        return {'status': status}

    def confirm_selected(self, project, identifiers, actor):
        self.repo.get_project(project)
        requested = list(dict.fromkeys(identifiers))
        confirmed = self.store.confirm_selected(project, requested, actor)
        return {'confirmed_ids': [identifier for identifier in requested if identifier in confirmed],
                'skipped_ids': [identifier for identifier in requested if identifier not in confirmed]}

    def revoke(self, project, identifier, reason, actor):
        if not self.store.revoke(project, identifier, reason, actor):
            raise ComparisonConflict('关联已撤销或已更新，请刷新对照结果。')
        return {'status': 'rejected'}
