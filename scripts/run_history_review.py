"""Local integration for the two approved historical queues. Run from service root."""

import collections
import json
import hashlib
import gzip
import time
import sys
import runpy
import httpx
from pathlib import Path
from contextlib import closing, nullcontext
from concurrent.futures import ThreadPoolExecutor, as_completed
from rdflib import RDFS
import argparse
from scripts import history_isolated as isolated
from scripts.history_joint import joint_ids, choose_definitions, used_definitions, vocabulary, confirm_joint, resolvable_classes
from scripts.history_semantic import risk, audit_outcome, AUDIT, AUDIT_REVIEW, REVIEW_PROMPT
from scripts.history_semantic import ReviewPins, only_relation_constraints_removed
from scripts.history_semantic import ranked_choices, arrow_roles, review_target
from scripts.history_semantic import REUSE_PROMPT, evidence_choices
from knowledge_service.services.ontology_vocabulary import alternative_labels
from scripts.history_semantic import retry_primary, retry_secondary, partition_reviews
from scripts.history_semantic import role_choices, wrong_role
from scripts.history_semantic import matches_reviewed_entity
from scripts.history_semantic import REVIEW_WORKERS, same_review_profile
from scripts.history_joint import batch_minimum, additive_commands
from scripts.history_semantic import (
    PROMPT,
    shortlist,
    classify,
    ledger,
    bundle,
    retry_transient,
)

from scripts.history_review import save, read, exclusive
from scripts.history_reuse import collect, choose, decisions, conflicts, reconcile
from scripts.history_reuse import source_decision, validate_actions, existing_targets
from scripts.history_semantic import preflight_snapshot, scope_budget, request_groups, approved_lineage
from scripts.history_semantic import audit_case, isolate_failed, bounded_scope_plan
from scripts.history_semantic import MINIMUM_NEW_EDGES, publication_progress
from scripts.history_semantic import compatible_scope, expansion_rows, needs_preflight, shrinking_batches
from knowledge_service.domain.applicability import DIMENSIONS
from math import prod

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / ".temp" / "v24-pending-20261215"
if not __debug__:
    raise RuntimeError("历史核验不支持关闭断言")
if not (HOME / "history40.py").is_file():
    raise SystemExit("找不到本机历史队列适配器，不能在其他环境直接启动")
sys.path.insert(0, str(HOME))
import history40 as h  # noqa: E402

p = h.p
baseline = "89ac50e1-6486-4c4e-9b0e-57419c67c1dc"
profile = "7cf0abd9-422b-46e9-a7c7-cd9d509e3610"
folder = h.home / "queue43" / "semantic29"
folder.mkdir(parents=True, exist_ok=True)
pub = h.pub
lineage_file = folder / "published.json"
lineage = approved_lineage(p, baseline, json.loads(read(lineage_file)) if lineage_file.exists() else [])
release = lineage[-1]
_inherited = {}  # In-memory read aliases only. New receipts use the current version.


def frozen():
    path = folder / "scope.json"
    raw = path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != "96ffe496c24d7957715a8e671ab01faf8441f9b2f2b6e44c59c12847882df8d7"
    ):
        raise RuntimeError("原历史审核清单发生变化")
    data = json.loads(raw)
    if data["project"] != p or data["release"] != baseline:
        raise RuntimeError("历史清单范围错误")
    scope = {i: g for g in data["groups"] for i in g["ids"]}
    if len(scope) != 1425 or sum(len(g["ids"]) for g in data["groups"]) != 1425:
        raise RuntimeError("候选数量不一致")
    extra = folder / "joint-extra.json"
    if extra.exists():
        raw = extra.read_bytes()
        if hashlib.sha256(raw).hexdigest() != "db44ca09881439c12e4643aceb7a1d8439e9d51cffd109948b3eef382c7dc25b":
            raise RuntimeError("联合审核清单发生变化")
        package = json.loads(raw)
        if package["project"] != p or scope.keys() & package["ids"].keys():
            raise RuntimeError("联合审核项目或候选重复")
        scope.update({i: dict(reason="joint", version=version) for i, version in package["ids"].items()})
    extended = folder / "joint-extended.json.gz"
    if extended.exists():
        raw = extended.read_bytes()
        if hashlib.sha256(raw).hexdigest() != "d9a640958b764d4849d5dd44185995c88dc8a3d09a5df31d932256add4f0f08a":
            raise RuntimeError("扩展历史清单发生变化")
        scope.update(expansion_rows(json.loads(gzip.decompress(raw)), p, lineage, scope))
    priority = isolated.priority_scope(folder, p, lineage)
    with closing(h.repo()) as reader:
        additional = isolated.supplement_scope(reader, p)
    if scope.keys() & priority.keys() or additional.keys() & (scope.keys() | priority.keys()):
        raise RuntimeError("补充队列与历史清单重复")
    scope.update(priority)
    scope.update(additional)
    return scope


def history_rows(r, scope, pairs):
    extra = {cid for cid in pairs if scope[cid]["reason"] == "joint"}
    if not extra:
        yield from h.source_rows(set(pairs))
        return
    archive = HOME.parent / "v23-joint-20261215" / "backlog.jsonl.gz"
    if hashlib.sha256(archive.read_bytes()).hexdigest() != "20c7f14b7713fa6524fcab91ec0c96b5460dd0fe9623d397a90750494bf84197":
        raise RuntimeError("历史来源包已变化")
    additional = collections.defaultdict(list)
    with gzip.open(archive, "rt", encoding="utf8") as fp:
        for line in fp:
            x = json.loads(line)
            if x["id"] in extra and x["document_version_id"] == scope[x["id"]]["version"]:
                additional[x["document_version_id"]].append(x)
    with gzip.open(h.wave / "current.gz", "rt", encoding="utf8") as fp:
        for line in fp:
            g = json.loads(line)
            for x in g["rows"]:
                if x["id"] in pairs and x["id"] not in extra:
                    yield g, x
            for x in additional.pop(g["doc"]["version_id"], []):
                if (x["document_id"] == g["doc"]["id"]
                        and scope[x["id"]].get("current", g["current"]) == g["current"]):
                    yield g, x
    # Some historical documents were never present in the isolated-node export.
    # Read the pinned original, never substitute a later text for it.
    versions = [key for key, items in additional.items() if scope[items[0]["id"]].get("current")]
    for start in range(0, len(versions), 80):
        chunk = versions[start:start+80]
        pinned = [scope[additional[ver][0]["id"]]["current"] for ver in chunk]
        current = {row["version_id"]:row for row in r._db.execute(
            """SELECT id,version_id,payload::jsonb->'metadata'->'applicability' AS scope,
                      payload::jsonb->'metadata'->'scope_correction'->>'id' AS correction,
                      payload::jsonb->'metadata'->>'run_id' AS source_run
               FROM record_versions WHERE project_id=? AND version_id=ANY(?::text[])
               AND superseded_at IS NULL AND read_visible AND NOT read_quarantined""", (p,pinned))}
        for doc in r.records_by_version_ids(p, chunk):
            md = doc["metadata"]
            if (doc["project_id"] != p or not md.get("applicability") or not md.get("title")
                    or "征求意见" in md["title"] or "草案" in md["title"]
                    or (not doc.get("valid_until") and any(t in md["title"] for t in ("已失效", "历史版本")))):
                continue
            for x in additional[doc["version_id"]]:
                pin = scope[x["id"]]
                row = current.get(pin.get("current"))
                if not row or row["id"] != doc["id"] or x["document_id"] != doc["id"] or row["source_run"] != x["run_id"]:
                    continue
                actual = json.loads(row["scope"]) if isinstance(row["scope"], str) else row["scope"]
                if compatible_scope(md["applicability"], actual, corrected=bool(row["correction"])):
                    yield dict(doc=doc, current=pin["current"], scope=actual,
                               mode="dated" if doc.get("valid_from") else "undated"), x


