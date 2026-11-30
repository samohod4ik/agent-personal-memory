"""Private encrypted, version-bound receipts supplied by a trusted host verifier."""
from __future__ import annotations

import hashlib
import json

from .crypto import decrypt_record, derive_lookup_key, encrypt_record, keyed_lookup_hash
from .journal import stamp
from .layered_store import encode
from .store import PersonalMemoryStore, utcnow_iso
from .types import Actor


def journal_coordinates(proof: dict) -> tuple[int, int]:
    """Return the original message coordinates witnessed by the current receipt."""
    sequence, created = proof['sequence'], proof['created_at_ms']
    if type(sequence) is not int or sequence < 1 or type(created) is not int or created < 0:
        raise ValueError('invalid message coordinates')
    if 'edit_origin' not in proof:
        return sequence, created
    origin = proof['edit_origin']
    if not isinstance(origin, dict) or set(origin) != {'sequence', 'created_at_ms'}:
        raise ValueError('invalid edit origin')
    first, stamp_ms = origin['sequence'], origin['created_at_ms']
    if type(first) is not int or not 0 < first < sequence or type(stamp_ms) is not int or not 0 <= stamp_ms <= created:
        raise ValueError('invalid edit coordinates')
    return first, stamp_ms


def _valid_proof(proof, text, metadata, occurred_at, event_hash, tenant, store):
    if not isinstance(proof, dict) or set(proof) - {'server_id','source_event_id','sequence','text_sha256','created_at_ms','ingress_order','task','preference_revoke','automatic_context','edit_origin'}:
        return False
    try:
        sequence, original_ms = journal_coordinates(proof)
    except (KeyError, ValueError):
        return False
    if (not all(isinstance(proof.get(k), str) and 0 < len(proof[k]) <= 256 for k in ('server_id','source_event_id'))
            or type(proof.get('ingress_order')) is not int or proof['ingress_order'] < 1
            or proof.get('text_sha256') != hashlib.sha256(text).hexdigest()
            or original_ms//1000 != int(stamp(occurred_at).timestamp())
            or metadata.get('role') != 'user' or metadata.get('origin') != 'direct'
            or json.loads(metadata.get('attachments', '[]')) != []):
        return False
    thread = metadata.get('session_id', '')
    if not isinstance(thread, str) or not thread.startswith('thr_'):
        return False
    raw = f"bb-{thread}-{thread}:user-seed:{sequence}"
    event_id = raw if len(raw) <= 200 else 'bb-' + hashlib.sha256(raw.encode()).hexdigest()[:48]
    if keyed_lookup_hash(derive_lookup_key(store._kek), tenant, 'journal', event_id) != event_hash:
        return False
    task = proof.get('task')
    if task is not None:
        if (not isinstance(task, dict) or set(task) != {'rootEventId','answerEventId','rootSequence','answerSequence'}
                or not isinstance(task['rootEventId'], str) or not task['rootEventId']
                or type(task['rootSequence']) is not int or task['rootSequence'] < 1):
            return False
        if task['answerEventId'] is None:
            if task['answerSequence'] is not None or task['rootSequence'] != proof['sequence'] or task['rootEventId'] != proof['source_event_id']:
                return False
        elif (not isinstance(task['answerEventId'], str) or not task['answerEventId'] or type(task['answerSequence']) is not int
              or not task['rootSequence'] < task['answerSequence'] < proof['sequence']):
            return False
    revoke = proof.get('preference_revoke')
    if revoke is not None and (not isinstance(revoke, dict) or set(revoke) != {'axis'} or revoke['axis'] not in ('reply_length', 'test_report')):
        return False
    automatic=proof.get('automatic_context')
    if automatic is not None:
        if (not isinstance(automatic,dict) or set(automatic)!={'rootEventId','answerEventId','rootSequence','answerSequence'}
                or not all(isinstance(automatic.get(k),str) and automatic[k] for k in ('rootEventId','answerEventId'))
                or len({automatic['rootEventId'],automatic['answerEventId'],proof['source_event_id']})!=3
                or type(automatic.get('rootSequence')) is not int or type(automatic.get('answerSequence')) is not int
                or not 0 < automatic['rootSequence'] < automatic['answerSequence'] < proof['sequence']):
            return False
    return len(encode(proof)) <= 8192


