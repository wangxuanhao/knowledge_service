"""Submit a project library for open discovery using the existing batch API."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import quote
from uuid import uuid4

import httpx


class LibraryLogin(httpx.Auth):
    """Use ordinary administrator login to renew this process's session on expiry."""

    requires_request_body = True
    requires_response_body = True

    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.token = None

    def auth_flow(self, request):
        for attempt in range(2):
            if not self.token:
                url = request.url.copy_with(path='/api/auth/login', query=None, fragment=None)
                login = yield httpx.Request('POST', url, json={'username': self.username, 'password': self.password})
                login.raise_for_status()
                token = login.json().get('access_token')
                if not isinstance(token, str) or not token:
                    raise ValueError('登录接口没有返回可用的令牌')
                self.token = token
            request.headers['Authorization'] = f'Bearer {self.token}'
            response = yield request
            if response.status_code != 401 or attempt:
                return
            self.token = None


def write_state(path, state):
    """Keep a complete previous state if the process stops during a write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(state, stream, ensure_ascii=False, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(8):
            try:
                temporary.replace(path)
                break
            except PermissionError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32) or attempt == 7:
                    raise
                time.sleep(0.15 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def catalog_ids(client, project_path, maximum, material=None):
    ids, cursors = set(), set()
    params = {'limit': min(200, maximum) if maximum else 200, 'summary_only': 'true', 'state': 'all'}
    total = None
    field = 'metadata.material_category'
    selected = {'field': field, 'op': 'eq', 'value': material}
    category = {'or': [selected, {'field': field, 'op': 'exists', 'value': False}]} if material == 'platform_rule' else selected
    scope = {'filters': category} if material else {}
    while True:
        page = client.post(f'{project_path}/sources', params=params, json=scope).raise_for_status().json()
        if total is None:
            total = page['total']
        current = [item['id'] for item in page['documents']]
        if page['total'] != total or len(set(current)) != len(current) or ids.intersection(current):
            raise ValueError('生成预览期间资料库发生变化，请重新预览')
        remaining = maximum - len(ids) if maximum else len(current)
        ids.update(current[:remaining])
        if maximum and len(ids) == maximum:
            return sorted(ids)
        cursor = page.get('next_cursor')
        if not cursor:
            if len(ids) != total:
                raise ValueError('资料目录计数与分页结果不一致，请重新预览')
            return sorted(ids)
        if cursor in cursors or not current:
            raise ValueError('资料目录分页未推进，请重新预览')
        cursors.add(cursor)
        params['cursor'] = cursor


def run(client, path, project, *, execute=False, batch_size=None, maximum=None,
        poll_seconds=10, continue_on_errors=False, material=None, extraction_context=None, window_tokens=None,
        first_batch_size=None, concurrency=None, max_batches=None, document_ids=None, confirm_batch=None,
        extract_attributes=None, llm_profile_id=None, settle_batch=None):
    base_url = str(client.base_url)
    project_path = f'/api/projects/{quote(project, safe="")}'
    if path.exists():
        state = json.loads(path.read_text(encoding='utf-8'))
        if (state.get('version'), state.get('base_url'), state.get('project')) != (1, base_url, project):
            raise ValueError('状态文件的版本、服务地址或项目不匹配')
        if (material is not None and state.get('material') != material or
                extraction_context is not None and state.get('extraction_context', 'chunks') != extraction_context or
                window_tokens is not None and state.get('window_tokens') != window_tokens or
                first_batch_size is not None and state.get('first_batch_size') != first_batch_size or
                concurrency is not None and state.get('requested_concurrency') != concurrency or
                extract_attributes is not None and state.get('extract_attributes', True) != extract_attributes or
                llm_profile_id is not None and state.get('llm_profile_id') != llm_profile_id):
            raise ValueError('状态文件中的资料类别或抽取设置与本次参数不匹配')
    elif execute:
        raise ValueError('请先生成预览，核对后使用同一个状态文件执行')
    else:
        if window_tokens is not None and (extraction_context != 'adaptive' or not 1024 <= window_tokens <= 262144):
            raise ValueError('--window-tokens 只适用于 adaptive，范围是 1024–262144')
        capabilities = client.get('/api/ingest/capabilities', params={'project_id': project}).raise_for_status().json()
        server_limit = capabilities['max_batch_items']
        size = min(batch_size or 500, server_limit)
        if size < 1:
            raise ValueError('服务端未开放可用的批次容量')
        if first_batch_size is not None and not 1 <= first_batch_size <= server_limit:
            raise ValueError(f'首批规模必须在 1 至 {server_limit} 之间')
        if concurrency is not None and (
                concurrency not in capabilities.get('concurrency_choices', [])
                or isinstance(concurrency, int) and concurrency > capabilities['server_concurrency_limit']):
            raise ValueError('文件并发超出当前服务支持的范围')
        if document_ids is None:
            ids = catalog_ids(client, project_path, maximum, material)
        else:
            if (not isinstance(document_ids, list) or not all(isinstance(value, str) and value.strip()
                    and len(value) <= 300 for value in document_ids) or len(set(document_ids)) != len(document_ids)):
                raise ValueError('资料 ID 清单必须为无重复的字符串数组')
            ids = document_ids[:maximum] if maximum else document_ids
        if not ids:
            raise ValueError('该项目没有可列出的资料')
        state = {'version': 1, 'base_url': base_url, 'project': project, 'run_id': uuid4().hex,
                 'batch_size': size, 'document_ids': ids, 'batches': {}, 'material': material,
                 'extraction_context': extraction_context or 'chunks', 'window_tokens': window_tokens,
                 'first_batch_size': first_batch_size, 'requested_concurrency': concurrency,
                 'extract_attributes': bool(extract_attributes), 'llm_profile_id': llm_profile_id}
        write_state(path, state)

    ids, size = state['document_ids'], state['batch_size']
    # Older saved plans sent true. Keep their request fingerprint on replay.
    include_attributes = state.get('extract_attributes', True)
    first_size = min(len(ids), state.get('first_batch_size') or size)
    total = 1 + (len(ids) - first_size + size - 1) // size
    print(f'项目 {project} · {state.get("material") or "全库"} · {len(ids)} 份资料 · {total} 批 '
          f'· 开放发现，{"含属性" if include_attributes else "仅实体和关系"} '
          f'· {state.get("extraction_context", "chunks")}', flush=True)
    if execute and state.get('require_batch_settlement') and settle_batch is None:
        raise ValueError('此计划要求按批审核发布，请使用 --review-and-publish 继续')
    if settle_batch is not None:
        directory = getattr(settle_batch, 'review_directory', None)
        directory = str(directory) if directory is not None else None
        if state.get('require_batch_settlement'):
            if state.get('review_directory') != directory:
                raise ValueError('此计划的发布复核目录已固定，请沿用原目录继续')
        else:
            state.update(require_batch_settlement=True, review_directory=directory)
            write_state(path, state)
    if not execute:
        return 0

    had_errors = False
    for index in range(min(total, max_batches) if max_batches else total):
        number = str(index + 1)
        receipt = state['batches'].get(number)
        if receipt is None:
            start = 0 if index == 0 else first_size + (index - 1) * size
            stop = first_size if index == 0 else start + size
            payload = {
                'document_ids': ids[start:stop],
                'extraction_mode': 'discovery', 'extract_attributes': include_attributes,
                'idempotency_key': f'library-discovery:{state["run_id"]}:{number}',
            }
            if 'extraction_context' in state:
                payload['extraction_context'] = state['extraction_context']
            if state.get('window_tokens') is not None:
                payload['extraction_window_tokens'] = state['window_tokens']
            if state.get('requested_concurrency') is not None:
                payload['requested_concurrency'] = state['requested_concurrency']
            if state.get('llm_profile_id') is not None:
                payload['llm_profile_id'] = state['llm_profile_id']
            response = client.post(f'{project_path}/documents/reprocess', json=payload).raise_for_status().json()
            receipt = {'id': response['batch']['id'] if response['batch'] else None,
                       'skipped': [{'document_id': row['document_id'], 'code': row['code']}
                                   for row in response['skipped']]}
            state['batches'][number] = receipt
            write_state(path, state)
        if receipt.get('status') != 'completed':
            batch_id = receipt['id']
            status = 'all_skipped'
            if batch_id:
                batch_path = f'{project_path}/ingest-batches/{quote(batch_id, safe="")}'
                print(f'批次 {number}/{total} · {batch_id}', flush=True)
                previous = None
                while True:
                    batch = client.get(batch_path).raise_for_status().json()
                    status = batch['status']
                    counts = batch.get('counts', {})
                    progress = tuple(counts.get(key, 0) for key in
                                     ('completed', 'running', 'queued', 'retry_wait', 'needs_attention'))
                    if counts and progress != previous:
                        labels = ('完成', '运行', '排队', '等待重试', '待处理')
                        detail = ' · '.join(f'{label} {count}' for label, count in zip(labels, progress))
                        print(f'批次 {number}/{total} · {detail}', flush=True)
                        previous = progress
                    if status not in ('queued', 'running'):
                        break
                    time.sleep(poll_seconds)
                receipt['completed_at'] = batch.get('completed_at')
            receipt['status'] = status
            write_state(path, state)
        status = receipt['status']
        print(f'批次 {number}/{total} · {status} · 跳过 {len(receipt["skipped"])} 份', flush=True)
        if status not in ('completed', 'completed_with_errors', 'all_skipped'):
            print('请在构建与任务核对批次状态，再用同一个状态文件继续。', flush=True)
            return 2
        if settle_batch is not None and receipt['id']:
            checkpoint = receipt.setdefault('settlement', {})
            completed_at = receipt.get('completed_at')
            if (checkpoint.get('result', {}).get('status') != 'completed'
                    or checkpoint.get('completed_at') != completed_at):
                result = settle_batch(project, receipt['id'], checkpoint, lambda: write_state(path, state))
                checkpoint.update(result=result, completed_at=completed_at)
                write_state(path, state)
                print(f'批次 {number}/{total} · 审核发布 · {json.dumps(result, ensure_ascii=False)}', flush=True)
                if result.get('status') != 'completed':
                    return 2
        previous_confirmation = receipt.get('graph_confirmation') or {}
        needs_confirmation = (previous_confirmation.get('status') != 'completed'
                              or receipt.get('graph_confirmation_at') != receipt.get('completed_at'))
        if confirm_batch and receipt['id'] and needs_confirmation:
            result = confirm_batch(project, receipt['id'])
            receipt['graph_confirmation'] = result
            receipt['graph_confirmation_at'] = receipt.get('completed_at')
            write_state(path, state)
            if result.get('status') == 'completed':
                confirmed = result.get('confirmed', 0) + result.get('already_confirmed', 0)
                print(f'本批已确认 {confirmed} 条候选 · 待复核 {result.get("needs_review", 0)} 条', flush=True)
            else:
                print('本批候选需要重新核对，详情见状态文件。', flush=True)
                had_errors = True
                if not continue_on_errors:
                    return 2
        if status != 'completed' or receipt['skipped']:
            had_errors = True
            if not continue_on_errors:
                print('存在失败或跳过项。处理后重跑，或显式带 --continue-on-errors 继续后续批次。', flush=True)
                return 2
    return 2 if had_errors else 0


def positive_int(value):
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError('必须是正整数')
    return result


def run_with_retries(operation):
    for delay in (2, 5, 15, 30, 60, 120, None):
        try:
            return operation()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if delay is None or (isinstance(exc, httpx.HTTPStatusError)
                                 and exc.response.status_code not in (429, 502, 503, 504)):
                raise
            print(f'服务暂不可用，{delay} 秒后从已保存进度重试。', file=sys.stderr, flush=True)
            time.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, help='项目 ID')
    parser.add_argument('--state', required=True, type=Path, help='本地状态 JSON 路径')
    parser.add_argument('--base-url', default='http://127.0.0.1:8100')
    parser.add_argument('--batch-size', type=positive_int, help='预览时设置每批规模，默认 500')
    parser.add_argument('--first-batch-size', type=positive_int, help='预览时指定较小的首批，用同一计划做验收')
    parser.add_argument('--max-batches', type=positive_int, help='执行时只处理计划中的前 N 批')
    parser.add_argument('--concurrency', type=lambda v: 'auto' if v == 'auto' else positive_int(v),
                        help='预览时设置批次文件并发，例如 auto 或 4')
    parser.add_argument('--max-documents', type=positive_int, help='预览时仅选择指定数量，用于小批验收')
    parser.add_argument('--ids-file', type=Path, help='预览时使用已核对的资料 ID JSON 数组')
    parser.add_argument('--material', choices=('platform_rule', 'regulatory'), help='预览时只选一种资料')
    parser.add_argument('--extraction-context', choices=('chunks', 'adaptive'),
                        help='预览时选择逐片或自适应长上下文抽取')
    parser.add_argument('--window-tokens', type=positive_int, help='预览时设定自适应窗口的 token 估算上限')
    parser.add_argument('--extract-attributes', action=argparse.BooleanOptionalAction, default=None,
                        help='仅在预览时显式开启属性抽取，默认关闭')
    parser.add_argument('--llm-profile-id', help='生成预览时显式固定批次使用的模型配置版本')
    parser.add_argument('--poll-seconds', type=positive_int, default=10)
    parser.add_argument('--execute', action='store_true', help='执行或继续已有的预览')
    workflow = parser.add_mutually_exclusive_group()
    workflow.add_argument('--confirm-into-graph', action='store_true',
                          help='执行时确认每个已结束批次中的明确候选，使用同一服务的本机数据库配置')
    workflow.add_argument('--review-and-publish', action='store_true',
                          help='每批抽取结束后审核实体和关系，发布已复核的新定义，通过后才提交下一批')
    parser.add_argument('--review-directory', type=Path, help='可选，本批新定义的复核清单目录')
    parser.add_argument('--continue-on-errors', action='store_true', help='允许跳过有失败或跳过项的已结束批次')
    args = parser.parse_args(argv)
    if args.confirm_into_graph and not args.execute:
        parser.error('--confirm-into-graph 需与 --execute 一起使用')
    if args.review_directory and not args.review_and_publish:
        parser.error('--review-directory 需与 --review-and-publish 一起使用')
    if ((args.confirm_into_graph or args.review_and_publish)
            and httpx.URL(args.base_url).host not in ('127.0.0.1', 'localhost', '::1')):
        parser.error('批次审核请在业务服务所在机器上运行，并使用本机服务地址')
    token = os.environ.get('KNOWLEDGE_LIBRARY_TOKEN', '').strip()
    username = os.environ.get('KNOWLEDGE_LIBRARY_USERNAME', '').strip()
    password = os.environ.get('KNOWLEDGE_LIBRARY_PASSWORD', '')
    if not token and not (username and password):
        parser.error('请提供 KNOWLEDGE_LIBRARY_TOKEN 或用于续登的 KNOWLEDGE_LIBRARY_USERNAME 和 KNOWLEDGE_LIBRARY_PASSWORD')
    auth = None if token else LibraryLogin(username, password)
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        document_ids = json.loads(args.ids_file.read_text(encoding='utf-8-sig')) if args.ids_file else None
        confirm_batch = None
        if args.confirm_into_graph:
            from confirm_discovery_batch import confirm_local_batch
            confirm_batch = confirm_local_batch
        with httpx.Client(base_url=args.base_url, headers=headers, auth=auth,
                          trust_env=False, timeout=60) as client:
            settle_batch = None
            if args.review_and_publish:
                from settle_discovery_batch import BatchSettlement
                directory = args.review_directory or args.state.with_suffix('.reviews')
                settle_batch = BatchSettlement(client, directory.resolve())
            return run_with_retries(lambda: run(
                client, args.state, args.project, execute=args.execute, batch_size=args.batch_size,
                maximum=args.max_documents, poll_seconds=args.poll_seconds,
                continue_on_errors=args.continue_on_errors, material=args.material,
                extraction_context=args.extraction_context, window_tokens=args.window_tokens,
                first_batch_size=args.first_batch_size, concurrency=args.concurrency, max_batches=args.max_batches,
                document_ids=document_ids, confirm_batch=confirm_batch,
                extract_attributes=args.extract_attributes, llm_profile_id=args.llm_profile_id,
                settle_batch=settle_batch))
    except httpx.HTTPStatusError as exc:
        print(f'服务返回 HTTP {exc.response.status_code}。核对服务版本、权限及任务状态后，用原状态文件重试。',
              file=sys.stderr)
        return 1
    except (httpx.RequestError, KeyboardInterrupt):
        print('连接或客户端中断。恢复后使用同一个状态文件重新运行。', file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