def paused():
    return h.paused() or (folder / "pause").exists()


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def config(profiles):
    cfg = profiles.resolve(p, "llm").llm_config()
    h.require_local_review(cfg, "dsv4")
    if cfg.extraction_concurrency < 2 or (cfg.profile_id != profile and not same_review_profile(
            profiles.store.row(profile), profiles.store.row(cfg.profile_id))):
        raise RuntimeError("模型配置已切换")
    return cfg


def guard(r):
    if paused() or r.current_ontology_id(p) != release:
        raise RuntimeError("暂停或本体已切换，须按新定义重新核验")


def relation_roles(o):
    """Use declared endpoint labels for retrieval, not as proof of a fact."""
    def labels(k, role):
        return {str(label) for node in o.graph.objects(k, role)
                for label in o.graph.objects(node, RDFS.label)}
    roles = {}
    for k in o.relations:
        left, right = labels(k, RDFS.domain), labels(k, RDFS.range)
        arrows = arrow_roles(str(o.graph.value(k, RDFS.comment) or ""))
        roles[str(k)] = (left or {a for a,b in arrows}, right or {b for a,b in arrows})
    return roles


def inventory(r, scope=None, *, legacy=False):
    guard(r)
    v = r.get_ontology(p)
    o = pub.Ontology(v["turtle"])
    parent = None
    if not legacy and len(lineage) > 1 and lineage[-1] == v["id"]:
        previous = r.get_ontology(p, lineage[-2])
        if previous and only_relation_constraints_removed(pub.Ontology(previous["turtle"]).graph, o.graph):
            parent = lineage[-2]
    reused = 0
    terms = {
        str(k): (
            str(o.graph.value(k, RDFS.label) or ""),
            str(o.graph.value(k, RDFS.comment) or ""),
        )
        for k in o.relations
    }
    roles = relation_roles(o)
    aliases = {str(k): alternative_labels(o.graph, k) for k in o.relations if o.is_active_term(k)}
    by_roles = collections.defaultdict(set)
    by_name = collections.defaultdict(set)
    for iri, names in aliases.items():
        for name in (terms[iri][0], *names):
            if name:
                by_name[name].add(iri)
        left, right = roles[iri]
        for source in left:
            for target in right:
                by_roles[source, target].add(iri)
    queues = list(h.queues().values())
    votes, held = collect(queues)
    if scope is None:
        scope = frozen()
    ids = sorted(scope)
    proposed = {
        i: (item.get("new_type") or {})
        for q in queues
        for i, item in q.done.items()
        if i in scope and held.get(i) == "new"
    }
    for i, g in scope.items():
        if g["reason"] == "joint":
            continue
        if g["reason"] == "new":
            if not proposed.get(i) or proposed[i].get("label") != g["target"]:
                raise RuntimeError("新增建议来源变化")
        elif g["reason"] != "semantic_review" or votes.get(i) != g["target"]:
            raise RuntimeError("复用建议来源变化")
    held = {}
    claims = {}

    def fetch(keys):
        for j in range(0, len(keys), 400):
            claims.update(r.get_assertions(p, keys[j : j + 400]))

    fetch(ids)
    if any(i not in claims or claims[i]["kind"] != "relation" for i in ids):
        raise RuntimeError("候选缺失或类型变化")
    for i in ids:
        if claims[i]["status"] != "pending":
            held[i] = claims[i]["status"]
    pairs = {
        i: tuple(claims[i]["payload"][k] for k in ("subject_id", "object_id"))
        for i in ids
        if i not in held
    }
    fetch(sorted({e for ends in pairs.values() for e in ends}))
    bound = {
        i
        for i, x in claims.items()
        if x.get("canonical_record_id")
        and x["status"] == "accepted"
        and x["kind"] == "entity"
    }
    cases = {}
    full = {}
    choices_cache = {}
    ranked_cache = {}
    from itertools import chain
    archived = {i:ends for i,ends in pairs.items() if not scope[i].get("direct")}
    for g, x in chain(isolated.direct_rows(r, p, scope, pairs, claims),
                      history_rows(r, scope, archived) if archived else ()):
        i = x["id"]
        d = g["doc"]
        if g["mode"] not in ("expired dated", "dated", "undated") or (
            scope[i]["reason"] != "joint" and i not in proposed and votes[i] not in terms
        ):
            held[i] = "source_or_term"
            continue
        if any(
            z not in claims
            or claims[z]["document_version_id"] != d["version_id"]
            or not claims[z]["quote"]
            or claims[z]["quote"]
            != d["text"][claims[z]["start_char"] : claims[z]["end_char"]]
            for z in (i, *pairs[i])
        ):
            held[i] = "source_mismatch"
            continue
        if (
            any(
                x[k] != claims[i]["payload"][k]
                for k in (
                    "subject",
                    "object",
                    "subject_id",
                    "object_id",
                    "proposed_type",
                )
            )
            or x["quote"] != claims[i]["quote"]
        ):
            held[i] = "claim_mismatch"
            continue
        for side in ("subject", "object"):
            a = claims[x[side + "_id"]]
            x[side + "_record"] = a.get("canonical_record_id")
            if (
                a["status"] not in ("accepted", "pending")
                or a["kind"] != "entity"
                or a["payload"]["text"] != x[side]
                or a["payload"]["proposed_type"] != x[side + "_type"]
                or x[side] not in a["quote"]
                or bool(x[side + "_record"]) != (a["status"] == "accepted")
            ):
                held[i] = "endpoint_change"
        if i in held:
            continue
        quote = x["quote"]
        ctx = d["text"][max(0, x["start_char"] - 160) : x["end_char"] + 130]
        from scripts.history_reuse import deleted_span

        if any(
            deleted_span(d["text"], claims[k]["start_char"], claims[k]["end_char"])
            for k in (i, *pairs[i])
        ):
            held[i] = "deleted_span"
            continue
        if len(quote) > 1300 or "~~" in ctx or "征求意见稿" in d["metadata"]["title"]:
            held[i] = "source_review"
            continue
        initial = None if scope[i]["reason"] == "joint" else votes.get(i)
        label, definition = terms.get(
            initial,
            (
                proposed.get(i, {}).get("label", ""),
                proposed.get(i, {}).get("definition", ""),
            ),
        )
        lookup = ((x["proposed_type"] + " " + label).strip(), initial)
        if lookup not in choices_cache:
            choices_cache[lookup] = shortlist(*lookup, terms)
        choices = choices_cache[lookup]
        if x["subject_id"] == x["object_id"] or (
            x["subject_record"] and x["subject_record"] == x["object_record"]
        ):
            held[i] = "self_link"
            continue
        case = dict(
            subject=x["subject"],
            object=x["object"],
            subject_type=x["subject_type"],
            object_type=x["object_type"],
            quote=quote,
            context=ctx,
            title=d["metadata"]["title"],
            scope=g["scope"],
            dates=[d.get("valid_from"), d.get("valid_until")],
            original=x["proposed_type"],
            relation=label,
            definition=definition,
            choices=choices,
            initial=initial,
            origin=scope[i]["reason"],
        )
        pins = ReviewPins(digest, p, release, parent, [
            profile, PROMPT, i, case, initial, x["document_version_id"], g["current"], pairs[i],
        ])
        # Keep successful v2 reviews, including their original choice codes.
        # A retry is a new immutable request, never an edit to the old receipt.
        old = result(pins.current) if not legacy else None
        if not legacy and retry_primary(old, case, {}):
            hint = label
            key = (x["proposed_type"], hint, initial, x["subject_type"], x["object_type"])
            if key not in ranked_cache:
                ranked_cache[key] = ranked_choices(dict(case, relation=hint), terms, roles)
            ranked = ranked_cache[key]
            case = dict(case, choices=ranked)
            pins.advance("direct-evidence-v3", REVIEW_PROMPT, ranked)
        if not legacy:
            current = result(pins.current)
            target = audit_case(case, current)
            if not current or (target and wrong_role(case, target["relation"])):
                options = role_choices(case, case["choices"], terms)
                if options and options != case["choices"]:
                    case = dict(case, choices=options)
                    pins.advance("endpoint-roles-v1", REVIEW_PROMPT, options)
            # Prior receipts retain their own immutable prompt and choice codes.
            if not result(pins.current):
                candidates = (by_roles[x["subject_type"], x["object_type"]]
                              | by_name[x["proposed_type"]])
                options = evidence_choices(case, case["choices"], terms, roles, aliases, candidates)
                case = dict(case, choices=options)
                pins.advance("predicate-reuse-v4", REUSE_PROMPT, options)
                # Only the current prompt format is eligible. Keep all publication
                # checks, source binding and plan fingerprints on the new release.
                prior = pins.inherit(_stored_result)
                if prior:
                    _inherited[pins.current] = prior
                    for prompt in (AUDIT, AUDIT_REVIEW):
                        _inherited[digest([pins.current, prompt])] = digest([prior, prompt])
                    reused += 1
        cases[i] = (case, pins.current)
        full[i] = (g, x, initial)
    for i in pairs.keys() - cases.keys():
        held.setdefault(i, "missing_snapshot")
    order = choose({k: pairs[k] for k in cases}, bound, len(cases))

    def rank(i):
        a = cases[i][0]
        direct = all(a[k].strip("《》 ") in a["quote"] for k in ("subject", "object"))
        return not direct, a["origin"] == "new", a["relation"] != a["original"]

    order.sort(key=rank)
    # Mix both queues so proposed definitions are reviewed from the first batch.
    from itertools import zip_longest

    joint = [i for i in order if scope[i]["reason"] == "joint"]
    reuse = [i for i in order if i not in proposed and scope[i]["reason"] != "joint"]
    new = [i for i in order if i in proposed]
    order = [
        i
        for group in zip_longest(reuse[::3], reuse[1::3], reuse[2::3], new, joint[::3], joint[1::3], joint[2::3])
        for i in group
        if i is not None
    ]
    order.sort(key=lambda i: (not scope[i].get("supplement"), not scope[i].get("direct"),
                              not scope[i].get("isolated"), not scope[i].get("exact")))
    if parent:
        print("unchanged model receipts", reused, "from", parent, flush=True)
    print("inventory", len(cases), collections.Counter(held.values()), flush=True)
    return v, o, cases, full, order, held


