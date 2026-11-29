"""Bounded current-fact core, recall, grounded links and explicit Markdown export."""
from __future__ import annotations

import math
import uuid

from .auto_core import REPLY_LENGTH_POLICY, latest_reply_length_on, reply_length
from .journal import _evidence_source_on, evidence_for_claim, query_journal
from .store import NotFoundError, PersonalMemoryStore, utcnow_iso
from .text_norm import query_terms, tokenize
from .types import Actor
from .validation import ValidationError


def current_claims_on(store, conn, tenant, *, include_auto_core=True):
    """All authorized current facts, not an arbitrary recent-500 window."""
    now = utcnow_iso()
    rows = conn.execute("""SELECT c.id AS claim_id,c.claim_kind,v.* FROM memory_claims c
        JOIN memory_claim_versions v ON v.claim_id=c.id AND v.tenant_id=c.tenant_id
        WHERE c.tenant_id=? AND c.deleted_at IS NULL AND v.state='confirmed'
        AND v.sensitivity<>'restricted' AND (v.expires_at IS NULL OR v.expires_at>?)
        AND (v.valid_from IS NULL OR v.valid_from<=?) AND (v.valid_to IS NULL OR v.valid_to>?)
        AND v.version=(SELECT MAX(x.version) FROM memory_claim_versions x WHERE x.claim_id=c.id)
        ORDER BY v.created_at DESC,c.id""", (tenant, now, now, now)).fetchall()
    out, automatic = [], []
    principal = conn.execute("SELECT platform FROM memory_principals WHERE id=?", (tenant,)).fetchone()
    for row in rows:
        if not store._claim_current_visible_on(conn,tenant,row['claim_id'],row['version']):
            continue
        is_auto = row["change_reason"] == REPLY_LENGTH_POLICY
        if is_auto and principal and principal['platform'] == 'bb':
            # A separately verified owner authorization can make this exact
            # legacy version current; the original protocol flag cannot.
            allowed=getattr(store._authorization_read_scope,'allowed',None)
            if not (allowed is not None and (row['claim_id'],row['version']) in allowed and conn.execute(
                    'SELECT 1 FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=? AND claim_version=? AND active=1',
                    (tenant,row['claim_id'],row['version'])).fetchone()):
                continue
            is_auto = False
        if is_auto and not include_auto_core:
            continue
        content, _ = store._decrypt_claim_fields(conn, tenant_id=tenant, claim_id=row["claim_id"], version_row=row)
        evidence = [dict(r) for r in conn.execute("SELECT source_id,source_version,span_start,span_end FROM memory_evidence WHERE tenant_id=? AND claim_id=? AND claim_version=?", (tenant, row["claim_id"], row["version"]))]
        item = {"claim_id": row["claim_id"], "version": row["version"], "claim_kind": row["claim_kind"],
                "state": "confirmed", "content": content.decode("utf-8"), "created_at": row["created_at"],
                "evidence": evidence}
        (automatic if is_auto else out).append(item)
    if out or not automatic:
        # Confirmed free-form facts have no typed conflict boundary.
        return out
    latest = latest_reply_length_on(store, conn, tenant)
    if latest is None or latest[1] is None:
        return out
    for item in automatic:
        if reply_length(item["content"]) != latest[1] or len(item["evidence"]) != 1:
            continue
        proof = item["evidence"][0]
        try:
            event, quote = _evidence_source_on(
                store, conn, tenant, proof["source_id"], proof["source_version"],
                proof["span_start"], proof["span_end"], require_unredacted=True,
            )
        except (NotFoundError, ValidationError):
            continue
        if (event.get("whole_owner_turn") and event["occurred_at"] == latest[0] and event["role"] == "user"
                and event["origin"] == "direct" and not event["attachments"]
                and quote == event["text"] == item["content"]):
            return [item]
    return []


def _claim_snapshot(actor, store):
    provided={'items':[],'warnings':[]}
    provider=getattr(store,'_preference_provider',None)
    if actor.platform == 'bb' and provider is not None:
        provided=provider(actor)
    with store._tx() as conn:
        claims=current_claims_on(store, conn, store._ensure_principal_on(conn, actor))
    return claims + provided['items'], provided['warnings']


