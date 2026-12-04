"""Retrieve platform evidence for a regulation and preserve reviewed decisions."""
# 先从平台资料中查找与监管要求相关的证据，再保留审核人的确认与未找到裁决。
from ..repository.regulatory_comparison import RegulatoryComparisonStore
from ..utils.filters import matches_filter


MATERIAL_FIELD = 'metadata.material_category'
REGULATORY_MATERIALS = {'field': MATERIAL_FIELD, 'op': 'eq', 'value': 'regulatory'}
PLATFORM_MATERIALS = {'or': [
    {'field': MATERIAL_FIELD, 'op': 'eq', 'value': 'platform_rule'},
    {'field': MATERIAL_FIELD, 'op': 'exists', 'value': False},
]}
MATERIALS = {'regulation': REGULATORY_MATERIALS, 'rule': PLATFORM_MATERIALS}


class ComparisonConflict(ValueError):
    pass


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
        if row['kind'] != 'chunk' or not row.get('source_id') or not matches_filter(row, MATERIALS[side]):
            raise KeyError(version)
        if row.get('superseded_at') or row.get('metadata', {}).get('_deleted'):
            raise ComparisonConflict('原文片段已更新，请重新打开资料并选择当前版本。')
        self._check_document(self.repo.get_record(project, row['source_id']), side)
        return row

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
        filters = REGULATORY_MATERIALS if reverse else PLATFORM_MATERIALS
        scope = {'platforms': {'mode': 'specific', 'values': [platform]}} if platform and not reverse else None
        result = self.service.search(project, {
            'query': (requirement or anchor['text'])[:10000],
            'kinds': ['chunk'], 'k': 12, 'k_chunks': 12, 'k_per_platform': 12,
            'applicability': scope, 'filters': filters,
            'retrieval_mode': 'hybrid', 'hybrid_strategy': 'fusion',
        })
        candidates = {row['version_id']: row for row in result['hits']
                      if row.get('kind') == 'chunk' and row.get('source_id')
                      and row['source_id'] != anchor['source_id'] and matches_filter(row, filters)}
        complete = result.get('complete', True)
        match_id = None
        if reverse:
            saved = self.store.add_reverse(project, anchor, platform, requirement, candidates.values(), complete)
        else:
            match_id = self.store.add(project, anchor, platform, requirement, list(candidates.values()), complete)
            saved = match_id is not None
        if not saved:
            raise ComparisonConflict('原文片段已更新，请选择当前版本并重新匹配。')
        return {'candidate_count': len(candidates), 'complete': complete, 'match_id': match_id}

    def link(self, project, regulation_version, rule_version, platform, reason, actor):
        regulation = self._regulation(project, regulation_version)
        rule = self._chunk(project, rule_version, 'rule')
        if not self.store.link(project, regulation, rule, platform, reason, actor):
            raise ComparisonConflict('对应候选已拒绝或原文片段已更新，请重新核对。')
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
        evidence = {row['version_id']: self.evidence(row) for row in records}
        for row in items:
            row['regulation'] = evidence.get(row['regulation_chunk_version'])
            row['rule'] = evidence.get(row['rule_chunk_version'])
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