def result(pin):
    item = _stored_result(pin)
    if item is None and pin in _inherited:
        return _stored_result(_inherited[pin])
    return item


def _stored_result(pin):
    f = folder / "results" / (pin + ".json")
    if f.exists():
        data = json.loads(read(f))
        if data["pin"] != pin:
            raise RuntimeError("结果与请求不符")
        return data["item"]


def model(cfg, cases, ids):
    keys = {str(j): i for j, i in enumerate(ids, 1)}
    items = []
    for key, i in keys.items():
        case = cases[i][0]
        public = {
            k: v
            for k, v in case.items()
            if k not in ("relation", "definition", "origin", "choices", "initial")
        }
        choices = {
            k: [v["label"], v["definition"][:200]] for k, v in case["choices"].items()
        }
        items.append(dict(id=key, **public, choices=choices))
    req = {
        **h.review["completion_options"](cfg.model),
        "model": cfg.model,
        "stream": True,
        "temperature": 0,
        "max_tokens": min(cfg.max_tokens, 4600),
        "response_format": {"type": "json_object"},
        "messages": [
            dict(role="system", content=REUSE_PROMPT),
            dict(role="user", content=json.dumps(items, ensure_ascii=False)),
        ],
    }
    raw, _, _ = h.review["stream_model"](
        cfg, json.dumps(req, ensure_ascii=False).encode()
    )
    if not isinstance(raw, dict):
        raise ValueError("格式错误")
    for k, item in decisions(keys, raw.get("decisions")).items():
        i = keys[k]
        if item.get("action") not in ("reuse", "new", "hold"):
            continue
        case, pin = cases[i]
        decision = classify(case, item)
        if case["origin"] != "joint":
            decision["action"] = ledger(decision, case["initial"], case["origin"])
        save(folder / "results" / (pin + ".json"), dict(pin=pin, item=decision))


def audit_pin(pin, case=None):
    previous = digest([pin, AUDIT])
    if not retry_secondary(result(previous), case):
        return previous
    return digest([pin, AUDIT_REVIEW])


class ReleaseAdvanced(Exception):
    """Discard in-memory choices and rebuild them against the new release."""


def audit_model(cfg, cases, ids):
    keys = {str(j): i for j, i in enumerate(ids, 1)}
    items = []
    for key, i in keys.items():
        a = review_target(cases[i][0], result(cases[i][1]))
        if not a:
            raise ValueError("待复核定义不在候选清单内")
        items.append(
            dict(
                id=key,
                **{
                    k: a[k]
                    for k in (
                        "subject",
                        "object",
                        "subject_type",
                        "object_type",
                        "quote",
                        "context",
                        "relation",
                        "definition",
                    )
                },
            )
        )
    req = {
        **h.review["completion_options"](cfg.model),
        "model": cfg.model,
        "stream": True,
        "temperature": 0,
        "max_tokens": min(cfg.max_tokens, 3500),
        "response_format": {"type": "json_object"},
        "messages": [
            dict(role="system", content=AUDIT_REVIEW),
            dict(role="user", content=json.dumps(items, ensure_ascii=False)),
        ],
    }
    raw, _, _ = h.review["stream_model"](
        cfg, json.dumps(req, ensure_ascii=False).encode()
    )
    if not isinstance(raw, dict):
        raise ValueError("格式错误")
    for k, item in decisions(keys, raw.get("decisions")).items():
        if item.get("verdict") not in ("yes", "no"):
            continue
        case, pin = cases[keys[k]]
        pin = audit_pin(pin, case)
        save(
            folder / "results" / (pin + ".json"),
            dict(
                pin=pin,
                item=audit_outcome(case, item),
            ),
        )


