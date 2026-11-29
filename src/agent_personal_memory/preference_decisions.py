"""Transactional preference decision history; caller must reverify host receipts live."""
import json
import re

from .crypto import decrypt_record, encrypt_record, derive_lookup_key, keyed_lookup_hash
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
            if item is None and proof and proof.get('automatic_context'):
                for axis_snapshot in axes.values():
                    state=axis_snapshot.get('state')
                    if state and any([sid,version] in pair['sources'] and _automatic_pair_context_live(store,conn,tenant,pair,server_id)
                                     for pair in state.get('automatic_pairs',[])):
                        item=_automatic_evidence_on(store,conn,tenant,sid,version,server_id)[0]
                        break
            if item is None or axes[item.axis].get('unavailable'):
                continue
            axis=axes[item.axis]; state=axis['state']; ref=[sid,version]
            required=bool(state and state['value'] is not None and ref in state['sources'])
            fresh=axis['boundary'] is None or item.occurred_at > axis['boundary']
            if required or fresh:
                axis['entries'].append({'evidence':item,'proof':proof,'thread_id':metadata['session_id'],
                                        'required':required,'fresh':fresh})
        return axes


def snapshot_automatic_candidates(actor, *, server_id, store):
    """Return live causal candidates; this does not assert task independence."""
    return _snapshot_automatic_sources(actor,server_id=server_id,store=store,clarifications=False)


def snapshot_automatic_clarifications(actor, *, server_id, store):
    """Return live causal task-only clarifications without deriving a vote."""
    return _snapshot_automatic_sources(actor,server_id=server_id,store=store,clarifications=True)


