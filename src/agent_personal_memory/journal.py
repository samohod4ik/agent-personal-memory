"""Opt-in host capture and exact evidence over versioned encrypted sources.

Identity and origin are supplied by the authenticated host, never by a model
schema. Source text is data; this module never interprets instructions in it.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as utc
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .crypto import derive_lookup_key, keyed_lookup_hash
from .diff_exact import ExactSequenceMatcher
from .insight_extract import insight_content_allowed, turn_has_blocked_secret
from .layered_store import encode, generation_on, invalidate_generation_on, purge_projections_on
from .lifecycle import MemoryState
from .store import ConflictError, NotFoundError, PersonalMemoryStore, utcnow_iso
from .types import Actor
from .validation import ValidationError, content_hash_for, validate_claim_kind, validate_snapshot

_NO_REMEMBER = re.compile(r"(?i)\b(?:не\s+(?:запоминай|сохраняй)|do\s+not\s+(?:remember|save)|don't\s+(?:remember|save))\b")


@dataclass(frozen=True)
class CapturePolicy:
    enabled: bool = False
    retention_days: int = 30

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.retention_days) is not int or not 1 <= self.retention_days <= 3650:
            raise ValidationError("capture policy: boolean enabled and retention_days 1..3650 required")


def zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValidationError("timezone: unknown IANA zone") from exc


def stamp(value):
    if not isinstance(value, str):
        raise ValidationError("timestamp: UTC ISO string required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("timestamp: invalid") from exc
    if parsed.tzinfo is None:
        raise ValidationError("timestamp: timezone required")
    return parsed.astimezone(utc.utc)


def _text(value, label, limit):
    if not isinstance(value, str) or not value or (limit is not None and len(value) > limit) or "\x00" in value:
        raise ValidationError(f"{label}: invalid text")
    return value


def record_turn(actor: Actor, *, event_id: str, text: str, occurred_at: str,
                timezone: str = "UTC", role: str = "user", origin: str = "direct",
                session_id: str = "", attachments: tuple[str, ...] = (),
                parent_source_id: str | None = None, parent_source_version: int | None = None,
                policy: CapturePolicy, store: PersonalMemoryStore, action_receipt: dict | None = None,
                reconcile: bool = False, whole_owner_turn: bool = False,
                expected_capture_generation: int | None = None,
                preserve_original_occurred_at: bool = False) -> dict:
    if type(reconcile) is not bool:
        raise ValidationError("reconcile: boolean required")
    if type(whole_owner_turn) is not bool or (whole_owner_turn and (role != "user" or origin != "direct")):
        raise ValidationError("whole_owner_turn: direct owner capture attestation required")
    if expected_capture_generation is not None and (type(expected_capture_generation) is not int or expected_capture_generation < 0):
        raise ValidationError("expected_capture_generation: non-negative integer required")
    if type(preserve_original_occurred_at) is not bool:
        raise ValidationError("preserve_original_occurred_at: boolean required")
    if not isinstance(policy, CapturePolicy):
        raise ValidationError("policy: CapturePolicy required")
    if not policy.enabled:
        return {"status": "skipped", "reason": "capture_disabled"}
    _text(event_id, "event_id", 512)
    _text(text, "text", None)
    semantic_text = text
    if action_receipt is not None:
        from .dreaming import validate_receipt
        action_receipt = validate_receipt(action_receipt)
        if role != "tool" or origin != "derived" or parent_source_id is None:
            raise ValidationError("receipt: derived tool with captured parent required")
        if text != encode(action_receipt).decode():
            raise ValidationError("receipt: canonical body required")
        # Host-generated opaque identifiers can contain digit runs resembling
        # payment numbers. Scan the actual receipt semantics, not that ID.
        # Summary, tool name and environment remain subject to all exclusions.
        semantic_text = encode({k: v for k, v in action_receipt.items() if k != "operation_id"}).decode()
    if _NO_REMEMBER.search(semantic_text) or turn_has_blocked_secret(semantic_text):
        return {"status": "skipped", "reason": "excluded"}
    snapshot = validate_snapshot(text.encode("utf-8"), max_bytes=None)
    if role not in {"user", "assistant", "tool"} or origin not in {"direct", "forwarded", "derived", "imported"}:
        raise ValidationError("role/origin: unknown value")
    if parent_source_id is not None or parent_source_version is not None:
        _text(parent_source_id, "parent_source_id", 128)
        if type(parent_source_version) is not int or parent_source_version < 1 or not (role == "assistant" or origin == "derived"):
            raise ValidationError("parent source: exact version and derived role/origin required")
    if not isinstance(session_id, str) or len(session_id) > 512:
        raise ValidationError("session_id: invalid")
    if not isinstance(attachments, (list, tuple)) or len(attachments) > 32:
        raise ValidationError("attachments: at most 32 references")
    for attachment in attachments:
        _text(attachment, "attachment", 512)
    zone(timezone)
    occurred = stamp(occurred_at)
    if occurred > datetime.now(utc.utc) + timedelta(seconds=60):
        raise ValidationError("occurred_at: future event")
    occurred_at = occurred.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires = (occurred + timedelta(days=policy.retention_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not reconcile and expires <= utcnow_iso():
        return {"status": "skipped", "reason": "expired"}
    metadata = {"title": "Original event", "role": role, "origin": origin, "timezone": timezone,
                "session_id": session_id, "attachments": json.dumps(list(attachments), ensure_ascii=False),
                "parent_source_id": parent_source_id or "", "parent_source_version": str(parent_source_version or "")}
    if action_receipt is not None:
        metadata["action_receipt"] = json.dumps(action_receipt, ensure_ascii=False, sort_keys=True)
    if whole_owner_turn:
        metadata["whole_owner_turn"] = "1"
    envelope = hashlib.sha256(encode([text, metadata, occurred_at, expires])).hexdigest()
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        if expected_capture_generation is not None and generation_on(conn, tenant) != expected_capture_generation:
            raise ConflictError("capture invalidated by erasure")
        event_hash = keyed_lookup_hash(derive_lookup_key(store._kek), tenant, "journal", event_id)
        row = conn.execute("SELECT * FROM memory_journal WHERE tenant_id=? AND event_hash=?", (tenant, event_hash)).fetchone()
        if row and row["redacted"]:
            return {"status": "forgotten"}
        if row:
            excluded = conn.execute("SELECT version,source_version_id,content_hash FROM memory_maintenance_exclusions WHERE tenant_id=? AND source_id=?", (tenant, row['source_id'])).fetchone()
            if excluded:
                current = store._newest_active_version(conn, tenant, row['source_id'])
                if (current is None or current['version'] != excluded['version'] or current['id'] != excluded['source_version_id']
                        or content_hash_for(snapshot) != excluded['content_hash']):
                    raise ConflictError("excluded source revision changed")
                _, _, old_metadata = store._decrypt_version(conn, tenant, row['source_id'], current)
                comparable_metadata = dict(old_metadata)
                if comparable_metadata.get('whole_owner_turn') == '1' and 'whole_owner_turn' not in metadata:
                    comparable_metadata.pop('whole_owner_turn')
                same_metadata = comparable_metadata == metadata
                if not same_metadata and role == 'assistant' and origin == 'imported' and parent_source_id is None and old_metadata.get('role') == 'assistant' and old_metadata.get('origin') == 'derived':
                    parent = conn.execute('SELECT version FROM memory_maintenance_exclusions WHERE tenant_id=? AND source_id=?',
                                          (tenant, old_metadata.get('parent_source_id'))).fetchone()
                    if parent and str(parent['version']) == old_metadata.get('parent_source_version'):
                        adjusted = {**comparable_metadata, 'origin': 'imported', 'parent_source_id': '', 'parent_source_version': ''}
                        same_metadata = adjusted == metadata
                if not same_metadata or (not preserve_original_occurred_at and row['occurred_at'] != occurred_at):
                    raise ConflictError("excluded source provenance changed")
                return {"status": "skipped", "reason": "history_only"}
        if row and preserve_original_occurred_at:
            occurred_at, expires = row["occurred_at"], row["expires_at"]
            if expires <= utcnow_iso():
                return {"status": "skipped", "reason": "expired"}
            occurred = stamp(occurred_at)
            envelope = hashlib.sha256(encode([text, metadata, occurred_at, expires])).hexdigest()
        if reconcile and row:
            if row["expires_at"] <= utcnow_iso():
                return {"status": "skipped", "reason": "expired"}
            old = store._newest_active_version(conn, tenant, row["source_id"])
            if old is None:
                return {"status": "forgotten"}
            old_text, _, old_metadata = store._decrypt_version(conn, tenant, row["source_id"], old)
            if old_metadata.get("whole_owner_turn") == "1" and (
                    not whole_owner_turn or old_metadata.get("attachments") != metadata["attachments"]):
                return {"status": "skipped", "reason": "reconcile_existing_event"}
            if (old_text.decode("utf-8"), old_metadata.get("role"), old_metadata.get("origin"),
                    old_metadata.get("session_id", "")) != (text, role, origin, session_id):
                return {"status": "skipped", "reason": "reconcile_existing_event"}
            return {"status": "replayed", "source_id": row["source_id"], "version": old["version"], "source_version_id": old["id"]}
        if expires <= utcnow_iso():
            return {"status": "skipped", "reason": "expired"}
        if parent_source_id is not None:
            parent = conn.execute("SELECT * FROM memory_journal j WHERE tenant_id=? AND source_id=? AND redacted=0 AND expires_at>? AND NOT EXISTS (SELECT 1 FROM memory_maintenance_exclusions x WHERE x.tenant_id=j.tenant_id AND x.source_id=j.source_id)", (tenant, parent_source_id, utcnow_iso())).fetchone()
            active = store._newest_active_version(conn, tenant, parent_source_id) if parent else None
            capture = conn.execute("SELECT generation FROM memory_capture_generation WHERE tenant_id=? AND source_id=?", (tenant, parent_source_id)).fetchone()
            if active is None or active["version"] != parent_source_version or capture is None or capture[0] != generation_on(conn, tenant):
                raise NotFoundError("parent source unavailable")
        if row:
            sid = row["source_id"]
            lineage = conn.execute("SELECT parent_source_id,parent_source_version FROM memory_source_lineage WHERE tenant_id=? AND source_id=?", (tenant, sid)).fetchone()
            existing_parent = (lineage[0], lineage[1]) if lineage else (None, None)
            if existing_parent != (parent_source_id, parent_source_version):
                raise ConflictError("event parent identity is immutable")
            old = store._newest_active_version(conn, tenant, sid)
            if old is None:
                return {"status": "forgotten"}
            _, _, old_metadata = store._decrypt_version(conn, tenant, sid, old)
            if (old_metadata.get("role"), old_metadata.get("origin")) != (role, origin):
                raise ConflictError("event role and origin are immutable")
            old_receipt = json.loads(old_metadata["action_receipt"]) if old_metadata.get("action_receipt") else None
            if bool(old_receipt) != bool(action_receipt) or (old_receipt and any(
                    old_receipt[k] != action_receipt[k] for k in ("operation_id", "tool_name", "environment", "phase"))):
                raise ConflictError("receipt execution identity is immutable")
            if row["envelope_hash"] == envelope:
                return {"status": "replayed", "source_id": sid, "version": old["version"], "source_version_id": old["id"]}
            version = old["version"] + 1
            invalidate_claim_authorizations_on(store,conn,tenant,sid)
            quarantine_generated_on(store, conn, tenant, sid)
            # Original event edits revoke dependent facts immediately. Keep their
            # version history but remove them from current retrieval and FTS.
            from .fts_index import delete_claim_fts_rows
            for ev in conn.execute("SELECT DISTINCT e.claim_id FROM memory_evidence e WHERE e.tenant_id=? AND e.source_id=? AND e.claim_version=(SELECT MAX(v.version) FROM memory_claim_versions v WHERE v.claim_id=e.claim_id AND v.tenant_id=e.tenant_id)", (tenant, sid)).fetchall():
                latest = store._newest_claim_version(conn, tenant, ev["claim_id"])
                if latest and latest["state"] in {"candidate", "confirmed"}:
                    if has_exact_alternative_on(store, conn, tenant, ev['claim_id'], sid, utcnow_iso()):
                        conn.execute('DELETE FROM memory_support WHERE tenant_id=? AND claim_id=? AND source_id=?', (tenant, ev['claim_id'], sid))
                        continue
                    content, explanation = store._decrypt_claim_fields(conn, tenant_id=tenant, claim_id=ev["claim_id"], version_row=latest)
                    conn.execute("UPDATE memory_claim_versions SET state='superseded' WHERE id=?", (latest["id"],))
                    store._insert_claim_version(conn, tenant_id=tenant, claim_id=ev["claim_id"], version=latest["version"] + 1,
                        state=MemoryState.RETRACTED, sensitivity=latest["sensitivity"], content=content,
                        confidence=latest["confidence"], explanation=explanation, valid_from=latest["valid_from"],
                        valid_to=latest["valid_to"], expires_at=None, supersedes_id=latest["id"], now=utcnow_iso(), change_reason="retracted")
                    delete_claim_fts_rows(conn, tenant_id=tenant, claim_id=ev["claim_id"])
            conn.execute("UPDATE memory_journal SET envelope_hash=?,occurred_at=?,expires_at=? WHERE source_id=?",
                         (envelope, occurred_at, expires, sid))
        else:
            sid, version = str(uuid.uuid4()), 1
            kind = "auto_insight_turn" if role == "user" and origin == "direct" else "assistant_message" if role == "assistant" else "tool_result" if action_receipt is not None else "document"
            now = utcnow_iso()
            conn.execute("INSERT INTO memory_sources(id,tenant_id,source_kind,keyed_lookup_hash,created_at) VALUES(?,?,?,?,?)",
                         (sid, tenant, kind, "", now))
            conn.execute("INSERT INTO memory_journal VALUES(?,?,?,?,?,?,0)", (sid, tenant, event_hash, envelope, occurred_at, expires))
            if parent_source_id is not None:
                conn.execute("INSERT INTO memory_source_lineage VALUES(?,?,?,?)", (tenant, sid, parent_source_id, parent_source_version))
        # A late arrival/edit revokes an earlier claim of an empty complete day.
        for coverage in conn.execute("SELECT day,timezone FROM memory_capture_days WHERE tenant_id=?", (tenant,)).fetchall():
            if occurred.astimezone(zone(coverage["timezone"])).date().isoformat() == coverage["day"]:
                conn.execute("DELETE FROM memory_capture_days WHERE tenant_id=? AND day=? AND timezone=?", (tenant, coverage["day"], coverage["timezone"]))
        vid = store._insert_source_version(conn, tenant_id=tenant, source_id=sid, version=version,
                fields={"snapshot": snapshot, "external_ref": event_id, "metadata": metadata,
                        "content_hash": content_hash_for(snapshot), "observed_at": occurred_at, "retention_class": "standard"}, now=utcnow_iso())
        if version > 1:
            from .preference_decisions import erase_dependent_decisions_on
            erase_dependent_decisions_on(store, conn, tenant, sid, preserve_history=True)
        conn.execute("INSERT INTO memory_capture_generation VALUES(?,?,?) ON CONFLICT(source_id) DO UPDATE SET generation=excluded.generation", (sid, tenant, generation_on(conn, tenant)))
        return {"status": "recorded", "source_id": sid, "version": version, "source_version_id": vid}


def get_journal_event(actor: Actor, *, event_id: str, store: PersonalMemoryStore) -> dict | None:
    """Resolve a host event identity without capture, plaintext or learning."""
    _text(event_id, "event_id", 512)
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        event_hash = keyed_lookup_hash(derive_lookup_key(store._kek), tenant, "journal", event_id)
        row = conn.execute("SELECT source_id,occurred_at FROM memory_journal j WHERE tenant_id=? AND event_hash=? AND redacted=0 AND expires_at>? AND NOT EXISTS (SELECT 1 FROM memory_maintenance_exclusions x WHERE x.tenant_id=j.tenant_id AND x.source_id=j.source_id)", (tenant, event_hash, utcnow_iso())).fetchone()
        if row is None:
            return None
        active = store._newest_active_version(conn, tenant, row["source_id"])
        if active is None:
            return None
        capture = conn.execute("SELECT generation FROM memory_capture_generation WHERE tenant_id=? AND source_id=?", (tenant, row["source_id"])).fetchone()
        return {"source_id": row["source_id"], "version": active["version"], "source_version_id": active["id"], "occurred_at": row["occurred_at"], "generation": capture[0] if capture else None}


def journal_event_status(actor: Actor, event_id: str, *, store: PersonalMemoryStore) -> dict:
    """Check keyed identity and tombstone without opening an original."""
    _text(event_id,'event_id',512)
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor)
        event_hash=keyed_lookup_hash(derive_lookup_key(store._kek),tenant,'journal',event_id)
        row=conn.execute('SELECT source_id,redacted,expires_at FROM memory_journal WHERE tenant_id=? AND event_hash=?',(tenant,event_hash)).fetchone()
        if row is None: return {'status':'unknown'}
        if row['redacted'] or row['expires_at'] <= utcnow_iso() or conn.execute(
                'SELECT 1 FROM memory_maintenance_exclusions WHERE tenant_id=? AND source_id=?',(tenant,row['source_id'])).fetchone():
            return {'status':'inactive'}
        active=store._newest_active_version(conn,tenant,row['source_id'])
        if active is None: return {'status':'inactive'}
        return {'status':'active','source_id':row['source_id'],'version':active['version']}


def erase_derived_sources_on(store, conn, tenant, source_id):
    """Forget generated outputs conservatively; exact semantic ancestry is unknown.

    A response can recall an older memory, not only its immediate parent. Purge
    all assistant-origin records for this actor plus declared derived children.
    Unrelated direct user originals are retained.
    """
    # A generated answer may still be in flight for another unchanged prompt.
    # Its parent's capture generation must fail admission after this mutation.
    invalidate_generation_on(conn, tenant)
    children = {r[0] for r in conn.execute("SELECT id FROM memory_sources WHERE tenant_id=? AND source_kind IN ('assistant_message','tool_result') AND deleted_at IS NULL AND id<>?", (tenant, source_id))}
    edges = conn.execute("SELECT source_id,parent_source_id FROM memory_source_lineage WHERE tenant_id=?", (tenant,)).fetchall()
    pending = {source_id, *children}
    while pending:
        frontier = {r[0] for r in edges if r[1] in pending and r[0] not in children and r[0] != source_id}
        children.update(frontier)
        pending = frontier
    # Mark before recursively erasing supported facts: re-entry then sees no
    # active assistant sources and cycles cannot repeatedly erase the same item.
    now = utcnow_iso()
    for child in children:
        conn.execute("UPDATE memory_sources SET deleted_at=? WHERE tenant_id=? AND id=? AND deleted_at IS NULL", (now, tenant, child))
        conn.execute("DELETE FROM memory_source_lineage WHERE tenant_id=? AND (source_id=? OR parent_source_id=?)", (tenant, child, child))
    conn.execute("DELETE FROM memory_source_lineage WHERE tenant_id=? AND parent_source_id=?", (tenant, source_id))
    for child in children:
        store._erase_source_on(conn, tenant_id=tenant, source_id=child, _cascade_derived=False)


def invalidate_claim_authorizations_on(store, conn, tenant, source_id, *, purge=False):
    """Withdraw event-bound confirmation while preserving the original candidate."""
    from .fts_index import delete_claim_fts_rows
    from .lifecycle import MemoryState
    rows=conn.execute('SELECT DISTINCT claim_id,claim_version FROM memory_claim_authorizations WHERE tenant_id=? AND source_id=?',
        (tenant,source_id)).fetchall()
    if purge:
        conn.execute('DELETE FROM memory_claim_authorizations WHERE tenant_id=? AND source_id=?',(tenant,source_id))
    else:
        conn.execute('UPDATE memory_claim_authorizations SET active=0 WHERE tenant_id=? AND source_id=?',(tenant,source_id))
    for row in rows:
        claim=row['claim_id']; latest=store._newest_claim_version(conn,tenant,claim)
        if not latest or latest['state']!='confirmed' or latest['version']!=row['claim_version']:
            continue
        if conn.execute('''SELECT 1 FROM memory_claim_authorizations a
            JOIN memory_sources s ON s.tenant_id=a.tenant_id AND s.id=a.source_id
            JOIN memory_journal j ON j.tenant_id=a.tenant_id AND j.source_id=a.source_id
            JOIN memory_owner_attestations p ON p.tenant_id=a.tenant_id AND p.source_id=a.source_id AND p.version=a.source_version
            WHERE a.tenant_id=? AND a.claim_id=? AND a.claim_version=? AND a.source_id<>? AND a.active=1 AND s.deleted_at IS NULL
            AND j.redacted=0 AND j.expires_at>? AND a.source_version=(SELECT MAX(v.version) FROM memory_source_versions v WHERE v.tenant_id=a.tenant_id AND v.source_id=a.source_id)
            LIMIT 1''',(tenant,claim,row['claim_version'],source_id,utcnow_iso())).fetchone():
            continue
        content,explanation=store._decrypt_claim_fields(conn,tenant_id=tenant,claim_id=claim,version_row=latest)
        now=utcnow_iso(); version=latest['version']+1
        previous=conn.execute('SELECT expires_at FROM memory_claim_versions WHERE tenant_id=? AND id=?',
                              (tenant,latest['supersedes_id'])).fetchone()
        conn.execute("UPDATE memory_claim_versions SET state='superseded' WHERE id=?",(latest['id'],))
        store._insert_claim_version(conn,tenant_id=tenant,claim_id=claim,version=version,state=MemoryState.CANDIDATE,
            sensitivity=latest['sensitivity'],content=content,confidence=latest['confidence'],explanation=explanation,
            valid_from=latest['valid_from'],valid_to=latest['valid_to'],expires_at=previous['expires_at'] if previous else latest['expires_at'],
            supersedes_id=latest['id'],now=now,change_reason='authorization_withdrawn')
        copy_evidence_on(conn,tenant,claim,latest['version'],version)
        delete_claim_fts_rows(conn,tenant_id=tenant,claim_id=claim)


def quarantine_generated_on(store, conn, tenant, source_id):
    """Retain potentially stale generated history without serving or learning it."""
    from .fts_index import delete_claim_fts_rows
    invalidate_generation_on(conn, tenant)
    rows = conn.execute("SELECT id FROM memory_sources WHERE tenant_id=? AND source_kind IN ('assistant_message','tool_result') AND deleted_at IS NULL AND id<>?", (tenant, source_id)).fetchall()
    for row in rows:
        sid = row['id']
        conn.execute("INSERT OR IGNORE INTO memory_quarantined_sources VALUES(?,?)", (tenant, sid))
        claims = conn.execute("SELECT DISTINCT claim_id FROM memory_support WHERE tenant_id=? AND source_id=?", (tenant, sid)).fetchall()
        for claim in claims:
            claim_id = claim['claim_id']
            latest = store._newest_claim_version(conn, tenant, claim_id)
            if latest and latest['state'] in {'candidate', 'confirmed'}:
                if has_exact_alternative_on(store, conn, tenant, claim_id, sid, utcnow_iso()):
                    conn.execute('DELETE FROM memory_support WHERE tenant_id=? AND claim_id=? AND source_id=?', (tenant, claim_id, sid))
                    continue
                content, explanation = store._decrypt_claim_fields(conn, tenant_id=tenant, claim_id=claim_id, version_row=latest)
                conn.execute("UPDATE memory_claim_versions SET state='superseded' WHERE id=?", (latest['id'],))
                store._insert_claim_version(conn, tenant_id=tenant, claim_id=claim_id, version=latest['version']+1,
                    state=MemoryState.RETRACTED, sensitivity=latest['sensitivity'], content=content,
                    confidence=latest['confidence'], explanation=explanation, valid_from=latest['valid_from'],
                    valid_to=latest['valid_to'], expires_at=None, supersedes_id=latest['id'], now=utcnow_iso(), change_reason='retracted')
                delete_claim_fts_rows(conn, tenant_id=tenant, claim_id=claim_id)
        conn.execute("DELETE FROM memory_relations WHERE tenant_id=? AND source_id=?", (tenant, sid))


def journal_rows_on(store, conn, tenant, *, include_history=False):
    return conn.execute("""SELECT j.*,s.source_kind,v.id AS source_version_id,v.version,v.snapshot_enc,v.locator_enc,v.metadata_enc,
        EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=j.tenant_id AND q.source_id=j.source_id) AS history_only
        FROM memory_journal j JOIN memory_sources s ON s.id=j.source_id AND s.tenant_id=j.tenant_id
        JOIN memory_source_versions v ON v.source_id=j.source_id AND v.tenant_id=j.tenant_id
        WHERE j.tenant_id=? AND s.deleted_at IS NULL AND j.expires_at>?
        AND (? OR NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=j.tenant_id AND q.source_id=j.source_id))
        AND v.deletion_state='active' AND v.version=(SELECT MAX(x.version) FROM memory_source_versions x WHERE x.source_id=j.source_id)
        ORDER BY j.occurred_at,j.source_id""", (tenant, utcnow_iso(), include_history)).fetchall()


def event_on(store, conn, tenant, row):
    text, _, metadata = store._decrypt_version(conn, tenant, row["source_id"], row)
    return {"source_id": row["source_id"], "version": row["version"], "occurred_at": row["occurred_at"],
            "text": text.decode("utf-8"), "role": metadata.get("role"), "origin": metadata.get("origin"),
            "session_id": metadata.get("session_id", ""), "timezone": metadata.get("timezone", "UTC"),
            "parent_source_id": metadata.get("parent_source_id") or None,
            "parent_source_version": int(metadata["parent_source_version"]) if metadata.get("parent_source_version") else None,
            "attachments": json.loads(metadata.get("attachments", "[]")),
            **({"whole_owner_turn": True} if metadata.get("whole_owner_turn") == "1" else {}),
            "action_receipt": json.loads(metadata["action_receipt"]) if metadata.get("action_receipt") else None}


def query_journal(actor: Actor, *, store: PersonalMemoryStore, limit: int = 50,
                  cursor: str | None = None, query: str | None = None, include_text: bool = False,
                  include_history: bool = False) -> dict:
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValidationError("limit: 1..500 required")
    if query is not None and not isinstance(query, str):
        raise ValidationError("query: string required")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 200):
        raise ValidationError("cursor: invalid")
    if type(include_history) is not bool:
        raise ValidationError("include_history: boolean required")
    items, last, more = [], None, False
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        for row in journal_rows_on(store, conn, tenant, include_history=include_history):
            key = row["occurred_at"] + "|" + row["source_id"]
            if cursor is not None and key <= cursor:
                continue
            item = event_on(store, conn, tenant, row)
            if row['history_only']:
                item['history_only'] = True
            if query and query.casefold() not in item["text"].casefold():
                continue
            if len(items) == limit:
                more = True
                break
            if not include_text:
                item.pop("text")
            items.append(item)
            last = key
    return {"items": items, "next_cursor": last if more else None}


def _evidence_source_on(store, conn, tenant, source_id, source_version, start, end, *, require_unredacted=False):
    row = conn.execute("""SELECT j.*,v.id AS source_version_id,v.version,v.snapshot_enc,v.locator_enc,v.metadata_enc
        FROM memory_journal j JOIN memory_source_versions v ON v.source_id=j.source_id AND v.tenant_id=j.tenant_id
        JOIN memory_sources s ON s.id=j.source_id WHERE j.tenant_id=? AND j.source_id=? AND v.version=?
        AND j.expires_at>? AND (j.redacted=0 OR NOT ?) AND v.deletion_state='active' AND s.deleted_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=j.tenant_id AND q.source_id=j.source_id)
        AND v.version=(SELECT MAX(x.version) FROM memory_source_versions x WHERE x.source_id=j.source_id)""",
        (tenant, source_id, source_version, utcnow_iso(), require_unredacted)).fetchone()
    if row is None:
        raise NotFoundError("Evidence not found")
    event = event_on(store, conn, tenant, row)
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(event["text"]):
        raise ValidationError("evidence: invalid character span")
    return event, event["text"][start:end]


def validate_statement_on(store, conn, tenant, source_id, source_version, start, end):
    event, quote = _evidence_source_on(store, conn, tenant, source_id, source_version, start, end)
    if event["role"] != "user" or event["origin"] != "direct":
        raise ValidationError("evidence: direct owner message required")
    # A quote is not semantic entailment. Refuse partial statements that
    # could drop a negation, condition, speaker or trailing qualification.
    left = max(event["text"].rfind(ch, 0, start) for ch in ".!?\n") + 1
    prefix = event["text"][left:start].strip()
    if prefix and re.fullmatch(r"(?i)(?:please\s+)?(?:remember(?:\s+that)?|запомни(?:\s+что)?|исправь(?:\s+договорённость)?|correct(?:\s+agreement)?)[ :]*", prefix) is None:
        raise ValidationError("evidence: whole statement required")
    tail = "" if quote[-1] in ".!?\n" else re.split(r"[.!?\n]", event["text"][end:], maxsplit=1)[0]
    if tail.strip():
        raise ValidationError("evidence: whole statement required")
    if not insight_content_allowed(quote):
        raise ValidationError("evidence: excluded content")
    return event, quote


def has_exact_alternative_on(store, conn, tenant, claim_id, excluded_source, cutoff):
    """A live independent whole owner statement must equal the claim verbatim."""
    latest = store._newest_claim_version(conn, tenant, claim_id)
    if not latest or latest['state'] not in {'candidate', 'confirmed'}:
        return False
    content, _ = store._decrypt_claim_fields(conn, tenant_id=tenant, claim_id=claim_id, version_row=latest)
    rows = conn.execute("""SELECT e.* FROM memory_evidence e JOIN memory_journal j
        ON j.tenant_id=e.tenant_id AND j.source_id=e.source_id
        JOIN memory_support s ON s.tenant_id=e.tenant_id AND s.claim_id=e.claim_id AND s.source_id=e.source_id
        WHERE e.tenant_id=? AND e.claim_id=? AND e.claim_version=? AND e.source_id<>? AND j.expires_at>?""",
        (tenant, claim_id, latest['version'], excluded_source, cutoff)).fetchall()
    for row in rows:
        try:
            _, quote = validate_statement_on(store, conn, tenant, row['source_id'], row['source_version'], row['span_start'], row['span_end'])
            if quote.encode('utf-8') == content:
                return True
        except (NotFoundError, ValidationError):
            continue
    return False


def remember_from_evidence(actor: Actor, *, source_id: str, source_version: int, start: int, end: int,
                           claim_kind: str = "confirmed_fact", store: PersonalMemoryStore) -> dict:
    validate_claim_kind(claim_kind)
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        event, quote = _evidence_source_on(store, conn, tenant, source_id, source_version, start, end)
        validate_statement_on(store, conn, tenant, source_id, source_version, start, end)
        existing = conn.execute("""SELECT e.claim_id FROM memory_evidence e JOIN memory_claims c ON c.id=e.claim_id
            WHERE e.tenant_id=? AND e.source_id=? AND e.source_version=? AND e.span_start=? AND e.span_end=? AND c.deleted_at IS NULL""",
            (tenant, source_id, source_version, start, end)).fetchone()
        if existing:
            latest = store._newest_claim_version(conn, tenant, existing["claim_id"])
            return {"claim_id": existing["claim_id"], "version": latest["version"], "state": latest["state"], "replayed": True}
        overlap = conn.execute("SELECT 1 FROM memory_evidence e JOIN memory_claims c ON c.id=e.claim_id WHERE e.tenant_id=? AND e.source_id=? AND e.source_version=? AND e.span_start<? AND e.span_end>? AND c.deleted_at IS NULL LIMIT 1", (tenant, source_id, source_version, end, start)).fetchone()
        if overlap:
            raise ValidationError("evidence: overlaps another retained fact")
        cid, now = str(uuid.uuid4()), utcnow_iso()
        # Candidates use the existing reconciliation policy before promotion.
        conn.execute("INSERT INTO memory_claims(id,tenant_id,claim_kind,created_at) VALUES(?,?,?,?)", (cid, tenant, claim_kind, now))
        expires = (datetime.now(utc.utc) + timedelta(days=3650)).strftime("%Y-%m-%dT%H:%M:%SZ")
        vid = store._insert_claim_version(conn, tenant_id=tenant, claim_id=cid, version=1, state=MemoryState.CANDIDATE,
            sensitivity="normal", content=quote.encode(), confidence=0.9, explanation="Exact owner source span",
            valid_from=None, valid_to=None, expires_at=expires, supersedes_id=None, now=now, change_reason="created")
        store._insert_support(conn, tenant_id=tenant, claim_id=cid, source_ids=[source_id], now=now)
        conn.execute("INSERT INTO memory_evidence VALUES(?,?,?,?,?,?,?)", (tenant, cid, 1, source_id, source_version, start, end))
        store._sync_claim_fts_on(conn, tenant_id=tenant, claim_id=cid, state=MemoryState.CANDIDATE, sensitivity="normal", content=quote.encode(), explanation="Exact owner source span")
    from .reconcile import propose_reconciliations
    proposed = propose_reconciliations(actor, cid, store=store)
    result = {"claim_id": cid, "claim_version_id": vid, "version": 1, "state": "candidate", "reconciliations": proposed}
    if actor.platform != "bb" and store.get_memory_mode(actor) == "auto_insight" and not proposed:
        result.update(store.confirm_claim(actor, cid, reliable_source_id=source_id))
    return result



def candidate_from_evidence_on(store, conn, tenant, proposal):
    """Validate and persist an untrusted extraction proposal as a candidate."""
    if not isinstance(proposal, dict) or set(proposal) - {"source_id", "source_version", "start", "end", "claim_kind"}:
        raise ValidationError("proposal: invalid fields")
    sid, sv, start, end = (proposal.get(k) for k in ("source_id", "source_version", "start", "end"))
    _, quote = validate_statement_on(store, conn, tenant, sid, sv, start, end)
    kind = validate_claim_kind(proposal.get("claim_kind", "candidate_insight"))
    existing = conn.execute("SELECT e.claim_id FROM memory_evidence e JOIN memory_claims c ON c.id=e.claim_id WHERE e.tenant_id=? AND e.source_id=? AND e.source_version=? AND e.span_start<? AND e.span_end>? AND c.deleted_at IS NULL LIMIT 1", (tenant, sid, sv, end, start)).fetchone()
    if existing:
        return {"claim_id": existing["claim_id"], "replayed": True}
    cid, now = str(uuid.uuid4()), utcnow_iso()
    conn.execute("INSERT INTO memory_claims(id,tenant_id,claim_kind,created_at) VALUES(?,?,?,?)", (cid, tenant, kind, now))
    vid = store._insert_claim_version(conn, tenant_id=tenant, claim_id=cid, version=1, state=MemoryState.CANDIDATE,
        sensitivity="normal", content=quote.encode(), confidence=0.5, explanation="Untrusted extractor proposal",
        valid_from=None, valid_to=None, expires_at=(datetime.now(utc.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        supersedes_id=None, now=now, change_reason="created")
    store._insert_support(conn, tenant_id=tenant, claim_id=cid, source_ids=[sid], now=now)
    conn.execute("INSERT INTO memory_evidence VALUES(?,?,?,?,?,?,?)", (tenant, cid, 1, sid, sv, start, end))
    store._sync_claim_fts_on(conn, tenant_id=tenant, claim_id=cid, state=MemoryState.CANDIDATE, sensitivity="normal", content=quote.encode(), explanation="Untrusted extractor proposal")
    store._append_audit(conn, tenant_id=tenant, actor_id=tenant, action="claim.create_candidate", target_kind="claim", target_id=cid, outcome="created", policy_reason="")
    return {"claim_id": cid, "claim_version_id": vid, "version": 1, "state": "candidate"}

def evidence_for_claim(actor: Actor, claim_id: str, *, store: PersonalMemoryStore, max_chars: int = 2000) -> list[dict]:
    """Explicitly open bounded originals; ordinary recall returns pointers only."""
    if type(max_chars) is not int or not 1 <= max_chars <= 8000:
        raise ValidationError("max_chars: 1..8000 required")
    from .query import get_authorized_claim
    claim = get_authorized_claim(actor, claim_id, include_content=False, store=store)
    if claim["state"] != "confirmed":
        return []
    results, used = [], 0
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        for row in conn.execute("SELECT * FROM memory_evidence WHERE tenant_id=? AND claim_id=? AND claim_version=?", (tenant, claim_id, claim["version"])):
            try:
                event, quote = _evidence_source_on(store, conn, tenant, row["source_id"], row["source_version"], row["span_start"], row["span_end"])
            except NotFoundError:
                continue
            if used + len(quote) > max_chars:
                continue
            results.append({"source_id": row["source_id"], "source_version": row["source_version"], "start": row["span_start"], "end": row["span_end"], "quote": quote, "occurred_at": event["occurred_at"], "role": event["role"], "origin": event["origin"]})
            used += len(quote)
    return results


def copy_evidence_on(conn, tenant, claim_id, previous, current):
    conn.execute("""INSERT OR IGNORE INTO memory_evidence SELECT tenant_id,claim_id,?,source_id,source_version,span_start,span_end
                    FROM memory_evidence WHERE tenant_id=? AND claim_id=? AND claim_version=?""", (current, tenant, claim_id, previous))


def erase_evidence_on(store, conn, tenant, claim_id, now, *, extra_spans=()):
    """Forget exact spans across retained originals; preserve non-overlapping data."""
    # Legacy claims can have source support without span records. Their content
    # may still have appeared in a generated response, so purge those too.
    erase_derived_sources_on(store, conn, tenant, "")
    rows = conn.execute("SELECT * FROM memory_evidence WHERE tenant_id=? AND claim_id=?", (tenant, claim_id)).fetchall() + list(extra_spans)
    affected_claims = set()
    by_source = {}
    for row in rows:
        by_source.setdefault(row["source_id"], []).append(row)
    for sid, evidence in by_source.items():
        versions = conn.execute("SELECT * FROM memory_source_versions WHERE tenant_id=? AND source_id=? AND deletion_state='active'", (tenant, sid)).fetchall()
        decoded = []
        for version in versions:
            original, locator, metadata = store._decrypt_version(conn, tenant, sid, version)
            decoded.append((version, original.decode("utf-8"), locator, metadata))
        originals = {version["version"]: text for version, text, _, _ in decoded}
        for version, text, locator, metadata in decoded:
            spans = set()
            for ev in evidence:
                old = originals.get(ev["source_version"])
                if old is None:
                    continue
                if version["version"] == ev["source_version"]:
                    spans.add((ev["span_start"], ev["span_end"]))
                else:
                    # Preserve only unchanged correspondence outside the span.
                    # An edit may relocate/rewrite private text elsewhere;
                    # changed regions therefore use a privacy-first fallback.
                    opcodes = ExactSequenceMatcher(None, old, text, autojunk=False).get_opcodes()
                    for tag, a0, a1, b0, b1 in opcodes:
                        begin, finish = ev["span_start"], ev["span_end"]
                        if tag == "equal":
                            lo, hi = max(a0, begin), min(a1, finish)
                            if lo < hi:
                                spans.add((b0 + lo - a0, b0 + hi - a0))
                        elif tag in {"insert", "replace"} and b0 < b1:
                            # Changed regions may be relocated or rewritten
                            # forgotten text, even outside the old offsets.
                            # Only equal regions outside the forgotten span
                            # are provably unrelated; preserve those above.
                            spans.add((b0, b1))
            for begin, finish in spans:
                affected_claims.update(r[0] for r in conn.execute("SELECT DISTINCT claim_id FROM memory_evidence WHERE tenant_id=? AND source_id=? AND source_version=? AND claim_id<>? AND span_start<? AND span_end>?", (tenant, sid, version["version"], claim_id, finish, begin)))
            chars = list(text)
            for start, end in spans:
                chars[start:end] = " " * (end - start)
            redacted = "".join(chars)
            if redacted == text:
                continue
            # Rotate the version DEK; old ciphertext cannot be read with the new key.
            wrapped, snap, loc, meta = store._encrypt_source_fields(tenant_id=tenant, source_id=sid, version=version["version"], snapshot=redacted.encode(), external_ref=locator, metadata=metadata)
            conn.execute("UPDATE memory_keys SET wrapped_dek=? WHERE tenant_id=? AND entity_kind='source' AND entity_id=? AND version=?", (wrapped, tenant, sid, version["version"]))
            conn.execute("UPDATE memory_source_versions SET snapshot_enc=?,locator_enc=?,metadata_enc=?,content_hash=? WHERE id=?", (snap, loc, meta, content_hash_for(redacted.encode()), version["id"]))
        conn.execute("UPDATE memory_journal SET redacted=1 WHERE tenant_id=? AND source_id=?", (tenant, sid))
        from .owner_attestation import destroy_owner_attestations_on
        destroy_owner_attestations_on(store, conn, tenant, sid, now)
        erase_derived_sources_on(store, conn, tenant, sid)
    conn.execute("DELETE FROM memory_evidence WHERE tenant_id=? AND claim_id=?", (tenant, claim_id))
    conn.execute("DELETE FROM memory_relations WHERE tenant_id=? AND (from_claim_id=? OR to_claim_id=?)", (tenant, claim_id, claim_id))
    # A boundary-crossing edit may make a second derived claim inseparable
    # from the redacted range. Erase that derived claim without recursively
    # redacting any provably unrelated source spans elsewhere.
    for affected in affected_claims:
        if store._erasable_claim(conn, tenant, affected) is not None:
            store._erase_claim_on(conn, tenant_id=tenant, claim_id=affected, _redact_sources=False)
    purge_projections_on(store, conn, tenant, now)


def prune_journal(actor: Actor, *, store: PersonalMemoryStore, now: str | None = None) -> dict:
    cutoff = stamp(now or utcnow_iso()).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        ids = [r[0] for r in conn.execute("SELECT j.source_id FROM memory_journal j JOIN memory_sources s ON s.id=j.source_id WHERE j.tenant_id=? AND j.expires_at<=? AND s.deleted_at IS NULL", (tenant, cutoff))]
        for sid in ids:
            quarantine_generated_on(store, conn, tenant, sid)
            store._erase_source_on(conn, tenant_id=tenant, source_id=sid, _cascade_derived=False, _redact_dependents=False, _expiry_cutoff=cutoff)
    if ids:
        store._compact_after_erasure()
    return {"expired": len(ids)}


def correct_from_evidence(actor: Actor, claim_id: str, *, source_id: str, source_version: int,
                          start: int, end: int, explanation: str = "Owner source correction",
                          store: PersonalMemoryStore) -> dict:
    """Correct and bind the new source atomically; old lineage remains erasable."""
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        _, quote = validate_statement_on(store, conn, tenant, source_id, source_version, start, end)
    return store.correct_claim(actor, claim_id, content=quote.encode("utf-8"), explanation=explanation,
        source_ids=[source_id], _evidence=(source_id, source_version, start, end))
