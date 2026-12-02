"""Retrieve platform evidence for a regulation and preserve reviewed decisions."""
# 先从平台资料中查找与监管要求相关的证据，再保留审核人的确认与未找到裁决。
from ..repository.regulatory_comparison import RegulatoryComparisonStore
from ..utils.filters import matches_filter


MATERIAL_FIELD = 'metadata.material_category'
PLATFORM_MATERIALS = {'or': [
    {'field': MATERIAL_FIELD, 'op': 'eq', 'value': 'platform_rule'},
    {'field': MATERIAL_FIELD, 'op': 'exists', 'value': False},
]}


class ComparisonConflict(ValueError):
    pass


class RegulatoryComparison:
    def __init__(self, service):
        self.service = service
        self.repo = service.repository
        self.store = RegulatoryComparisonStore(self.repo)

    def articles(self, project, document_id):
        with self.repo.independent_read_view() as reader:
            doc = reader.get_record(project, document_id)
            metadata = doc.get('metadata', {})
            if doc['kind'] != 'document' or metadata.get('material_category') != 'regulatory':
                raise KeyError(document_id)
            if metadata.get('status') != 'ready':
                raise ComparisonConflict('请等待资料入库完成后再匹配。')
            rows = reader.document_chunks(project, document_id)
        rows.sort(key=lambda row: (row.get('metadata', {}).get('start_char', 0), row['id']))
        return [self.evidence(row) for row in rows]

    def _regulation(self, project, version):
        row = self.repo.get_record_version(project, version)
        if row['kind'] != 'chunk' or row.get('metadata', {}).get('material_category') != 'regulatory':
            raise KeyError(version)
        if row.get('superseded_at') or row.get('metadata', {}).get('_deleted'):
            raise ComparisonConflict('法规切片已更新，请重新打开法规资料。')
        document = self.repo.get_record(project, row['source_id'])
        meta = document.get('metadata', {})
        if meta.get('status') != 'ready' or meta.get('material_category') != 'regulatory':
            raise ComparisonConflict('请等待法规入库完成后再匹配。')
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

    def match(self, project, version, platform, requirement):
        regulation = self._regulation(project, version)
        scope = {'platforms': {'mode': 'specific', 'values': [platform]}} if platform else None
        result = self.service.search(project, {
            'query': (requirement or regulation['text'])[:10000],
            'kinds': ['chunk'], 'k': 12, 'k_chunks': 12, 'k_per_platform': 12,
            'applicability': scope, 'filters': PLATFORM_MATERIALS,
            'retrieval_mode': 'hybrid', 'hybrid_strategy': 'fusion',
        })
        rules = {row['version_id']: row for row in result['hits']
                 if row.get('kind') == 'chunk' and row.get('source_id')
                 and row['source_id'] != regulation['source_id']
                 and matches_filter(row, PLATFORM_MATERIALS)}
        complete = result.get('complete', True)
        match_id = self.store.add(project, regulation, platform, requirement, list(rules.values()), complete)
        return {'candidate_count': len(rules), 'complete': complete, 'match_id': match_id}

    def mark_not_found(self, project, version, platform, requirement, match_id, reason, actor):
        regulation = self._regulation(project, version)
        if not self.store.mark_not_found(project, regulation, platform, requirement, match_id, reason, actor):
            raise ComparisonConflict('请完成当前平台的匹配并处理待审候选；已有确认结果或已保存的核查结果时无需重复记录。')
        return {'status': 'not_found'}

    def listing(self, project, document=None, status=None, source_version=None, offset=0, *,
                regulation_chunk_version=None, platform=None, requirement=None):
        with self.repo.independent_read_view() as reader:
            reader.get_project(project)
            rows = RegulatoryComparisonStore(reader).listing(
                project, document=document, status=status, source_version=source_version, offset=offset, limit=51,
                regulation_chunk_version=regulation_chunk_version, platform=platform, requirement=requirement)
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
        return {'items': items, 'next_offset': offset + 50 if len(rows) > 50 else None}

    def decide(self, project, identifier, status, reason, actor):
        if not self.store.decide(project, identifier, status, reason, actor):
            raise ComparisonConflict('候选已处理或原文版本已更新，请刷新审核列表。')
        return {'status': status}