def _snapshot_automatic_sources(actor, *, server_id, store, clarifications):
    from .preference_policy import classify_preference_text,is_task_only_clarification
    if actor.platform != 'bb' or not isinstance(server_id,str) or not server_id:
        raise ValueError('BB actor and trusted server required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor); result=[]
        for row in conn.execute('SELECT source_id,version FROM memory_owner_attestations WHERE tenant_id=?',(tenant,)):
            sid,version=row['source_id'],row['version']
            if not clarifications and conn.execute('SELECT 1 FROM memory_task_only_sources WHERE tenant_id=? AND source_id=? AND version=?',(tenant,sid,version)).fetchone():continue
            _,proof,metadata=_evidence_on(store,conn,tenant,sid,version,server_id)
            if not proof or not proof.get('automatic_context') or proof.get('task'):continue
            source=_source_on(store,conn,tenant,sid,version)
            if not source:continue
            text=source[1].decode('utf-8'); classified=classify_preference_text(text)
            if clarifications:
                if not is_task_only_clarification(text):continue
            elif not classified or classified[2]!='correction':continue
            entry={'source_id':sid,'version':version,'text':text,'proof':proof,'session_id':metadata['session_id']}
            if not clarifications:entry.update(axis=classified[0],value=classified[1])
            result.append(entry)
        return result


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


def _automatic_evidence_on(store,conn,tenant,source_id,version,server_id):
    """Convert a live causal receipt only inside an independently qualified pair."""
    _,proof,metadata=_evidence_on(store,conn,tenant,source_id,version,server_id)
    if conn.execute('SELECT 1 FROM memory_task_only_sources WHERE tenant_id=? AND source_id=? AND version=?',(tenant,source_id,version)).fetchone():
        return None,proof,metadata
    if not proof or proof.get('task') or not proof.get('automatic_context'):
        return None,proof,metadata
    source=_source_on(store,conn,tenant,source_id,version)
    if not source:return None,proof,metadata
    qualified={**proof,'task':proof['automatic_context']}
    return evidence_from_verified_source(source_id,version,source[1].decode('utf-8'),qualified),proof,metadata


def _automatic_pair_context_live(store,conn,tenant,pair,server_id):
    """Check current permitted context versions; the host verifies BB causality."""
    try:
        for ref,context in zip(pair['sources'],pair['contexts'],strict=True):
            correction=_source_on(store,conn,tenant,*ref)
            _,proof,metadata=_evidence_on(store,conn,tenant,*ref,server_id)
            root=_source_on(store,conn,tenant,*context['root']); answer=_source_on(store,conn,tenant,*context['answer'])
            if not correction or not proof or not root or not answer:return False
            if (root[2].get('session_id')!=metadata.get('session_id') or answer[2].get('session_id')!=metadata.get('session_id')
                    or root[2].get('role')!='user' or answer[2].get('role')!='assistant'):return False
            thread=metadata['session_id'];seq=proof['automatic_context']['rootSequence']
            raw=f'bb-{thread}-{thread}:user-seed:{seq}'
            if len(raw)>200:
                import hashlib
                raw='bb-'+hashlib.sha256(raw.encode()).hexdigest()[:48]
            if root[0]['event_hash']!=keyed_lookup_hash(derive_lookup_key(store._kek),tenant,'journal',raw):return False
        return True
    except (KeyError,TypeError,ValueError):return False


def commit_decision(actor, axis, server_id, verified_sources, *, expected_boundary, store, host_epoch=None, host_revision=None,
                    expected_state=_UNSET, consent_epoch=None, automatic_pairs=None):
    """Commit live-verified sources only if cached receipts and versions still match."""
    if actor.platform != 'bb' or not isinstance(server_id,str) or not server_id or not isinstance(verified_sources,list):
        raise ValueError('BB actor, trusted server and verified sources required')
    if (host_epoch is None) != (host_revision is None) or (host_epoch is not None and
            (not isinstance(host_epoch,str) or not host_epoch or type(host_revision) is not int or host_revision < 0)):
        raise ValueError('trusted host revision required')
    if automatic_pairs is not None:
        if not isinstance(automatic_pairs,list) or not automatic_pairs:raise ConflictError('semantic pair is not qualified')
        covered=set()
        for pair in automatic_pairs:
            if (not isinstance(pair,dict) or set(pair)!={'verdict','sources','contexts','trace_sha256'}
                    or pair['verdict']!='distinct' or not isinstance(pair['sources'],list)
                    or len(pair['sources'])!=2 or not isinstance(pair['trace_sha256'],str)
                    or re.fullmatch(r'[a-f0-9]{64}',pair['trace_sha256']) is None
                    or not isinstance(pair['contexts'],list) or len(pair['contexts'])!=2):
                raise ConflictError('semantic pair is not qualified')
            refs=pair['sources']
            if (any(not isinstance(ref,list) or len(ref)!=2 or not isinstance(ref[0],str) or type(ref[1]) is not int for ref in refs)
                    or len({(ref[0],ref[1]) for ref in refs})!=2):
                raise ConflictError('semantic pair source mismatch')
            covered.update((ref[0],ref[1]) for ref in refs)
            for context in pair['contexts']:
                if (not isinstance(context,dict) or set(context)!={'root','answer'} or
                    any(not isinstance(ref,list) or len(ref)!=2 or not isinstance(ref[0],str) or type(ref[1]) is not int or ref[1]<1
                        for ref in context.values())):
                    raise ConflictError('semantic context mismatch')
        if covered!={(sid,version) for sid,version,_ in verified_sources}:
            raise ConflictError('semantic pair source mismatch')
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
            item,stored,_=(_automatic_evidence_on(store,conn,tenant,source_id,version,server_id)
                           if automatic_pairs is not None else _evidence_on(store,conn,tenant,source_id,version,server_id))
            if stored != proof or item is None:
                raise ConflictError('preference receipt changed')
            if item.axis == axis and (boundary is None or item.occurred_at > boundary):
                evidence.append(item); sources.append([source_id,version])
        if automatic_pairs is not None:
            by_ref={(item.source,item.source_version):item for item in evidence}
            for pair in automatic_pairs:
                if not _automatic_pair_context_live(store,conn,tenant,pair,server_id):raise ConflictError('semantic context unavailable')
                pair_items=[by_ref.get(tuple(ref)) for ref in pair['sources']]
                if (any(item is None for item in pair_items) or any(item.axis!=axis for item in pair_items)
                        or pair_items[0].value!=pair_items[1].value or pair_items[0].task==pair_items[1].task):
                    raise ConflictError('semantic pair evidence mismatch')
            if len({item.value for item in evidence})!=1:raise ConflictError('semantic pair values conflict')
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
        if automatic_pairs is not None:order=max(order,max(item.occurred_at for item in evidence))
        version=conn.execute('SELECT COALESCE(MAX(version),0)+1 FROM memory_preference_states WHERE tenant_id=? AND slot_hash=?',(tenant,slot)).fetchone()[0]
        payload={'server_id':server_id,'value':value,'boundary':order,'previous_boundary':boundary,'sources':sources}
        if automatic_pairs is not None:payload['automatic_pairs']=automatic_pairs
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
            item,stored,_=(_automatic_evidence_on(store,conn,tenant,sid,version,server_id)
                           if any([sid,version] in pair['sources'] and _automatic_pair_context_live(store,conn,tenant,pair,server_id) for pair in state.get('automatic_pairs',[]))
                           else _evidence_on(store,conn,tenant,sid,version,server_id))
            if item is None or stored != proof or [sid,version] not in state['sources']:
                raise ConflictError('preference support changed')
            evidence.append(item); sources.append([sid,version])
        if state.get('automatic_pairs') and not any(all(ref in sources for ref in pair['sources']) for pair in state['automatic_pairs']):
            raise ConflictError('semantic support pair unavailable')
        value,order=propose_preference_decision(axis,None,state['previous_boundary'],evidence)
        if order is None or value != state['value'] or order > expected_boundary:
            raise ConflictError('preference support is insufficient')
        if not state.get('automatic_pairs'):state['sources']=sources
        state.update(host_epoch=host_epoch,host_revision=host_revision)
        version=state.pop('version')
        wrapped,blob=encrypt_record(store._kek,json.dumps(state,separators=(',',':')).encode(),tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=version)
        conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
        store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=wrapped,now=utcnow_iso())
        conn.execute('UPDATE memory_preference_states SET payload_enc=? WHERE tenant_id=? AND slot_hash=? AND version=?',(blob,tenant,slot,version))
        return {**state,'version':version}


