"""Exact Desktop confirmation commands without digit-bearing opaque IDs."""
from __future__ import annotations

import uuid
import re

from .validation import ValidationError


def confirmation_command(claim_id: str, version: int) -> str:
    try:
        identity=uuid.UUID(claim_id)
    except (ValueError,TypeError,AttributeError) as exc:
        raise ValidationError('claim_id: invalid') from exc
    if str(identity) != claim_id or type(version) is not int or not 1 <= version <= 2**63-1:
        raise ValidationError('confirmation target: invalid')
    letters=str.maketrans('0123456789abcdef','abcdefghijklmnop')
    token=identity.hex.translate(letters)
    return f'/memory confirm {token} {format(version,"x").translate(letters)}'


def parse_confirmation_command(text: str) -> tuple[str, int] | None:
    if not isinstance(text,str):
        return None
    match=re.fullmatch(r'/memory confirm ([a-p]{32}) ([b-p][a-p]{0,15})',text)
    if match is None:
        return None
    digits=str.maketrans('abcdefghijklmnop','0123456789abcdef')
    version=int(match.group(2).translate(digits),16)
    if version > 2**63-1:
        return None
    identity=str(uuid.UUID(hex=match.group(1).translate(digits)))
    return identity,version


def confirmation_spans_on(store,conn,tenant,claim):
    """Return exact command spans and conservative preview counts."""
    from .crypto import CryptoError
    from .store import utcnow_iso
    links=conn.execute('''SELECT DISTINCT a.claim_version,a.source_id,a.source_version,s.deleted_at,j.redacted,j.expires_at
        FROM memory_claim_authorizations a JOIN memory_sources s ON s.tenant_id=a.tenant_id AND s.id=a.source_id
        LEFT JOIN memory_journal j ON j.tenant_id=a.tenant_id AND j.source_id=a.source_id
        WHERE a.tenant_id=? AND a.claim_id=?''',(tenant,claim)).fetchall()
    spans=[]; unavailable=set(); changed=set(); sources=set()
    for link in links:
        sid=link['source_id']
        if link['deleted_at'] is not None: continue
        sources.add(sid)
        if link['redacted'] is None or link['redacted'] or not link['expires_at'] or link['expires_at'] <= utcnow_iso():
            unavailable.add(sid); continue
        row=conn.execute('SELECT * FROM memory_source_versions WHERE tenant_id=? AND source_id=? AND version=? AND deletion_state=\'active\'',
                         (tenant,sid,link['source_version'])).fetchone()
        if row is None:
            unavailable.add(sid); continue
        try:
            text=store._decrypt_version(conn,tenant,sid,row)[0].decode('utf-8')
            target=parse_confirmation_command(text)
        except (CryptoError,UnicodeError,ValueError,LookupError,TypeError):
            unavailable.add(sid); continue
        if target is None or target[0]!=claim or target[1] not in (link['claim_version']-1,link['claim_version']):
            unavailable.add(sid); continue
        spans.append({'source_id':sid,'source_version':link['source_version'],'span_start':0,'span_end':len(text)})
        newest=store._newest_active_version(conn,tenant,sid)
        if newest is not None and newest['version'] != link['source_version']: changed.add(sid)
    return spans,len(sources),len(changed),len(unavailable)
