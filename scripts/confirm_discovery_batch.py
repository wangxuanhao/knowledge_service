"""Preview or confirm source-backed facts for a completed discovery batch."""

import argparse
import json
from pathlib import Path
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from knowledge_service.core.config import load_environment
from knowledge_service.repository import Repository
from knowledge_service.repository.connection import resolve_dsn
from knowledge_service.services.discovery_auto_confirmation import confirm_batch_discovery


def confirm_local_batch(project, batch, *, apply=True, include_attributes=True, relations_only=False,
                        relation_review=None):
    load_environment()
    repo = Repository(resolve_dsn(), bootstrap=False)
    try:
        options = {}
        if relation_review is not None:
            review = json.loads(relation_review.read_text(encoding='utf-8-sig'))
            if (not isinstance(review, dict) or review.get('project') != project
                    or review.get('batch') != batch or not isinstance(review.get('ontology_id'), str)):
                raise ValueError('关系复核文件与当前项目或批次不一致')
            decisions = review.get('relations')
            required = {'document_version_id', 'subject_id', 'object_id', 'relation_iri'}
            optional = {'subject_record_id', 'object_record_id', 'reverse'}
            if (not isinstance(decisions, dict) or not decisions
                    or any(not cid or not isinstance(decision, dict) or not required <= decision.keys()
                           or decision.keys() - (required | optional)
                           or ('reverse' in decision and type(decision['reverse']) is not bool)
                           or any(not isinstance(decision[key], str) or not decision[key]
                                  for key in decision.keys() - {'reverse'})
                           for cid, decision in decisions.items())):
                raise ValueError('关系复核文件缺少原文版本、关系 IRI 或端点')
            options = {'reviewed_relations': decisions, 'reviewed_ontology_id': review['ontology_id']}
        return confirm_batch_discovery(
            repo, project, batch, apply=apply, include_attributes=include_attributes and not relations_only,
            relations_only=relations_only, group_sources=relations_only,
            allow_additive_upgrade=relations_only, **options)
    finally:
        repo.close()