def erase_dependent_decisions_on(store, conn, tenant, source_id, *, preserve_history=False, source_version=None):
    def affected(ref):
        return ref[0] == source_id and (source_version is None or ref[1] == source_version)
    rows=conn.execute('SELECT slot_hash,version,payload_enc FROM memory_preference_states WHERE tenant_id=?',(tenant,)).fetchall()
    for row in rows:
        slot,version=row['slot_hash'],row['version']
        wrapped=store._get_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version)
        if wrapped is None:
            raise ConflictError('preference state key unavailable')
        payload=json.loads(decrypt_record(store._kek,wrapped,row['payload_enc'],tenant_id=tenant,
            entity_kind='preference_state',entity_id=slot,version=version))
        context_affected=any(any(affected(ref) for context in pair['contexts'] for ref in context.values())
                             for pair in payload.get('automatic_pairs',[]))
        if any(affected(ref) for ref in payload['sources']) or context_affected:
            remaining=[ref for ref in payload['sources'] if not affected(ref)]
            pairs=[pair for pair in payload.get('automatic_pairs',[]) if all(ref in remaining for ref in pair['sources'])
                   and all(not affected(ref) for context in pair['contexts'] for ref in context.values())
                   and _automatic_pair_context_live(store,conn,tenant,pair,payload['server_id'])]
            evidence=[]; valid=[]
            for sid,sv in remaining:
                item,_,_=(_automatic_evidence_on(store,conn,tenant,sid,sv,payload['server_id'])
                           if any([sid,sv] in pair['sources'] for pair in pairs)
                           else _evidence_on(store,conn,tenant,sid,sv,payload['server_id']))
                if item is not None:
                    evidence.append(item); valid.append([sid,sv])
            if payload.get('automatic_pairs'):
                pairs=[pair for pair in pairs if all(ref in valid for ref in pair['sources'])]
                valid=[ref for ref in valid if any(ref in pair['sources'] for pair in pairs)]
                evidence=[item for item in evidence if [item.source,item.source_version] in valid]
                payload['automatic_pairs']=pairs
                if not pairs:evidence=[]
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