def review(limit, apply=False, *, workers=REVIEW_WORKERS, batch_size=192):
    scope = frozen()
    pages = review_pages(scope)
    totals = collections.Counter()
    ready = set()
    suggestions = {}
    last_attempt = 0
    for page, group in enumerate(pages, 1):
        if paused() or limit < 1:
            break
        print("inventory page", page, len(pages), len(group), flush=True)
        def checkpoint(passed, proposals, final):
            nonlocal last_attempt
            ready.update(passed)
            suggestions.update(proposals)
            eligible = joint_ids(ready, suggestions)
            save(folder / "staging.json", dict(
                project=p, release=release, page=page, pages=len(pages),
                minimum_edges=MINIMUM_NEW_EDGES, passed_audit=len(ready),
                joint_reviewed=len(eligible),
                proposed_evidence=dict(collections.Counter(x["evidence"] for x in suggestions.values())),
                candidates=sorted(ready), updated=time.time()))
            save(folder / "pending-definitions.json", dict(
                project=p, release=release, candidates=suggestions))
            if not apply or paused():
                return
            if needs_preflight(len(eligible), last_attempt, final=final and page == len(pages)):
                # Only re-read and plan rows with two complete model receipts.
                # The writer still reloads assertions, evidence and formal targets.
                last_attempt = len(eligible)
                if eligible and settle(True, eligible=eligible):
                    raise ReleaseAdvanced
        limit -= review_page(limit, group, workers, batch_size, checkpoint, totals,
                             len(scope), page, len(pages), live_scope=scope if apply else None)


def review_pages(scope):
    return isolated.pages(scope)


def review_page(limit, scope, workers, batch_size, checkpoint, totals, queue_total, page, pages, *, live_scope=None):
    with closing(h.repo()) as r:
        profiles = h.review["ModelProfiles"](r)
        config(profiles)
        r._db.execute("SET default_transaction_read_only=on")
        _, _, cases, full, order, held = inventory(r, scope)
        from scripts.history_reuse import drain

        ids = [i for i in order if not edition_hold(cases[i][0], full[i][1])]
        cache = {i: result(cases[i][1]) for i in ids}
        print("priority eligible", sum(bool(scope[i].get("direct")) for i in ids),
              "supplements", sum(bool(scope[i].get("supplement")) for i in ids), flush=True)
        todo = [i for i in ids if not cache[i]][:limit]
        counts = collections.Counter(held.values())
        counts["edition_review"] += len(order) - len(ids)

        receipts = {}

        def process(group, handler=model):
            guard(r)
            cfg = config(profiles)
            chunks = request_groups(group, workers, cfg.extraction_concurrency)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(handler, cfg, cases, chunk)
                    for chunk in chunks
                ]
                for f in as_completed(futures):
                    try:
                        f.result()
                    except (
                        httpx.TransportError,
                        httpx.HTTPStatusError,
                        ValueError,
                    ) as exc:
                        if isinstance(
                            exc, httpx.HTTPStatusError
                        ) and exc.response.status_code not in (
                            408,
                            429,
                            500,
                            502,
                            503,
                            504,
                        ):
                            raise
                        print("retry", type(exc).__name__, flush=True)
            if handler is audit_model:
                for i in group:
                    case, pin = cases[i]
                    saved = result(audit_pin(pin, case))
                    if saved:
                        receipts[i] = saved
            else:
                cache.update({i: result(cases[i][1]) for i in group})
            report()

        def report():
            decisions = totals + collections.Counter(x["action"] for x in cache.values() if x)
            passed, proposals = partition_reviews(cache, receipts)
            status = dict(
                project=p,
                release=release,
                queue_total=queue_total, page=page, pages=pages, page_total=len(scope),
                workers=workers, batch_size=batch_size,
                page_eligible=len(ids), minimum_edges=MINIMUM_NEW_EDGES,
                returned=sum(decisions.values()), decisions=dict(decisions),
                priority_returned=sum(bool(z and scope[i].get("direct")) for i,z in cache.items()),
                supplement_returned=sum(bool(z and scope[i].get("supplement")) for i,z in cache.items()),
                page_passed_audit=len(passed),
                page_proposed_evidence=dict(collections.Counter(x["evidence"] for x in proposals.values())),
                precheck=dict(counts),
                updated=time.time(),
            )
            save(folder / "progress.json", status)
            print(status, flush=True)

        report()

        def top_up():
            # Pull a bounded slice of newly committed supplements between model
            # batches. Their source pins and formal checks are identical to a restart.
            nonlocal queue_total
            if live_scope is None or paused() or limit < batch_size:
                return
            fresh = isolated.supplement_scope(r, p)
            keys = [i for i in fresh if i not in live_scope][:workers*4]
            if not keys:
                return
            new = {i:fresh[i] for i in keys}
            _, _, extra, sources, ranked, reasons = inventory(r, new)
            live_scope.update(new)
            scope.update(new)
            queue_total = len(live_scope)
            counts.update(reasons.values())
            cases.update(extra)
            full.update(sources)
            take = [i for i in ranked if not edition_hold(cases[i][0], full[i][1])]
            ids.extend(take)
            cache.update({i:result(cases[i][1]) for i in take})
            missing = [i for i in take if not cache[i]]
            if missing:
                drain(missing, lambda i: bool(cache[i]), process, lambda: None,
                      request_size=workers*4, pause=paused, backoff=lambda n: time.sleep(10*n))

        def finish():
            top_up()
            checks = []
            for i, z in cache.items():
                if not z or i in receipts:
                    continue
                case, pin = cases[i]
                target = review_target(case, z)
                blocked = risk(target, z) if target else "unverified_target"
                if blocked:
                    if z["action"] == "new":
                        receipts[i] = dict(ok=False, reason=blocked)
                    continue
                saved = result(audit_pin(pin, case))
                if saved:
                    receipts[i] = saved
                else:
                    checks.append(i)
            checks.sort(key=lambda i: cache[i]["action"] == "new")

            pending = drain(
                checks,
                lambda i: i in receipts,
                lambda ids: process(ids, audit_model),
                lambda: None,
                request_size=workers * 4,
                pause=paused,
                backoff=lambda n: time.sleep(10 * n),
            )
            print("predicate checks", len(receipts), "missing", len(pending), flush=True)
            if not paused():
                passed, proposals = partition_reviews(cache, receipts)
                checkpoint(passed, proposals, not todo or all(cache[i] for i in todo))

        if todo and any(cache.values()):
            finish()  # Restore saved decisions and retry only missing secondary checks.
        missing = drain(
            todo,
            lambda i: bool(cache[i]),
            process,
            finish,
            batch_size=batch_size,
            request_size=workers * 4,
            pause=paused,
            backoff=lambda n: time.sleep(10 * n),
        )
        print("missing", len(missing), flush=True)
        totals.update(x["action"] for x in cache.values() if x)
        return len(todo)


