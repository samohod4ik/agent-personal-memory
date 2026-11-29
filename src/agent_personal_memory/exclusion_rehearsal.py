"""Private exact-source history-only rehearsal; distinct from trusted forget."""
from __future__ import annotations

from .layered_store import invalidate_generation_on, read_projection
from .store import ConflictError, PersonalMemoryStore, utcnow_iso
from .types import Actor
from .validation import content_hash_for


def exclude_exact_sources(actor: Actor, targets: list[dict], *, store: PersonalMemoryStore,
                          reviewed_projections: dict[str, str] | None = None) -> None:
    if not targets or len({item.get('source_id') for item in targets}) != len(targets):
        raise ConflictError('invalid exclusion targets')
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        ids = [item.get('source_id') for item in targets]
        if any(not isinstance(sid, str) or not sid for sid in ids):
            raise ConflictError('invalid exclusion targets')
        earliest = None
        originals = []
        for item in targets:
            sid = item['source_id']
            source = conn.execute('''SELECT s.created_at FROM memory_sources s JOIN memory_journal j
                ON j.source_id=s.id AND j.tenant_id=s.tenant_id
                WHERE s.id=? AND s.tenant_id=? AND s.deleted_at IS NULL AND j.redacted=0 AND j.expires_at>?''',
                (sid, tenant, utcnow_iso())).fetchone()
            version = store._newest_active_version(conn, tenant, sid) if source else None
            if not version or type(item.get('version')) is not int or version['version'] != item['version'] or version['id'] != item.get('source_version_id'):
                raise ConflictError('excluded source revision changed')
            snapshot, _, _ = store._decrypt_version(conn, tenant, sid, version)
            if content_hash_for(snapshot) != item.get('content_hash'):
                raise ConflictError('excluded source content changed')
            originals.append(snapshot.decode('utf-8'))
            if conn.execute('SELECT 1 FROM memory_quarantined_sources WHERE tenant_id=? AND source_id=?', (tenant, sid)).fetchone():
                raise ConflictError('source already quarantined')
            earliest = min(earliest, source['created_at']) if earliest else source['created_at']
        marks = ','.join('?' for _ in ids)
        for table in ('memory_support', 'memory_evidence', 'memory_relations'):
            if conn.execute(f'SELECT 1 FROM {table} WHERE tenant_id=? AND source_id IN ({marks}) LIMIT 1', (tenant, *ids)).fetchone():
                raise ConflictError('excluded source has dependent records')
        if conn.execute(f'SELECT 1 FROM memory_source_lineage WHERE tenant_id=? AND parent_source_id IN ({marks}) AND source_id NOT IN ({marks}) LIMIT 1', (tenant, *ids, *ids)).fetchone():
            raise ConflictError('excluded source has external descendants')
        if conn.execute("SELECT 1 FROM memory_jobs WHERE tenant_id=? AND state IN ('running','batch_running') LIMIT 1", (tenant,)).fetchone():
            raise ConflictError('consolidation is running')
        projections = conn.execute('SELECT * FROM memory_projections WHERE tenant_id=? AND created_at>=?',
                                   (tenant, earliest)).fetchall()
        if projections:
            if not isinstance(reviewed_projections,dict) or {row['id']:row['fingerprint'] for row in projections} != reviewed_projections:
                raise ConflictError('new projection requires dependency review')
            allowed={'bounds','candidates','children','claim_ids','coverage','evidence','method','model_attempt',
                     'period','reviews','start','text','timezone','usage'}
            def has_target(value):
                if isinstance(value,dict): return any(has_target(v) for v in value.values())
                if isinstance(value,list): return any(has_target(v) for v in value)
                return isinstance(value,str) and (value in ids or any(text and text in value for text in originals))
            for row in projections:
                payload=read_projection(store,conn,tenant,row)
                if (not isinstance(payload,dict) or set(payload)-allowed or payload.get('method')!='extractive'
                    or any(payload.get(k) for k in ('text','children','claim_ids','candidates','reviews'))
                    or not isinstance(payload.get('evidence'),dict)
                    or set(payload['evidence'])!={'review_version','sources','claims','children','capture_windows'}
                    or payload['evidence'].get('claims') or payload['evidence'].get('children')
                    or not isinstance(payload['evidence'].get('sources'),list)
                    or any(not isinstance(x,list) or len(x)!=4 or has_target(x[1:]) for x in payload['evidence']['sources'])
                    or has_target(payload['evidence']['capture_windows'])
                    or has_target({k:v for k,v in payload.items() if k!='evidence'})):
                    raise ConflictError('reviewed projection has substantive dependencies')
        for item in targets:
            conn.execute('INSERT INTO memory_quarantined_sources VALUES (?,?)', (tenant, item['source_id']))
            conn.execute('INSERT INTO memory_maintenance_exclusions VALUES (?,?,?,?,?)',
                (tenant, item['source_id'], item['version'], item['source_version_id'], item['content_hash']))
        invalidate_generation_on(conn, tenant)
