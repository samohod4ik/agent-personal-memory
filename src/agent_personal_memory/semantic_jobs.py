"""Bounded semantic-pair admission, using the existing durable job ledger."""
import json
import time

from .crypto import derive_lookup_key, keyed_lookup_hash
from .owner_attestation import _source_on
from .store import ConflictError


def _key(store, tenant, refs, policy):
    if (not isinstance(refs,list) or len(refs)!=2 or len({tuple(ref) for ref in refs})!=2
            or any(not isinstance(ref,list) or len(ref)!=2 or not isinstance(ref[0],str)
                   or type(ref[1]) is not int or ref[1]<1 for ref in refs)
            or not isinstance(policy,str) or not policy):
        raise ValueError('two exact source versions and policy are required')
    return keyed_lookup_hash(derive_lookup_key(store._kek),tenant,'semantic-job',
                             json.dumps([sorted(refs),policy],separators=(',',':')))


def semantic_job(actor, refs, policy, *, store, action='read', verdict=None, input_tokens=0, output_tokens=0):
    """Admit exactly once; interrupted attempts never silently launch again."""
    if action not in ('read','admit','complete','not_started'):
        raise ValueError('unknown semantic job action')
    with store._tx() as conn:
        tenant=store._ensure_principal_on(conn,actor);key=_key(store,tenant,refs,policy)
        row=conn.execute('SELECT state,owner,calls FROM memory_jobs WHERE tenant_id=? AND job_key=?',(tenant,key)).fetchone()
        if action=='read':
            if not row:return 'new'
            if row['state']=='completed' and row['owner'] in ('distinct','same','unknown'):
                return row['owner']
            return 'uncertain' if row['calls'] else 'new'
        if action=='admit':
            if row and row['calls']:return 'uncertain'
            if any(type(value) is not int or value<0 for value in (input_tokens,output_tokens)):
                raise ValueError('invalid semantic budget reservation')
            for sid,version in refs:
                if not _source_on(store,conn,tenant,sid,version) or conn.execute(
                        'SELECT 1 FROM memory_task_only_sources WHERE tenant_id=? AND source_id=? AND version=?',
                        (tenant,sid,version)).fetchone():raise ConflictError('semantic source unavailable')
            ordered=sorted(refs)
            conn.execute('INSERT OR REPLACE INTO memory_semantic_jobs VALUES(?,?,?,?,?,?,?,?)',
                         (tenant,key,ordered[0][0],ordered[0][1],ordered[1][0],ordered[1][1],'running',None))
            conn.execute("INSERT OR REPLACE INTO memory_jobs VALUES(?,?,?,'running',?,'semantic',1,?,?)",
                         (tenant,key,key,time.time()+120,input_tokens,output_tokens))
            return 'admitted'
        if not row or row['state']!='running' or row['owner']!='semantic':
            raise ConflictError('semantic admission changed')
        if action=='not_started':
            conn.execute('DELETE FROM memory_jobs WHERE tenant_id=? AND job_key=?',(tenant,key))
            conn.execute('DELETE FROM memory_semantic_jobs WHERE tenant_id=? AND job_key=?',(tenant,key))
            return 'new'
        if verdict not in ('distinct','same','unknown'):raise ValueError('invalid semantic verdict')
        conn.execute("UPDATE memory_jobs SET state='completed',owner=?,lease_until=0 WHERE tenant_id=? AND job_key=?",(verdict,tenant,key))
        conn.execute("UPDATE memory_semantic_jobs SET state='completed',verdict=? WHERE tenant_id=? AND job_key=?",(verdict,tenant,key))
        return verdict