def edition_hold(case, x):
    return (
        x["document_version_id"].startswith(("c8888c76", "20962a2e"))
        or "变更公示通知" in case["title"]
    )


JOINT_NOTE = "历史关系联合审核，按原文核验两端和方向，仅新增有实际连线的关系定义。"


def joint_candidates(r, v, o, cases, order):
    proposals = {}
    classes = resolvable_classes(o)
    for i in order:
        case, pin = cases[i]
        item = result(pin)
        if not item or item["action"] != "new":
            continue
        target = review_target(case, item)
        if (not target or risk(target, item) or not (result(audit_pin(pin, case)) or {}).get("ok")
                or case["subject_type"] not in classes or case["object_type"] not in classes):
            continue
        proposals[i] = dict(item, evidence="verified", left=case["subject_type"], right=case["object_type"])
    if not proposals:
        return {}, {}
    idx = pub.PublishedTermIndex(v["turtle"], pub.read_term_bindings(r, p, v["id"]))
    existing = {key[-1] for key in idx.labels}
    existing.update(key[-1] if isinstance(key, tuple) else key for key in idx.bindings)
    return choose_definitions(proposals, existing)


def screen(r, cases, full, order, held, *, new_labels=None):
    entries = {}
    docs = {}
    for i in order:
        case, pin = cases[i]
        item = result(pin)
        g, x, iri = full[i]
        if new_labels and i in new_labels and item and item["action"] == "new":
            actual = review_target(case, item)
            if actual and item["name"] == new_labels[i]:
                item = dict(action="new_checked", iri=pub.generated_term_iri(p, item["name"]),
                            reason=item["definition"])
            else:
                actual = None
        else:
            actual = audit_case(case, item)
        if actual:
            case, iri = actual, item["iri"]
        if edition_hold(case, x):
            held[i] = "edition_review"
        elif not item:
            held[i] = "awaiting_model"
        elif item["action"] not in ("reuse", "remap", "new_checked"):
            held[i] = item["action"]
        elif not actual:
            held[i] = "mapping_changed"
        elif risk(case, item):
            held[i] = risk(case, item)
        elif not (second := result(audit_pin(pin, case))):
            held[i] = "awaiting_predicate"
        elif not second["ok"]:
            held[i] = "predicate_review:" + second.get("reason", "legacy")
        elif not iri or item.get("iri") != iri:
            held[i] = "mapping_changed"
        else:
            doc = x["document_id"]
            if doc not in docs:
                docs[doc] = r.get_record(p, doc)
            d = source_decision(g, x, iri, docs[doc], item["reason"])
            if not d:
                held[i] = "stale_source"
                continue
            d["source_proof"]["predicate_quote"] = second["predicate"]
            d["source_proof"]["reviewed_role_ids"] = [
                x[side + "_id"] for side in ("subject", "object")
                if not x[side + "_record"] and x[side] == x[side + "_type"]
                and x[side] in case["quote"]
            ]
            ver = x["document_version_id"]
            if (
                ver.startswith("6f76f9c5")
                and "于2024年3月23日最新修订生效。" in g["doc"]["text"]
            ):
                d["source_proof"]["validity"]["valid_from"] = (
                    "2024-03-22T16:00:00.000000Z"
                )
                d["source_proof"]["validity_basis"] = "于2024年3月23日最新修订生效。"
            entry = entries.setdefault(
                ver,
                dict(
                    document_version_id=ver,
                    batch=x["batch_id"],
                    run_id=x["run_id"],
                    title=case["title"],
                    relations={},
                ),
            )
            entry["relations"][i] = d
    return entries


def plan_batch(r, v, o, full, entries, held, *, in_transaction=False):
    if not entries:
        return
    m = runpy.run_path(str(h.root / "adopt-platform-history-model-w1-20261214.py"))
    if m["project"] != p or o._has_shacl_terms():
        raise RuntimeError("project_or_validation_change")
    scopes = {k: set() for k in DIMENSIONS}
    for k, col in zip(
        ("platforms", "businesses", "audiences"),
        ("platform_values", "business_values", "audience_values"),
    ):
        for z in r._db.execute(
            f"""SELECT DISTINCT {col} vals FROM record_versions WHERE project_id=? AND read_kind IN ('entity','relation','attribute')
                AND superseded_at IS NULL AND read_visible AND NOT read_quarantined""",
            (p,),
        ):
            vals = z["vals"] or []
            if isinstance(vals, str):
                vals = json.loads(vals)
            scopes[k].update(vals)
    for entry in entries.values():
        for d in entry["relations"].values():
            for k, dim in d["source_proof"]["adjudicated_applicability"].items():
                scopes[k].update(dim["values"])
    contexts = prod(max(1, len(vs_)) for vs_ in scopes.values())
    print("validation contexts", contexts, flush=True)
    for batch in shrinking_batches(entries):
        dec = {i: d for e in batch for i, d in e["relations"].items()}
        group = list(m["table"]["load_groups"](r, dict(groups=batch)))
        if len(group) != len(batch):
            raise RuntimeError("missing_source")
        with (nullcontext() if in_transaction else preflight_snapshot(r)):
            if not in_transaction:
                guard(r)
            elif paused() or r.current_ontology_id(p) != v["id"]:
                raise RuntimeError("joint_release_changed")
            with scope_budget(contexts):
                plan, adopted, reasons = m["prepare"](r, v, group)
            print(
                "plan", len(dec), len(adopted.get("relations", {})), reasons, flush=True
            )
            for i in dec.keys() - adopted.get("relations", {}).keys():
                held[i] = "business_review"
                del entries[dec[i]["document_version_id"]]["relations"][i]
            if not plan:
                return
            prior = existing_targets(plan["actions"], adopted["relations"])
            if prior:
                for cid in prior:
                    held[cid] = "existing_edge_review"
                    del entries[dec[cid]["document_version_id"]]["relations"][cid]
                continue
            try:
                edges = validate_actions(plan["actions"], adopted, dec)
            except ValueError as exc:
                if str(exc) != "shared_edge_evidence":
                    raise
                # Keep different conditions separate. Rebuild without the entire
                # ambiguous group, never edit a formal plan in place.
                grouped = collections.defaultdict(list)
                for action in plan["actions"]:
                    if action["kind"] == "assertion_accept" and action["assertion"]["id"] in dec:
                        grouped[action["canonical_record_id"]].append(action["assertion"]["id"])
                for ids in grouped.values():
                    if len(ids) > 1:
                        for cid in ids:
                            held[cid] = "shared_edge_evidence"
                            del entries[dec[cid]["document_version_id"]]["relations"][cid]
                continue
            blocked = conflicts(r._db, p, edges)
            if blocked:
                for i in blocked:
                    held[i] = "overlapping_edge"
                    del entries[dec[i]["document_version_id"]]["relations"][i]
                continue
            rows = {
                a["record"]["id"]: a["record"]
                for a in plan["actions"]
                if a["kind"] == "record_put"
            }
            scopes_by_record = collections.defaultdict(lambda: collections.defaultdict(set))
            changed = set()
            for i, ends in adopted["relations"].items():
                g, x, iri = full[i]
                for side, rid in zip(("subject", "object"), ends):
                    if x[side + "_record"]:
                        if rid != x[side + "_record"]:
                            raise ValueError("endpoint_changed")
                    else:
                        if rid != adopted["entity_assertions"][x[side + "_id"]]:
                            raise ValueError("identity_changed")
                        z = rows.get(rid) or r.get_record(p, rid)
                        entity_type = str(o.resolve(x[side + "_type"], o.classes))
                        if not matches_reviewed_entity(g, x[side], entity_type, z):
                            changed.add(i)
                        else:
                            scopes_by_record[rid][digest(g["scope"])].add(i)
            for claims_by_scope in scopes_by_record.values():
                if len(claims_by_scope) > 1:
                    changed.update(*claims_by_scope.values())
            if changed:
                # Drop only the conflicting inputs, then rebuild the complete plan.
                for i in changed:
                    held[i] = "identity_or_scope_review"
                    del entries[dec[i]["document_version_id"]]["relations"][i]
                continue
            return plan, edges, adopted


