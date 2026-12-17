"""Advisory review of newly inserted incremental candidates only."""
import json
import logging

from ..core.time import utc_now
from ..integrations.regulatory_llm import review_batch
from ..repository.regulatory_llm import RegulatoryReviewStore
from .llm_runtime import pin_project_llm, using_llm
from .regulatory_comparison import _pair_scope_matches

LOG = logging.getLogger(__name__)
BATCH_SIZE = 4


def _item(row):
    law, rule = (json.loads(row[side]) for side in ('law', 'rule'))
    if not _pair_scope_matches(law, rule):
        return None
    left, right = law.get('metadata', {}), rule.get('metadata', {})
    return dict(id=row['id'], platform=row['platform'], article=left.get('article_number') or '',
                law_title=left.get('title') or '', rule_title=right.get('title') or '',
                law_text=law['text'], rule_text=rule['text'])


def review_increment(service, project, ids, progress, task_id):
    repo = service.repository
    store = RegulatoryReviewStore(repo)
    token = repo.get_artifact('job', task_id).get('lease_token')
    if not token:
        raise RuntimeError('法规复核租约已失效')
    reviewed = unavailable = 0
    config = None
    for start in range(0, len(ids), BATCH_SIZE):
        remaining = ids[start:start + BATCH_SIZE]
        for attempt in range(2):
            if not remaining:
                break
            progress(f'核对增量法规候选 {start + 1}–{min(start + BATCH_SIZE, len(ids))}/{len(ids)}',
                     5 + start * 90 // len(ids))
            snapshot = store.inputs(project, remaining, task_id, token)
            items = [item for row in snapshot.values() if (item := _item(row))]
            if not items:
                break
            # Resolution pins a single project profile across retries. External calls hold no DB locks.
            try:
                if config is None:
                    config = pin_project_llm(service.llm_models, 'job:' + task_id, project)
                with using_llm(service, config):
                    results = review_batch(config, items) if config.configured else {}
            except Exception as exc:
                LOG.warning('增量法规复核调用未完成 · 异常类型=%s', type(exc).__name__)
                results = {}
            complete = {r['id']: dict(results[r['id']], status='completed', model=config.model,
                                      reviewed_at=utc_now()) for r in items if r['id'] in results}
            if complete:
                progress('正在核验引用和候选状态')
                reviewed += store.finish(project, snapshot, task_id, token, complete)
            remaining = [r['id'] for r in items if r['id'] not in complete]
            if remaining and (attempt or not config or not config.configured):
                progress('无法核实的候选保留人工审核')
                unavailable += store.finish(project, snapshot, task_id, token, dict.fromkeys(remaining))
                break
    return {'reviewed': reviewed, 'unavailable': unavailable, 'skipped': len(ids) - reviewed - unavailable}
