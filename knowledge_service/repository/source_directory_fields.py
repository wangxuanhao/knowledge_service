"""Version-keyed source directory fields and resumable historical backfill."""

SOURCE_FIELDS = frozenset((
    'material_category', 'regulatory_type', 'regulatory_issuer', 'status', 'extraction_mode',
    'source_format', 'source_file', 'title', 'original_zip_name', 'package_single_document',
))


def source_directory_from(record='r', fields='directory'):
    return (f'record_versions {record} LEFT JOIN source_directory_fields {fields} ON '
            f'{fields}.project_id={record}.project_id AND {fields}.version_id={record}.version_id')


def source_metadata(record, field, fields=None):
    legacy = f"{record}.payload::jsonb#>'{{metadata,{field}}}'"
    if fields is None or field not in SOURCE_FIELDS:
        return legacy
    # A populated row with a missing key still owns that answer. Only an
    # absent version may fall back while rollout or historical backfill runs.
    return f'CASE WHEN {fields}.version_id IS NULL THEN {legacy} ELSE {fields}.{field} END'


def backfill_source_fields(database, project, *, batch_size=500, include_history=False):
    """Commit each batch independently. Re-running continues with missing versions."""
    if type(batch_size) is not int or not 1 <= batch_size <= 5000:
        raise ValueError('资料字段回填批次必须在 1 到 5000 之间')
    if database.execute('SELECT 1 FROM projects WHERE id=?', (project,)).fetchone() is None:
        raise KeyError(project)

    time_filter = '' if include_history else 'AND r.superseded_at IS NULL'
    filled = 0
    while True:
        # Lock the authoritative versions before extracting metadata so an
        # in-place payload repair or project deletion cannot leave a stale row.
        batch = database.execute(f'''WITH pending AS MATERIALIZED (
            SELECT r.project_id, r.version_id, r.payload
            FROM {source_directory_from()} WHERE r.project_id=? AND r.read_kind='document'
              AND directory.version_id IS NULL {time_filter}
            ORDER BY r.id,r.version LIMIT ? FOR NO KEY UPDATE OF r
        ), inserted AS (
            INSERT INTO source_directory_fields
            SELECT fields.* FROM pending p
            CROSS JOIN LATERAL extract_source_directory_fields(p.project_id,p.version_id,p.payload) fields
            ON CONFLICT DO NOTHING RETURNING 1
        ) SELECT (SELECT count(*) FROM pending) AS pending,
                 (SELECT count(*) FROM inserted) AS inserted''', (project, batch_size)).fetchone()
        filled += batch['inserted']
        if batch['pending'] < batch_size:
            return filled


def main():
    import argparse
    from ..core.config import load_environment
    from .connection import resolve_dsn
    from .pg_engine import SqliteishConnection

    parser = argparse.ArgumentParser(description='按项目补齐用于资料筛选的高频字段')
    parser.add_argument('project_id')
    parser.add_argument('--batch-size', type=int, default=500)
    parser.add_argument('--include-history', action='store_true')
    args = parser.parse_args()
    load_environment()
    database = SqliteishConnection(resolve_dsn(), lock_timeout_ms=3000)
    try:
        filled = backfill_source_fields(database, args.project_id, batch_size=args.batch_size,
                                        include_history=args.include_history)
    finally:
        database.close()
    print(f'已补齐 {filled} 个资料版本的目录字段')


if __name__ == '__main__':
    main()
