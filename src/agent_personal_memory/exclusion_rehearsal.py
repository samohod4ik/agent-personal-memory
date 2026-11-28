"""Private exact-source history-only rehearsal; distinct from trusted forget."""
from __future__ import annotations

from .layered_store import invalidate_generation_on
from .store import ConflictError, PersonalMemoryStore, utcnow_iso
from .types import Actor
from .validation import content_hash_for


def exclude_exact_sources(actor: Actor, targets: list[dict], *, store: PersonalMemoryStore) -> None:
    if not targets or len({item.get('source_id') for item in targets}) != len(targets):
        raise ConflictError('invalid exclusion targets')
    with store._tx() as conn:
        tenant = store._ensure_principal_on(conn, actor)
        ids = [item.get('source_id') for item in targets]
        if any(not isinstance(sid, str) or not sid for sid in ids):
            raise ConflictError('invalid exclusion targets')
        earliest = None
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
        if conn.execute('SELECT 1 FROM memory_projections WHERE tenant_id=? AND created_at>=? LIMIT 1', (tenant, earliest)).fetchone():
            raise ConflictError('new projection requires dependency review')
        for item in targets:
            conn.execute('INSERT INTO memory_quarantined_sources VALUES (?,?)', (tenant, item['source_id']))
            conn.execute('INSERT INTO memory_maintenance_exclusions VALUES (?,?,?,?,?)',
                (tenant, item['source_id'], item['version'], item['source_version_id'], item['content_hash']))
        invalidate_generation_on(conn, tenant)
