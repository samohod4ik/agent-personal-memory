"""One encrypted, consent-scoped contiguous receipt frontier per BB actor."""
import json

from .crypto import decrypt_record, derive_lookup_key, encrypt_record, keyed_lookup_hash
from .revision_registry import RegistryError
from .store import ConflictError, utcnow_iso
from .preference_watermarks import _slot as _watermark_slot, _read_on as _watermark_read_on, _write_on as _watermark_write_on


def _ids(store,tenant,epoch):
    key=derive_lookup_key(store._kek)
    return (keyed_lookup_hash(key,tenant,'preference-frontier','global'),
            keyed_lookup_hash(key,tenant,'preference-consent-epoch',epoch))


def _validate(actor,server,epoch,consent):
    if (actor.platform != 'bb' or not isinstance(server,str) or not server or len(server)>256 or not isinstance(epoch,str) or not epoch or len(epoch)>256
            or type(consent) is not int or consent < 0):
        raise ValueError('BB actor, server and consent epoch required')


def _read_on(store,conn,tenant,slot,server,epoch,consent):
    row=conn.execute('SELECT epoch_hash,payload_enc,unavailable FROM memory_preference_frontiers WHERE tenant_id=? AND slot_hash=?',(tenant,slot)).fetchone()
    if row is None: return None
    if row['unavailable']: raise RegistryError('consent frontier unavailable after restore')
    wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_frontier',entity_id=slot,version=1)
    if wrapped is None or row['payload_enc'] is None: raise RegistryError('consent frontier key unavailable')
    payload=json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,
        entity_kind='preference_frontier',entity_id=slot,version=1))
    if (payload.get('server_id') != server or payload.get('epoch') != epoch or payload.get('consent_revision') != consent
            or row['epoch_hash'] != _ids(store,tenant,epoch)[1] or type(payload.get('order')) is not int or payload['order'] < 0):
        raise RegistryError('consent frontier identity changed')
    return payload


def _write_on(store,conn,tenant,slot,epoch_hash,payload):
    wrapped,blob=encrypt_record(store._kek,json.dumps(payload,separators=(',',':')).encode(),tenant_id=tenant,
        entity_kind='preference_frontier',entity_id=slot,version=1)
    conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_frontier' AND entity_id=?",(tenant,slot))
    store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_frontier',entity_id=slot,version=1,wrapped_dek=wrapped,now=utcnow_iso())
    conn.execute('INSERT OR REPLACE INTO memory_preference_frontiers VALUES(?,?,?,?,0)',(tenant,slot,epoch_hash,blob))


def begin_frontier(actor, server, epoch, consent_revision, start_order, current_max, *, store, event_start=0, current_event_max=0):
    _validate(actor,server,epoch,consent_revision)
    if (type(start_order) is not int or type(current_max) is not int or start_order < 0 or start_order != current_max
            or type(event_start) is not int or type(current_event_max) is not int or event_start < 0 or event_start != current_event_max):
        raise ConflictError('new consent must begin at current host boundary')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot,epoch_hash=_ids(store,tenant,epoch)
        row=conn.execute('SELECT epoch_hash,payload_enc,unavailable FROM memory_preference_frontiers WHERE tenant_id=? AND slot_hash=?',(tenant,slot)).fetchone()
        if row and row['epoch_hash'] == epoch_hash:
            try: current=_read_on(store,conn,tenant,slot,server,epoch,consent_revision)
            except RegistryError as exc: raise ConflictError('new consent epoch required') from exc
            if current['start_order'] != start_order or current.get('event_start',0) != event_start:
                raise ConflictError('consent epoch cannot be reset')
            return current['order']
        if row and not row['unavailable']:
            wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_frontier',entity_id=slot,version=1)
            if wrapped is None or row['payload_enc'] is None:
                raise RegistryError('consent frontier key unavailable')
            old=json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,
                entity_kind='preference_frontier',entity_id=slot,version=1))
            if (old.get('server_id') != server or type(old.get('order')) is not int or old['order'] > start_order
                    or type(old.get('event_start',0)) is not int or old.get('event_start',0) > event_start):
                raise ConflictError('new consent cannot roll back host frontier')
        for axis in ('reply_length','test_report'):
            watermark_slot=_watermark_slot(store,tenant,axis)
            try:
                prior=_watermark_read_on(store,conn,tenant,watermark_slot,server)
            except RegistryError:
                raw=conn.execute('SELECT unavailable FROM memory_preference_watermarks WHERE tenant_id=? AND slot_hash=?',(tenant,watermark_slot)).fetchone()
                if not raw or not raw['unavailable']:
                    raise
                prior=None
            if prior is not None and prior > start_order:
                raise ConflictError('host order precedes previous preference boundary')
            _watermark_write_on(store,conn,tenant,watermark_slot,server,start_order)
        payload={'server_id':server,'epoch':epoch,'consent_revision':consent_revision,'start_order':start_order,'order':start_order,'event_start':event_start}
        _write_on(store,conn,tenant,slot,epoch_hash,payload)
        return start_order


def read_frontier(actor, server, epoch, consent_revision, *, store):
    payload=read_frontier_state(actor,server,epoch,consent_revision,store=store)
    return None if payload is None else payload['order']


def read_frontier_state(actor, server, epoch, consent_revision, *, store):
    _validate(actor,server,epoch,consent_revision)
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot,_=_ids(store,tenant,epoch)
        return _read_on(store,conn,tenant,slot,server,epoch,consent_revision)


def advance_frontier(actor, server, epoch, consent_revision, expected_order, new_order, *, store, host_epoch=None, host_revision=None):
    _validate(actor,server,epoch,consent_revision)
    if type(expected_order) is not int or type(new_order) is not int or expected_order < 0 or new_order < expected_order:
        raise ValueError('monotone frontier required')
    if (host_epoch is None) != (host_revision is None) or (host_epoch is not None and
            (not isinstance(host_epoch,str) or not host_epoch or type(host_revision) is not int or host_revision < 0)):
        raise ValueError('trusted host revision required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot,epoch_hash=_ids(store,tenant,epoch)
        payload=_read_on(store,conn,tenant,slot,server,epoch,consent_revision)
        if payload is None or payload['order'] != expected_order:
            raise ConflictError('consent frontier changed')
        if new_order != expected_order or host_epoch is not None:
            payload['order']=new_order
            if host_epoch is not None:
                payload.update(host_epoch=host_epoch,host_revision=host_revision)
            _write_on(store,conn,tenant,slot,epoch_hash,payload)
        return new_order