def _claims(actor, store):
    return _claim_snapshot(actor,store)[0]


def _core_from_claims(claims, char_budget, warnings):
    items, lines = [], []
    for item in claims:
        line = "- " + item["content"].replace("\n", " ")
        if len("\n".join(lines + [line])) <= char_budget:
            items.append(item)
            lines.append(line)
    text = "\n".join(lines)
    result={"text": text, "items": items, "chars_used": len(text)}
    if warnings:
        result['warnings']=warnings
    return result


def build_core(actor: Actor, *, store: PersonalMemoryStore, char_budget: int = 1200) -> dict:
    if type(char_budget) is not int or not 0 <= char_budget <= 12000:
        raise ValidationError("char_budget: 0..12000 required")
    claims,warnings=_claim_snapshot(actor,store)
    return _core_from_claims(claims,char_budget,warnings)


def _score(query, text):
    terms = query_terms(query)
    if not terms:
        return 0.0
    stems = {t.stem for t in tokenize(text)}
    lower = text.casefold().replace("ё", "е")
    return sum(t.raw in lower or t.stem in stems for t in terms) / len(terms)


def link_memories(actor: Actor, *, from_claim_id: str, to_claim_id: str, relation: str,
                  source_id: str, source_version: int, start: int, end: int, store: PersonalMemoryStore) -> dict:
    """Host proposal for a grounded typed link; names alone never merge entities."""
    if relation not in {"related_to", "depends_on", "same_entity"} or from_claim_id == to_claim_id:
        raise ValidationError("relation: invalid")
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        current = {c["claim_id"]: c for c in current_claims_on(store, conn, tenant)}
        if from_claim_id not in current or to_claim_id not in current:
            raise NotFoundError("Claim not found")
        event, quote = _evidence_source_on(store, conn, tenant, source_id, source_version, start, end)
        if event["role"] != "user" or event["origin"] != "direct":
            raise ValidationError("relation: direct owner evidence required")
        if any(current[c]["content"] not in quote for c in (from_claim_id, to_claim_id)):
            raise ValidationError("relation: both exact facts must occur in evidence")
        identity = str(uuid.uuid4())
        conn.execute("INSERT INTO memory_relations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (identity, tenant,
            from_claim_id, current[from_claim_id]["version"], to_claim_id, current[to_claim_id]["version"], relation,
            source_id, source_version, start, end))
        return {"relation_id": identity, "relation": relation}


def _neighbors(actor, store, seeds, current, max_nodes):
    selected = []
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        for row in conn.execute("SELECT * FROM memory_relations WHERE tenant_id=? ORDER BY id", (tenant,)):
            a, b = row["from_claim_id"], row["to_claim_id"]
            if a not in current or b not in current or current[a]["version"] != row["from_version"] or current[b]["version"] != row["to_version"]:
                continue
            if a not in seeds and b not in seeds:
                continue
            try:
                _evidence_source_on(store, conn, tenant, row["source_id"], row["source_version"], row["span_start"], row["span_end"])
            except NotFoundError:
                continue
            for identity in (a, b):
                if identity not in seeds and identity not in selected:
                    selected.append(identity)
                    if len(selected) >= max_nodes:
                        return selected
    return selected