def inspect_targets(r, ids, expected):
    status = r.get_assertions(p, ids)
    if not status:
        return {}
    active = {
        i: z["canonical_record_id"]
        for i, z in status.items()
        if z["status"] == "accepted"
    }
    if active:
        actual = {
            z["id"]: z
            for z in r._db.execute(
                """SELECT id,read_subject_id s,read_object_id o,read_type t
             FROM record_versions WHERE project_id=? AND id=ANY(?::text[]) AND superseded_at IS NULL AND read_visible
             AND NOT read_quarantined AND read_kind='relation'""",
                (p, list(set(active.values()))),
            )
        }
        for i, rid in active.items():
            z = actual.get(rid)
            if not z or [rid, z["s"], z["o"], z["t"]] != expected[i]:
                raise RuntimeError("edge_mismatch")
    return {i: x["status"] for i, x in status.items()}


def release_progress(r, edges):
    ids = sorted({row["id"] for row in edges.values()})
    existing = r._db.execute(
        "SELECT DISTINCT id FROM record_versions WHERE project_id=? AND id=ANY(?::text[]) "
        "AND superseded_at IS NULL", (p, ids)
    ) if ids else ()
    return publication_progress(edges, (row["id"] for row in existing))


def one_time_approval():
    approved = json.loads(read(folder / "reviewed-one-time-v31.json"))
    if digest(approved) != "f93301f1dfc23538884b6398635af6e1224b5acc21476467064e9131e4298234":
        raise ValueError("单次审核清单已变化")
    return approved


def settle(apply, *, eligible=None, one_time=False):
    approval = one_time_approval() if one_time else None
    if approval:
        batch_minimum(p, release, eligible, approval)
    with exclusive(h.wave / "writer"), closing(h.repo()) as r:
        r._db.execute("SET jit=off")
        r._db.execute("SET statement_timeout='240s'")
        r._db.execute("SET lock_timeout='20s'")
        guard(r)
        if not apply:
            r._db.execute("SET default_transaction_read_only=on")
        for path in folder.glob("batch-*.json"):
            old = json.loads(read(path))
            if old["pin"]["release"] not in lineage or old["pin"]["project"] != p:
                raise RuntimeError("bad_pin")
            if old["state"] == "verified":
                current = inspect_targets(r, old["ids"], old["pin"]["edges"])
                if set(current) != set(old["ids"]) or set(current.values()) != {
                    "accepted"
                }:
                    raise RuntimeError("receipt_mismatch")
                continue
            state = inspect_targets(r, old["ids"], old["pin"]["edges"])
            if len(state) != len(old["ids"]):
                raise RuntimeError("missing_claim")
            if set(state.values()) == {"accepted"}:
                save(path, dict(old, state="verified", accepted=old["ids"]))
            elif set(state.values()) != {"pending"}:
                raise RuntimeError("unexpected_partial_commit")
        scope = frozen()
        if eligible is not None:
            scope = {i:scope[i] for i in eligible}
        v, o, cases, full, order, held = inventory(r, scope)
        definitions, selected = joint_candidates(r, v, o, cases, order)
        entries = screen(r, cases, full, order, held, new_labels=selected)
        answered = {
            i: result(cases[i][1]) for i in order if held.get(i) in ("new", "remap")
        }
        proposals = bundle({i: c[0] for i, c in cases.items()}, answered)
        save(
            folder / ("preflight-proposals.json" if eligible is not None else "proposals.json"),
            dict(
                project=p,
                release=release,
                groups=proposals,
                remap={
                    i: x["iri"] for i, x in answered.items() if x["action"] == "remap"
                },
            ),
        )
        print(
            "screened",
            sum(len(e["relations"]) for e in entries.values()),
            collections.Counter(held.values()),
            flush=True,
        )
        proposed = used_definitions(definitions, selected, (i for e in entries.values() for i in e["relations"]))
        preview = v
        if proposed:
            turtle, _ = vocabulary(pub, p, v, proposed, JOINT_NOTE)
            preview = dict(v, turtle=turtle)
        planned = checked_batch(r, preview, o, full, entries, held)
        status = dict(
            project=p,
            release=release,
            updated=time.time(),
            counts=dict(collections.Counter(held.values())),
            ready=[],
        )
        if planned:
            plan, edges, adopted = planned
            expected = {
                i: [z["id"], z["subject_id"], z["object_id"], z["type"]]
                for i, z in edges.items()
            }
            status["ready"] = sorted(edges)
            print(
                "ready",
                [
                    (
                        full[i][1]["subject"],
                        edges[i]["type"].split(":")[-1],
                        full[i][1]["object"],
                    )
                    for i in edges
                ][:25],
                flush=True,
            )
        if sum(status["counts"].values()) + len(status["ready"]) != len(scope):
            raise RuntimeError("incomplete_queue")
        progress = release_progress(r, edges if planned else {})
        status.update(progress)
        print("staged", status["staged_edges"], "remaining", status["remaining"], flush=True)
        status["preflight_rows"] = len(scope)
        used = used_definitions(definitions, selected, status["ready"])
        status["joint_definition_count"] = len(used)
        status["new_type_edges"] = len({edges[i]["id"] for i in status["ready"] if i in selected})
        status["existing_type_edges"] = status["staged_edges"] - status["new_type_edges"]
        print("joint preview",len(used),status["new_type_edges"],status["existing_type_edges"],flush=True)
        save(folder / "dispositions.json", dict(project=p, release=release, held=held))
        save(folder / "screen.json", status)
        if not planned or not apply or (not status["can_write"] and not approval):
            return
        if proposed:
            if not used:
                return
            return publish_joint(r, v, full, entries, used, expected, progress, approval)
        if approval:
            raise RuntimeError("单次联合发布须包含实际使用的新定义")

        def commit(ids):
            if set(ids) != set(edges):
                raise RuntimeError("changed_batch")
            with r._project_snapshot_write(p, serializable=True):
                r._db.execute(
                    "SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE",
                    (p,),
                ).fetchone()
                guard(r)
                if r._db.execute(
                    "SELECT 1 FROM ingest_batches WHERE project_id=? AND status IN ('running','queued') LIMIT 1",
                    (p,),
                ).fetchone():
                    raise RuntimeError("ingest_active")
                if conflicts(r._db, p, edges):
                    raise RuntimeError("edge_conflict")
                if release_progress(r, edges) != progress:
                    raise RuntimeError("new_edge_count_changed")
                for doc, ver in {
                    (full[i][1]["document_id"], full[i][0]["current"]) for i in ids
                }:
                    if r.get_record(p, doc)["version_id"] != ver:
                        raise RuntimeError("source_changed")
                r.execute_formal_write(plan)
                if set(inspect_targets(r, ids, expected).values()) != {"accepted"}:
                    raise RuntimeError("write_mismatch")
                entities = adopted["entity_assertions"]
                if entities:
                    after = r.get_assertions(p, list(entities))
                    if any(
                        after[i]["status"] != "accepted"
                        or after[i]["canonical_record_id"] != rid
                        for i, rid in entities.items()
                    ):
                        raise RuntimeError("entity_mismatch")

        pin = dict(project=p, release=release, edges=expected, minimum_edges=MINIMUM_NEW_EDGES)
        reconcile(
            folder / ("batch-" + digest(pin) + ".json"),
            pin,
            sorted(edges),
            lambda ids: inspect_targets(r, ids, expected),
            commit,
            paused=paused,
        )
        if (
            json.loads(read(folder / ("batch-" + digest(pin) + ".json")))["state"]
            == "verified"
        ):
            from scripts.history_semantic import committed_status
            committed_status(status, edges, len(adopted["entity_assertions"]))
            status["distinct_edges"] = status["staged_edges"]
            status.update(publication_progress({}))
            save(folder / "screen.json", status)
            print("verified", len(edges), len(adopted["entity_assertions"]), flush=True)


