"""Encrypted monotone reset boundaries for the two supported global axes."""
from .crypto import decrypt_record, derive_lookup_key, encrypt_record, keyed_lookup_hash
from .revision_registry import RegistryError
from .store import utcnow_iso

_AXES = frozenset({'reply_length', 'test_report'})


def _slot(store, tenant, axis):
    if axis not in _AXES:
        raise ValueError('unsupported preference axis')
    return keyed_lookup_hash(derive_lookup_key(store._kek), tenant, 'preference-watermark', 'global:' + axis)


def _read_on(store, conn, tenant, slot):
    row = conn.execute('SELECT payload_enc,unavailable FROM memory_preference_watermarks WHERE tenant_id=? AND slot_hash=?', (tenant,slot)).fetchone()
    if row is None:
        return None
    if row['unavailable']:
        raise RegistryError('preference watermark is unavailable after restore')
    wrapped = store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_watermark',entity_id=slot,version=1)
    if wrapped is None or row['payload_enc'] is None:
        raise RegistryError('preference watermark key unavailable')
    value = decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,entity_kind='preference_watermark',entity_id=slot,version=1)
    return int(value.decode('ascii'))


def read_watermark(actor, axis, *, store):
    if actor.platform != 'bb':
        raise ValueError('BB actor required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor)
        return _read_on(store,conn,tenant,_slot(store,tenant,axis))


def advance_watermark(actor, axis, trusted_order, *, store):
    if actor.platform != 'bb':
        raise ValueError('BB actor required')
    if type(trusted_order) is not int or trusted_order < 1:
        raise ValueError('trusted event order required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot=_slot(store,tenant,axis)
        old=_read_on(store,conn,tenant,slot)
        if old is not None and trusted_order <= old:
            return old
        wrapped, blob=encrypt_record(store._kek,str(trusted_order).encode('ascii'),tenant_id=tenant,
                                     entity_kind='preference_watermark',entity_id=slot,version=1)
        conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_watermark' AND entity_id=?",(tenant,slot))
        store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_watermark',entity_id=slot,version=1,wrapped_dek=wrapped,now=utcnow_iso())
        conn.execute('INSERT OR REPLACE INTO memory_preference_watermarks VALUES(?,?,?,0)',(tenant,slot,blob))
        return trusted_order