def _source_on(store, conn, tenant, source_id, version):
    row = conn.execute('''SELECT j.occurred_at,j.event_hash,v.* FROM memory_journal j
        JOIN memory_sources s ON s.id=j.source_id AND s.tenant_id=j.tenant_id
        JOIN memory_source_versions v ON v.source_id=s.id AND v.tenant_id=s.tenant_id
        WHERE j.tenant_id=? AND j.source_id=? AND j.redacted=0 AND j.expires_at>? AND s.deleted_at IS NULL
        AND v.version=? AND v.deletion_state='active' AND v.version=(SELECT MAX(x.version) FROM memory_source_versions x WHERE x.source_id=s.id)
        AND NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=j.tenant_id AND q.source_id=j.source_id)
        AND NOT EXISTS (SELECT 1 FROM memory_maintenance_exclusions x WHERE x.tenant_id=j.tenant_id AND x.source_id=j.source_id)''',
        (tenant, source_id, utcnow_iso(), version)).fetchone()
    if not row:
        return None
    text, _, metadata = store._decrypt_version(conn, tenant, source_id, row)
    return row, text, metadata


def attach_owner_attestation(actor: Actor, source_id: str, version: int, proof: dict, *, store: PersonalMemoryStore) -> bool:
    if actor.platform != 'bb' or not isinstance(source_id, str) or type(version) is not int or version < 1:
        return False
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        source = _source_on(store, conn, tenant, source_id, version)
        if not source:
            return False
        row, text, metadata = source
        if not _valid_proof(proof, text, metadata, row['occurred_at'], row['event_hash'], tenant, store):
            return False
        previous = conn.execute('SELECT payload_enc FROM memory_owner_attestations WHERE tenant_id=? AND source_id=? AND version=?', (tenant,source_id,version)).fetchone()
        if previous:
            wrapped = store._get_record_dek(conn,tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version)
            if wrapped is None:
                return False
            old = json.loads(decrypt_record(store._kek,wrapped,previous['payload_enc'],tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version))
            if old == proof:
                return True
            # A Desktop edit can create a new receipt even when its text is identical.
            if ('edit_origin' not in proof or old['server_id'] != proof['server_id']
                    or journal_coordinates(old) != journal_coordinates(proof)
                    or old['sequence'] >= proof['sequence'] or old['ingress_order'] >= proof['ingress_order']):
                return False
            wrapped, blob = encrypt_record(store._kek,encode(proof),tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version)
            conn.execute("""UPDATE memory_keys SET wrapped_dek=? WHERE tenant_id=? AND entity_kind='owner_attestation'
                AND entity_id=? AND version=? AND destroyed_at IS NULL""",(wrapped,tenant,source_id,version))
            conn.execute('UPDATE memory_owner_attestations SET payload_enc=? WHERE tenant_id=? AND source_id=? AND version=?',
                         (blob,tenant,source_id,version))
            return True
        wrapped, blob = encrypt_record(store._kek,encode(proof),tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version)
        store._put_record_dek(conn,tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version,wrapped_dek=wrapped,now=utcnow_iso())
        conn.execute('INSERT INTO memory_owner_attestations VALUES (?,?,?,?)',(tenant,source_id,version,blob))
        return True


def get_owner_attestation(actor: Actor, source_id: str, version: int, *, store: PersonalMemoryStore) -> dict | None:
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        source = _source_on(store,conn,tenant,source_id,version)
        row = conn.execute('SELECT payload_enc FROM memory_owner_attestations WHERE tenant_id=? AND source_id=? AND version=?',(tenant,source_id,version)).fetchone()
        if not source or not row:
            return None
        wrapped = store._get_record_dek(conn,tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version)
        if wrapped is None:
            return None
        proof = json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version))
        item,text,metadata = source
        return proof if _valid_proof(proof,text,metadata,item['occurred_at'],item['event_hash'],tenant,store) else None


def destroy_owner_attestations_on(store, conn, tenant, source_id, now):
    store._destroy_keys(conn,tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,now=now)
    conn.execute('DELETE FROM memory_owner_attestations WHERE tenant_id=? AND source_id=?',(tenant,source_id))