def checked_batch(r, v, o, full, entries, held):
    """Retry read-only planning on smaller sets. Never split a write transaction."""
    ids = [i for entry in entries.values() for i in entry["relations"]]
    previous = folder / "screen.json"
    if previous.exists():
        last = json.loads(read(previous))
        if last.get("project") == p and last.get("release") == release:
            prior = set(last.get("ready", ()))
            docs = {full[i][1]["document_version_id"] for i in ids if i in prior}
            ids.sort(key=lambda i: (i not in prior, full[i][1]["document_version_id"] not in docs))

    def attempt(keys):
        chosen = set(keys)
        subset = {k: {**e, "relations": selected} for k, e in entries.items()
                  if (selected := {i:d for i,d in e["relations"].items() if i in chosen})}
        reasons = {}
        print("preflight candidates", len(keys), "of", len(ids), flush=True)
        plan = identity_checked_batch(r, v, o, full, subset, reasons)
        return plan, chosen, reasons

    result = bounded_scope_plan(ids, attempt)
    plan, chosen, reasons = result or (None, set(), {})
    held.update(reasons)
    for cid in set(ids) - chosen:
        held[cid] = "scope_deferred"
    return plan


def identity_checked_batch(r, v, o, full, entries, held):
    try:
        return plan_batch(r, v, o, full, entries, held)
    except ValueError as exc:
        if str(exc) != "identity_changed":
            raise
    ids = [i for entry in entries.values() for i in entry["relations"]]

    def subset(keys):
        wanted = set(keys)
        return {k: {**e, "relations": selected} for k, e in entries.items()
                if (selected := {i: d for i, d in e["relations"].items() if i in wanted})}

    def probe(keys):
        plan_batch(r, v, o, full, subset(keys), {})
        return keys

    keep = isolate_failed(ids, probe)
    for cid in set(ids) - set(keep):
        held[cid] = "identity_or_scope_review"
    try:
        return plan_batch(r, v, o, full, subset(keep), held)
    except ValueError as exc:
        if str(exc) != "identity_changed":
            raise
        for cid in keep:
            held[cid] = "joint_conflict"


def recover_joint(r):
    """Repair the local receipt after a committed transaction or a lost reply."""
    global release, lineage
    path = folder / ("joint-" + release + ".json")
    if not path.exists():
        return False
    item = json.loads(read(path))
    if item["base"] != release or item["project"] != p:
        raise RuntimeError("joint_receipt_scope")
    actual = r.current_ontology_id(p)
    if actual == release:
        return False
    row = r._db.execute(
        "SELECT published_ontology_id FROM ontology_drafts WHERE project_id=? AND id=? "
        "AND base_ontology_id=? AND status='accepted'", (p, item["draft"], release)
    ).fetchone()
    if not row or row["published_ontology_id"] != actual:
        raise RuntimeError("joint_release_changed")
    expected = item["edges"]
    approval = one_time_approval() if item.get("one_time") else None
    confirm_joint(expected, expected, batch_minimum(p, release, expected, approval))
    state = inspect_targets(r, list(expected), expected)
    if set(state) != set(expected) or set(state.values()) != {"accepted"}:
        raise RuntimeError("joint_edge_receipt_mismatch")
    version = r.get_ontology(p, actual)["version"]
    prior = json.loads(read(lineage_file)) if lineage_file.exists() else []
    prior.append(dict(project=p, base=release, draft=item["draft"], release=actual,
                      version=version, distinct_edges=len({z[0] for z in expected.values()})))
    lineage = approved_lineage(p, baseline, prior)
    save(lineage_file, prior)
    release = actual
    _inherited.clear()
    print("joint release verified", version, prior[-1]["distinct_edges"], flush=True)
    return True


