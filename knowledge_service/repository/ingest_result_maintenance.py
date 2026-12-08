"""Project-scoped, bounded maintenance of successful ingest result copies."""
import argparse
import json

from ..core.config import load_environment
from .connection import resolve_dsn
from .core import Repository
from .ingest_batch_store import _RESULT_DOCUMENT, _RESULT_RUN


def history_page(repo, project_id, *, after='', limit=128, action='preview'):
    """Preview or change one stable page. Revisit from the start to pick up skipped locks."""
    if action not in ('preview', 'compact', 'restore'):
        raise ValueError('invalid ingest result maintenance action')
    if not 1 <= limit <= 256:
        raise ValueError('maintenance limit must be between 1 and 256')

    restore = action == 'restore'
    write = action != 'preview'
    attempt = 'i.result_attempt' if restore else 'i.attempt'
    saved_result = ',a.result AS saved_result' if restore else ''
    terminal = '' if restore else """
        AND b.status='completed' AND i.status='succeeded' AND i.result_attempt IS NULL
        AND i.result::text COLLATE "C" = a.result::text COLLATE "C"
    """
    query = f"""
        WITH scope AS MATERIALIZED (
            SELECT id FROM ingest_batch_items
            WHERE project_id=? AND id>? ORDER BY id LIMIT ?
        ), matches AS MATERIALIZED (
            SELECT i.id,a.attempt{saved_result}
            FROM scope s JOIN ingest_batch_items i ON i.id=s.id
            JOIN ingest_batches b ON b.id=i.batch_id AND b.project_id=i.project_id
            JOIN ingest_item_attempts a ON a.item_id=i.id AND a.attempt={attempt}
            WHERE i.project_id=? AND a.status='succeeded' AND a.result <> 'null'::jsonb
            {terminal}
            {'FOR UPDATE OF i,a SKIP LOCKED' if write else ''}
        )
    """
    if write:
        if restore:
            assignment = """result=m.saved_result, result_attempt=NULL,
                            result_document_id=NULL, result_run_id=NULL"""
        else:
            assignment = f"""result=NULL, result_attempt=m.attempt,
                             result_document_id={_RESULT_DOCUMENT}, result_run_id={_RESULT_RUN}"""
        query += f""", changed AS (
            UPDATE ingest_batch_items i SET {assignment}
            FROM matches m WHERE i.id=m.id RETURNING i.id
        )"""
    changed = '(SELECT COUNT(*) FROM changed)' if write else '0'
    query += f"""SELECT COUNT(*) AS scanned, MAX(id) AS next_after,
                        (SELECT COUNT(*) FROM matches) AS eligible, {changed} AS changed
                 FROM scope"""
    context = repo.unit_of_work if write else repo.read_snapshot
    with context():
        repo.get_project(project_id)
        if write:
            repo._db.execute("SET LOCAL lock_timeout = '1s'")
            repo._db.execute("SET LOCAL statement_timeout = '15s'")
        return dict(repo._db.execute(query, (project_id, after, limit, project_id)).fetchone())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project_id')
    parser.add_argument('--after', default='', help='Previous next_after cursor')
    parser.add_argument('--limit', type=int, default=128)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--compact', action='store_true', help='Convert exact duplicates in this page')
    actions.add_argument('--restore-inline', action='store_true', help='Restore inline results in this page')
    args = parser.parse_args()
    action = 'restore' if args.restore_inline else 'compact' if args.compact else 'preview'
    load_environment()
    repo = Repository(resolve_dsn(), bootstrap=False)
    try:
        print(json.dumps(history_page(repo, args.project_id, after=args.after,
                                      limit=args.limit, action=action)))
    finally:
        repo.close()


if __name__ == '__main__':
    main()
