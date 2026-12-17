"""Business-time visibility of a specific source edition, independent of review status."""
from datetime import datetime

from ..core.time import normalize_time

# Match editorial markers, not a discussion of expired products in a rule title.
_ARCHIVE = r'(^[[:space:]]*[【（(［[]?[[:space:]]*(已失效|已废止|已作废|已下线|历史版本)|[【（(［[]历史版本[]】）)］])'
_DRAFT = r'征求意见稿|意见征集通知|意见征求通知|征集意见稿|公开征求意见|意见征集[）)]?$|[（(【]草案[）)】]'


def _eligible(title, bounded):
    # A known validity interval remains queryable before its end. Undated
    # archived sources and proposals remain accessible in all-time/reference reads.
    return (f"(COALESCE({title},'') !~ '{_DRAFT}' AND "
            f"({bounded} OR COALESCE({title},'') !~ '{_ARCHIVE}'))")


def _dated_incident(support, record, valid_at, known_at):
    """An independently dated relation can establish its two historical endpoints.

    Use the exact same edition and an actual published relation, never another
    document with a similar title. Only reached for unbounded archived entities.
    """
    instant = datetime.fromisoformat(normalize_time(valid_at).replace('Z', '+00:00'))
    epoch = int(instant.timestamp() * 1000)
    known = 'inc.known_until IS NULL AND edge.superseded_at IS NULL'
    if known_at:
        # Re-serialize a parsed instant, never input text, in this repeated predicate.
        at = datetime.fromisoformat(normalize_time(known_at).replace('Z', '+00:00')).isoformat()
        known = (f"inc.known_from<='{at}' AND (inc.known_until IS NULL OR inc.known_until>'{at}') "
                 f"AND edge.recorded_at<='{at}' AND (edge.superseded_at IS NULL OR edge.superseded_at>'{at}')")
    return f"""({record}.read_kind='entity' AND EXISTS (
        SELECT 1 FROM source_context_support inc JOIN record_versions edge
          ON edge.project_id=inc.project_id AND edge.id=inc.record_id
        WHERE inc.project_id={support}.project_id AND inc.document_id={support}.document_id
          AND inc.document_version_id={support}.document_version_id AND inc.kind='relation'
          AND inc.invalid_reason IS NULL AND edge.read_kind='relation' AND edge.read_visible
          AND NOT edge.read_quarantined AND {known}
          AND edge.valid_until_known AND edge.valid_until_epoch_ms>{epoch}
          AND edge.valid_from_known AND edge.valid_from_epoch_ms<={epoch}
          AND {record}.id IN (edge.read_subject_id, edge.read_object_id)))"""


def source_status(support, record, valid_at, known_at):
    """Correlate with the same support that qualifies the fact, never its latest upload."""
    title = ("COALESCE((SELECT dir.title#>>'{}' FROM source_directory_fields dir "
             f"WHERE dir.project_id={support}.project_id AND dir.version_id={support}.document_version_id),"
             "(SELECT edition.payload::jsonb#>>'{metadata,title}' FROM record_versions edition "
             f"WHERE edition.project_id={support}.project_id AND edition.version_id={support}.document_version_id "
             "AND edition.read_kind='document'))")
    incident = _dated_incident(support, record, valid_at, known_at)
    return (f"({support}.document_version_id IS NULL OR CASE "
            f"WHEN {title} ~ '{_DRAFT}' THEN FALSE "
            f"WHEN {record}.valid_until_known THEN TRUE "
            f"WHEN {title} ~ '{_ARCHIVE}' THEN {incident} ELSE TRUE END)")


def status_clause(record, known_at, valid_at, *, direct=False, kinds=None):
    """Documents, chunks and legacy identity reads bypass normal support qualification."""
    params, branches = [], []
    if not kinds or 'document' in kinds:
        title = f"{record}.payload::jsonb#>>'{{metadata,title}}'"
        branches.append(f"WHEN {record}.read_kind='document' THEN " + _eligible(title, f'{record}.valid_until_known'))
    if not kinds or 'chunk' in kinds:
        known = 'parent.superseded_at IS NULL'
        if known_at:
            known = 'parent.recorded_at<=? AND (parent.superseded_at IS NULL OR parent.superseded_at>?)'
            params.extend([known_at, known_at])
        title = "parent.payload::jsonb#>>'{metadata,title}'"
        branches.append(f"WHEN {record}.read_kind='chunk' THEN NOT EXISTS (SELECT 1 FROM record_versions parent "
                        f"WHERE parent.project_id={record}.project_id AND parent.id={record}.payload::jsonb->>'source_id' "
                        f"AND parent.read_kind='document' AND {known} AND NOT " +
                        _eligible(title, 'parent.valid_until_known') + ")")
    if direct and (not kinds or set(kinds) - {'document', 'chunk'}):
        known = 'origin_ctx.known_until IS NULL'
        if known_at:
            known = 'origin_ctx.known_from<=? AND (origin_ctx.known_until IS NULL OR origin_ctx.known_until>?)'
            params.extend([known_at, known_at])
        branches.append(f"WHEN {record}.read_kind IN ('entity','relation','attribute') THEN "
                        f"COALESCE((SELECT bool_or({source_status('origin_ctx', record, valid_at, known_at)}) "
                        f"FROM source_context_support origin_ctx WHERE origin_ctx.project_id={record}.project_id "
                        f"AND origin_ctx.record_id={record}.id AND origin_ctx.invalid_reason IS NULL AND {known}), TRUE)")
    return ('(CASE ' + ' '.join(branches) + ' ELSE TRUE END)' if branches else 'TRUE'), params
