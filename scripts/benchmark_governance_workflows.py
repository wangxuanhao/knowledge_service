"""Measure governed ontology workflows against a disposable PostgreSQL database."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch


class Measurements:
    def __init__(self, client):
        self.client = client
        self.samples = {}
        self.requests = {}

    def request(self, label, method, url, body=None, *, expected=200):
        started = perf_counter()
        response = self.client.request(method, url, json=body)
        elapsed = round(perf_counter() - started, 4)
        if label:
            sample = {
                'seconds': elapsed, 'bytes': len(response.content),
                'status': response.status_code,
            }
            self.samples.setdefault(label, []).append(sample)
            if request_id := response.headers.get('X-Request-ID'):
                self.requests[request_id] = sample
        if response.status_code != expected:
            raise RuntimeError(f'{label or url}: HTTP {response.status_code}: {response.text[:500]}')
        return response.json()

    def attach_diagnostics(self, log):
        sql = re.compile(r'PostgreSQL 语句完成 · 类型=(\S+) .*?耗时=([\d.]+) ms')
        phase = re.compile(r' · ((?:候选|父类发现模型调用|正式发布)[^·]*?)完成 · 耗时=([\d.]+) ms')
        request = re.compile(r'请求ID=([0-9a-f]+)')
        for sample in self.requests.values():
            sample.update(sql_statements=0, write_statements=0, sql_ms=0, phases_ms={})
        with log.open(encoding='utf-8') as lines:
            for line in lines:
                key = request.search(line)
                if not key or (sample := self.requests.get(key[1])) is None:
                    continue
                if result := sql.search(line):
                    sample['sql_statements'] += 1
                    sample['write_statements'] += result[1] in {'INSERT', 'UPDATE', 'DELETE'}
                    sample['sql_ms'] = round(sample['sql_ms'] + float(result[2]), 1)
                if result := phase.search(line):
                    sample['phases_ms'][result[1]] = float(result[2])

    def summary(self):
        return {label: {'median_seconds': round(median(row['seconds'] for row in rows), 4),
                        'max_seconds': max(row['seconds'] for row in rows),
                        'samples': rows}
                for label, rows in self.samples.items()}


def candidates(prefix, count):
    entities = count * 2 // 3 + 1
    rows = [{'id': f'{prefix}-entity-{i}', 'kind': 'entity', 'text': f'实体 {i}',
             'proposed_type': f'候选实体{i % 290}'} for i in range(entities)]
    rows.extend({'id': f'{prefix}-link-{i}', 'kind': 'relation',
                 'subject_id': rows[i]['id'], 'object_id': rows[i + 1]['id'],
                 'proposed_type': f'候选关系{i % 144}'} for i in range(count - entities))
    return rows


def selection(measurements, url, rows, previous=None, *, labels=False):
    body = {'expected_ontology_id': None, 'candidate_ids': [row['id'] for row in rows],
            'create_new_draft': previous is None, 'name': '性能验收'}
    if previous:
        body.update(target_draft_id=previous['draft_id'], expected_revision=previous['revision'])
    preview = measurements.request('selection_preview' if labels else None,
                                   'POST', url + '/selection-preview', body)
    if not preview['can_add']:
        raise RuntimeError('Synthetic selection blocked: ' + str([
            issue['code'] for issue in preview['conflicts']]))
    body.update(source_fingerprint=preview['source_fingerprint'],
                preview_fingerprint=preview['preview_fingerprint'],
                idempotency_key='large' if labels else 'seed')
    result = measurements.request('add_selection' if labels else None,
                                  'POST', url + '/add-selection?view=receipt', body)
    receipt = result['receipt']
    if labels:
        retry = measurements.request('add_replay', 'POST', url + '/add-selection?view=receipt', body)
        assert retry['receipt'] == receipt
        print(f"candidate_count={len(rows)} operations={receipt['structure']['added']}", flush=True)
    assert receipt['facts']['selected'] == len(rows)
    return receipt


def trial(measurements, repo, scoped_source, hierarchy, index, count, publish, intake_only,
          approval_view):
    project = repo.create_project('性能验收')['id']
    base = f'/api/projects/{project}'
    drafts = base + '/ontology-drafts'
    intake = base + '/ontology-discovery'
    small = [{'id': f'{index}-first-{i}', 'kind': 'entity', 'text': f'前批 {i}',
              'proposed_type': f'首批类型{i % 68}'} for i in range(100)]
    large = candidates(str(index), count)
    with repo.unit_of_work():
        scoped_source(repo, project, 'benchmark-a', small)
        scoped_source(repo, project, 'benchmark-b', large)

    manual = measurements.request('create_draft', 'POST', drafts,
                                  {'base_ontology_id': None, 'title': '手工草案'}, expected=201)
    measurements.request('draft_command', 'POST', drafts + '/' + manual['id'] + '/commands',
                         {'expected_revision': manual['revision'], 'command': {
                             'action': 'create_term', 'kind': 'class', 'target_iri': 'urn:benchmark:Manual'}})
    first = selection(measurements, intake, small)
    added = selection(measurements, intake, large, first, labels=True)
    if intake_only:
        return
    path = drafts + '/' + added['draft_id']
    rev = added['revision']
    canvas = measurements.request('draft_canvas', 'GET', path + '?view=canvas')
    assert canvas['revision'] == rev
    stage = drafts + '/stage-availability?draft_id=' + added['draft_id']
    measurements.request('stage_conditions', 'GET', stage)

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=4) as workers:
        reads = [workers.submit(measurements.client.get, url)
                 for url in (stage, path + '?view=canvas', stage, path + '?view=canvas')]
        assert all(job.result().status_code == 200 for job in reads)
    measurements.samples.setdefault('concurrent_4_reads', []).append({
        'seconds': round(perf_counter() - started, 4), 'status': 200, 'bytes': None})

    with patch.object(hierarchy, 'suggest_hierarchy',
                      return_value={f'候选实体{i}': ['首批类型0'] for i in range(min(60, count // 2))}):
        parents = measurements.request('discover_parents_local', 'POST', path + '/discover-parents?view=review',
                                       {'expected_revision': rev})
    assert parents['added_count'] > 0
    submitted = measurements.request('submit_review', 'POST', path + '/submit?view=review',
                                    {'expected_revision': parents['draft']['revision']})
    plan = measurements.request('review_plan', 'GET', path + '/review-plan')
    assert plan['revision'] == submitted['revision'] and plan['items']
    body = {'expected_revision': submitted['revision'], 'expected_ontology_id': None,
            'validation_fingerprint': submitted['validation_fingerprint'],
            'acknowledged_warning_codes': []}
    single = measurements.request('review_definition', 'POST', path + '/decisions/by-definition?view=review',
                                  {**body, 'target_iri': plan['items'][0]['target_iri'], 'action': 'approve'})
    body['expected_revision'] = single['draft']['revision']
    approved = measurements.request('batch_approve', 'POST',
                                    path + f'/decisions/batch-approve?view={approval_view}', body)
    approval = approved['approval'] if approval_view == 'receipt' else approved['draft']
    body['expected_revision'] = approval['revision']
    readiness = measurements.request('publish_readiness', 'GET', path + '/publish-readiness')
    assert readiness['ready'], [item['code'] for item in readiness['items']]
    if publish:
        measurements.request('publish_ontology', 'POST', path + '/publish',
                             {**body, 'idempotency_key': 'benchmark-publish', 'note': '性能测试发布'})
        assert repo.current_ontology_id(project) is not None


@contextmanager
def benchmark_app(temp, workspace, actual_quality, profile_publish):
    if not os.environ.get('KG_TEST_POSTGRES_ADMIN_DSN'):
        raise ValueError('Set KG_TEST_POSTGRES_ADMIN_DSN to a disposable PostgreSQL instance')
    os.environ.update(KG_SKIP_DOTENV='1', KG_AUTH_DISABLED='1', KG_SOURCE_OBJECT_BACKEND='local',
                      KG_SOURCE_OBJECT_ROOT=str(temp / 'sources'), KG_LOG_DIR=str(temp / 'logs'),
                      KG_LLM_KEY_FILE=str(temp / 'model.key'), KG_LOG_LEVEL='WARNING')
    sys.path[:0] = [str(workspace), str(workspace / 'tests' / 'service')]
    import pg_support
    from fastapi.testclient import TestClient
    from knowledge_service.api import create_app
    from knowledge_service.integrations.embeddings import HashingEncoder
    from knowledge_service.services import hierarchy_suggestion
    from test_ontology_intake import _DeterministicQualityEngine, _scoped_source

    pg_support.begin_test()
    try:
        app = create_app(pg_support.target(temp / 'measurements'), HashingEncoder())
        if not actual_quality:
            app.state.ontology_drafts.quality_engine = _DeterministicQualityEngine()
        if profile_publish:
            from cProfile import Profile
            from pstats import Stats
            original = app.state.ontology_drafts.publish

            def profiled(*args, **kwargs):
                profiler = Profile()
                try:
                    return profiler.runcall(original, *args, **kwargs)
                finally:
                    Stats(profiler, stream=sys.stderr).sort_stats('cumulative').print_stats(35)

            app.state.ontology_drafts.publish = profiled
        with TestClient(app) as client:
            yield Measurements(client), app.state.service.data, _scoped_source, hierarchy_suggestion
    finally:
        pg_support.teardown()
        logging.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--count', type=int, default=748)
    parser.add_argument('--rounds', type=int, default=1)
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--intake-only', action='store_true')
    parser.add_argument('--profile-publish', action='store_true')
    parser.add_argument('--actual-quality', action='store_true')
    parser.add_argument('--approval-view', choices=('review', 'receipt'), default='review',
                        help='Use the legacy review response or the browser approval receipt')
    parser.add_argument('--diagnostics', action='store_true', help='Count client SQL statements and attach phase timings')
    args = parser.parse_args()
    if not 10 <= args.count <= 2000 or args.rounds < 1:
        parser.error('count must be 10–2000 and rounds must be positive')
    if args.diagnostics:
        os.environ['KG_LOG_SQL'] = '1'
    with TemporaryDirectory(prefix='kg-workflow-benchmark-') as folder:
        with benchmark_app(Path(folder), args.workspace.resolve(), args.actual_quality,
                           args.profile_publish) as inputs:
            for index in range(args.rounds):
                trial(*inputs, index, args.count, args.publish, args.intake_only, args.approval_view)
            if args.diagnostics:
                inputs[0].attach_diagnostics(Path(folder) / 'logs' / 'service.log')
            print(json.dumps({'candidates': args.count, 'rounds': args.rounds,
                              'quality': 'actual' if args.actual_quality else 'fixture',
                              'approval_view': args.approval_view,
                              'routes': inputs[0].summary()}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