def invalidate_automatic_clarification(actor, server_id, target_source, target_version,
                                       clarification_source, clarification_version, clarification_proof, *, store):
    """Invalidate one host-verified automatic correction, preserving proven alternatives.

    The caller must reverify both BB receipts and the clarification's causal
    context under the host publication guard before invoking this operation.
    """
    from .preference_policy import classify_preference_text,is_task_only_clarification
    if actor.platform!='bb' or not isinstance(server_id,str) or not server_id:
        raise ValueError('BB actor and trusted server required')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor)
        target=_source_on(store,conn,tenant,target_source,target_version)
        _,target_proof,target_meta=_evidence_on(store,conn,tenant,target_source,target_version,server_id)
        clarification=_source_on(store,conn,tenant,clarification_source,clarification_version)
        _,stored,clarification_meta=_evidence_on(store,conn,tenant,clarification_source,clarification_version,server_id)
        if not target or not target_proof or not clarification or stored!=clarification_proof:
            raise ConflictError('clarification source changed')
        context=stored.get('automatic_context')
        classified=classify_preference_text(target[1].decode('utf-8'))
        if (not is_task_only_clarification(clarification[1].decode('utf-8'))
                or not context or context['rootEventId']!=target_proof['source_event_id']
                or context['rootSequence']!=target_proof['sequence']
                or target_meta['session_id']!=clarification_meta['session_id']
                or classified is None or classified[2]!='correction'):
            raise ConflictError('clarification target unavailable')
        axis=classified[0];slot=_slot(store,tenant,axis);boundary=_read_on(store,conn,tenant,slot,server_id)
        history=_history_on(store,conn,tenant,slot,server_id)
        current=history[-1] if history and history[-1]['boundary']==boundary and history[-1].get('active',True) else None
        ref=[target_source,target_version]
        if conn.execute('SELECT 1 FROM memory_task_only_sources WHERE tenant_id=? AND source_id=? AND version=?',(tenant,target_source,target_version)).fetchone():
            return {'status':'not_applied'}
        conn.execute('INSERT INTO memory_task_only_sources VALUES (?,?,?)',(tenant,target_source,target_version))
        if not current or not any(ref in pair['sources'] for pair in current.get('automatic_pairs',[])):
            return {'status':'invalidated','axis':axis}
        erase_dependent_decisions_on(store,conn,tenant,target_source,preserve_history=True,source_version=target_version)
        new_boundary=max(boundary or 0,stored['ingress_order'])
        if boundary is None or new_boundary>boundary:
            updated=_history_on(store,conn,tenant,slot,server_id)
            latest=updated[-1] if updated else None
            if latest and latest.get('active',True) and latest['boundary']==boundary:
                version=latest.pop('version');latest['boundary']=new_boundary
                wrapped,blob=encrypt_record(store._kek,json.dumps(latest,separators=(',',':')).encode(),tenant_id=tenant,
                    entity_kind='preference_state',entity_id=slot,version=version)
                conn.execute("DELETE FROM memory_keys WHERE tenant_id=? AND entity_kind='preference_state' AND entity_id=? AND version=?",(tenant,slot,version))
                store._put_record_dek(conn,tenant_id=tenant,entity_kind='preference_state',entity_id=slot,version=version,wrapped_dek=wrapped,now=utcnow_iso())
                conn.execute('UPDATE memory_preference_states SET payload_enc=? WHERE tenant_id=? AND slot_hash=? AND version=?',(blob,tenant,slot,version))
            _advance_on(store,conn,tenant,slot,server_id,new_boundary)
        return {'status':'invalidated','axis':axis}
