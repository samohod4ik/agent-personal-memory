"""Transactional preference decision history; caller must reverify host receipts live."""
import json

from .crypto import decrypt_record, encrypt_record
from .owner_attestation import _source_on, _valid_proof
from .preference_policy import evidence_from_verified_source, propose_preference_decision
from .preference_watermarks import _advance_on, _read_on, _slot
from .store import ConflictError, utcnow_iso

_UNSET=object()


def _history_on(store, conn, tenant, slot, server_id):
    result=[]
    for row in conn.execute('SELECT version,payload_enc FROM memory_preference_states WHERE tenant_id=? AND slot_hash=? ORDER BY version',(tenant,slot)):
        wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=row['version'])
        if wrapped is None:
            raise ConflictError('preference state key unavailable')
        payload=json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=row['version']))
        if payload.get('server_id') != server_id:
            raise ConflictError('preference state belongs to another server')
        payload['version']=row['version']
        result.append(payload)
    return result


def read_decision_history(actor, axis, *, server_id, store):
    if actor.platform != 'bb' or not isinstance(server_id,str) or not server_id:
        raise ValueError('BB actor and trusted server required')
    from .journal import prune_journal
    prune_journal(actor,store=store)
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot=_slot(store,tenant,axis)
        _read_on(store,conn,tenant,slot,server_id)
        return _history_on(store,conn,tenant,slot,server_id)


def snapshot_preferences(actor, *, server_id, store, consent_epoch=None):
    """Read current states and relevant cached witnesses in one protected transaction."""
    from .revision_registry import RegistryError
    if actor.platform != 'bb' or not isinstance(server_id,str) or not server_id:
        raise ValueError('BB actor and trusted server required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); axes={}
        for axis in ('reply_length','test_report'):
            try:
                slot=_slot(store,tenant,axis); boundary=_read_on(store,conn,tenant,slot,server_id)
                history=_history_on(store,conn,tenant,slot,server_id)
                state=history[-1] if (history and history[-1]['boundary']==boundary and history[-1].get('active',True)
                    and (consent_epoch is None or history[-1].get('consent_epoch') == consent_epoch)) else None
                axes[axis]={'boundary':boundary,'state':state,'entries':[]}
            except (RegistryError,ConflictError):
                axes[axis]={'unavailable':True}
        for row in conn.execute('SELECT source_id,version FROM memory_owner_attestations WHERE tenant_id=?',(tenant,)):
            sid,version=row['source_id'],row['version']
            item,proof,metadata=_evidence_on(store,conn,tenant,sid,version,server_id)
            if item is None or axes[item.axis].get('unavailable'):
                continue
            axis=axes[item.axis]; state=axis['state']; ref=[sid,version]
            required=bool(state and state['value'] is not None and ref in state['sources'])
            fresh=axis['boundary'] is None or item.occurred_at > axis['boundary']
            if required or fresh:
                axis['entries'].append({'evidence':item,'proof':proof,'thread_id':metadata['session_id'],
                                        'required':required,'fresh':fresh})
        return axes


def _evidence_on(store, conn, tenant, source_id, version, server_id):
    source=_source_on(store,conn,tenant,source_id,version)
    if not source:
        return None, None, None
    row,text,metadata=source
    cached=conn.execute('SELECT payload_enc FROM memory_owner_attestations WHERE tenant_id=? AND source_id=? AND version=?',(tenant,source_id,version)).fetchone()
    wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='owner_attestation',entity_id=source_id,version=version)
    if not cached or wrapped is None:
        return None, None, None
    proof=json.loads(decrypt_record(store._kek,wrapped,cached['payload_enc'],tenant_id=tenant,
        entity_kind='owner_attestation',entity_id=source_id,version=version))
    if proof.get('server_id') != server_id or not _valid_proof(proof,text,metadata,row['occurred_at'],row['event_hash'],tenant,store):
        return None, None, None
    return evidence_from_verified_source(source_id,version,text.decode('utf-8'),proof), proof, metadata


