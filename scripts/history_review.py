"""Resume fixed historical review queues. No document ingestion or UI hooks."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import httpx


def read(path):
    return path.read_text(encoding='utf-8-sig')


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def exclusive(directory):
    """Kernel lock, automatically released even on process termination."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory/'.history.lock').open('a+b') as f:
        f.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Queue:
    delays = (30, 120, 600, 1800)
    # A missing decision can coexist with four good ones in the same response.
    malformed = {'missing_decision', 'duplicate_decision'}

    def __init__(self, path, results, identity):
        raw = read(path)
        data = json.loads(raw)
        self.identity = identity
        self.results = results
        self.rows = data['rows']
        self.allowed = set(self.rows)
        if (not self.rows or not isinstance(self.rows, list) or len(self.allowed) != len(self.rows)
                or not all(isinstance(k, str) and k for k in self.rows)
                or any(data[k] != identity[k] for k in ('project', 'release'))):
            raise ValueError('队列身份错误或 ID 不唯一')
        self.checkpoint = path.with_suffix('.resume.json')
        self.pin = dict(identity, digest=sha256(raw.encode()).hexdigest())
        self.attempts = {}
        if self.checkpoint.exists():
            state = json.loads(read(self.checkpoint))
            if state['pin'] != self.pin:
                raise ValueError('清单或模型发生改变，停止续跑')
            self.attempts = state['attempts']
        self.done = {}

    def _parse(self, data, expected):
        if any(data.get(k) != v for k, v in self.identity.items()):
            raise ValueError('复核回执项目、本体或模型不一致')
        ids, decisions = data['ids'], data['validated']
        if (not ids or len(ids) != len(set(ids.values())) or not set(ids.values()) <= expected
                or not decisions.keys() <= ids.keys()):
            raise ValueError('回执超出授权清单或候选重复')
        for key, item in decisions.items():
            if self.malformed.intersection(item.get('issues', [])):
                continue
            if item['state'] not in ('suggested', 'held'):
                raise ValueError('无法识别的模型结果')
            if item['state'] == 'suggested' and (item['action'] not in ('new', 'reuse')
                    or item.get('issues') or item.get('endpoint_issues')):
                raise ValueError('模型结果与校验状态冲突')
            yield ids[key], item

    def scan(self):
        done = {}
        self.incomplete = set()
        files = list(self.results.glob('*.json')) + list((self.results/'recovered').glob('*.json'))
        for file in files:
            data = json.loads(read(file))
            self.incomplete.update(data['ids'].values())
            for cid, item in self._parse(data, self.allowed):
                if cid in done:
                    raise ValueError('重复复核结果，需核对')
                done[cid] = item
        self.done = done
        self.incomplete.difference_update(done)
        return done

    def exhausted(self):
        return [cid for cid, a in self.attempts.items()
                if cid not in self.done and a['count'] >= len(self.delays)]

    def due(self, now, excluded=()):
        blocked = self.done.keys() | set(excluded) | set(self.exhausted())
        return [cid for cid in self.rows if cid not in blocked
                and self.attempts.get(cid, {}).get('after', 0) <= now]

    def retry(self, now, review, *, busy=False, paused=False, excluded=()):
        if busy or paused:
            return False
        self.scan()
        due = self.due(now, excluded)
        if not due:
            return False
        count = self.attempts.get(due[0], {}).get('count', 0)
        size = (5, 2, 1, 1)[count]
        group = [k for k in due if self.attempts.get(k, {}).get('count', 0) == count][:size]
        for cid in group:
            self.attempts[cid] = dict(count=count+1, after=now+self.delays[count], error='interrupted')
        self._save()
        try:
            response = review(group)
        except (httpx.TransportError, TimeoutError, httpx.HTTPStatusError, ValueError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (408, 429, 500, 502, 503, 504):
                raise
            for cid in group:
                self.attempts[cid]['error'] = type(exc).__name__
        else:
            accepted = dict(self._parse(response, set(group)))
            digest = sha256(json.dumps([group, count]).encode()).hexdigest()
            save(self.results/'recovered'/f'recovery-{digest}.json', response)
            self.done.update(accepted)
            for cid in group:
                if cid in accepted:
                    self.attempts.pop(cid)
                else:
                    self.attempts[cid]['error'] = 'missing_or_duplicate_decision'
        self._save()
        return True

    def _save(self):
        save(self.checkpoint, dict(pin=self.pin, attempts=self.attempts))


def release_approved(client, intent, state, persist):
    """Publish only the pinned, previously approved revision. Never submit or approve here."""
    digest = sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
    if state and state.get('pin') != digest:
        raise ValueError('发布授权已变更')
    if state.get('receipt'):
        return state['receipt']
    project, draft = (quote(intent[k], safe='') for k in ('project', 'draft_id'))
    path = f'/api/projects/{project}/ontology-drafts/{draft}'

    def get(route):
        return client.get(path+route, timeout=240).raise_for_status().json()

    def commit(result):
        state['receipt'] = {'id': result['id'], 'version': result['version']}
        persist()
        return state['receipt']

    if state.get('request'):
        key = quote(state['request']['idempotency_key'], safe='')
        receipt = get(f'/publish-requests/{key}')
        if receipt['status'] == 'committed':
            return commit(receipt['ontology'])
        if receipt['status'] != 'unconfirmed':
            return None
    current = get('')
    fp, rev = intent['validation_fingerprint'], intent['revision']
    if (not fp or current['status'] != 'pending' or not current.get('submitted_at')
            or current['base_ontology_id'] != intent['release']
            or current['revision'] != rev or current['validation_fingerprint'] != fp):
        return None
    ready = get('/publish-readiness')
    counts = ready['approval_counts']
    if (not ready['ready'] or not counts['total'] or counts['pending']
            or counts['approved'] != counts['total'] or ready['revision'] != rev
            or ready['validation_fingerprint'] != fp
            or any(item['severity'] in ('warning', 'error') for item in ready['items'])):
        return None
    request = dict(idempotency_key='history:'+digest, expected_ontology_id=intent['release'],
                   expected_revision=rev, validation_fingerprint=fp, acknowledged_warning_codes=[],
                   note='历史候选已核验清单集中发布')
    if state.get('request', request) != request:
        raise ValueError('发布请求不一致')
    state.update(pin=digest, request=request)
    persist()
    return commit(client.post(path+'/publish', json=request, timeout=240).raise_for_status().json())


def finalize(directory, queues, connect):
    """Consume only the independent reviewer's authorization, never a model-created draft."""
    authorization = directory/'approved-release.json'
    checkpoint = directory/'release-checkpoint.json'
    if not authorization.exists():
        if checkpoint.exists():
            raise ValueError('发布授权缺失，请核查已有发布回执')
        return {'status':'no_draft'}
    intent = json.loads(read(authorization))
    selected = intent['candidate_ids']
    if (not queues or intent['queues'] != [q.pin for q in queues]
            or any(intent[k] != q.identity[k] for q in queues for k in ('project','release'))
            or not isinstance(selected, list) or not selected or len(set(selected)) != len(selected)
            or not intent['draft_id'] or not intent['validation_fingerprint'] or not intent['revision']):
        raise ValueError('发布授权与历史清单不符')
    state = json.loads(read(checkpoint)) if checkpoint.exists() else {}
    if not state.get('request'):
        eligible = {k for q in queues for k,v in q.scan().items()
                    if v['state']=='suggested' and v['action']=='new' and v.get('new_type')}
        if not set(selected) <= eligible:
            raise ValueError('清单内存在未核验的新定义来源')
    with closing(connect()) as client:
        receipt = release_approved(client, intent, state, lambda:save(checkpoint,state))
    if not receipt:
        return {'status':'needs_review'}
    return {'status':'published', 'ontology':receipt}


def advance(directory, queues, poll, settle_facts, connect):
    """Run under the queue lock. Resume uncertain commits before checking the old base."""
    if (directory/'release-checkpoint.json').exists():
        return {'state':'reconciliation', 'publication':finalize(directory, queues, connect)}
    result = poll()
    if result['state'] == 'paused':
        return result
    result['facts'] = settle_facts()
    if result['state'] == 'accounted':
        result['publication'] = finalize(directory, queues, connect)
    return result
