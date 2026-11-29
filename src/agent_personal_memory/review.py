"""Bilingual candidate-review flows over authorized personal-memory APIs.

Delete previews route through the standalone confirm-gate in
``confirmation.py`` (explicit ``SessionBinding`` + host-provided ``send``)."""

from __future__ import annotations

from .lifecycle import MemoryState
from .locale import (
    format_candidate_list_heading,
    format_claim_summary,
    format_mutation_confirmation,
    normalize_language,
)
from .mutations import _register_actor_source
from .confirmation import SessionBinding, create_delete_preview, reject_legacy_confirm
from .query import get_authorized_claim, query_claims, _claim_metadata
from .store import PersonalMemoryStore, utcnow_iso, _LEGACY_UNPROVEN_AUTO
from .types import Actor
from .validation import ValidationError, validate_list_limit


def _memory(store: PersonalMemoryStore | None) -> PersonalMemoryStore:
    return store if store is not None else PersonalMemoryStore()


def _require_claim_id(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("claim_id: must be a non-empty string")
    return value


def _require_candidate(
    actor: Actor,
    claim_id: str,
    *,
    store: PersonalMemoryStore,
) -> dict[str, object]:
    row = get_authorized_claim(actor, claim_id, store=store, _legacy_review=True)
    if str(row.get("state")) != MemoryState.CANDIDATE.value:
        raise ValidationError("claim: not a candidate")
    return row


def list_candidate_memories(
    actor: Actor,
    *,
    language: object = "en",
    include_content: bool = False,
    limit: object = 50,
    store: PersonalMemoryStore | None = None,
) -> dict[str, object]:
    lang = normalize_language(language)
    lim = validate_list_limit(limit)
    memory = _memory(store)
    rows = query_claims(
        actor,
        states=[MemoryState.CANDIDATE.value],
        include_content=bool(include_content),
        limit=lim,
        store=memory,
    )
    if actor.platform == 'bb':
        # Keep unproven legacy versions reviewable without presenting them as
        # current facts or rewriting their persisted history.
        with memory._tx() as conn:
            tenant = memory._ensure_principal_on(conn,actor)
            legacy = conn.execute('''SELECT c.id AS claim_id,c.claim_kind,v.*,v.id AS claim_version_id
                FROM memory_claims c JOIN memory_claim_versions v ON v.tenant_id=c.tenant_id AND v.claim_id=c.id
                WHERE c.tenant_id=? AND c.deleted_at IS NULL AND v.sensitivity<>'restricted'
                AND (v.expires_at IS NULL OR v.expires_at>?)
                AND v.version=(SELECT MAX(x.version) FROM memory_claim_versions x WHERE x.claim_id=c.id)
                AND NOT EXISTS (SELECT 1 FROM memory_claim_authorizations a WHERE a.tenant_id=c.tenant_id AND a.claim_id=c.id)
                AND '''+_LEGACY_UNPROVEN_AUTO+' ORDER BY v.created_at DESC,c.id LIMIT ?', (tenant,utcnow_iso(),lim)).fetchall()
            for row in legacy:
                item = _claim_metadata(row)
                item['state'] = MemoryState.CANDIDATE.value
                item['legacy_unverified'] = True
                unavailable = not memory._legacy_original_available_on(conn,tenant,row['claim_id'],row['version'])
                if unavailable:
                    item['original_unavailable'] = True
                if include_content and not unavailable:
                    item['content'],item['explanation'] = memory._decrypt_claim_fields(
                        conn,tenant_id=tenant,claim_id=row['claim_id'],version_row=row)
                rows.append(item)
        rows.sort(key=lambda item: item['created_at'],reverse=True)
        rows = rows[:lim]
    items: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        item["summary"] = format_claim_summary(
            row,
            language=lang,
            include_content=bool(include_content),
        )
        items.append(item)
    return {
        "language": lang,
        "heading": format_candidate_list_heading(lang),
        "count": len(items),
        "items": items,
    }


def confirm_candidate_memory(
    actor: Actor,
    claim_id: object,
    *,
    language: object = "en",
    store: PersonalMemoryStore,
) -> dict[str, object]:
    lang = normalize_language(language)
    memory = store
    claim = _require_claim_id(claim_id)
    _require_candidate(actor, claim, store=memory)
    confirmation = _register_actor_source(
        actor,
        source_kind="user_confirmation",
        label="candidate_confirm",
        payload=claim.encode("utf-8"),
        store=memory,
    )
    confirmed = memory.confirm_claim(
        actor,
        claim,
        confirmation_source_id=str(confirmation["source_id"]),
    )
    return {
        "language": lang,
        "claim_id": confirmed["claim_id"],
        "claim_version_id": confirmed["claim_version_id"],
        "version": confirmed["version"],
        "state": confirmed["state"],
        "confirmation": format_mutation_confirmation("confirm_candidate", language=lang),
    }


def reject_candidate_memory(
    actor: Actor,
    claim_id: object,
    *,
    confirm: object = False,
    language: object = "en",
    store: PersonalMemoryStore,
    session_binding: SessionBinding | None = None,
) -> dict[str, object]:
    reject_legacy_confirm(confirm)
    lang = normalize_language(language)
    memory = store
    claim = _require_claim_id(claim_id)
    _require_candidate(actor, claim, store=memory)
    return create_delete_preview(
        actor,
        action="reject_candidate_memory",
        claim_ids=[claim],
        language=lang,
        store=memory,
        session_binding=session_binding,
        require_state=MemoryState.CANDIDATE.value,
        empty_kind="do_not_remember_none",
        preview_kind="reject_candidate_preview",
    )