def commit_decision(actor, axis, server_id, verified_sources, *, expected_boundary, store, host_epoch=None, host_revision=None,
                    expected_state=_UNSET, consent_epoch=None):
    """Commit live-verified sources only if cached receipts and versions still match."""
    if actor.platform != 'bb' or not isinstance(server_id,str) or not server_id or not isinstance(verified_sources,list):
        raise ValueError('BB actor, trusted server and verified sources required')
    if (host_epoch is None) != (host_revision is None) or (host_epoch is not None and
            (not isinstance(host_epoch,str) or not host_epoch or type(host_revision) is not int or host_revision < 0)):
        raise ValueError('trusted host revision required')
    from .journal import prune_journal
    prune_journal(actor,store=store)
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot=_slot(store,tenant,axis)
        boundary=_read_on(store,conn,tenant,slot,server_id)
        if boundary != expected_boundary:
            raise ConflictError('preference boundary changed')
        history=_history_on(store,conn,tenant,slot,server_id)
        current=history[-1] if (history and history[-1]['boundary'] == boundary and history[-1].get('active',True)
            and (consent_epoch is None or history[-1].get('consent_epoch') == consent_epoch)) else None
        if expected_state is not _UNSET and current != expected_state:
            raise ConflictError('preference state changed')
        prior=current['value'] if current else None
        if prior is not None and boundary is None:
            raise ConflictError('preference boundary unavailable')
        evidence=[]; sources=[]
        for source_id,version,proof in verified_sources:
            item,stored,_=_evidence_on(store,conn,tenant,source_id,version,server_id)
            if stored != proof or item is None:
                raise ConflictError('preference receipt changed')
            if item.axis == axis and (boundary is None or item.occurred_at > boundary):
                evidence.append(item); sources.append([source_id,version])
        supplied={(sid,version) for sid,version in sources}
        missing=[]
        for row in conn.execute('SELECT source_id,version FROM memory_owner_attestations WHERE tenant_id=?',(tenant,)):
            if (row['source_id'],row['version']) in supplied:
                continue
            item,_,_=_evidence_on(store,conn,tenant,row['source_id'],row['version'],server_id)
            if item is not None and item.axis == axis and (boundary is None or item.occurred_at > boundary):
                missing.append(item)
        opposite_tasks={item.task for item in [*evidence,*missing]
                        if prior is not None and item.kind == 'correction' and item.value != prior}
        if any(not (prior is not None and item.kind == 'correction' and item.value == prior
                    and item.task not in opposite_tasks) for item in missing):
            raise ConflictError('preference evidence changed during verification')
        value,order=propose_preference_decision(axis,prior,boundary,evidence)
        if order is None:
            return {'value':prior,'boundary':boundary,'changed':False}
        version=conn.execute('SELECT COALESCE(MAX(version),0)+1 FROM memory_preference_states WHERE tenant_id=? AND slot_hash=?',(tenant,slot)).fetchone()[0]
        payload={'server_id':server_id,'value':value,'boundary':order,'previous_boundary':boundary,'sources':sources}
        if host_epoch is not None:
            payload.update(host_epoch=host_epoch,host_revision=host_revision)
        if consent_epoch is not None:
            payload['consent_epoch']=consent_epoch
        wrapped,blob=encrypt_record(store._kek,json.dumps(payload,separators=(',',':')).encode(),tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=version)
        store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=wrapped,now=utcnow_iso())
        conn.execute('INSERT INTO memory_preference_states VALUES(?,?,?,?)',(tenant,slot,version,blob))
        _advance_on(store,conn,tenant,slot,server_id,order)
        return {'value':value,'boundary':order,'changed':True,'state':{**payload,'version':version}}


