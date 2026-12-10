"""Adopt source-backed open discovery facts using the active published vocabulary."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
import re
from time import sleep

from psycopg.errors import QueryCanceled
from rdflib import Literal, OWL, RDF, RDFS, URIRef
from rdflib.compare import to_canonical_graph

from ..core.time import utc_now
from ..domain.entity_identity import compatible_identity, source_boundary
from ..repository import OntologyNotPublished
from ..repository.core import FormalWriteConflict, OntologyPublicationConflict
from .discovery_term_groups import PublishedTermIndex, read_term_bindings
from .ontology import Ontology, UnknownOntologyTerm
from .ontology_discovery import _candidates, _materialize_candidates, _reuse_materialized_records
from .ontology_intake import materialization_context, materialized_records, prepare_intake_facts


_CONNECTORS = re.compile(r'[\s《》「」【】“”"：:，,]*')
_QUALIFIED = re.compile(r'不得|禁止|不适用|不应|除非|除外|以外|仅限|拟|征求意见|公示期|示例|假设')
_SELF_REFERENCE = r'本(?:规则|规范|办法|条例|协议|制度|活动|规定|细则|标准|法)'
_ARTICLE_START = re.compile(r'^\s*第[一二三四五六七八九十百千万零〇两\d]+条\s*')
_BASIS_INTRO = re.compile(r'(?:为[^。；\r\n]{1,180}[，,]\s*)?(?:根据|依据|依照)\s*《')
_BASIS_END = re.compile(r'[，,]\s*(?:现|特)?制定' + _SELF_REFERENCE + r'[。；;]?$')
_BASIS_TITLES = re.compile(
    r'(?:^|[，,])\s*(?:根据|依据|依照)\s*'
    r'(《[^《》\r\n]+》(?:\s*[、，,和及]?\s*《[^《》\r\n]+》)*)')
_BASIS_LABELS = ('依据', '制定依据', '法律依据')
_NAMED_BASIS = re.compile(
    r'(?:根据|依据|依照)\s*'
    r'(?P<citations>《[^《》\r\n]+》(?:\s*[、，,和及]?\s*《[^《》\r\n]+》)*)'
    r'(?:\s*等(?:法律、法规和规章|法律法规|法律、法规|有关规定|相关规定)?)?'
    r'(?:的(?:有关)?规定)?[，,]\s*'
    r'(?:[\u3400-\u9fff]{2,24}(?:局|部|委|委员会|政府|办公室))?'
    r'(?:制定|编制)了?\s*《(?P<work>[^《》\r\n]+)》'
    r'(?:（附后）)?(?:[，,]\s*现予以发布)?[。；;]?')
_PUBLISHER_LABELS = ('发布单位', '发布机关', '发布机构', '监管发布单位')
_PUBLISHER_FIELD = re.compile(r'[*\s]*(?:发布单位|发布机关|发布机构)[*]*[：:]\s*([^\r\n。；;]+)[。；;]?')
_DRAFTER_LABELS = ('起草单位', '标准起草单位')
_DRAFTER_FIELD = re.compile(r'[*\s]*(?:本(?:标准|文件))?(?:主要)?起草单位[*]*[：:]\s*([^\r\n。；;]+)[。；;]?')
_STANDARD_NUMBER = re.compile(r'^[A-Z]{1,8}(?:/[A-Z][A-Z0-9]*)?\s*[\d.]+[-—]\d{4}\s+')
_SUCCESSOR_NOTE = re.compile(r'\s*(?:（现[^（）]+）|\(现[^()]+\))$')
_UNNAMED_PUBLISHERS = re.compile(r'等(?:[一二三四五六七八九十百\d]+(?:部门|单位|机构))?$')
_REGULATORY_OBLIGATION = '平台经营者应遵守监管规范'
_QUOTED_TITLE = re.compile(r'《([^《》\r\n]+)》')


def _document_name(value):
    return re.sub(r'^标准号[：:]\s*', '', str(value or '').strip()).strip('《》').strip()


def _drafting_document_title(source, title, source_document):
    if source == _document_name(title):
        return True
    metadata = (source_document or {}).get('metadata') or {}
    if metadata.get('material_category') != 'regulatory' or not title:
        return False
    name = re.escape(source)
    issued_as = rf'(?:《{name}》|{name})'
    return bool(re.fullmatch(rf'[^《》\r\n]{{1,80}}令\s*[（(]\s*第\s*\d+\s*号\s*[）)]\s*{issued_as}',
                             title.strip())
                or re.fullmatch(rf'[^《》\r\n]{{0,80}}关于(?:印发|发布)\s*{issued_as}(?:的)?(?:通知|公告|通告)',
                                title.strip()))


def _named_list(value):
    return {part.strip().strip('“”"《》「」').strip()
            for part in re.split(r'[、，,]', value)}


def _explicit_relation(row, subject, obj):
    evidence = row.get('evidence') or ''
    predicate = str(row.get('proposed_type') or '').strip()
    if not predicate or _QUALIFIED.search(evidence):
        return False
    s, o = subject['text'].strip('《》 '), obj['text'].strip('《》 ')
    if not s or not o or s == o:
        return False
    connector = _CONNECTORS.pattern
    return re.fullmatch(
        connector + re.escape(s) + connector + re.escape(predicate) + connector
        + re.escape(o) + connector + r'[。；;]?', evidence.strip()) is not None


def _source_bound_relation(row, subject, obj, quote, source_document=None):
    """Recognize explicit publication, applicability and citation statements."""
    predicate = str(row.get('proposed_type') or '').strip()
    raw_quote, quote = quote, quote.strip()
    if _QUALIFIED.search(quote):
        return None
    source, target = (str(record.get('text') or '').strip().strip('《》').strip()
                      for record in (subject, obj))
    if not source or not target or source == target:
        return None
    if predicate in ('发布规则', '平台发布规则') and re.fullmatch(
            re.escape(source) + r'\s*(?:正式|现)?发布\s*《' + re.escape(target) + r'》[。；;]?', quote):
        return '平台发布规则'
    if predicate in ('包含', '包括'):
        listing = re.fullmatch(
            r'(?:' + _SELF_REFERENCE + r'所称\s*)?[“「]?' + re.escape(source)
            + r'[”」]?\s*(?:包括|包含)(?:\s*但不限于)?\s*[:：]?\s*([^。\r\n；;]+)[。；;]?', quote)
        if listing and target in _named_list(listing[1].removesuffix('等')):
            return '包含'
    if predicate in _DRAFTER_LABELS and source_document:
        metadata = source_document.get('metadata') or {}
        if (metadata.get('material_category') == 'regulatory'
                and metadata.get('regulatory_type') == 'standard'
                and _STANDARD_NUMBER.sub('', _document_name(metadata.get('title')))
                == _STANDARD_NUMBER.sub('', source)
                and (field := _DRAFTER_FIELD.fullmatch(quote))
                and target in _named_list(field[1])
                and _whole_source_line(row, source_document, raw_quote)):
            return '标准起草单位'
    if predicate == '触发':
        provision = _ARTICLE_START.sub('', quote)
        # Only the mandatory list precedes an optional or more severe disposition.
        action = re.match(
            re.escape(source) + r'的[，,]\s*由[^，。；;\r\n]{2,45}(?:主管部门|监管部门|执法机关)'
            + r'(?:依法)?予以\s*([^，,。；;\r\n]+)', provision)
        if (action and not re.search(r'或|可予|可以|视情况|酌情', action[1])
                and not re.match(r'[，,；;]\s*但', provision[action.end():])
                and target in _named_list(action[1])):
            return predicate
        if re.fullmatch(
                re.escape(source) + r'\s*处置措施为[:：]?\s*' + re.escape(target)
                + r'(?:[，,]\s*平台有权[^。；;\r\n]+)?[。；;]?', provision):
            return predicate
    if predicate in _BASIS_LABELS:
        clause = _ARTICLE_START.sub('', quote)
        named = _NAMED_BASIS.fullmatch(clause)
        if named and named['work'] == source and target in _QUOTED_TITLE.findall(named['citations']):
            return '依据'
        if _drafting_document_title(source, row.get('document_title'), source_document):
            end = _BASIS_END.search(clause)
            if end and _BASIS_INTRO.match(clause):
                body = clause[:end.start()]
                if not re.search(r'[。；;\r\n]|(?:不|未|并非)(?:依据|根据|依照)', body):
                    for match in _BASIS_TITLES.finditer(body):
                        if target in _QUOTED_TITLE.findall(match[1]):
                            return '依据'

    title = _document_name(row.get('document_title'))
    if source != title:
        return None
    if predicate in _PUBLISHER_LABELS:
        offset = row.get('assertion_start_char')
        field = _PUBLISHER_FIELD.fullmatch(quote)
        if type(offset) is int and 0 <= offset < 800 and field:
            publishers = {_SUCCESSOR_NOTE.sub('', part)
                          for part in _named_list(_UNNAMED_PUBLISHERS.sub('', field[1]))}
            if target in publishers:
                return '监管发布单位'
    if predicate in ('适用对象', '适用平台', '适用类目'):
        listing = re.fullmatch(_SELF_REFERENCE + r'\s*适用于?\s*([^。\r\n；;]+)[。；;]?', quote)
        if listing and target in _named_list(listing[1].removesuffix('等')):
            return predicate
    return None


def _whole_source_line(row, source_document, quote):
    text = source_document.get('text')
    if text is None:
        return True
    offset = row.get('assertion_start_char')
    if type(offset) is not int or offset < 0 or text[offset:offset + len(quote)] != quote:
        return False
    start, end = text.rfind('\n', 0, offset) + 1, offset + len(quote)
    line_end = text.find('\n', end)
    return not text[start:offset].strip(' \t\r-*') and not text[end:line_end if line_end >= 0 else None].strip(' \t\r*')


def _verified_publisher_field(row, source_document, quote):
    if source_document is None:
        return True
    metadata = source_document.get('metadata') or {}
    return (metadata.get('material_category') == 'regulatory'
            and metadata.get('regulatory_type') in ('law', 'standard', 'policy')
            and _whole_source_line(row, source_document, quote))


def _explicit_regulatory_obligation(row, subject, obj, quote):
    if row.get('proposed_type') not in ('须遵守', '应当遵守', '应遵守', '遵守', _REGULATORY_OBLIGATION):
        return False
    actor = subject['text'].strip()
    if actor not in ('平台经营者', '网络交易平台经营者') or _QUALIFIED.search(_QUOTED_TITLE.sub('', quote)):
        return False
    clause = re.fullmatch(
        re.escape(actor) + r'(?:应当|必须|应|须|要)遵守\s*'
        r'((?:《[^《》\r\n]+》\s*[、和及与]?\s*)+)'
        r'(?:[，,]避免[^。；\r\n]+)?[。；;]?', _ARTICLE_START.sub('', quote.strip()))
    return bool(clause and _document_name(obj['text']) in _QUOTED_TITLE.findall(clause[1]))


def select_confirmable(candidates, verified, terms, *, source_document=None, accepted_types=None):
    """Require an unambiguous published mapping and a verbatim source span."""
    by_id = {row['id']: row for row in candidates}
    selected, held = {}, {}
    metadata = (source_document or {}).get('metadata') or {}
    regulatory_title = (_document_name(metadata.get('title'))
                        if metadata.get('material_category') == 'regulatory' else '')
    for row in candidates:
        cid, kind = row['id'], row['kind']
        if row.get('assertion_status') not in ('pending', 'accepted'):
            continue
        if kind == 'relation':
            continue
        if kind != 'entity':
            if row['assertion_status'] == 'pending':
                held[cid] = 'attribute_requires_review'
            continue
        if row['assertion_status'] == 'accepted' and accepted_types is not None:
            term = terms.terms.get(accepted_types.get(cid))
            if term and term['target_kind'] != 'class':
                term = None
        else:
            term = terms.match(row)
        name = str(row.get('text') or '').strip()
        if cid not in verified:
            held[cid] = 'unverified_source'
        elif not term:
            held[cid] = 'unmapped_term'
        elif row['assertion_status'] != 'accepted' and (
                not name or name not in verified[cid] or name == row.get('proposed_type')
                or name in {'本平台', '该平台', '本规范', '本办法', '有关部门'}):
            held[cid] = 'ambiguous_entity'
        else:
            if (row['assertion_status'] == 'pending' and regulatory_title
                    and _document_name(name) == regulatory_title and row['proposed_type'] == '规则文档'):
                term = terms.match({**row, 'proposed_type': '监管依据文档', 'iri': None}) or term
            selected[cid] = term['target_iri']
    for row in candidates:
        cid = row['id']
        if row['kind'] != 'relation' or row.get('assertion_status') != 'pending':
            continue
        term = terms.match(row)
        left, right = (row.get(key) for key in ('subject_id', 'object_id'))
        supported = False
        if cid in verified and left in selected and right in selected:
            quote = verified[cid]
            label = _source_bound_relation(row, by_id[left], by_id[right], quote, source_document)
            if (not label and regulatory_title
                    and _explicit_regulatory_obligation(row, by_id[left], by_id[right], quote)):
                label = _REGULATORY_OBLIGATION
            if label == '监管发布单位' and not _verified_publisher_field(row, source_document, verified[cid]):
                label = None
            if label:
                resolved = terms.match({**row, 'proposed_type': label, 'iri': None})
                if resolved and (not term or term['target_iri'] == resolved['target_iri']):
                    term = resolved
                    supported = True
        if cid not in verified:
            held[cid] = 'unverified_source'
        elif not term:
            held[cid] = 'unmapped_term'
        elif left not in selected or right not in selected:
            held[cid] = 'unresolved_endpoint'
        elif not supported and (row.get('proposed_type') in _DRAFTER_LABELS
                                or not _explicit_relation(row, by_id[left], by_id[right])):
            held[cid] = 'unclear_relation_evidence'
        else:
            selected[cid] = term['target_iri']
    return selected, held


def _name(text):
    return str(text or '').strip().casefold()


def _merge_records(records, existing, ontology):
    """Use an identical name, published type and compatible scope for reuse."""
    names = defaultdict(dict)
    merged, targets = {}, {}
    def index(record):
        aliases = record.get('metadata', {}).get('aliases') or []
        for name in {_name(record['text']), *map(_name, aliases)} - {''}:
            names[record['type'], name][record['id']] = record

    for row in existing:
        if row['kind'] == 'entity':
            index(row)

    def attach(target, item):
        if target['id'] not in merged:
            merged[target['id']] = deepcopy(target)
        ids = merged[target['id']]['metadata'].setdefault('discovery_candidate_ids', [])
        ids[:] = list(dict.fromkeys([*ids, *item['metadata'].get('discovery_candidate_ids', [])]))

    for row in records:
        if row['kind'] != 'entity':
            continue
        matches = names[row['type'], _name(row['text'])]
        if row['id'] in matches:
            target = matches[row['id']]
        elif matches:
            compatible = [other for other in matches.values()
                          if source_boundary(other) == source_boundary(row)
                          and compatible_identity(other, row, ontology.identity_policy(row['type']))]
            if len(compatible) != 1:
                continue
            target = compatible[0]
        else:
            target = row
            index(row)
        attach(target, row)
        targets[row['id']] = target['id']
    for row in records:
        if row['kind'] != 'relation':
            continue
        s, o = (targets.get(row[key]) for key in ('subject_id', 'object_id'))
        if not s or not o or s == o:
            continue
        try:
            violations = ontology.relation_constraint_issues(row['type'], merged[s]['type'], merged[o]['type'])
        except UnknownOntologyTerm:
            continue
        if not violations:
            merged[row['id']] = {**row, 'subject_id': s, 'object_id': o}
    return list(merged.values())


def _selected_records(project, candidates, selected, existing, repo, ontology, release):
    scoped = [row for row in candidates if row['id'] in selected]
    source = {'id': 'automatic-batch-confirmation', 'candidate_snapshot': scoped}
    records, _ = _materialize_candidates(project, source, release, repository=repo, candidate_types=selected)
    processed = {row['id'] for row in scoped if row['assertion_status'] == 'accepted'}
    records = _reuse_materialized_records(records, existing, processed)
    return _merge_records(records, existing, ontology)


@lru_cache(maxsize=4)
def additive_review_ontology(previous, current):
    """Accept new named definitions while preserving the old ontology and constraints."""
    old = set(to_canonical_graph(Ontology(previous).graph))
    new = set(to_canonical_graph(Ontology(current).graph))
    additions = new - old
    if not old <= new or not additions:
        return False
    old_nodes = {node for triple in old for node in triple if isinstance(node, URIRef)}
    subjects = {subject for subject, _, _ in additions}
    if subjects & old_nodes or not all(isinstance(subject, URIRef) for subject in subjects):
        return False
    definitions = {subject for subject, predicate, obj in additions
                   if predicate == RDF.type and obj in (OWL.Class, OWL.ObjectProperty, OWL.DatatypeProperty)}
    return subjects == definitions and all(
        (predicate == RDF.type and obj in (OWL.Class, OWL.ObjectProperty, OWL.DatatypeProperty))
        or (predicate in (RDFS.label, RDFS.comment) and isinstance(obj, Literal))
        or (predicate in (RDFS.subClassOf, RDFS.domain, RDFS.range) and isinstance(obj, URIRef))
        for _, predicate, obj in additions)


def confirm_batch_discovery(repo, project, batch, progress=lambda *_: None, *, apply=True,
                            include_attributes=True, allow_running=False, source_run_ids=None,
                            relations_only=False, allow_additive_upgrade=False, group_sources=False):
    """Resume by reading the persisted assertion decisions of each finished source."""
    header = repo.ingest_batches.get_batch(project, batch)
    states = ('completed', 'running') if allow_running else ('completed',)
    if not header or header['status'] not in states or header['settings'].get('extraction_mode') != 'discovery':
        raise ValueError('自动确认只处理已结束的开放发现批次')
    try:
        active = repo.get_ontology(project)
    except OntologyNotPublished:
        return {'batch_id': batch, 'status': 'needs_review', 'reason': 'ontology_unpublished'}
    release = active['id']
    expected = header['settings'].get('ontology_id')
    bindings = {}
    if expected and release != expected:
        try:
            previous = repo.get_ontology(project, expected) if allow_additive_upgrade else None
        except KeyError:
            previous = None
        if not previous or not additive_review_ontology(previous['turtle'], active['turtle']):
            return {'batch_id': batch, 'status': 'needs_review', 'reason': 'ontology_changed'}
        bindings.update(read_term_bindings(repo, project, expected))
    ontology = Ontology(active['turtle'])
    bindings.update(read_term_bindings(repo, project, release))
    terms = PublishedTermIndex(active['turtle'], bindings)
    all_sources = repo.ingest_batches.discovery_confirmation_sources(project, batch)
    sources = all_sources if source_run_ids is None else [
        source for source in all_sources if source['run_id'] in source_run_ids]
    totals, reasons = Counter(), Counter()
    reviewed, deferred = [], []
    options = {'include_attributes': include_attributes, 'relations_only': relations_only}
    remaining = sources
    if group_sources and 1 < len(sources) <= 8:
        try:
            with repo.read_snapshot():
                if repo.current_ontology_id(project) != release:
                    raise _GroupFallback
                counts, held, plan = _plan_group(repo, project, sources, ontology, terms, release, **options)
            if apply and plan:
                repo.execute_formal_write(plan)
            totals.update(counts)
            reasons.update(held)
            reviewed.extend(source['run_id'] for source in sources)
            remaining = ()
        except (_GroupFallback, QueryCanceled):
            pass
        except (FormalWriteConflict, OntologyPublicationConflict) as exc:
            if not exc.retryable:
                raise
    for index, source in enumerate(remaining):
        progress(f'核对本批知识 {index + 1}/{len(sources)}', 5 + 90 * index // len(sources))
        for attempt in range(3):
            try:
                locked = apply and attempt == 2 and not group_sources
                with repo._formal_write_transaction() if locked else repo.read_snapshot():
                    if repo.current_ontology_id(project) != release:
                        return {'batch_id': batch, 'status': 'needs_review', 'reason': 'ontology_changed',
                                **totals, 'review_ontology_id': release, 'review_reasons': dict(reasons),
                                'reviewed_run_ids': reviewed, 'deferred_run_ids': deferred}
                    counts, held, plan = _plan_source(repo, project, source, ontology, terms, release,
                                                      **options, **({'scoped': True} if group_sources else {}))
                    if locked and plan:
                        repo.execute_formal_write(plan)
                if apply and not locked and plan:
                    repo.execute_formal_write(plan)
                totals.update(counts)
                reasons.update(held)
                reviewed.append(source['run_id'])
                break
            except (FormalWriteConflict, OntologyPublicationConflict, QueryCanceled) as exc:
                if not isinstance(exc, QueryCanceled) and not getattr(exc, 'retryable', False):
                    raise
                if attempt == 2:
                    deferred.append(source['run_id'])
                    break
                sleep(attempt + 1)
    return {'batch_id': batch, 'status': 'needs_review' if deferred else header['status'],
            'documents': len(sources), 'review_ontology_id': release,
            'reviewed_run_ids': reviewed, 'deferred_run_ids': deferred,
            'unverified_documents': header['counts'].get('succeeded', 0) - len(all_sources), **totals,
            'needs_review': sum(reasons.values()), 'review_reasons': dict(reasons)}


class _GroupFallback(Exception):
    """Review sources separately when a shared plan cannot be committed."""


@dataclass
class _SourceSelection:
    counts: Counter
    held: dict
    candidates: list
    pending: set
    selected: dict


def _select_source(repo, project, source, ontology, terms, *, include_attributes, relations_only):
    document = repo.get_record(project, source['document_id'])
    if document['metadata'].get('run_id') != source['run_id'] or document['metadata'].get('_deleted'):
        return _SourceSelection(Counter(skipped_documents=1), {}, [], set(), {})
    version = source['document_version_id']
    frozen = repo.get_record_version(project, version)
    if frozen['id'] != document['id']:
        raise ValueError('本批资料与固定原文版本不一致')
    assertions = [row for row in repo.list_assertions(project, document_id=document['id'])
                  if row['document_version_id'] == version]
    kinds = ('entity', 'relation', 'attribute') if include_attributes else ('entity', 'relation')
    title = (frozen.get('metadata') or {}).get('title', document['id'])
    candidates = [{**row, 'document_title': title} for row in _candidates([document], assertions)
                  if row.get('assertion_id') and row['kind'] in kinds]
    selected_assertions = {row['id']: row for row in assertions}
    text = frozen.get('text') or ''
    verified = {}
    for row in candidates:
        assertion = selected_assertions[row['id']]
        start, end, quote = (assertion.get(key) for key in ('start_char', 'end_char', 'quote'))
        if (type(start) is int and type(end) is int and 0 <= start < end <= len(text)
                and quote == text[start:end] == row.get('evidence')):
            verified[row['id']] = quote
    accepted_ids = {row['id']: row['canonical_record_id'] for row in assertions
                    if row['id'] in verified and row['kind'] == 'entity' and row['status'] == 'accepted'
                    and row.get('canonical_record_id')}
    accepted_types = {}
    if accepted_ids:
        active_types = {}
        for row in repo.records_at_knowledge_time(project, sorted(set(accepted_ids.values())), utc_now()):
            if row['kind'] != 'entity' or (row.get('metadata') or {}).get('_deleted'):
                continue
            try:
                active_types[row['id']] = str(ontology.resolve(row['type'], ontology.classes))
            except UnknownOntologyTerm:
                continue
        accepted_types = {cid: active_types[rid] for cid, rid in accepted_ids.items() if rid in active_types}
    selected, held = select_confirmable(candidates, verified, terms, source_document=frozen,
                                        accepted_types=accepted_types)
    pending = {row['id'] for row in candidates if row['assertion_status'] == 'pending'}
    counts = Counter(already_confirmed=sum(row['assertion_status']=='accepted' for row in candidates))
    if not selected.keys() & pending:
        return _SourceSelection(counts, held, [], set(), {})
    if relations_only:
        relations = [row for row in candidates if row['kind'] == 'relation' and row['id'] in selected]
        if not relations:
            return _SourceSelection(counts, held, [], set(), {})
        required = {row[key] for row in relations for key in ('id', 'subject_id', 'object_id')}
        selected = {cid: selected[cid] for cid in required}
    for linked in repo.overlapping_intake_bindings(project, list(selected)):
        for cid in selected.keys() & set(linked.get('accepted_candidate_ids') or ()):
            if cid in pending:
                held[cid] = 'already_in_draft'
    if any(cid in held for cid in selected):
        selected = {cid: iri for cid, iri in selected.items() if cid not in held}
    if relations_only and all(row['id'] not in selected for row in relations):
        return _SourceSelection(counts, held, [], set(), {})
    return _SourceSelection(counts, held, candidates, pending, selected)


def _plan_source(repo, project, source, ontology, terms, release, *, include_attributes=True,
                 relations_only=False, scoped=False):
    selection = _select_source(repo, project, source, ontology, terms,
                               include_attributes=include_attributes, relations_only=relations_only)
    return _write_selection(repo, project, [selection], ontology, release,
                            relations_only=relations_only, scoped=scoped)


def _plan_group(repo, project, sources, ontology, terms, release, *, include_attributes, relations_only):
    selections = [_select_source(repo, project, source, ontology, terms,
                                 include_attributes=include_attributes, relations_only=relations_only)
                  for source in sources]
    return _write_selection(repo, project, selections, ontology, release,
                            relations_only=relations_only, scoped=True)


def _write_selection(repo, project, selections, ontology, release, *, relations_only, scoped):
    counts, held, selected, candidates, pending = Counter(), {}, {}, [], set()
    for selection in selections:
        counts.update(selection.counts)
        held.update(selection.held)
        selected.update(selection.selected)
        candidates.extend(selection.candidates)
        pending.update(selection.pending)
    if not selected:
        return counts, Counter(held.values()), None
    scope_ids = {row[key] for row in candidates if row['id'] in selected
                 for key in ('document_id', 'assertion_chunk_id') if row.get(key)}
    scope = {'assertion_ids': sorted(selected)} if scoped else {}
    snapshot = repo.discovery_write_snapshot(project, sorted(scope_ids), **scope)
    existing = materialized_records(repo, project, snapshot=snapshot)
    records = _selected_records(project, candidates, selected, existing, repo, ontology, release)
    if relations_only:
        relations = [row for row in records if row['kind'] == 'relation']
        endpoints = {row[key] for row in relations for key in ('subject_id', 'object_id')}
        records = [*relations, *(row for row in records if row['id'] in endpoints)]
    adopted = {cid for row in records for cid in row['metadata'].get('discovery_candidate_ids', ())} & pending
    if adopted and not ontology.validate_timeline(materialization_context(records, existing))['conforms']:
        if len(selections) > 1:
            raise _GroupFallback
        held.update(dict.fromkeys(adopted, 'ontology_validation_failed'))
        adopted = set()
    plan = None
    if adopted:
        try:
            plan = prepare_intake_facts(repo, project, records, candidates, snapshot=snapshot)
        except ValueError:
            if len(selections) > 1:
                raise _GroupFallback from None
            held.update(dict.fromkeys(adopted, 'formal_constraints'))
            return counts, Counter(held.get(cid, 'unresolved_identity_or_endpoint') for cid in pending), None
        counts['confirmed'] = len(adopted)
        counts['confirmed_relations'] = sum(row['kind'] == 'relation' and row['id'] in adopted
                                            for row in candidates)
    held.update({cid: 'unresolved_identity_or_endpoint' for cid in pending-adopted-held.keys()})
    return counts, Counter(held.values()), plan