def recall(actor: Actor, *, query: str, store: PersonalMemoryStore, token_budget: int = 4000,
           limit: int = 20, include_journal: bool = False) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValidationError("query: nonempty string up to 2000 characters required")
    if type(token_budget) is not int or not 1 <= token_budget <= 32000 or type(limit) is not int or not 1 <= limit <= 500:
        raise ValidationError("recall budget: out of range")
    claims,warnings = _claim_snapshot(actor,store)
    # Rank virtual preferences against their current, independently verified
    # source statements as well as their display text.  The source text is
    # used only for scoring and is never included in the returned item.
    support_scores = {}
    if actor.platform == 'bb' and any(item.get('virtual_policy') for item in claims):
        allowed = []
        with store._tx() as conn:
            tenant=store._ensure_principal_on(conn,actor)
            for item in claims:
                if not item.get('virtual_policy'):
                    allowed.append(item);continue
                evidence=item.get('evidence')
                if not isinstance(evidence,list) or not evidence:
                    warnings.append('Preference support changed; retry.');continue
                scores=[]
                try:
                    for proof in evidence:
                        event,quote=_evidence_source_on(store,conn,tenant,proof['source_id'],proof['source_version'],
                            proof['start'],proof['end'],require_unredacted=True)
                        if event['role']!='user' or event['origin']!='direct' or quote!=event['text']:
                            raise ValidationError('preference support changed')
                        scores.append(_score(query,quote))
                except (NotFoundError,ValidationError,KeyError,TypeError):
                    warnings.append('Preference support changed; retry.');continue
                support_scores[item['claim_id']]=max(scores,default=0.0)
                allowed.append(item)
        claims=allowed
    core = _core_from_claims(claims,min(1200,token_budget * 4),warnings)
    used = math.ceil(len(core["text"]) / 4)
    current = {c["claim_id"]: c for c in claims}
    ranked = sorted(((max(_score(query, c["content"]),support_scores.get(c['claim_id'],0.0)), c)
                     for c in current.values()), key=lambda pair: (-pair[0], pair[1]["claim_id"]))
    candidates = [{**c, "layer": "claim", "score": score} for score, c in ranked if score > 0]
    seeds = {c["claim_id"] for c in candidates[:3]}
    for cid in _neighbors(actor, store, seeds, current, 5):
        if cid not in {c["claim_id"] for c in candidates}:
            candidates.append({**current[cid], "layer": "related_claim", "score": 0.0})
    from .consolidation import valid_projections
    for projection in valid_projections(actor, store=store):
        score = _score(query, projection["text"])
        if score:
            candidates.append({"layer": "summary", "content": projection["text"], "score": score,
                               "period": projection["period"], "start": projection["start"], "evidence": projection["evidence"]})
    if include_journal:
        # Explicit bounded original opening; excludes assistant/forwarded text
        # from owner-fact retrieval. Today is searchable before consolidation.
        page = query_journal(actor, store=store, limit=500, query=query, include_text=True)
        for event in page["items"]:
            if event["role"] == "user" and event["origin"] == "direct":
                if actor.platform == 'bb':
                    verifier=getattr(store,'_journal_owner_verifier',None)
                    if verifier is None or not verifier(actor,event['source_id'],event['version']):
                        continue
                pos = event["text"].casefold().find(query.casefold())
                start = max(0, pos - 200)
                excerpt = event["text"][start:start + 800]
                candidates.append({"layer": "journal", "content": excerpt, "source_id": event["source_id"],
                                   "source_version": event["version"], "start": start, "end": start + len(excerpt), "score": 1.0})
    items = []
    for item in candidates:
        tokens = max(1, math.ceil(len(item["content"]) / 4))
        if len(items) >= limit:
            break
        if used + tokens <= token_budget:
            items.append(item)
            used += tokens
    return {"core": core, "items": items, "budgets": {"token_limit": token_budget, "tokens_estimated": used, "record_limit": limit, "records_used": len(items), "truncated": len(items) < len(candidates)}}


def export_markdown(actor: Actor, *, store: PersonalMemoryStore) -> str:
    """Explicit owner projection; returns text without writing or publishing it."""
    from .consolidation import valid_projections
    lines = ["# Personal memory", "", "## Current facts", ""]
    claims,warnings = _claim_snapshot(actor,store)
    for claim in claims:
        lines += [f"### {claim['claim_id']}", "", "> " + claim["content"].replace("\n", "\n> "), ""]
        evidence_items=claim['evidence'] if claim.get('virtual_policy') else evidence_for_claim(actor, claim["claim_id"], store=store)
        for evidence in evidence_items:
            lines.append(f"Source: [[{evidence['source_id']}]] v{evidence['source_version']}, characters {evidence['start']}:{evidence['end']}, {evidence['occurred_at']}")
        lines.append("")
    lines += ["## Period summaries", ""]
    for projection in valid_projections(actor, store=store):
        lines += [f"### {projection['period']} {projection['start']} ({projection['timezone']})", "", "> " + projection["text"].replace("\n", "\n> "), ""]
    for warning in warnings:
        lines += [f"> {warning}", ""]
    return "\n".join(lines)
