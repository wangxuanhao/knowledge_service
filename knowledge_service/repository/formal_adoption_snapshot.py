"""Exact PostgreSQL row fingerprints for detached adoption plans."""
from hashlib import sha256


def assertion_dependencies(snapshot):
    if 'assertion_fingerprints' in snapshot:
        return {'assertion_fingerprints': snapshot['assertion_fingerprints']}
    return {'assertions': {row['id']: row['decision_version'] for row in snapshot['assertions']}}


def read_fingerprinted_rows(database, query, parameters, order, *, summary=None, summary_params=()):
    """Read ordered rows for planning, or just their fingerprint for validation."""
    # Each row contributes a fixed-width hex digest of its complete PostgreSQL
    # representation. The ordering and bytes are identical on both paths.
    row_hash = "encode(sha256(convert_to(selected::text,'UTF8')),'hex')"
    if summary is not None:
        batch_hash = f"""encode(sha256(convert_to(coalesce(
            string_agg({row_hash}, '' ORDER BY {order}), ''),'UTF8')),'hex') AS fingerprint"""
        body = ', '.join((batch_hash, *summary))
        result = database.execute(
            f'SELECT {body} FROM ({query}) AS selected', (*summary_params, *parameters)).fetchone()
        return [], dict(result)
    cursor = database.execute(
        f'SELECT selected.*, {row_hash} AS row_fingerprint FROM ({query}) AS selected ORDER BY {order}',
        parameters)
    digest = sha256()
    rows = []
    for source in cursor:
        item = dict(source)
        digest.update(item.pop('row_fingerprint').encode('ascii'))
        rows.append(item)
    return rows, {'fingerprint': digest.hexdigest()}