def follow_project(project, path, *, include_attributes, poll_seconds, plans, historical_batches,
                   replay_relations=False):
    from reprocess_library import write_state

    scope = {'plans': sorted(str(plan.resolve()) for plan in plans),
             'historical_batches': sorted(set(historical_batches))}
    state = (json.loads(path.read_text(encoding='utf-8')) if path.exists()
             else {'project': project, 'include_attributes': include_attributes,
                   'scope': scope, 'reviewed_runs': [], 'finished_batches': {}})
    if (state['project'], state['include_attributes'], state['scope']) != (project, include_attributes, scope):
        raise ValueError('核对状态文件与当前项目、批次范围或属性设置不一致')
    reviewed = set(state['reviewed_runs'])
    finished = state['finished_batches']
    replayed = set(state.get('replayed_relation_runs', ()))
    replay_finished = state.setdefault('relation_replay_finished', {}) if replay_relations else {}
    endpoint_replays = state.setdefault('relation_endpoint_replays', {}) if replay_relations else {}
    retry_at = {}
    next_endpoint_scan = 0
    load_environment()
    repo = Repository(resolve_dsn(), bootstrap=False)
    try:
        while True:
            review_ontology = repo.current_ontology_id(project) if replay_relations else None
            checkpoint_ontology = state.get('relation_replay_ontology_id')
            if replay_relations and checkpoint_ontology != review_ontology:
                if checkpoint_ontology is None:
                    replayed.clear()
                else:
                    # Reopen only runs with unresolved candidates. Accepted assertions stay bound.
                    kinds = ['entity', 'relation', 'attribute'] if include_attributes else ['entity', 'relation']
                    with repo.read_snapshot():
                        pending = {row['id'] for row in repo._db.execute("""
                            SELECT r.id FROM ingest_runs r
                            WHERE r.project_id=? AND r.id=ANY(?::text[]) AND EXISTS (
                                SELECT 1 FROM assertions a WHERE a.project_id=r.project_id
                                  AND a.document_id=r.document_id AND a.document_version_id=r.document_version_id
                                  AND a.status='pending' AND a.kind=ANY(?::text[]))
                            """, (project, sorted(reviewed | replayed), kinds)).fetchall()}
                    reviewed.difference_update(pending)
                    replayed.difference_update(pending)
                    finished.clear()
                    state['reviewed_runs'] = sorted(reviewed)
                replay_finished.clear()
                endpoint_replays.clear()
                next_endpoint_scan = 0
                state['relation_replay_ontology_id'] = review_ontology
                state['replayed_relation_runs'] = sorted(replayed)
                write_state(path, state)
            authorized = set(historical_batches)
            for filename in scope['plans']:
                plan = json.loads(Path(filename).read_text(encoding='utf-8'))
                if plan['project'] != project:
                    raise ValueError('抽取计划与核对项目不一致')
                authorized.update(receipt['id'] for receipt in plan['batches'].values() if receipt.get('id'))
            with repo.read_snapshot():
                batches = repo._db.execute("""SELECT id,status,completed_at FROM ingest_batches
                    WHERE project_id=? AND status IN ('running','completed')
                      AND id=ANY(?::text[])
                      AND settings_json->>'extraction_mode'='discovery'
                    ORDER BY status='completed' DESC, completed_at DESC NULLS LAST, started_at DESC
                    """, (project, sorted(authorized))).fetchall()
            progressed = False
            for batch in batches:
                if replay_relations and monotonic() >= next_endpoint_scan:
                    with repo.read_snapshot():
                        eligible = repo.ingest_batches.discovery_bound_relation_replays(
                            project, sorted(reviewed & replayed), [row['id'] for row in batches])
                    next_endpoint_scan = monotonic() + max(60, poll_seconds)
                    # A digest changes with endpoint decisions or with the current formal
                    # versions. Keep only runs that still have bound pending edges.
                    current_digests = {row['run_id']: row['digest'] for row in eligible}
                    retained = endpoint_replays.keys() & current_digests.keys()
                    if retained != endpoint_replays.keys():
                        for run in endpoint_replays.keys() - retained:
                            del endpoint_replays[run]
                        write_state(path, state)
                    pending = [row for row in eligible if endpoint_replays.get(row['run_id']) != row['digest']
                               and retry_at.get(row['run_id'], 0) <= monotonic()
                               and retry_at.get(row['batch_id'], 0) <= monotonic()]
                    if pending:
                        batch_id = pending[0]['batch_id']
                        group = {row['run_id']: row['digest'] for row in
                                 [row for row in pending if row['batch_id'] == batch_id][:8]}
                        started = monotonic()
                        result = confirm_batch_discovery(
                            repo, project, batch_id, include_attributes=False, allow_running=True,
                            source_run_ids=set(group), relations_only=True, allow_additive_upgrade=True,
                            group_sources=True)
                        if result.get('review_ontology_id') == review_ontology:
                            endpoint_replays.update({run: group[run] for run in result.get('reviewed_run_ids', ())})
                            write_state(path, state)
                        for run in result.get('deferred_run_ids', ()):
                            retry_at[run] = monotonic() + 60
                        if result.get('reason'):
                            retry_at[batch_id] = monotonic() + 60
                        _report_review(result, historical_relations=True, endpoint_replay=True,
                                       elapsed_seconds=round(monotonic() - started, 2))
                ident = batch['id']
                stamp = str(batch['completed_at'] or '')
                review_done = bool(stamp and finished.get(ident) == stamp)
                replay_done = not replay_relations or bool(stamp and replay_finished.get(ident) == stamp)
                if (review_done and replay_done) or retry_at.get(ident, 0) > monotonic():
                    continue
                with repo.read_snapshot():
                    sources = repo.ingest_batches.discovery_confirmation_sources(project, ident)
                runs = [row['run_id'] for row in sources]
                # In relationship replay mode, confirm evidence-backed edges and
                # their endpoints before adopting the remaining standalone entities.
                fresh = [run for run in runs if run not in reviewed and (not replay_relations or run in replayed)]
                relation_queue = [run for run in runs if run not in replayed] if not replay_done else []
                changed = False
                for remaining, history in ((relation_queue, True), (fresh, False)):
                    eligible = [run for run in remaining if retry_at.get(run, 0) <= monotonic()]
                    if not eligible:
                        continue
                    started = monotonic()
                    result = confirm_batch_discovery(
                        repo, project, ident, include_attributes=include_attributes and not history,
                        allow_running=True, source_run_ids=set(eligible[:4 if replay_relations else 8]),
                        relations_only=history, allow_additive_upgrade=True, group_sources=True)
                    passed = result.get('reviewed_run_ids', ())
                    if not history:
                        reviewed.update(passed)
                    if replay_relations and result.get('review_ontology_id') == review_ontology:
                        replayed.update(passed)
                    progressed |= bool(passed)
                    changed |= bool(passed)
                    for run in result.get('deferred_run_ids', ()):
                        retry_at[run] = monotonic() + 60
                    if result.get('reason') or result['status'] == 'needs_review' and not passed:
                        retry_at[ident] = monotonic() + 60
                    _report_review(result, historical_relations=history,
                                   elapsed_seconds=round(monotonic() - started, 2))
                if not review_done and stamp and all(run in reviewed for run in runs):
                    finished[ident] = stamp
                    changed = True
                if not replay_done and stamp and all(run in replayed for run in runs):
                    replay_finished[ident] = stamp
                    changed = True
                if changed:
                    state['reviewed_runs'] = sorted(reviewed)
                    if replay_relations:
                        state['replayed_relation_runs'] = sorted(replayed)
                    write_state(path, state)
            if not progressed:
                sleep(poll_seconds)
    finally:
        repo.close()