def refresh_decision_verification(actor, axis, server_id, verified_sources, *, expected_boundary, expected_version,
                                  host_epoch, host_revision, store):
    """Refresh an unchanged decision after a full live host revision check."""
    if (actor.platform != 'bb' or not isinstance(server_id,str) or not server_id or not isinstance(host_epoch,str)
            or not host_epoch or type(host_revision) is not int or host_revision < 0):
        raise ValueError('trusted host revision required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); slot=_slot(store,tenant,axis)
        if _read_on(store,conn,tenant,slot,server_id) != expected_boundary:
            raise ConflictError('preference boundary changed')
        history=_history_on(store,conn,tenant,slot,server_id)
        if not history or history[-1]['version'] != expected_version or history[-1]['boundary'] != expected_boundary:
            raise ConflictError('preference state changed')
        state=history[-1]; evidence=[]; sources=[]
        for sid,version,proof in verified_sources:
            item,stored,_=_evidence_on(store,conn,tenant,sid,version,server_id)
            if item is None or stored != proof or [sid,version] not in state['sources']:
                raise ConflictError('preference support changed')
            evidence.append(item); sources.append([sid,version])
        value,order=propose_preference_decision(axis,None,state['previous_boundary'],evidence)
        if order is None or value != state['value'] or order > expected_boundary:
            raise ConflictError('preference support is insufficient')
        state.update(sources=sources,host_epoch=host_epoch,host_revision=host_revision)
        version=state.pop('version')
        wrapped,blob=encrypt_record(store._kek,json.dumps(state,separators=(',',':')).encode(),tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=version)
        conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
        store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=wrapped,now=utcnow_iso())
        conn.execute('UPDATE memory_preference_states SET payload_enc=? WHERE tenant_id=? AND slot_hash=? AND version=?',(blob,tenant,slot,version))
        return {**state,'version':version}


def erase_dependent_decisions_on(store, conn, tenant, source_id, *, preserve_history=False):
    rows=conn.execute('SELECT slot_hash,version,payload_enc FROM memory_preference_states WHERE tenant_id=?',(tenant,)).fetchall()
    for row in rows:
        slot,version=row['slot_hash'],row['version']
        wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version)
        if wrapped is None:
            raise ConflictError('preference state key unavailable')
        payload=json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=version))
        if any(ref[0] == source_id for ref in payload['sources']):
            remaining=[ref for ref in payload['sources'] if ref[0] != source_id]
            evidence=[]; valid=[]
            for sid,sv in remaining:
                item,_,_=_evidence_on(store,conn,tenant,sid,sv,payload['server_id'])
                if item is not None:
                    evidence.append(item); valid.append([sid,sv])
            axis=evidence[0].axis if evidence else None
            value,order=propose_preference_decision(axis,None,payload['previous_boundary'],evidence) if axis else (None,None)
            if order is not None and value == payload['value']:
                payload['sources']=valid
                payload['active']=True
                old_boundary=payload['boundary']; payload['boundary']=max(old_boundary,order)
                new_key,blob=encrypt_record(store._kek,json.dumps(payload,separators=(',',':')).encode(),tenant_id=tenant,
                    entity_kind='preference_state',entity_id=slot,version=version)
                conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
                store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=new_key,now=utcnow_iso())
                conn.execute('UPDATE memory_preference_states SET payload_enc=? WHERE tenant_id=? AND slot_hash=? AND version=?',(blob,tenant,slot,version))
                current=_read_on(store,conn,tenant,slot,payload['server_id'])
                if current == old_boundary and payload['boundary'] > old_boundary:
                    _advance_on(store,conn,tenant,slot,payload['server_id'],payload['boundary'])
            elif preserve_history:
                payload['active']=False
                new_key,blob=encrypt_record(store._kek,json.dumps(payload,separators=(',',':')).encode(),tenant_id=tenant,
                    entity_kind='preference_state',entity_id=slot,version=version)
                conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
                store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=new_key,now=utcnow_iso())
                conn.execute('UPDATE memory_preference_states SET payload_enc=? WHERE tenant_id=? AND slot_hash=? AND version=?',(blob,tenant,slot,version))
            else:
                conn.execute('DELETE FROM memory_preference_states WHERE tenant_id=? AND slot_hash=? AND version=?',(tenant,slot,version))
                conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