def publish_joint(r, base, full, entries, definitions, expected, progress, approval=None):
    """The historical draft, approvals and exact formal plan share a transaction."""
    from types import SimpleNamespace
    minimum = batch_minimum(p, release, expected, approval)
    confirm_joint(expected, expected, minimum)
    if (progress["staged_edges"] != len({edge[0] for edge in expected.values()})
            or progress["staged_edges"] < minimum or not definitions or not set(expected) <= set(frozen())):
        raise ValueError("联合发布范围或数量不符")
    groups = [{**entry, "relations": subset} for entry in entries.values()
              if (subset := {i:d for i,d in entry["relations"].items() if i in expected})]
    turtle, command = vocabulary(pub, p, base, definitions, JOINT_NOTE)
    token = digest([p, release, expected, definitions])
    examples = []
    for label in sorted(definitions):
        iri = pub.generated_term_iri(p, label)
        group = next(e for e in groups if any(d["relation_iri"] == iri for d in e["relations"].values()))
        rows = {i:d for i,d in group["relations"].items() if d["relation_iri"] == iri}
        examples.append((SimpleNamespace(batch=group["batch"],version=group["document_version_id"]),
                         iri, None, rows, {}))
    module = runpy.run_path(str(h.root / "adopt-platform-history-model-w1-20261214.py"))
    adapter = module["table"]["v16"]
    admission = adapter["admission"]
    actor = admission.actor_name()
    with scope_budget(16384), r._project_snapshot_write(p, serializable=True):
        r._db.execute("SET LOCAL statement_timeout='900s'")
        r._db.execute("SET LOCAL idle_in_transaction_session_timeout='30min'")
        r._db.execute("SELECT projection_seq FROM project_projection_sequences WHERE project_id=? FOR UPDATE",
                      (p,)).fetchone()
        guard(r)
        if r._db.execute("SELECT 1 FROM ingest_batches WHERE project_id=? AND status IN ('running','queued') LIMIT 1",
                         (p,)).fetchone():
            raise RuntimeError("ingest_active")
        for doc, version in {(full[i][1]["document_id"], full[i][0]["current"]) for i in expected}:
            if r.get_record(p, doc)["version_id"] != version:
                raise RuntimeError("source_changed")
        drafts = admission.publication.support.ScopedOntologyDrafts(r, publisher=r)
        context = dict(batch_ids=sorted({case.batch for case,*_ in examples}),
                       examples=[dict(document_version_id=case.version, assertion_ids=sorted(rows)[:3])
                                 for case, _, _, rows, _ in examples])
        atoms = additive_commands(command, {x[1] for x in examples})
        draft = drafts.create(p, base["id"], "manual", "历史关系联合发布 " + token[:16],
                              actor, summary=JOINT_NOTE, source_context=context)
        print("compiling reviewed additions",len(atoms),flush=True)
        compiled = drafts._compile_intake_commands(p,draft,atoms,pub.Ontology(base["turtle"]))
        print("validated additions",len(compiled),flush=True)
        drafts.store.append_operations(p, draft["id"], compiled)
        drafts._cas(p, draft["id"], draft["revision"], dict(
            validation_report=None, validation_fingerprint=None, validated_at=None, submitted_at=None))
        draft = drafts.get(p, draft["id"])
        print("compiled joint draft",len(draft["operations"]),flush=True)
        if ({x["target_iri"] for x in draft["operations"]} != {x[1] for x in examples}
                or set(pub.Ontology(draft["turtle"]).graph) != set(pub.Ontology(turtle).graph)):
            raise ValueError("历史草案与核对清单不符")
        draft = drafts.submit(p, draft["id"], draft["revision"])
        print("submitted joint draft", draft["id"], len(definitions), flush=True)
        result = drafts.batch_approve(p, draft["id"], **admission.guard(draft, release),
                                      actor=actor, include_high_risk=True)
        if result["batch"]["skipped"] or not result["batch"]["approved"]:
            raise ValueError("联合草案存在需复核的操作")
        draft = result["draft"]
        print("approved joint operations", result["batch"]["approved"], flush=True)
        save(folder / ("joint-" + release + ".json"),
             dict(project=p, base=release, draft=draft["id"], edges=expected, token=token,
                  one_time=bool(approval)))
        published = drafts.publish(p, draft["id"], **admission.guard(draft, release),
                                   actor=actor, idempotency_key="history-joint:" + token, note=JOINT_NOTE)
        if set(pub.Ontology(published["turtle"]).graph) != set(pub.Ontology(turtle).graph):
            raise RuntimeError("joint_ontology_mismatch")
        plan = plan_batch(r, published, pub.Ontology(turtle), full,
                          {g["document_version_id"]:g for g in groups}, {}, in_transaction=True)
        if not plan:
            raise RuntimeError("joint_plan_empty")
        write, edges, adopted = plan
        actual = {i:[z["id"], z["subject_id"], z["object_id"], z["type"]] for i,z in edges.items()}
        confirm_joint(expected, actual, minimum)
        if release_progress(r, edges) != progress or paused():
            raise RuntimeError("joint_count_changed_or_paused")
        r.execute_formal_write(write)
        if set(inspect_targets(r, list(expected), expected).values()) != {"accepted"}:
            raise RuntimeError("joint_write_mismatch")
        entities = adopted["entity_assertions"]
        if entities:
            after = r.get_assertions(p, list(entities))
            if any(after[i]["status"] != "accepted" or after[i]["canonical_record_id"] != rid
                   for i, rid in entities.items()):
                raise RuntimeError("joint_entity_mismatch")
    if not recover_joint(r):
        raise RuntimeError("joint_release_not_visible")
    return True


def main():
    parser = argparse.ArgumentParser(description="指定历史队列语义复核和正式入图")
    parser.add_argument("mode", choices=["status", "review", "preview", "apply", "run"])
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--workers", type=int, default=REVIEW_WORKERS)
    parser.add_argument("--batch-size", type=int, default=192)
    args = parser.parse_args()
    if args.limit is None:
        args.limit = len(frozen())
    if not 1 <= args.workers <= REVIEW_WORKERS or not 1 <= args.batch_size <= 1425:
        parser.error(f"审核并发为 1–{REVIEW_WORKERS} 且不超过内网模型额度，结算大小为 1–1425")
    if args.limit < 1:
        parser.error("limit 必须为正整数")
    if args.mode == "status":
        try:
            with exclusive(folder / "worker"):
                active = False
        except OSError:
            active = True
        print(dict(running=active, paused=paused(), release=release, queue=len(frozen()),
                   minimum_edges=MINIMUM_NEW_EDGES))
        for name in ("progress", "staging", "screen"):
            path = folder / (name + ".json")
            if path.exists():
                snapshot = json.loads(read(path))
                if snapshot.get("release") != release:
                    continue
                if name == "screen" and "minimum_edges" not in snapshot:
                    continue
                snapshot.pop("candidates", None)
                snapshot.pop("ready", None)
                print(name, json.dumps(snapshot, ensure_ascii=False))
        return
    if ROOT != Path.cwd():
        raise SystemExit("请在服务仓库目录运行")
    # A second group of eight slots is shared with the isolated-entity job.
    extra_slots = (exclusive(folder / "shared-extra-eight")
                   if args.mode in ("review", "run") and args.workers > 8 else nullcontext())
    with exclusive(folder / "worker"), extra_slots:
        if args.mode in ("run", "apply"):
            with exclusive(h.wave / "writer"), closing(h.repo()) as r:
                recover_joint(r)
        if args.mode in ("apply", "preview"):
            retry_transient(lambda: settle(args.mode == "apply"), time.sleep, paused)
        else:
            if args.mode == "run" and any(json.loads(read(path))["state"] != "verified"
                                           for path in folder.glob("batch-*.json")):
                # Settle recovered decisions before issuing the next model request.
                retry_transient(lambda: settle(True), time.sleep, paused)
            while not paused():
                try:
                    retry_transient(
                        lambda: review(args.limit, apply=args.mode == "run", workers=args.workers,
                                       batch_size=args.batch_size), time.sleep, paused
                    )
                    break
                except ReleaseAdvanced:
                    continue


if __name__ == "__main__":
    main()