def _report_review(result, **fields):
    counts = {key: value for key, value in result.items()
              if key not in ('reviewed_run_ids', 'deferred_run_ids')}
    print(json.dumps({**fields, **counts, 'deferred_sources': len(result.get('deferred_run_ids', ()))},
                     ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--batch')
    target.add_argument('--follow-state', type=Path, help='单独持续核对项目中已完成抽取的资料')
    parser.add_argument('--apply', action='store_true', help='写入通过校验的事实。省略时仅预估。')
    parser.add_argument('--exclude-attributes', action='store_true', help='仅核对实体与关系候选。')
    parser.add_argument('--poll-seconds', type=int, default=20)
    parser.add_argument('--replay-relations', action='store_true',
                        help='优先核对关系及其端点，并沿用原文和断点补核授权范围内的历史关系')
    parser.add_argument('--relations-only', action='store_true', help='指定单个批次为其历史候选补充已核对关系')
    parser.add_argument('--relation-review', type=Path, help='只处理已核对的关系清单，沿用其中的发布本体和源版本')
    parser.add_argument('--extraction-plan', type=Path, action='append', default=[],
                        help='持续核对时，显式指定由跑批脚本提交的计划文件')
    parser.add_argument('--historical-batch', action='append', default=[],
                        help='持续核对时，显式授权一个历史批次')
    args = parser.parse_args()
    if args.replay_relations and not args.follow_state:
        parser.error('--replay-relations 需要 --follow-state')
    if args.follow_state and (args.relations_only or args.relation_review):
        parser.error('--relations-only 和 --relation-review 用于明确指定的单个批次')
    if args.follow_state:
        if not args.apply or args.poll_seconds < 1 or not (args.extraction_plan or args.historical_batch):
            parser.error('--follow-state 需要 --apply、正数轮询间隔及明确的计划或历史批次范围')
        follow_project(args.project, args.follow_state, include_attributes=not args.exclude_attributes,
                       poll_seconds=args.poll_seconds, plans=args.extraction_plan,
                       historical_batches=args.historical_batch, replay_relations=args.replay_relations)
        return
    result = confirm_local_batch(args.project, args.batch, apply=args.apply,
                                 include_attributes=not args.exclude_attributes,
                                 relations_only=args.relations_only or bool(args.relation_review),
                                 relation_review=args.relation_review)
    print(json.dumps({'dry_run': not args.apply, **result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
