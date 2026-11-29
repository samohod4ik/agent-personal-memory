"""SQLite schema foundation for the agent-personal-memory store."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .crypto import (
    FIELD_CONTENT,
    FIELD_EXPLANATION,
    FIELD_LOCATOR,
    FIELD_METADATA,
    FIELD_SNAPSHOT,
    CryptoError,
    decrypt_field,
    decrypt_record,
    derive_lookup_key,
    encrypt_field,
    encrypt_record,
    ensure_master_key,
    field_aad,
    keyed_lookup_hash,
    new_dek,
    record_aad,
    unwrap_dek,
    wrap_dek,
)
from .erasure import ErasureReceipt, compact_sqlite_store, new_erasure_receipt
from .lifecycle import ACTIVE_READ_STATES, CHANGE_REASONS, MemoryState
from .types import Actor
from .validation import (
    DEFAULT_MEMORY_MODE,
    MEMORY_MODES,
    ValidationError,
    canonicalize_metadata,
    confirmation_source_is_reliable,
    validate_correct_fields,
    validate_create_candidate_fields,
    validate_memory_mode,
    validate_valid_time_order,
    validate_list_limit,
    validate_optional_claim_kind,
    validate_optional_source_kind,
    validate_register_fields,
    validate_source_ids,
    content_hash_for,
)

logger = logging.getLogger("plugins.personal-memory")

SCHEMA_VERSION = 15

_CREATE_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS memory_schema (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_principals (
        id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        user_id TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (platform, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_sources (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        keyed_lookup_hash TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        deleted_at TEXT,
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_source_versions (
        id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        snapshot_enc BLOB,
        locator_enc BLOB,
        metadata_enc BLOB,
        content_hash TEXT NOT NULL DEFAULT '',
        observed_at TEXT NOT NULL,
        retention_class TEXT NOT NULL DEFAULT '',
        deletion_state TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL,
        UNIQUE (source_id, version),
        FOREIGN KEY (source_id) REFERENCES memory_sources(id),
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_claims (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        claim_kind TEXT NOT NULL,
        created_at TEXT NOT NULL,
        deleted_at TEXT,
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_claim_versions (
        id TEXT PRIMARY KEY,
        claim_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'candidate',
        sensitivity TEXT NOT NULL DEFAULT '',
        content_enc BLOB,
        confidence REAL,
        explanation_enc BLOB,
        valid_from TEXT,
        valid_to TEXT,
        expires_at TEXT,
        supersedes_id TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (claim_id, version),
        FOREIGN KEY (claim_id) REFERENCES memory_claims(id),
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_support (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id),
        FOREIGN KEY (claim_id) REFERENCES memory_claims(id),
        FOREIGN KEY (source_id) REFERENCES memory_sources(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT,
        actor_id TEXT,
        action TEXT NOT NULL,
        target_kind TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL,
        policy_reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_keys (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        entity_kind TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        wrapped_dek BLOB NOT NULL,
        created_at TEXT NOT NULL,
        destroyed_at TEXT,
        UNIQUE (tenant_id, entity_kind, entity_id, version),
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
)

_V2_SCHEMA_SQL = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_sources_lookup
      ON memory_sources(tenant_id, source_kind, keyed_lookup_hash)
      WHERE keyed_lookup_hash <> ''
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_source_versions_tenant_insert
    BEFORE INSERT ON memory_source_versions
    FOR EACH ROW
    WHEN NEW.tenant_id <> (
        SELECT tenant_id FROM memory_sources WHERE id = NEW.source_id
    )
    BEGIN
        SELECT RAISE(ABORT, 'source version tenant mismatch');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_source_versions_tenant_update
    BEFORE UPDATE ON memory_source_versions
    FOR EACH ROW
    WHEN NEW.tenant_id <> (
        SELECT tenant_id FROM memory_sources WHERE id = NEW.source_id
    )
    BEGIN
        SELECT RAISE(ABORT, 'source version tenant mismatch');
    END
    """,
)

_V3_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS memory_deletion_manifest (
        receipt_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        target_kind TEXT NOT NULL,
        outcome TEXT NOT NULL,
        erased_at TEXT NOT NULL,
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id)
    )
    """,
)

_V4_SCHEMA_SQL = (
    """
    ALTER TABLE memory_principals
    ADD COLUMN memory_mode TEXT NOT NULL DEFAULT 'auto_insight'
    """,
)

_V5_SCHEMA_SQL = (
    """
    ALTER TABLE memory_claim_versions
    ADD COLUMN change_reason TEXT
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_claim_links (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        from_claim_id TEXT NOT NULL,
        to_claim_id TEXT NOT NULL,
        relation TEXT NOT NULL CHECK (relation = 'supersedes'),
        status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected')),
        to_version INTEGER NOT NULL,
        origin TEXT NOT NULL,
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        UNIQUE (tenant_id, from_claim_id, to_claim_id),
        FOREIGN KEY (tenant_id) REFERENCES memory_principals(id),
        FOREIGN KEY (from_claim_id) REFERENCES memory_claims(id),
        FOREIGN KEY (to_claim_id) REFERENCES memory_claims(id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_claim_links_to
      ON memory_claim_links(tenant_id, to_claim_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_claim_links_from
      ON memory_claim_links(tenant_id, from_claim_id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_claim_links_tenant_insert
    BEFORE INSERT ON memory_claim_links
    FOR EACH ROW
    WHEN NEW.tenant_id <> (
        SELECT tenant_id FROM memory_claims WHERE id = NEW.from_claim_id
    ) OR NEW.tenant_id <> (
        SELECT tenant_id FROM memory_claims WHERE id = NEW.to_claim_id
    )
    BEGIN
        SELECT RAISE(ABORT, 'claim link tenant mismatch');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_claim_links_tenant_update
    BEFORE UPDATE ON memory_claim_links
    FOR EACH ROW
    WHEN NEW.tenant_id <> (
        SELECT tenant_id FROM memory_claims WHERE id = NEW.from_claim_id
    ) OR NEW.tenant_id <> (
        SELECT tenant_id FROM memory_claims WHERE id = NEW.to_claim_id
    )
    BEGIN
        SELECT RAISE(ABORT, 'claim link tenant mismatch');
    END
    """,
)

AUDIT_ACTIONS = frozenset(
    {
        "source.register",
        "source.get",
        "claim.create_candidate",
        "claim.confirm",
        "claim.correct",
        "claim.list",
        "claim.query",
        "claim.erase",
        "source.query",
        "source.erase",
        "owner.export",
        "claim.explain",
        "actor.set_memory_mode",
        "claim.link_propose",
        "claim.link_accept",
        "claim.link_reject",
        "claim.retract",
        "claim.supersede",
        "claim.history",
    }
)
AUDIT_TARGET_KINDS = frozenset(
    {
        "source",
        "source_version",
        "claim",
        "claim_version",
        "export",
        "principal",
        "claim_link",
    }
)
AUDIT_OUTCOMES = frozenset(
    {
        "created",
        "replayed",
        "version_appended",
        "denied",
        "rejected",
        "confirmed",
        "superseded",
        "erased",
        "exported",
        "explained",
        "updated",
        "proposed",
        "accepted",
        "declined",
        "retracted",
    }
)
AUDIT_REASONS = frozenset(
    {
        "",
        "not_found",
        "validation_failed",
        "idempotent_replay",
        "content_changed",
        "confirmation_required",
        "invalid_transition",
        "auto_core_reply_length",
    }
)


class SchemaVersionError(RuntimeError):
    """Raised when the on-disk schema is newer than this package build."""


class NotFoundError(LookupError):
    """Raised when a record is missing or not visible to the actor."""


class ConflictError(RuntimeError):
    """Raised when source registration cannot be reconciled."""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _export_bytes(value: bytes) -> str | dict[str, str]:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "encoding": "base64",
            "data": base64.b64encode(value).decode("ascii"),
        }


def _source_label(metadata: object) -> str:
    if isinstance(metadata, dict):
        title = metadata.get("title")
        if isinstance(title, str):
            return title
    return ""


def default_data_dir() -> Path:
    override = (os.environ.get("PERSONAL_MEMORY_DATA_DIR") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".agent-personal-memory"


@dataclass(frozen=True)
class ErasureImpact:
    """Actor-scoped conservative generated-output purge scope, version 2."""
    generated_count: int
    lineage_count: int
    fingerprint: str
    confirmation_sources: int = 0
    confirmation_changed: int = 0
    confirmation_unavailable: int = 0


_LEGACY_UNPROVEN_AUTO = """(
    v.state='confirmed'
    AND (v.change_reason IS NULL OR v.change_reason<>'owner_confirmed')
    AND EXISTS (SELECT 1 FROM memory_support x JOIN memory_sources s
        ON s.tenant_id=x.tenant_id AND s.id=x.source_id
        WHERE x.tenant_id=c.tenant_id AND x.claim_id=c.id AND s.source_kind='auto_insight_turn')
)"""

_LEGACY_LIVE_ORIGINAL = """EXISTS (SELECT 1 FROM memory_evidence e
    JOIN memory_support x ON x.tenant_id=e.tenant_id AND x.claim_id=e.claim_id AND x.source_id=e.source_id
    JOIN memory_sources s ON s.tenant_id=e.tenant_id AND s.id=e.source_id
    JOIN memory_journal j ON j.tenant_id=e.tenant_id AND j.source_id=e.source_id
    JOIN memory_source_versions sv ON sv.tenant_id=e.tenant_id AND sv.source_id=e.source_id AND sv.version=e.source_version
    JOIN memory_keys k ON k.tenant_id=e.tenant_id AND k.entity_kind='source' AND k.entity_id=e.source_id AND k.version=e.source_version
    WHERE e.tenant_id=c.tenant_id AND e.claim_id=c.id AND e.claim_version=v.version AND s.source_kind='auto_insight_turn'
    AND s.deleted_at IS NULL AND j.redacted=0 AND j.expires_at>strftime('%Y-%m-%dT%H:%M:%SZ','now')
    AND sv.deletion_state='active' AND k.destroyed_at IS NULL
    AND sv.version=(SELECT MAX(v2.version) FROM memory_source_versions v2 WHERE v2.tenant_id=e.tenant_id AND v2.source_id=e.source_id)
    AND NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=e.tenant_id AND q.source_id=e.source_id)
    AND NOT EXISTS (SELECT 1 FROM memory_maintenance_exclusions x2 WHERE x2.tenant_id=e.tenant_id AND x2.source_id=e.source_id))"""


class PersonalMemoryStore:
    SCHEMA_VERSION = SCHEMA_VERSION

    def __init__(self, data_dir: str | Path | None = None, *, registry_dir: str | Path | None = None,
                 registry_initialize: bool = False) -> None:
        self.data_dir = Path(data_dir or default_data_dir())
        self._registry = None
        if registry_initialize and registry_dir is None:
            raise ValueError('registry_initialize requires registry_dir')
        if registry_dir is not None:
            from .revision_registry import RegistryError, RevisionRegistry
            registry_path = Path(registry_dir)
            if registry_path.resolve().is_relative_to(self.data_dir.resolve()):
                raise RegistryError('registry must be outside the memory directory')
            self._registry = RevisionRegistry(registry_path, initialize=registry_initialize)
            if not registry_initialize and (not (self.data_dir / 'personal_memory.db').is_file()
                                            or not (self.data_dir / 'master.key').is_file()):
                raise RegistryError('memory database or key unavailable')
        # Restrictive mode on a directory we create so the db/wal/outbox
        # inside inherit owner-only custody; a pre-existing user dir keeps
        # its mode (no chmod of foreign dirs), and non-POSIX filesystems
        # harmlessly ignore the mode bits.
        os.makedirs(str(self.data_dir), mode=0o700, exist_ok=True)
        self.db_path = self.data_dir / "personal_memory.db"
        self.key_path = self.data_dir / "master.key"
        self._kek = ensure_master_key(self.key_path)
        if self._registry:
            self._registry.store_marker = self._registry._mac(['store-key', self._kek.hex()])
            self._registry.location_marker = self._registry._mac(['store-location', str(self.data_dir.resolve())])
        self._lock = threading.RLock()
        self._authorization_read_scope = threading.local()
        with self._registry.locked() if self._registry else nullcontext():
            self._init_db()
            if not self._registry:
                conn = self._connect()
                try:
                    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_registry_binding'").fetchone()
                    if exists and conn.execute('SELECT 1 FROM memory_registry_binding LIMIT 1').fetchone():
                        from .revision_registry import RegistryError
                        raise RegistryError('this store requires its independent registry')
                finally:
                    conn.close()
            if self._registry:
                conn = self._connect()
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    if registry_initialize:
                        conn.execute('CREATE TABLE IF NOT EXISTS memory_registry_binding (store_marker TEXT NOT NULL)')
                        if conn.execute('SELECT 1 FROM memory_registry_binding LIMIT 1').fetchone():
                            raise RegistryError('store is already bound to a registry')
                        conn.execute('INSERT INTO memory_registry_binding VALUES (?)', (self._registry.store_marker,))
                        self._registry.append(self._registry.snapshot(conn))
                    else:
                        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_registry_binding'").fetchone():
                            raise RegistryError('store has no registry binding; offline reconciliation required')
                        binding = conn.execute('SELECT store_marker FROM memory_registry_binding').fetchone()
                        if binding is None or binding[0] != self._registry.store_marker:
                            raise RegistryError('store binding does not match registry')
                        self._registry.check(conn)
                    conn.execute('COMMIT')
                except Exception:
                    conn.execute('ROLLBACK')
                    raise
                finally:
                    conn.close()

    @contextmanager
    def verified_claim_scope(self, allowed: set[tuple[str, int]], publication_guard=None):
        """Limit event-bound current claims to a host-verified read snapshot."""
        previous=getattr(self._authorization_read_scope,'allowed',None)
        previous_guard=getattr(self._authorization_read_scope,'publication_guard',None)
        self._authorization_read_scope.allowed=frozenset(allowed)
        self._authorization_read_scope.publication_guard=publication_guard
        try:
            yield
        finally:
            self._authorization_read_scope.allowed=previous
            self._authorization_read_scope.publication_guard=previous_guard

    def publication_guard(self):
        guard=getattr(self._authorization_read_scope,'publication_guard',None)
        return guard() if guard is not None else nullcontext()

    @contextmanager
    def transaction_deadline(self, deadline: float):
        previous=getattr(self._authorization_read_scope,'deadline',None)
        self._authorization_read_scope.deadline=min(previous,deadline) if previous is not None else deadline
        try:
            yield
        finally:
            self._authorization_read_scope.deadline=previous

    def _transaction_remaining(self):
        deadline=getattr(self._authorization_read_scope,'deadline',None)
        if deadline is None: return None
        remaining=deadline-time.monotonic()
        if remaining <= 0: raise TimeoutError('memory transaction deadline exceeded')
        return min(30.0,remaining)

    def _claim_authorization_visible_on(self, conn, tenant, claim, version):
        bound=conn.execute('''SELECT 1 FROM memory_claim_authorizations a JOIN memory_claim_versions v
            ON v.tenant_id=a.tenant_id AND v.claim_id=a.claim_id
            WHERE a.tenant_id=? AND a.claim_id=? AND v.version=? AND v.state='confirmed' LIMIT 1''',
                           (tenant,claim,version)).fetchone()
        allowed=getattr(self._authorization_read_scope,'allowed',None)
        return not bound or (allowed is not None and (claim,version) in allowed)

    def _legacy_unproven_auto_on(self, conn, tenant, claim, version):
        return conn.execute('''SELECT 1 FROM memory_claims c JOIN memory_claim_versions v
            ON v.tenant_id=c.tenant_id AND v.claim_id=c.id JOIN memory_principals p ON p.id=c.tenant_id
            WHERE p.platform='bb' AND c.tenant_id=? AND c.id=? AND v.version=? AND ''' +
            _LEGACY_UNPROVEN_AUTO, (tenant,claim,version)).fetchone() is not None

    def _legacy_original_available_on(self, conn, tenant, claim, version):
        return conn.execute('''SELECT 1 FROM memory_claims c JOIN memory_claim_versions v
            ON v.tenant_id=c.tenant_id AND v.claim_id=c.id WHERE c.tenant_id=? AND c.id=? AND v.version=? AND '''+
            _LEGACY_LIVE_ORIGINAL,(tenant,claim,version)).fetchone() is not None

    def _claim_current_visible_on(self, conn, tenant, claim, version):
        if not self._claim_authorization_visible_on(conn,tenant,claim,version): return False
        if not self._legacy_unproven_auto_on(conn,tenant,claim,version): return True
        if not self._legacy_original_available_on(conn,tenant,claim,version): return False
        allowed=getattr(self._authorization_read_scope,'allowed',None)
        return (allowed is not None and (claim,version) in allowed and conn.execute(
            'SELECT 1 FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=? AND claim_version=? AND active=1',
            (tenant,claim,version)).fetchone() is not None)

    def _connect(self, timeout: float = 30) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        if self._registry:
            conn.execute("PRAGMA synchronous = FULL")
        conn.execute(f"PRAGMA busy_timeout = {max(1,int(timeout*1000))}")
        conn.execute("PRAGMA secure_delete = ON")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        remaining=self._transaction_remaining()
        acquired=self._lock.acquire() if remaining is None else self._lock.acquire(timeout=remaining)
        if not acquired:
            raise TimeoutError('memory transaction lock timed out')
        try:
            remaining=self._transaction_remaining()
            with self._registry.locked(timeout=remaining if remaining is not None else 30) if self._registry else nullcontext():
                remaining=self._transaction_remaining()
                conn = self._connect(timeout=remaining if remaining is not None else 30)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if self._registry:
                        from .revision_registry import RegistryError
                        binding = conn.execute("SELECT store_marker FROM memory_registry_binding").fetchall()
                        if len(binding) != 1 or binding[0][0] != self._registry.store_marker:
                            raise RegistryError('store registry binding changed')
                        self._registry.check(conn)
                    self._transaction_remaining()
                    yield conn
                    self._transaction_remaining()
                    if self._registry:
                        binding = conn.execute("SELECT store_marker FROM memory_registry_binding").fetchall()
                        if len(binding) != 1 or binding[0][0] != self._registry.store_marker:
                            raise RegistryError('store registry binding changed')
                        self._registry.append(self._registry.snapshot(conn))
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
        finally:
            self._lock.release()

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = self._read_schema_version(conn)
                if current > self.SCHEMA_VERSION:
                    raise SchemaVersionError(
                        f"Unknown future schema version: {current}"
                    )
                if current < 1:
                    for statement in _CREATE_SCHEMA_SQL:
                        conn.execute(statement)
                if current < 2:
                    for statement in _V2_SCHEMA_SQL:
                        conn.execute(statement)
                if current < 3:
                    for statement in _V3_SCHEMA_SQL:
                        conn.execute(statement)
                if current < 4:
                    for statement in _V4_SCHEMA_SQL:
                        conn.execute(statement)
                if current < 5:
                    for statement in _V5_SCHEMA_SQL:
                        conn.execute(statement)
                if current < 6:
                    from .layered_store import SCHEMA
                    for statement in SCHEMA:
                        conn.execute(statement)
                if current < 7:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_quarantined_sources (
                        tenant_id TEXT NOT NULL, source_id TEXT NOT NULL,
                        PRIMARY KEY(tenant_id,source_id), FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                if current < 8:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_owner_attestations (
                        tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL,
                        payload_enc BLOB NOT NULL, PRIMARY KEY(tenant_id,source_id,version),
                        FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                if current < 9:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_owner_attestations (
                        tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL,
                        payload_enc BLOB NOT NULL, PRIMARY KEY(tenant_id,source_id,version),
                        FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_preference_watermarks (
                        tenant_id TEXT NOT NULL, slot_hash TEXT NOT NULL, payload_enc BLOB,
                        unavailable INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant_id,slot_hash))""")
                if current < 10:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_preference_states (
                        tenant_id TEXT NOT NULL, slot_hash TEXT NOT NULL, version INTEGER NOT NULL,
                        payload_enc BLOB NOT NULL, PRIMARY KEY(tenant_id,slot_hash,version))""")
                if current < 11:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_preference_frontiers (
                        tenant_id TEXT NOT NULL, slot_hash TEXT NOT NULL, epoch_hash TEXT NOT NULL,
                        payload_enc BLOB, unavailable INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant_id,slot_hash))""")
                if current < 12:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_maintenance_exclusions (
                        tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL,
                        source_version_id TEXT NOT NULL, content_hash TEXT NOT NULL,
                        PRIMARY KEY(tenant_id,source_id), FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                if current < 13:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_claim_authorizations (
                        tenant_id TEXT NOT NULL, claim_id TEXT NOT NULL, claim_version INTEGER NOT NULL,
                        source_id TEXT NOT NULL, source_version INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY(tenant_id,claim_id,claim_version,source_id,source_version),
                        FOREIGN KEY(claim_id) REFERENCES memory_claims(id),
                        FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                if current < 14:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_task_only_sources (
                        tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL,
                        PRIMARY KEY(tenant_id,source_id,version), FOREIGN KEY(source_id) REFERENCES memory_sources(id))""")
                if current < 15:
                    conn.execute("""CREATE TABLE IF NOT EXISTS memory_semantic_jobs (
                        tenant_id TEXT NOT NULL, job_key TEXT NOT NULL, source_a TEXT NOT NULL, version_a INTEGER NOT NULL,
                        source_b TEXT NOT NULL, version_b INTEGER NOT NULL, state TEXT NOT NULL, verdict TEXT,
                        PRIMARY KEY(tenant_id,job_key), FOREIGN KEY(source_a) REFERENCES memory_sources(id),
                        FOREIGN KEY(source_b) REFERENCES memory_sources(id))""")
                if current < self.SCHEMA_VERSION:
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_schema(id, version) VALUES (1, ?)",
                        (self.SCHEMA_VERSION,),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def _read_schema_version(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'memory_schema'"
        ).fetchone()
        if row is None:
            return 0
        version_row = conn.execute(
            "SELECT version FROM memory_schema WHERE id = 1"
        ).fetchone()
        if version_row is None:
            return 0
        return int(version_row[0])

    def _ensure_principal_on(self, conn: sqlite3.Connection, actor: Actor) -> str:
        now = utcnow_iso()
        row = conn.execute(
            "SELECT id, display_name FROM memory_principals "
            "WHERE platform = ? AND user_id = ?",
            (actor.platform, actor.user_id),
        ).fetchone()
        if row:
            if actor.display_name and actor.display_name != row["display_name"]:
                conn.execute(
                    "UPDATE memory_principals SET display_name = ?, updated_at = ? "
                    "WHERE id = ?",
                    (actor.display_name, now, row["id"]),
                )
            return str(row["id"])
        principal_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO memory_principals("
            "id, platform, user_id, display_name, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                principal_id,
                actor.platform,
                actor.user_id,
                actor.display_name,
                now,
                now,
            ),
        )
        return principal_id

    def ensure_principal(self, actor: Actor) -> str:
        with self._tx() as conn:
            return self._ensure_principal_on(conn, actor)

    def _memory_mode_on(self, conn: sqlite3.Connection, tenant_id: str) -> str:
        row = conn.execute(
            "SELECT memory_mode FROM memory_principals WHERE id = ?",
            (tenant_id,),
        ).fetchone()
        if row is None:
            return DEFAULT_MEMORY_MODE
        value = str(row["memory_mode"] or "").strip()
        if value in MEMORY_MODES:
            return value
        return DEFAULT_MEMORY_MODE

    def get_memory_mode(self, actor: Actor) -> str:
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            return self._memory_mode_on(conn, tenant_id)

    def set_memory_mode(self, actor: Actor, mode: str) -> str:
        cleaned = validate_memory_mode(mode)
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            now = utcnow_iso()
            conn.execute(
                "UPDATE memory_principals SET memory_mode = ?, updated_at = ? "
                "WHERE id = ?",
                (cleaned, now, tenant_id),
            )
            self._append_audit(
                conn,
                tenant_id=tenant_id,
                actor_id=tenant_id,
                action="actor.set_memory_mode",
                target_kind="principal",
                target_id=tenant_id,
                outcome="updated",
                policy_reason="",
            )
            return cleaned

    def _put_record_dek(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        entity_kind: str,
        entity_id: str,
        version: int,
        wrapped_dek: bytes,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO memory_keys("
            "id, tenant_id, entity_kind, entity_id, version, wrapped_dek, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                tenant_id,
                entity_kind,
                entity_id,
                version,
                wrapped_dek,
                now,
            ),
        )

    def _get_record_dek(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        entity_kind: str,
        entity_id: str,
        version: int,
    ) -> bytes | None:
        row = conn.execute(
            "SELECT wrapped_dek FROM memory_keys "
            "WHERE tenant_id = ? AND entity_kind = ? AND entity_id = ? "
            "AND version = ? AND destroyed_at IS NULL",
            (tenant_id, entity_kind, entity_id, version),
        ).fetchone()
        if row is None:
            return None
        return bytes(row["wrapped_dek"])

    def encrypt_and_persist_key(
        self,
        plaintext: bytes,
        *,
        tenant_id: str,
        entity_kind: str,
        entity_id: str,
        version: int,
    ) -> tuple[bytes, bytes]:
        wrapped, blob = encrypt_record(
            self._kek,
            plaintext,
            tenant_id=tenant_id,
            entity_kind=entity_kind,
            entity_id=entity_id,
            version=version,
        )
        now = utcnow_iso()
        with self._tx() as conn:
            self._put_record_dek(
                conn,
                tenant_id=tenant_id,
                entity_kind=entity_kind,
                entity_id=entity_id,
                version=version,
                wrapped_dek=wrapped,
                now=now,
            )
        return wrapped, blob

    def decrypt_with_persisted_key(
        self,
        blob: bytes,
        *,
        tenant_id: str,
        entity_kind: str,
        entity_id: str,
        version: int,
    ) -> bytes:
        with self._tx() as conn:
            wrapped = self._get_record_dek(
                conn,
                tenant_id=tenant_id,
                entity_kind=entity_kind,
                entity_id=entity_id,
                version=version,
            )
        if wrapped is None:
            raise LookupError("Wrapped DEK not found")
        return decrypt_record(
            self._kek,
            wrapped,
            blob,
            tenant_id=tenant_id,
            entity_kind=entity_kind,
            entity_id=entity_id,
            version=version,
        )

    def _append_audit(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        actor_id: str,
        action: str,
        target_kind: str,
        target_id: str,
        outcome: str,
        policy_reason: str,
    ) -> None:
        if action not in AUDIT_ACTIONS:
            raise ValueError("audit action is not allowlisted")
        if target_kind not in AUDIT_TARGET_KINDS:
            raise ValueError("audit target_kind is not allowlisted")
        if outcome not in AUDIT_OUTCOMES:
            raise ValueError("audit outcome is not allowlisted")
        if policy_reason not in AUDIT_REASONS:
            raise ValueError("audit policy_reason is not allowlisted")
        conn.execute(
            "INSERT INTO memory_audit("
            "tenant_id, actor_id, action, target_kind, target_id, outcome, "
            "policy_reason, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tenant_id,
                actor_id,
                action,
                target_kind,
                target_id,
                outcome,
                policy_reason,
                utcnow_iso(),
            ),
        )

    def _lookup_source(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        source_kind: str,
        lookup_hash: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, tenant_id, source_kind, created_at, deleted_at "
            "FROM memory_sources "
            "WHERE tenant_id = ? AND source_kind = ? AND keyed_lookup_hash = ?",
            (tenant_id, source_kind, lookup_hash),
        ).fetchone()

    def _newest_active_version(
        self, conn: sqlite3.Connection, tenant_id: str, source_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, source_id, tenant_id, version, snapshot_enc, locator_enc, "
            "metadata_enc, content_hash, observed_at, retention_class, "
            "deletion_state, created_at "
            "FROM memory_source_versions "
            "WHERE source_id = ? AND tenant_id = ? AND deletion_state = 'active' "
            "ORDER BY version DESC LIMIT 1",
            (source_id, tenant_id),
        ).fetchone()

    def _encrypt_source_fields(
        self,
        *,
        tenant_id: str,
        source_id: str,
        version: int,
        snapshot: bytes,
        external_ref: str,
        metadata: dict[str, Any],
    ) -> tuple[bytes, bytes, bytes, bytes]:
        dek = new_dek()
        wrap_aad = record_aad(tenant_id, "source", source_id, version)
        wrapped = wrap_dek(self._kek, dek, wrap_aad)
        snapshot_enc = encrypt_field(
            dek,
            snapshot,
            field_aad(tenant_id, "source", source_id, version, FIELD_SNAPSHOT),
        )
        locator_enc = encrypt_field(
            dek,
            external_ref.encode("utf-8"),
            field_aad(tenant_id, "source", source_id, version, FIELD_LOCATOR),
        )
        metadata_enc = encrypt_field(
            dek,
            canonicalize_metadata(metadata),
            field_aad(tenant_id, "source", source_id, version, FIELD_METADATA),
        )
        return wrapped, snapshot_enc, locator_enc, metadata_enc

    def _insert_source_version(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        source_id: str,
        version: int,
        fields: dict[str, Any],
        now: str,
    ) -> str:
        version_id = str(uuid.uuid4())
        wrapped, snapshot_enc, locator_enc, metadata_enc = self._encrypt_source_fields(
            tenant_id=tenant_id,
            source_id=source_id,
            version=version,
            snapshot=fields["snapshot"],
            external_ref=fields["external_ref"],
            metadata=fields["metadata"],
        )
        conn.execute(
            "INSERT INTO memory_source_versions("
            "id, source_id, tenant_id, version, snapshot_enc, locator_enc, "
            "metadata_enc, content_hash, observed_at, retention_class, "
            "deletion_state, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (
                version_id,
                source_id,
                tenant_id,
                version,
                snapshot_enc,
                locator_enc,
                metadata_enc,
                fields["content_hash"],
                fields["observed_at"],
                fields["retention_class"],
                now,
            ),
        )
        self._put_record_dek(
            conn,
            tenant_id=tenant_id,
            entity_kind="source",
            entity_id=source_id,
            version=version,
            wrapped_dek=wrapped,
            now=now,
        )
        return version_id

    def _register_result(
        self,
        *,
        source_id: str,
        source_version_id: str,
        version: int,
        fields: dict[str, Any],
        created: bool,
        version_created: bool,
    ) -> dict[str, Any]:
        return {
            "source_id": source_id,
            "source_version_id": source_version_id,
            "version": version,
            "source_kind": fields["source_kind"],
            "content_hash": fields["content_hash"],
            "observed_at": fields["observed_at"],
            "retention_class": fields["retention_class"],
            "created": created,
            "version_created": version_created,
        }

    def _replay_or_append(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        source_row: sqlite3.Row,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        source_id = str(source_row["id"])
        newest = self._newest_active_version(conn, tenant_id, source_id)
        if newest is not None and newest["content_hash"] == fields["content_hash"]:
            self._append_audit(
                conn,
                tenant_id=tenant_id,
                actor_id=tenant_id,
                action="source.register",
                target_kind="source",
                target_id=source_id,
                outcome="replayed",
                policy_reason="idempotent_replay",
            )
            return self._register_result(
                source_id=source_id,
                source_version_id=str(newest["id"]),
                version=int(newest["version"]),
                fields={
                    **fields,
                    "observed_at": str(newest["observed_at"]),
                    "retention_class": str(newest["retention_class"]),
                },
                created=False,
                version_created=False,
            )
        next_version = 1 if newest is None else int(newest["version"]) + 1
        now = utcnow_iso()
        version_id = self._insert_source_version(
            conn,
            tenant_id=tenant_id,
            source_id=source_id,
            version=next_version,
            fields=fields,
            now=now,
        )
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action="source.register",
            target_kind="source_version",
            target_id=version_id,
            outcome="version_appended",
            policy_reason="content_changed",
        )
        return self._register_result(
            source_id=source_id,
            source_version_id=version_id,
            version=next_version,
            fields=fields,
            created=False,
            version_created=True,
        )

    def register_source(
        self,
        actor: Actor,
        *,
        source_kind: str,
        external_ref: str,
        content_hash: str,
        snapshot: bytes,
        observed_at: str,
        retention_class: str,
        metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            try:
                fields = validate_register_fields(
                    source_kind=source_kind,
                    external_ref=external_ref,
                    content_hash=content_hash,
                    snapshot=snapshot,
                    observed_at=observed_at,
                    retention_class=retention_class,
                    metadata=metadata,
                )
            except ValidationError as exc:
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="source.register",
                    target_kind="source",
                    target_id="",
                    outcome="rejected",
                    policy_reason="validation_failed",
                )
                pending_error = exc
            if pending_error is None:
                lookup_hash = keyed_lookup_hash(
                    derive_lookup_key(self._kek),
                    tenant_id,
                    fields["source_kind"],
                    fields["external_ref"],
                )
                if self._registry and self._registry.forgotten_lookup(tenant_id, fields['source_kind'], lookup_hash):
                    raise NotFoundError('Source was forgotten')
                existing = self._lookup_source(
                    conn, tenant_id, fields["source_kind"], lookup_hash
                )
                if existing is not None:
                    return self._replay_or_append(
                        conn, tenant_id=tenant_id, source_row=existing, fields=fields
                    )
                source_id = str(uuid.uuid4())
                now = utcnow_iso()
                try:
                    conn.execute(
                        "INSERT INTO memory_sources("
                        "id, tenant_id, source_kind, keyed_lookup_hash, created_at"
                        ") VALUES (?, ?, ?, ?, ?)",
                        (source_id, tenant_id, fields["source_kind"], lookup_hash, now),
                    )
                    version_id = self._insert_source_version(
                        conn,
                        tenant_id=tenant_id,
                        source_id=source_id,
                        version=1,
                        fields=fields,
                        now=now,
                    )
                except sqlite3.IntegrityError:
                    raced = self._lookup_source(
                        conn, tenant_id, fields["source_kind"], lookup_hash
                    )
                    if raced is None:
                        raise ConflictError("Source registration conflict")
                    return self._replay_or_append(
                        conn, tenant_id=tenant_id, source_row=raced, fields=fields
                    )
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="source.register",
                    target_kind="source",
                    target_id=source_id,
                    outcome="created",
                    policy_reason="",
                )
                return self._register_result(
                    source_id=source_id,
                    source_version_id=version_id,
                    version=1,
                    fields=fields,
                    created=True,
                    version_created=True,
                )
        raise pending_error

    def _decrypt_version(
        self, conn: sqlite3.Connection, tenant_id: str, source_id: str, version_row: sqlite3.Row
    ) -> tuple[bytes, str, dict[str, Any]]:
        wrapped = self._get_record_dek(
            conn,
            tenant_id=tenant_id,
            entity_kind="source",
            entity_id=source_id,
            version=int(version_row["version"]),
        )
        if wrapped is None:
            raise LookupError("Wrapped DEK not found")
        version = int(version_row["version"])
        dek = unwrap_dek(
            self._kek, wrapped, record_aad(tenant_id, "source", source_id, version)
        )
        snapshot = decrypt_field(
            dek,
            bytes(version_row["snapshot_enc"]),
            field_aad(tenant_id, "source", source_id, version, FIELD_SNAPSHOT),
        )
        locator = decrypt_field(
            dek,
            bytes(version_row["locator_enc"]),
            field_aad(tenant_id, "source", source_id, version, FIELD_LOCATOR),
        ).decode("utf-8")
        metadata = json.loads(
            decrypt_field(
                dek,
                bytes(version_row["metadata_enc"]),
                field_aad(tenant_id, "source", source_id, version, FIELD_METADATA),
            ).decode("utf-8")
        )
        return snapshot, locator, metadata

    def get_source(self, actor: Actor, source_id: str) -> dict[str, object]:
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            row = conn.execute(
                "SELECT id, source_kind, created_at, deleted_at FROM memory_sources "
                "WHERE id = ? AND tenant_id = ? AND NOT EXISTS "
                "(SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=memory_sources.tenant_id AND q.source_id=memory_sources.id)",
                (source_id, tenant_id),
            ).fetchone()
            version_row = None
            if row is not None:
                version_row = self._newest_active_version(conn, tenant_id, str(row["id"]))
            if row is None or version_row is None:
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="source.get",
                    target_kind="source",
                    target_id="",
                    outcome="denied",
                    policy_reason="not_found",
                )
            else:
                snapshot, locator, metadata = self._decrypt_version(
                    conn, tenant_id, str(row["id"]), version_row
                )
                return {
                    "source_id": str(row["id"]),
                    "source_version_id": str(version_row["id"]),
                    "version": int(version_row["version"]),
                    "source_kind": str(row["source_kind"]),
                    "content_hash": str(version_row["content_hash"]),
                    "observed_at": str(version_row["observed_at"]),
                    "retention_class": str(version_row["retention_class"]),
                    "created_at": str(row["created_at"]),
                    "deleted_at": row["deleted_at"],
                    "deletion_state": str(version_row["deletion_state"]),
                    "external_ref": locator,
                    "metadata": metadata,
                    "snapshot": snapshot,
                }
        raise NotFoundError("Source not found")

    def list_sources(
        self,
        actor: Actor,
        *,
        source_kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        kind = validate_optional_source_kind(source_kind)
        lim = validate_list_limit(limit)
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            sql = (
                "SELECT s.id AS source_id, s.source_kind, v.version, "
                "v.id AS source_version_id, v.content_hash, v.observed_at, "
                "v.retention_class, s.created_at "
                "FROM memory_sources s "
                "JOIN memory_source_versions v "
                "ON v.source_id = s.id AND v.tenant_id = s.tenant_id "
                "WHERE s.tenant_id = ? AND s.deleted_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=s.tenant_id AND q.source_id=s.id) "
                "AND v.deletion_state = 'active' AND v.version = ("
                "SELECT MAX(v2.version) FROM memory_source_versions v2 "
                "WHERE v2.source_id = s.id AND v2.deletion_state = 'active'"
                ")"
            )
            params: list[object] = [tenant_id]
            if kind is not None:
                sql += " AND s.source_kind = ?"
                params.append(kind)
            sql += " ORDER BY v.observed_at DESC, s.id DESC LIMIT ?"
            params.append(lim)
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "source_id": str(row["source_id"]),
                    "source_kind": str(row["source_kind"]),
                    "version": int(row["version"]),
                    "source_version_id": str(row["source_version_id"]),
                    "content_hash": str(row["content_hash"]),
                    "observed_at": str(row["observed_at"]),
                    "retention_class": str(row["retention_class"]),
                    "created_at": str(row["created_at"]),
                }
                for row in rows
            ]

    def _visible_source(
        self, conn: sqlite3.Connection, tenant_id: str, source_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, source_kind, tenant_id, created_at FROM memory_sources "
            "WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=memory_sources.tenant_id AND q.source_id=memory_sources.id)",
            (source_id, tenant_id),
        ).fetchone()

    def _require_visible_sources(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        source_ids: list[str],
    ) -> list[sqlite3.Row]:
        rows: list[sqlite3.Row] = []
        for source_id in source_ids:
            row = self._visible_source(conn, tenant_id, source_id)
            if row is None:
                raise ValidationError("source_ids: not visible")
            rows.append(row)
        return rows

    def _newest_claim_version(
        self, conn: sqlite3.Connection, tenant_id: str, claim_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, claim_id, tenant_id, version, state, sensitivity, "
            "content_enc, confidence, explanation_enc, valid_from, valid_to, "
            "expires_at, supersedes_id, created_at "
            "FROM memory_claim_versions "
            "WHERE claim_id = ? AND tenant_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (claim_id, tenant_id),
        ).fetchone()

    def _lookup_claim(
        self, conn: sqlite3.Connection, tenant_id: str, claim_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, tenant_id, claim_kind, created_at, deleted_at "
            "FROM memory_claims WHERE id = ? AND tenant_id = ?",
            (claim_id, tenant_id),
        ).fetchone()

    def _encrypt_claim_fields(
        self,
        *,
        tenant_id: str,
        claim_id: str,
        version: int,
        content: bytes,
        explanation: str,
    ) -> tuple[bytes, bytes, bytes]:
        dek = new_dek()
        wrap_aad = record_aad(tenant_id, "claim", claim_id, version)
        wrapped = wrap_dek(self._kek, dek, wrap_aad)
        content_enc = encrypt_field(
            dek,
            content,
            field_aad(tenant_id, "claim", claim_id, version, FIELD_CONTENT),
        )
        explanation_enc = encrypt_field(
            dek,
            explanation.encode("utf-8"),
            field_aad(tenant_id, "claim", claim_id, version, FIELD_EXPLANATION),
        )
        return wrapped, content_enc, explanation_enc

    def _decrypt_claim_fields(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        claim_id: str,
        version_row: sqlite3.Row,
    ) -> tuple[bytes, str]:
        version = int(version_row["version"])
        wrapped = self._get_record_dek(
            conn,
            tenant_id=tenant_id,
            entity_kind="claim",
            entity_id=claim_id,
            version=version,
        )
        if wrapped is None:
            raise LookupError("Wrapped DEK not found")
        dek = unwrap_dek(
            self._kek, wrapped, record_aad(tenant_id, "claim", claim_id, version)
        )
        content = decrypt_field(
            dek,
            bytes(version_row["content_enc"]),
            field_aad(tenant_id, "claim", claim_id, version, FIELD_CONTENT),
        )
        explanation = decrypt_field(
            dek,
            bytes(version_row["explanation_enc"]),
            field_aad(tenant_id, "claim", claim_id, version, FIELD_EXPLANATION),
        ).decode("utf-8")
        return content, explanation

    def _insert_support(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        claim_id: str,
        source_ids: list[str],
        now: str,
    ) -> None:
        existing = {
            str(row["source_id"])
            for row in conn.execute(
                "SELECT source_id FROM memory_support WHERE claim_id = ? AND tenant_id = ?",
                (claim_id, tenant_id),
            )
        }
        for source_id in source_ids:
            if source_id in existing:
                continue
            conn.execute(
                "INSERT INTO memory_support("
                "id, tenant_id, claim_id, source_id, created_at"
                ") VALUES (?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), tenant_id, claim_id, source_id, now),
            )
            existing.add(source_id)

    def _insert_claim_version(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        claim_id: str,
        version: int,
        state: MemoryState,
        sensitivity: str,
        content: bytes,
        confidence: float,
        explanation: str,
        valid_from: str | None,
        valid_to: str | None,
        expires_at: str | None,
        supersedes_id: str | None,
        now: str,
        change_reason: str,
    ) -> str:
        if change_reason not in CHANGE_REASONS:
            raise ValueError("change_reason is not allowlisted")
        version_id = str(uuid.uuid4())
        wrapped, content_enc, explanation_enc = self._encrypt_claim_fields(
            tenant_id=tenant_id,
            claim_id=claim_id,
            version=version,
            content=content,
            explanation=explanation,
        )
        conn.execute(
            "INSERT INTO memory_claim_versions("
            "id, claim_id, tenant_id, version, state, sensitivity, content_enc, "
            "confidence, explanation_enc, valid_from, valid_to, expires_at, "
            "supersedes_id, created_at, change_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                version_id,
                claim_id,
                tenant_id,
                version,
                state.value,
                sensitivity,
                content_enc,
                confidence,
                explanation_enc,
                valid_from,
                valid_to,
                expires_at,
                supersedes_id,
                now,
                change_reason,
            ),
        )
        self._put_record_dek(
            conn,
            tenant_id=tenant_id,
            entity_kind="claim",
            entity_id=claim_id,
            version=version,
            wrapped_dek=wrapped,
            now=now,
        )
        return version_id

    def _claim_result(
        self,
        *,
        claim_id: str,
        claim_version_id: str,
        version: int,
        claim_kind: str,
        state: MemoryState,
        sensitivity: str,
        confidence: float,
        expires_at: str | None,
        created_at: str,
        supersedes_id: str | None = None,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "claim_id": claim_id,
            "claim_version_id": claim_version_id,
            "version": version,
            "claim_kind": claim_kind,
            "state": state.value,
            "sensitivity": sensitivity,
            "confidence": confidence,
            "expires_at": expires_at,
            "created_at": created_at,
        }
        if supersedes_id is not None:
            result["supersedes_id"] = supersedes_id
        return result

    def _reject_claim(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        action: str,
        policy_reason: str,
    ) -> None:
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action=action,
            target_kind="claim",
            target_id="",
            outcome="rejected",
            policy_reason=policy_reason,
        )

    def _deny_claim(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        action: str,
    ) -> None:
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action=action,
            target_kind="claim",
            target_id="",
            outcome="denied",
            policy_reason="not_found",
        )

    def _sync_claim_fts_on(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        claim_id: str,
        state: MemoryState,
        sensitivity: str,
        content: bytes,
        explanation: str,
    ) -> None:
        from .fts_index import sync_claim_fts

        text: str | None = None
        if state in ACTIVE_READ_STATES and sensitivity != "restricted":
            try:
                body = content.decode("utf-8")
            except UnicodeDecodeError:
                body = ""
            text = f"{body}\n{explanation}".strip() or None
        sync_claim_fts(
            conn,
            tenant_id=tenant_id,
            claim_id=claim_id,
            text=text,
        )

    def create_candidate(
        self,
        actor: Actor,
        *,
        claim_kind: str,
        content: bytes,
        confidence: float,
        explanation: str | None,
        sensitivity: str,
        source_ids: list[str],
        valid_from: str | None = None,
        valid_to: str | None = None,
        expires_at: str,
    ) -> dict[str, object]:
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            try:
                fields = validate_create_candidate_fields(
                    claim_kind=claim_kind,
                    content=content,
                    confidence=confidence,
                    explanation=explanation,
                    sensitivity=sensitivity,
                    source_ids=source_ids,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    expires_at=expires_at,
                )
                self._require_visible_sources(conn, tenant_id, fields["source_ids"])
            except ValidationError as exc:
                self._reject_claim(
                    conn,
                    tenant_id=tenant_id,
                    action="claim.create_candidate",
                    policy_reason="validation_failed",
                )
                pending_error = exc
            if pending_error is None:
                claim_id = str(uuid.uuid4())
                now = utcnow_iso()
                conn.execute(
                    "INSERT INTO memory_claims("
                    "id, tenant_id, claim_kind, created_at"
                    ") VALUES (?, ?, ?, ?)",
                    (claim_id, tenant_id, fields["claim_kind"], now),
                )
                version_id = self._insert_claim_version(
                    conn,
                    tenant_id=tenant_id,
                    claim_id=claim_id,
                    version=1,
                    state=MemoryState.CANDIDATE,
                    sensitivity=fields["sensitivity"],
                    content=fields["content"],
                    confidence=fields["confidence"],
                    explanation=fields["explanation"],
                    valid_from=fields["valid_from"],
                    valid_to=fields["valid_to"],
                    expires_at=fields["expires_at"],
                    supersedes_id=None,
                    now=now,
                    change_reason="created",
                )
                self._insert_support(
                    conn,
                    tenant_id=tenant_id,
                    claim_id=claim_id,
                    source_ids=fields["source_ids"],
                    now=now,
                )
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="claim.create_candidate",
                    target_kind="claim",
                    target_id=claim_id,
                    outcome="created",
                    policy_reason="",
                )
                self._sync_claim_fts_on(
                    conn,
                    tenant_id=tenant_id,
                    claim_id=claim_id,
                    state=MemoryState.CANDIDATE,
                    sensitivity=fields["sensitivity"],
                    content=fields["content"],
                    explanation=fields["explanation"],
                )
                return self._claim_result(
                    claim_id=claim_id,
                    claim_version_id=version_id,
                    version=1,
                    claim_kind=fields["claim_kind"],
                    state=MemoryState.CANDIDATE,
                    sensitivity=fields["sensitivity"],
                    confidence=fields["confidence"],
                    expires_at=fields["expires_at"],
                    created_at=now,
                )
        raise pending_error

    def _resolve_confirmation_sources(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        *,
        confirmation_source_id: str | None,
        reliable_source_id: str | None,
        memory_mode: str,
    ) -> list[str]:
        if confirmation_source_id is None and reliable_source_id is None:
            raise ValidationError("confirmation: required")
        source_ids: list[str] = []
        if confirmation_source_id is not None:
            if not isinstance(confirmation_source_id, str) or not confirmation_source_id:
                raise ValidationError("confirmation: required")
            row = self._visible_source(conn, tenant_id, confirmation_source_id)
            if row is None:
                raise ValidationError("confirmation: not visible")
            if str(row["source_kind"]) != "user_confirmation":
                raise ValidationError("confirmation: required")
            source_ids.append(str(row["id"]))
        if reliable_source_id is not None:
            if not isinstance(reliable_source_id, str) or not reliable_source_id:
                raise ValidationError("confirmation: required")
            row = self._visible_source(conn, tenant_id, reliable_source_id)
            if row is None:
                raise ValidationError("confirmation: not visible")
            if not confirmation_source_is_reliable(str(row["source_kind"]), memory_mode):
                raise ValidationError("confirmation: required")
            source_ids.append(str(row["id"]))
        return source_ids

    def confirm_claim(
        self,
        actor: Actor,
        claim_id: str,
        *,
        confirmation_source_id: str | None = None,
        reliable_source_id: str | None = None,
        expected_version: int | None = None,
        owner_event: tuple[str, int] | None = None,
    ) -> dict[str, object]:
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise ValidationError('expected_version: positive integer required')
        if owner_event is not None and (actor.platform != 'bb' or expected_version is None
                or confirmation_source_id is not None or reliable_source_id is not None
                or not isinstance(owner_event,tuple) or len(owner_event)!=2
                or not isinstance(owner_event[0],str) or type(owner_event[1]) is not int):
            raise ValidationError('owner_event: invalid')
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            claim_row = self._lookup_claim(conn, tenant_id, claim_id)
            newest = None
            if claim_row is not None and claim_row["deleted_at"] is None:
                newest = self._newest_claim_version(conn, tenant_id, str(claim_row["id"]))
            if claim_row is None or newest is None:
                self._deny_claim(conn, tenant_id=tenant_id, action="claim.confirm")
                pending_error = NotFoundError("Claim not found")
            elif owner_event is not None and (str(newest['sensitivity']) == 'restricted'
                    or (newest['expires_at'] is not None and newest['expires_at'] <= utcnow_iso())):
                self._deny_claim(conn, tenant_id=tenant_id, action="claim.confirm")
                pending_error = NotFoundError("Claim not found")
            elif expected_version is not None and int(newest['version']) != expected_version:
                pending_error = ValidationError('claim: candidate version changed')
            elif str(newest["state"]) != MemoryState.CANDIDATE and not (owner_event is not None and str(newest['state']) == MemoryState.CONFIRMED):
                self._reject_claim(
                    conn,
                    tenant_id=tenant_id,
                    action="claim.confirm",
                    policy_reason="invalid_transition",
                )
                pending_error = ValidationError("claim: invalid transition")
            else:
                try:
                    if owner_event is not None:
                        from .owner_attestation import _source_on, _valid_proof
                        source = _source_on(self,conn,tenant_id,owner_event[0],owner_event[1])
                        attestation=conn.execute('SELECT payload_enc FROM memory_owner_attestations WHERE tenant_id=? AND source_id=? AND version=?',
                            (tenant_id,*owner_event)).fetchone()
                        from .claim_authorization import confirmation_command
                        expected=confirmation_command(claim_id,expected_version).encode()
                        if not source or not attestation or source[1] != expected:
                            raise ValidationError('owner_event: unavailable')
                        wrapped=self._get_record_dek(conn,tenant_id=tenant_id,entity_kind='owner_attestation',
                                                     entity_id=owner_event[0],version=owner_event[1])
                        if wrapped is None: raise ValidationError('owner_event: unavailable')
                        proof=json.loads(decrypt_record(self._kek,wrapped,attestation['payload_enc'],tenant_id=tenant_id,
                            entity_kind='owner_attestation',entity_id=owner_event[0],version=owner_event[1]))
                        if not _valid_proof(proof,source[1],source[2],source[0]['occurred_at'],source[0]['event_hash'],tenant_id,self):
                            raise ValidationError('owner_event: unavailable')
                        support_ids=[]
                    else:
                        support_ids = self._resolve_confirmation_sources(
                        conn,
                        tenant_id,
                        confirmation_source_id=confirmation_source_id,
                        reliable_source_id=reliable_source_id,
                        memory_mode=self._memory_mode_on(conn, tenant_id),
                    )
                except ValidationError as exc:
                    reason = (
                        "confirmation_required"
                        if "required" in str(exc)
                        else "validation_failed"
                    )
                    self._reject_claim(
                        conn,
                        tenant_id=tenant_id,
                        action="claim.confirm",
                        policy_reason=reason,
                    )
                    pending_error = exc
                if pending_error is None:
                    if owner_event is not None and str(newest['state']) != MemoryState.CONFIRMED:
                        prior=conn.execute('SELECT version FROM memory_claim_versions WHERE tenant_id=? AND claim_id=?',
                                           (tenant_id,claim_id)).fetchall()
                        if any(self._legacy_unproven_auto_on(conn,tenant_id,claim_id,row['version'])
                               and not self._legacy_original_available_on(conn,tenant_id,claim_id,row['version']) for row in prior):
                            raise ValidationError('claim: original unavailable')
                    if owner_event is not None and str(newest['state']) == MemoryState.CONFIRMED:
                        existing=conn.execute('SELECT 1 FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=? AND claim_version=? AND active=1 LIMIT 1',
                                              (tenant_id,claim_id,newest['version'])).fetchone()
                        if not existing:
                            if not self._legacy_unproven_auto_on(conn,tenant_id,claim_id,newest['version']):
                                raise ValidationError('claim: independent confirmation already exists')
                            if not self._legacy_original_available_on(conn,tenant_id,claim_id,newest['version']):
                                raise ValidationError('claim: original unavailable')
                        conn.execute('INSERT OR IGNORE INTO memory_claim_authorizations VALUES(?,?,?,?,?,1)',
                            (tenant_id,claim_id,newest['version'],*owner_event))
                        return {'claim_id':claim_id,'claim_version_id':str(newest['id']),
                                'version':newest['version'],'state':'confirmed'}
                    result = self._confirm_claim_on(
                        conn,
                        tenant_id,
                        claim_row=claim_row,
                        newest=newest,
                        support_ids=support_ids,
                        change_reason='owner_confirmed' if owner_event is not None else 'promoted',
                    )
                    if owner_event is not None:
                        conn.execute('INSERT INTO memory_claim_authorizations VALUES(?,?,?,?,?,1)',
                            (tenant_id,claim_id,result['version'],*owner_event))
                    return result
        raise pending_error

    def _confirm_claim_on(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        *,
        claim_row: sqlite3.Row,
        newest: sqlite3.Row,
        support_ids: list[str],
        change_reason: str = "promoted",
        expires_at: str | None = None,
        policy_reason: str = "",
    ) -> dict[str, object]:
        """Confirm a candidate claim inside an open transaction.

        Shared by ``confirm_claim`` and ``resolve_claim_link``; the caller
        performs the state/visibility checks and source resolution."""
        content, explanation = self._decrypt_claim_fields(
            conn,
            tenant_id=tenant_id,
            claim_id=str(claim_row["id"]),
            version_row=newest,
        )
        now = utcnow_iso()
        next_version = int(newest["version"]) + 1
        previous_id = str(newest["id"])
        conn.execute(
            "UPDATE memory_claim_versions SET state = ? "
            "WHERE id = ? AND tenant_id = ?",
            (MemoryState.SUPERSEDED.value, previous_id, tenant_id),
        )
        version_id = self._insert_claim_version(
            conn,
            tenant_id=tenant_id,
            claim_id=str(claim_row["id"]),
            version=next_version,
            state=MemoryState.CONFIRMED,
            sensitivity=str(newest["sensitivity"]),
            content=content,
            confidence=float(newest["confidence"]),
            explanation=explanation,
            valid_from=newest["valid_from"],
            valid_to=newest["valid_to"],
            expires_at=expires_at,
            supersedes_id=previous_id,
            now=now,
            change_reason=change_reason,
        )
        from .journal import copy_evidence_on
        copy_evidence_on(conn, tenant_id, str(claim_row["id"]), int(newest["version"]), next_version)
        self._insert_support(
            conn,
            tenant_id=tenant_id,
            claim_id=str(claim_row["id"]),
            source_ids=support_ids,
            now=now,
        )
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action="claim.confirm",
            target_kind="claim_version",
            target_id=version_id,
            outcome="confirmed",
            policy_reason=policy_reason,
        )
        self._sync_claim_fts_on(
            conn,
            tenant_id=tenant_id,
            claim_id=str(claim_row["id"]),
            state=MemoryState.CONFIRMED,
            sensitivity=str(newest["sensitivity"]),
            content=content,
            explanation=explanation,
        )
        return self._claim_result(
            claim_id=str(claim_row["id"]),
            claim_version_id=version_id,
            version=next_version,
            claim_kind=str(claim_row["claim_kind"]),
            state=MemoryState.CONFIRMED,
            sensitivity=str(newest["sensitivity"]),
            confidence=float(newest["confidence"]),
            expires_at=expires_at,
            created_at=now,
            supersedes_id=previous_id,
        )

    def correct_claim(
        self,
        actor: Actor,
        claim_id: str,
        *,
        content: bytes,
        explanation: str | None,
        source_ids: list[str],
        confidence: float | None = None,
        sensitivity: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        expires_at: str | None = None,
        _evidence: tuple[str, int, int, int] | None = None,
    ) -> dict[str, object]:
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            claim_row = self._lookup_claim(conn, tenant_id, claim_id)
            newest = None
            if claim_row is not None and claim_row["deleted_at"] is None:
                newest = self._newest_claim_version(conn, tenant_id, str(claim_row["id"]))
            if claim_row is None or newest is None:
                self._deny_claim(conn, tenant_id=tenant_id, action="claim.correct")
                pending_error = NotFoundError("Claim not found")
            elif str(newest["state"]) not in {item.value for item in ACTIVE_READ_STATES}:
                self._reject_claim(
                    conn,
                    tenant_id=tenant_id,
                    action="claim.correct",
                    policy_reason="invalid_transition",
                )
                pending_error = ValidationError("claim: invalid transition")
            else:
                try:
                    if _evidence is not None:
                        from .journal import validate_statement_on
                        _event, quote = validate_statement_on(self, conn, tenant_id, *_evidence)
                        if content != quote.encode("utf-8") or _evidence[0] not in source_ids:
                            raise ValidationError("correction: source content changed")
                        sid, sv, begin, finish = _evidence
                        overlap = conn.execute("SELECT 1 FROM memory_evidence e JOIN memory_claims c ON c.id=e.claim_id WHERE e.tenant_id=? AND e.source_id=? AND e.source_version=? AND e.span_start<? AND e.span_end>? AND e.claim_id<>? AND c.deleted_at IS NULL LIMIT 1", (tenant_id, sid, sv, finish, begin, claim_id)).fetchone()
                        if overlap:
                            raise ValidationError("correction: evidence overlaps another retained fact")
                    fields = validate_correct_fields(
                        content=content,
                        explanation=explanation,
                        source_ids=source_ids,
                        confidence=confidence,
                        sensitivity=sensitivity,
                        valid_from=valid_from,
                        valid_to=valid_to,
                        expires_at=expires_at,
                    )
                    next_valid_from = (
                        newest["valid_from"]
                        if fields["valid_from"] is None
                        else fields["valid_from"]
                    )
                    next_valid_to = (
                        newest["valid_to"]
                        if fields["valid_to"] is None
                        else fields["valid_to"]
                    )
                    validate_valid_time_order(next_valid_from, next_valid_to)
                    self._require_visible_sources(conn, tenant_id, fields["source_ids"])
                except ValidationError as exc:
                    self._reject_claim(
                        conn,
                        tenant_id=tenant_id,
                        action="claim.correct",
                        policy_reason="validation_failed",
                    )
                    pending_error = exc
                if pending_error is None:
                    now = utcnow_iso()
                    next_version = int(newest["version"]) + 1
                    previous_id = str(newest["id"])
                    previous_state = MemoryState(str(newest["state"]))
                    event_bound = previous_state is MemoryState.CONFIRMED and conn.execute(
                        'SELECT 1 FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=? AND claim_version=? LIMIT 1',
                        (tenant_id,claim_id,newest['version'])).fetchone() is not None
                    next_state = MemoryState.CANDIDATE if event_bound else previous_state
                    next_expires = fields["expires_at"]
                    if next_expires is None:
                        next_expires = newest["expires_at"]
                    if previous_state is MemoryState.CONFIRMED and fields["expires_at"] is None:
                        next_expires = None
                    if event_bound:
                        if fields['expires_at'] is None:
                            prior=conn.execute('SELECT expires_at FROM memory_claim_versions WHERE tenant_id=? AND id=?',
                                               (tenant_id,newest['supersedes_id'])).fetchone()
                            next_expires=prior['expires_at'] if prior else None
                        conn.execute('UPDATE memory_claim_authorizations SET active=0 WHERE tenant_id=? AND claim_id=? AND claim_version=?',
                                     (tenant_id,claim_id,newest['version']))
                    conn.execute(
                        "UPDATE memory_claim_versions SET state = ? "
                        "WHERE id = ? AND tenant_id = ?",
                        (MemoryState.SUPERSEDED.value, previous_id, tenant_id),
                    )
                    version_id = self._insert_claim_version(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        version=next_version,
                        state=next_state,
                        sensitivity=fields["sensitivity"] or str(newest["sensitivity"]),
                        content=fields["content"],
                        confidence=(
                            newest["confidence"]
                            if fields["confidence"] is None
                            else fields["confidence"]
                        ),
                        explanation=fields["explanation"],
                        valid_from=next_valid_from,
                        valid_to=next_valid_to,
                        expires_at=next_expires,
                        supersedes_id=previous_id,
                        now=now,
                        change_reason="changed",
                    )
                    if _evidence is not None:
                        sid, sv, begin, finish = _evidence
                        conn.execute("INSERT INTO memory_evidence VALUES(?,?,?,?,?,?,?)", (tenant_id, str(claim_row["id"]), next_version, sid, sv, begin, finish))
                    from .journal import erase_derived_sources_on
                    erase_derived_sources_on(self, conn, tenant_id, "")
                    self._insert_support(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        source_ids=fields["source_ids"],
                        now=now,
                    )
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.correct",
                        target_kind="claim_version",
                        target_id=version_id,
                        outcome="superseded",
                        policy_reason="",
                    )
                    self._sync_claim_fts_on(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        state=next_state,
                        sensitivity=fields["sensitivity"] or str(newest["sensitivity"]),
                        content=fields["content"],
                        explanation=fields["explanation"],
                    )
                    return self._claim_result(
                        claim_id=str(claim_row["id"]),
                        claim_version_id=version_id,
                        version=next_version,
                        claim_kind=str(claim_row["claim_kind"]),
                        state=next_state,
                        sensitivity=fields["sensitivity"] or str(newest["sensitivity"]),
                        confidence=(
                            float(newest["confidence"])
                            if fields["confidence"] is None
                            else fields["confidence"]
                        ),
                        expires_at=next_expires,
                        created_at=now,
                        supersedes_id=previous_id,
                    )
        raise pending_error

    def retract_claim(
        self,
        actor: Actor,
        claim_id: str,
        *,
        source_ids: list[str],
    ) -> dict[str, object]:
        """Append a terminal ``retracted`` version copying the newest one.

        Invisible newest versions (missing/foreign/deleted/restricted/
        expired) deny with the byte-identical not-found; a newest version
        outside ``ACTIVE_READ_STATES`` is an invalid transition. Any
        ``pending`` link touching the claim is rejected in the same
        transaction so it cannot wait on a resolution that will never
        be valid again.
        """
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            claim_row = self._lookup_claim(conn, tenant_id, claim_id)
            newest = None
            if claim_row is not None and claim_row["deleted_at"] is None:
                newest = self._newest_claim_version(
                    conn, tenant_id, str(claim_row["id"])
                )
            now = utcnow_iso()
            if (
                claim_row is None
                or newest is None
                or str(newest["state"]) == MemoryState.DELETED
                or str(newest["sensitivity"]) == "restricted"
                or (
                    newest["expires_at"] is not None
                    and str(newest["expires_at"]) <= now
                )
            ):
                self._deny_claim(
                    conn, tenant_id=tenant_id, action="claim.retract"
                )
                pending_error = NotFoundError("Claim not found")
            elif str(newest["state"]) not in {
                item.value for item in ACTIVE_READ_STATES
            }:
                self._reject_claim(
                    conn,
                    tenant_id=tenant_id,
                    action="claim.retract",
                    policy_reason="invalid_transition",
                )
                pending_error = ValidationError("claim: invalid transition")
            else:
                try:
                    support_ids = validate_source_ids(source_ids)
                    self._require_visible_sources(conn, tenant_id, support_ids)
                except ValidationError as exc:
                    self._reject_claim(
                        conn,
                        tenant_id=tenant_id,
                        action="claim.retract",
                        policy_reason="validation_failed",
                    )
                    pending_error = exc
                if pending_error is None:
                    content, explanation = self._decrypt_claim_fields(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        version_row=newest,
                    )
                    next_version = int(newest["version"]) + 1
                    previous_id = str(newest["id"])
                    conn.execute(
                        "UPDATE memory_claim_versions SET state = ? "
                        "WHERE id = ? AND tenant_id = ?",
                        (MemoryState.SUPERSEDED.value, previous_id, tenant_id),
                    )
                    version_id = self._insert_claim_version(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        version=next_version,
                        state=MemoryState.RETRACTED,
                        sensitivity=str(newest["sensitivity"]),
                        content=content,
                        confidence=float(newest["confidence"]),
                        explanation=explanation,
                        valid_from=newest["valid_from"],
                        valid_to=newest["valid_to"],
                        expires_at=None,
                        supersedes_id=previous_id,
                        now=now,
                        change_reason="retracted",
                    )
                    from .journal import erase_derived_sources_on
                    erase_derived_sources_on(self, conn, tenant_id, "")
                    self._insert_support(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        source_ids=support_ids,
                        now=now,
                    )
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.retract",
                        target_kind="claim_version",
                        target_id=version_id,
                        outcome="retracted",
                        policy_reason="",
                    )
                    self._sync_claim_fts_on(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(claim_row["id"]),
                        state=MemoryState.RETRACTED,
                        sensitivity=str(newest["sensitivity"]),
                        content=content,
                        explanation=explanation,
                    )
                    for link in conn.execute(
                        "SELECT id FROM memory_claim_links "
                        "WHERE tenant_id = ? AND status = 'pending' "
                        "AND (from_claim_id = ? OR to_claim_id = ?)",
                        (tenant_id, str(claim_row["id"]), str(claim_row["id"])),
                    ).fetchall():
                        conn.execute(
                            "UPDATE memory_claim_links SET status = 'rejected', "
                            "resolved_at = ? WHERE id = ? AND tenant_id = ?",
                            (now, str(link["id"]), tenant_id),
                        )
                        self._append_audit(
                            conn,
                            tenant_id=tenant_id,
                            actor_id=tenant_id,
                            action="claim.link_reject",
                            target_kind="claim_link",
                            target_id=str(link["id"]),
                            outcome="declined",
                            policy_reason="",
                        )
                    return self._claim_result(
                        claim_id=str(claim_row["id"]),
                        claim_version_id=version_id,
                        version=next_version,
                        claim_kind=str(claim_row["claim_kind"]),
                        state=MemoryState.RETRACTED,
                        sensitivity=str(newest["sensitivity"]),
                        confidence=float(newest["confidence"]),
                        expires_at=None,
                        created_at=now,
                        supersedes_id=previous_id,
                    )
        raise pending_error

    def list_active_claims(
        self,
        actor: Actor,
        *,
        claim_kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        kind = validate_optional_claim_kind(claim_kind)
        lim = validate_list_limit(limit)
        from .query import query_claims
        rows = query_claims(actor,claim_kinds=[kind] if kind else None,limit=lim,store=self)
        keys = ('claim_id','version','claim_version_id','claim_kind','state',
                'sensitivity','confidence','expires_at','created_at')
        return [{key:row[key] for key in keys} for row in rows]

    def _lookup_claim_link(
        self, conn: sqlite3.Connection, tenant_id: str, from_claim_id: str, to_claim_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, tenant_id, from_claim_id, to_claim_id, relation, "
            "status, to_version, origin, created_at, resolved_at "
            "FROM memory_claim_links "
            "WHERE tenant_id = ? AND from_claim_id = ? AND to_claim_id = ?",
            (tenant_id, from_claim_id, to_claim_id),
        ).fetchone()

    @staticmethod
    def _link_result(row: sqlite3.Row) -> dict[str, object]:
        return {
            "link_id": str(row["id"]),
            "from_claim_id": str(row["from_claim_id"]),
            "to_claim_id": str(row["to_claim_id"]),
            "relation": str(row["relation"]),
            "status": str(row["status"]),
            "origin": str(row["origin"]),
            "to_version": int(row["to_version"]),
            "created_at": str(row["created_at"]),
            "resolved_at": row["resolved_at"],
        }

    def create_claim_link(
        self,
        actor: Actor,
        *,
        from_claim_id: str,
        to_claim_id: str,
        origin: str,
    ) -> dict[str, object]:
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            if (
                not isinstance(from_claim_id, str)
                or not from_claim_id
                or not isinstance(to_claim_id, str)
                or not to_claim_id
                or from_claim_id == to_claim_id
                or not isinstance(origin, str)
                or not origin.strip()
            ):
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="claim.link_propose",
                    target_kind="claim_link",
                    target_id="",
                    outcome="rejected",
                    policy_reason="validation_failed",
                )
                pending_error = ValidationError("claim link: invalid")
            if pending_error is None:
                from_row = self._lookup_claim(conn, tenant_id, from_claim_id)
                to_row = self._lookup_claim(conn, tenant_id, to_claim_id)
                from_newest = (
                    self._newest_claim_version(conn, tenant_id, from_claim_id)
                    if from_row is not None and from_row["deleted_at"] is None
                    else None
                )
                to_newest = (
                    self._newest_claim_version(conn, tenant_id, to_claim_id)
                    if to_row is not None and to_row["deleted_at"] is None
                    else None
                )
                now = utcnow_iso()
                if (
                    from_newest is None
                    or to_newest is None
                    or str(from_newest["sensitivity"]) == "restricted"
                    or str(to_newest["sensitivity"]) == "restricted"
                    or (
                        from_newest["expires_at"] is not None
                        and str(from_newest["expires_at"]) <= now
                    )
                    or (
                        to_newest["expires_at"] is not None
                        and str(to_newest["expires_at"]) <= now
                    )
                ):
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.link_propose",
                        target_kind="claim_link",
                        target_id="",
                        outcome="denied",
                        policy_reason="not_found",
                    )
                    pending_error = NotFoundError("Claim not found")
            if pending_error is None:
                existing = self._lookup_claim_link(
                    conn, tenant_id, from_claim_id, to_claim_id
                )
                if existing is not None:
                    return self._link_result(existing)
                if str(from_newest["state"]) not in {
                    state.value for state in ACTIVE_READ_STATES
                }:
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.link_propose",
                        target_kind="claim_link",
                        target_id="",
                        outcome="rejected",
                        policy_reason="invalid_transition",
                    )
                    pending_error = ValidationError(
                        "claim link: source claim must be active"
                    )
                elif str(to_newest["state"]) != MemoryState.CONFIRMED:
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.link_propose",
                        target_kind="claim_link",
                        target_id="",
                        outcome="rejected",
                        policy_reason="invalid_transition",
                    )
                    pending_error = ValidationError(
                        "claim link: target claim must be confirmed"
                    )
            if pending_error is None:
                link_id = str(uuid.uuid4())
                now = utcnow_iso()
                conn.execute(
                    "INSERT INTO memory_claim_links("
                    "id, tenant_id, from_claim_id, to_claim_id, relation, "
                    "status, to_version, origin, created_at, resolved_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        link_id,
                        tenant_id,
                        from_claim_id,
                        to_claim_id,
                        "supersedes",
                        "pending",
                        int(to_newest["version"]),
                        origin,
                        now,
                        None,
                    ),
                )
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="claim.link_propose",
                    target_kind="claim_link",
                    target_id=link_id,
                    outcome="proposed",
                    policy_reason="",
                )
                row = self._lookup_claim_link(
                    conn, tenant_id, from_claim_id, to_claim_id
                )
                return self._link_result(row)
        raise pending_error

    def list_claim_links(
        self,
        actor: Actor,
        *,
        status: str | None = "pending",
        claim_id: str | None = None,
    ) -> list[dict[str, object]]:
        if status is not None and status not in ("pending", "accepted", "rejected"):
            raise ValidationError("link status: invalid")
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            sql = (
                "SELECT id, tenant_id, from_claim_id, to_claim_id, relation, "
                "status, to_version, origin, created_at, resolved_at "
                "FROM memory_claim_links WHERE tenant_id = ?"
            )
            params: list[object] = [tenant_id]
            if status is not None:
                sql += " AND status = ?"
                params.append(status)
            if claim_id is not None:
                sql += " AND (from_claim_id = ? OR to_claim_id = ?)"
                params.extend([claim_id, claim_id])
            sql += " ORDER BY created_at DESC, rowid DESC"
            rows = conn.execute(sql, params).fetchall()
            return [self._link_result(row) for row in rows]

    def _newest_state_on(
        self, conn: sqlite3.Connection, tenant_id: str, claim_id: str
    ) -> str | None:
        claim_row = self._lookup_claim(conn, tenant_id, claim_id)
        if claim_row is None or claim_row["deleted_at"] is not None:
            return None
        newest = self._newest_claim_version(conn, tenant_id, str(claim_row["id"]))
        return str(newest["state"]) if newest is not None else None

    def resolve_claim_link(
        self,
        actor: Actor,
        link_id: str,
        *,
        accept: bool,
        confirmation_source_id: str | None = None,
    ) -> dict[str, object]:
        """Resolve one pending supersedes link in a single transaction."""
        pending_error: Exception | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            action = "claim.link_accept" if accept else "claim.link_reject"
            link = None
            if isinstance(link_id, str) and link_id:
                link = conn.execute(
                    "SELECT id, tenant_id, from_claim_id, to_claim_id, relation, "
                    "status, to_version, origin, created_at, resolved_at "
                    "FROM memory_claim_links WHERE tenant_id = ? AND id = ?",
                    (tenant_id, link_id),
                ).fetchone()
            if link is None or str(link["status"]) != "pending":
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action=action,
                    target_kind="claim_link",
                    target_id="",
                    outcome="denied",
                    policy_reason="not_found",
                )
                pending_error = NotFoundError("Claim link not found")
            elif not accept:
                now = utcnow_iso()
                conn.execute(
                    "UPDATE memory_claim_links SET status = 'rejected', "
                    "resolved_at = ? WHERE id = ? AND tenant_id = ?",
                    (now, str(link["id"]), tenant_id),
                )
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="claim.link_reject",
                    target_kind="claim_link",
                    target_id=str(link["id"]),
                    outcome="declined",
                    policy_reason="",
                )
                resolved = conn.execute(
                    "SELECT id, tenant_id, from_claim_id, to_claim_id, relation, "
                    "status, to_version, origin, created_at, resolved_at "
                    "FROM memory_claim_links WHERE tenant_id = ? AND id = ?",
                    (tenant_id, str(link["id"])),
                ).fetchone()
                return {
                    "link": self._link_result(resolved),
                    "new_claim_id": str(link["from_claim_id"]),
                    "old_claim_id": str(link["to_claim_id"]),
                    "new_state": self._newest_state_on(
                        conn, tenant_id, str(link["from_claim_id"])
                    ),
                    "old_state": self._newest_state_on(
                        conn, tenant_id, str(link["to_claim_id"])
                    ),
                }
            else:
                try:
                    support_ids = self._resolve_confirmation_sources(
                        conn,
                        tenant_id,
                        confirmation_source_id=confirmation_source_id,
                        reliable_source_id=None,
                        memory_mode=self._memory_mode_on(conn, tenant_id),
                    )
                except ValidationError as exc:
                    reason = (
                        "confirmation_required"
                        if "required" in str(exc)
                        else "validation_failed"
                    )
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.link_accept",
                        target_kind="claim_link",
                        target_id=str(link["id"]),
                        outcome="rejected",
                        policy_reason=reason,
                    )
                    pending_error = exc
                if pending_error is None:
                    new_id = str(link["from_claim_id"])
                    old_id = str(link["to_claim_id"])
                    new_claim = self._lookup_claim(conn, tenant_id, new_id)
                    old_claim = self._lookup_claim(conn, tenant_id, old_id)
                    new_newest = (
                        self._newest_claim_version(conn, tenant_id, new_id)
                        if new_claim is not None
                        and new_claim["deleted_at"] is None
                        else None
                    )
                    old_newest = (
                        self._newest_claim_version(conn, tenant_id, old_id)
                        if old_claim is not None
                        and old_claim["deleted_at"] is None
                        else None
                    )
                    stale = (
                        old_newest is None
                        or int(old_newest["version"]) != int(link["to_version"])
                        or str(old_newest["state"]) != MemoryState.CONFIRMED
                        or str(old_newest["sensitivity"]) == "restricted"
                        or new_newest is None
                        or str(new_newest["state"])
                        not in (
                            MemoryState.CANDIDATE.value,
                            MemoryState.CONFIRMED.value,
                        )
                        or str(new_newest["sensitivity"]) == "restricted"
                    )
                    if stale:
                        self._append_audit(
                            conn,
                            tenant_id=tenant_id,
                            actor_id=tenant_id,
                            action="claim.link_accept",
                            target_kind="claim_link",
                            target_id=str(link["id"]),
                            outcome="rejected",
                            policy_reason="invalid_transition",
                        )
                        pending_error = ConflictError("Claim link is stale")
                if pending_error is None:
                    now = utcnow_iso()
                    new_state = MemoryState.CONFIRMED.value
                    if str(new_newest["state"]) == MemoryState.CANDIDATE:
                        self._confirm_claim_on(
                            conn,
                            tenant_id,
                            claim_row=new_claim,
                            newest=new_newest,
                            support_ids=support_ids,
                            change_reason="promoted",
                        )
                    old_content, old_explanation = self._decrypt_claim_fields(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=old_id,
                        version_row=old_newest,
                    )
                    previous_id = str(old_newest["id"])
                    conn.execute(
                        "UPDATE memory_claim_versions SET state = ? "
                        "WHERE id = ? AND tenant_id = ?",
                        (MemoryState.SUPERSEDED.value, previous_id, tenant_id),
                    )
                    self._insert_claim_version(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=old_id,
                        version=int(old_newest["version"]) + 1,
                        state=MemoryState.SUPERSEDED,
                        sensitivity=str(old_newest["sensitivity"]),
                        content=old_content,
                        confidence=float(old_newest["confidence"]),
                        explanation=old_explanation,
                        valid_from=old_newest["valid_from"],
                        valid_to=old_newest["valid_to"],
                        expires_at=old_newest["expires_at"],
                        supersedes_id=previous_id,
                        now=now,
                        change_reason="changed",
                    )
                    self._insert_support(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=old_id,
                        source_ids=support_ids,
                        now=now,
                    )
                    conn.execute(
                        "UPDATE memory_claim_links SET status = 'accepted', "
                        "resolved_at = ? WHERE id = ? AND tenant_id = ?",
                        (now, str(link["id"]), tenant_id),
                    )
                    self._append_audit(
                        conn,
                        tenant_id=tenant_id,
                        actor_id=tenant_id,
                        action="claim.link_accept",
                        target_kind="claim_link",
                        target_id=str(link["id"]),
                        outcome="accepted",
                        policy_reason="",
                    )
                    if str(new_newest["state"]) == MemoryState.CONFIRMED:
                        new_content, new_explanation = self._decrypt_claim_fields(
                            conn,
                            tenant_id=tenant_id,
                            claim_id=new_id,
                            version_row=new_newest,
                        )
                        self._sync_claim_fts_on(
                            conn,
                            tenant_id=tenant_id,
                            claim_id=new_id,
                            state=MemoryState.CONFIRMED,
                            sensitivity=str(new_newest["sensitivity"]),
                            content=new_content,
                            explanation=new_explanation,
                        )
                    self._sync_claim_fts_on(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=old_id,
                        state=MemoryState.SUPERSEDED,
                        sensitivity=str(old_newest["sensitivity"]),
                        content=old_content,
                        explanation=old_explanation,
                    )
                    resolved = conn.execute(
                        "SELECT id, tenant_id, from_claim_id, to_claim_id, relation, "
                        "status, to_version, origin, created_at, resolved_at "
                        "FROM memory_claim_links WHERE tenant_id = ? AND id = ?",
                        (tenant_id, str(link["id"])),
                    ).fetchone()
                    return {
                        "link": self._link_result(resolved),
                        "new_claim_id": new_id,
                        "old_claim_id": old_id,
                        "new_state": new_state,
                        "old_state": MemoryState.SUPERSEDED.value,
                    }
        raise pending_error

    def _try_decrypt_source_version(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        source_id: str,
        version_row: sqlite3.Row,
    ) -> tuple[bytes, str, dict[str, Any]] | None:
        if version_row["snapshot_enc"] is None:
            return None
        try:
            return self._decrypt_version(conn, tenant_id, source_id, version_row)
        except (LookupError, TypeError, ValueError, CryptoError):
            return None

    def _try_decrypt_claim_version(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        claim_id: str,
        version_row: sqlite3.Row,
    ) -> tuple[bytes, str] | None:
        if version_row["content_enc"] is None:
            return None
        try:
            return self._decrypt_claim_fields(
                conn,
                tenant_id=tenant_id,
                claim_id=claim_id,
                version_row=version_row,
            )
        except (LookupError, TypeError, ValueError, CryptoError):
            return None

    def _owner_source_label(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        source_id: str,
        version_row: sqlite3.Row | None,
    ) -> str:
        if version_row is None:
            return ""
        decrypted = self._try_decrypt_source_version(
            conn, tenant_id, source_id, version_row
        )
        if decrypted is None:
            return ""
        return _source_label(decrypted[2])

    def _owner_claim_provenance(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        claim_id: str,
    ) -> list[dict[str, object]]:
        rows = conn.execute(
            "SELECT s.id AS source_id, s.source_kind, v.snapshot_enc, v.locator_enc, "
            "v.metadata_enc, v.version "
            "FROM memory_support m "
            "JOIN memory_sources s ON s.id = m.source_id AND s.tenant_id = m.tenant_id "
            "LEFT JOIN memory_source_versions v "
            "ON v.source_id = s.id AND v.tenant_id = s.tenant_id AND v.version = ("
            "SELECT MAX(v2.version) FROM memory_source_versions v2 "
            "WHERE v2.source_id = s.id"
            ") "
            "WHERE m.tenant_id = ? AND m.claim_id = ? "
            "ORDER BY s.created_at, s.id",
            (tenant_id, claim_id),
        ).fetchall()
        provenance: list[dict[str, object]] = []
        for row in rows:
            provenance.append(
                {
                    "source_kind": str(row["source_kind"]),
                    "label": self._owner_source_label(
                        conn, tenant_id, str(row["source_id"]), row
                    ),
                }
            )
        return provenance

    def _version_reason(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        claim_id: str,
        version_row: sqlite3.Row,
    ) -> tuple[str, bool]:
        """Return ``(change_reason, inferred)`` for one claim version.

        Versions written under schema v5 carry ``change_reason``; rows
        migrated from v4 leave it NULL, so the reason is inferred from
        ``memory_audit`` (the audit row targeting this version id, or the
        ``claim.create_candidate`` row for version 1) and flagged as
        inferred.
        """
        stored = version_row["change_reason"]
        if stored is not None and str(stored) in CHANGE_REASONS:
            return str(stored), False
        row = conn.execute(
            "SELECT action FROM memory_audit "
            "WHERE tenant_id = ? AND target_kind = 'claim_version' "
            "AND target_id = ? ORDER BY rowid LIMIT 1",
            (tenant_id, str(version_row["id"])),
        ).fetchone()
        if row is not None:
            action = str(row["action"])
            if action == "claim.confirm":
                return "promoted", True
            if action == "claim.correct":
                return "changed", True
        if int(version_row["version"]) == 1:
            created = conn.execute(
                "SELECT 1 FROM memory_audit "
                "WHERE tenant_id = ? AND action = 'claim.create_candidate' "
                "AND target_kind = 'claim' AND target_id = ? LIMIT 1",
                (tenant_id, claim_id),
            ).fetchone()
            if created is not None:
                return "created", True
        return "unknown", True

    def export_owner_data(self, actor: Actor) -> dict[str, object]:
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            source_rows = conn.execute(
                "SELECT s.id AS source_id, s.source_kind, s.created_at, "
                "v.version, v.observed_at, v.retention_class, v.deletion_state, "
                "v.snapshot_enc, v.locator_enc, v.metadata_enc, "
                "EXISTS (SELECT 1 FROM memory_journal j WHERE j.tenant_id=s.tenant_id AND j.source_id=s.id) AS journal_source "
                "FROM memory_sources s "
                "JOIN memory_source_versions v "
                "ON v.source_id = s.id AND v.tenant_id = s.tenant_id "
                "WHERE s.tenant_id = ? AND s.deleted_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM memory_quarantined_sources q WHERE q.tenant_id=s.tenant_id AND q.source_id=s.id) "
                "AND (?=0 OR NOT EXISTS (SELECT 1 FROM memory_journal j WHERE j.tenant_id=s.tenant_id AND j.source_id=s.id AND (j.redacted=1 OR j.expires_at<=?))) "
                "AND (?=0 OR NOT EXISTS (SELECT 1 FROM memory_maintenance_exclusions x WHERE x.tenant_id=s.tenant_id AND x.source_id=s.id)) "
                "AND v.version = ("
                "SELECT MAX(v2.version) FROM memory_source_versions v2 "
                "WHERE v2.source_id = s.id"
                ") "
                "ORDER BY v.observed_at DESC, s.id DESC",
                (tenant_id, int(actor.platform=='bb'), utcnow_iso(), int(actor.platform=='bb')),
            ).fetchall()
            sources: list[dict[str, object]] = []
            for row in source_rows:
                source_id = str(row["source_id"])
                decrypted = self._try_decrypt_source_version(
                    conn, tenant_id, source_id, row
                )
                snapshot = ""
                locator = ""
                label = ""
                if decrypted is not None:
                    snapshot = _export_bytes(decrypted[0])
                    locator = decrypted[1]
                    label = _source_label(decrypted[2])
                source_item = {
                    "source_id": source_id,
                    "source_kind": str(row["source_kind"]),
                    "label": label,
                    "version": int(row["version"]),
                    "observed_at": str(row["observed_at"]),
                    "created_at": str(row["created_at"]),
                    "retention_class": str(row["retention_class"]),
                    "deletion_state": str(row["deletion_state"]),
                    "snapshot": snapshot,
                    "external_ref": locator,
                }
                if actor.platform == 'bb' and row['journal_source']:
                    metadata = decrypted[2] if decrypted is not None else {}
                    source_item['role'] = metadata.get('role')
                    source_item['origin'] = metadata.get('origin')
                sources.append(source_item)
            claim_rows = conn.execute(
                "SELECT id, claim_kind, created_at FROM memory_claims "
                "WHERE tenant_id = ? AND deleted_at IS NULL "
                "ORDER BY created_at, id",
                (tenant_id,),
            ).fetchall()
            claims: list[dict[str, object]] = []
            for claim in claim_rows:
                claim_id = str(claim["id"])
                newest = self._newest_claim_version(conn,tenant_id,claim_id)
                if newest is not None and not self._claim_current_visible_on(conn,tenant_id,claim_id,newest['version']):
                    continue
                versions = conn.execute(
                    "SELECT id, version, state, sensitivity, confidence, "
                    "content_enc, explanation_enc, valid_from, valid_to, "
                    "expires_at, created_at, change_reason "
                    "FROM memory_claim_versions "
                    "WHERE claim_id = ? AND tenant_id = ? ORDER BY version",
                    (claim_id, tenant_id),
                ).fetchall()
                lifecycle: list[dict[str, object]] = []
                for version in versions:
                    decrypted = self._try_decrypt_claim_version(
                        conn, tenant_id, claim_id, version
                    )
                    content = ""
                    explanation = ""
                    if decrypted is not None:
                        content = _export_bytes(decrypted[0])
                        explanation = decrypted[1]
                    reason, inferred = self._version_reason(
                        conn, tenant_id, claim_id, version
                    )
                    lifecycle.append(
                        {
                            "version": int(version["version"]),
                            "state": str(version["state"]),
                            "change_reason": reason,
                            "change_reason_inferred": inferred,
                            "confidence": float(version["confidence"]),
                            "sensitivity": str(version["sensitivity"]),
                            "created_at": str(version["created_at"]),
                            "expires_at": version["expires_at"],
                            "valid_from": version["valid_from"],
                            "valid_to": version["valid_to"],
                            "content": content,
                            "explanation": explanation,
                        }
                    )
                claims.append(
                    {
                        "claim_id": claim_id,
                        "claim_kind": str(claim["claim_kind"]),
                        "created_at": str(claim["created_at"]),
                        "lifecycle": lifecycle,
                        "provenance": self._owner_claim_provenance(
                            conn, tenant_id, claim_id
                        ),
                    }
                )
            receipts = [
                {
                    "receipt_id": str(row["receipt_id"]),
                    "operation": str(row["operation"]),
                    "target_kind": str(row["target_kind"]),
                    "outcome": str(row["outcome"]),
                    "erased_at": str(row["erased_at"]),
                }
                for row in conn.execute(
                    "SELECT receipt_id, operation, target_kind, outcome, erased_at "
                    "FROM memory_deletion_manifest WHERE tenant_id = ? "
                    "ORDER BY erased_at, receipt_id",
                    (tenant_id,),
                )
            ]
            links = [
                self._link_result(row)
                for row in conn.execute(
                    "SELECT id, tenant_id, from_claim_id, to_claim_id, "
                    "relation, status, to_version, origin, created_at, "
                    "resolved_at FROM memory_claim_links "
                    "WHERE tenant_id = ? ORDER BY created_at, id",
                    (tenant_id,),
                )
            ]
            self._append_audit(
                conn,
                tenant_id=tenant_id,
                actor_id=tenant_id,
                action="owner.export",
                target_kind="export",
                target_id="",
                outcome="exported",
                policy_reason="",
            )
            return {
                "exported_at": utcnow_iso(),
                "sources": sources,
                "claims": claims,
                "deletion_receipts": receipts,
                "links": links,
            }

    def explain_claim(self, actor: Actor, claim_id: str) -> dict[str, object]:
        from .history import history_entries_on

        pending_error: Exception | None = None
        explanation: dict[str, object] | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            row = None
            newest = None
            if isinstance(claim_id, str) and claim_id:
                row = self._lookup_claim(conn, tenant_id, claim_id)
                if row is not None and row["deleted_at"] is None:
                    newest = self._newest_claim_version(
                        conn, tenant_id, str(row["id"])
                    )
            # Mirror get_authorized_claim's invisibility rules exactly:
            # restricted and expired claims are byte-identical "not found".
            now = utcnow_iso()
            if (
                row is None
                or newest is None
                or (newest is not None and not self._claim_current_visible_on(conn,tenant_id,claim_id,newest['version']))
                or str(newest["state"]) == MemoryState.DELETED
                or str(newest["sensitivity"]) == "restricted"
                or (
                    newest["expires_at"] is not None
                    and str(newest["expires_at"]) <= now
                )
            ):
                self._deny_claim(conn, tenant_id=tenant_id, action="claim.explain")
                pending_error = NotFoundError("Claim not found")
            else:
                explanation = {
                    "claim_id": str(row["id"]),
                    "claim_kind": str(row["claim_kind"]),
                    "state": str(newest["state"]),
                    "confidence": float(newest["confidence"]),
                    "created_at": str(newest["created_at"]),
                    "expires_at": newest["expires_at"],
                    "valid_from": newest["valid_from"],
                    "valid_to": newest["valid_to"],
                    "sources": self._owner_claim_provenance(
                        conn, tenant_id, str(row["id"])
                    ),
                    "history": history_entries_on(
                        self,
                        conn,
                        tenant_id,
                        str(row["id"]),
                        collapse_promoted=True,
                        include_content=False,
                    )["entries"],
                }
                self._append_audit(
                    conn,
                    tenant_id=tenant_id,
                    actor_id=tenant_id,
                    action="claim.explain",
                    target_kind="claim",
                    target_id=str(row["id"]),
                    outcome="explained",
                    policy_reason="",
                )
        if pending_error is not None:
            raise pending_error
        if explanation is None:
            raise NotFoundError("Claim not found")
        return explanation

    def _compact_after_erasure(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                compact_sqlite_store(conn)
            except sqlite3.OperationalError:
                logger.exception(
                    "personal-memory compaction failed after committed erasure"
                )
            finally:
                conn.close()

    def _record_erasure(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        operation: str,
        target_kind: str,
        now: str,
    ) -> ErasureReceipt:
        receipt = new_erasure_receipt(
            operation=operation, target_kind=target_kind, erased_at=now
        )
        conn.execute(
            "INSERT INTO memory_deletion_manifest("
            "receipt_id, tenant_id, operation, target_kind, outcome, erased_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                receipt.receipt_id,
                tenant_id,
                receipt.operation,
                receipt.target_kind,
                receipt.outcome,
                receipt.erased_at,
            ),
        )
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action=operation,
            target_kind=target_kind,
            target_id=receipt.receipt_id,
            outcome="erased",
            policy_reason="",
        )
        return receipt

    def _destroy_keys(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        entity_kind: str,
        entity_id: str,
        now: str,
    ) -> None:
        rows = conn.execute(
            "SELECT id, length(wrapped_dek) AS n FROM memory_keys "
            "WHERE tenant_id = ? AND entity_kind = ? AND entity_id = ?",
            (tenant_id, entity_kind, entity_id),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE memory_keys SET wrapped_dek = zeroblob(?), destroyed_at = ? "
                "WHERE id = ?",
                (int(row["n"] or 0), now, row["id"]),
            )
        conn.execute(
            "DELETE FROM memory_keys WHERE tenant_id = ? AND entity_kind = ? "
            "AND entity_id = ?",
            (tenant_id, entity_kind, entity_id),
        )

    def _destroy_claim_blobs(
        self, conn: sqlite3.Connection, *, tenant_id: str, claim_id: str
    ) -> None:
        conn.execute(
            "UPDATE memory_claim_versions SET "
            "content_enc = CASE WHEN content_enc IS NULL THEN NULL "
            "ELSE zeroblob(length(content_enc)) END, "
            "explanation_enc = CASE WHEN explanation_enc IS NULL THEN NULL "
            "ELSE zeroblob(length(explanation_enc)) END "
            "WHERE claim_id = ? AND tenant_id = ?",
            (claim_id, tenant_id),
        )
        conn.execute(
            "UPDATE memory_claim_versions SET content_enc = NULL, explanation_enc = NULL "
            "WHERE claim_id = ? AND tenant_id = ?",
            (claim_id, tenant_id),
        )

    def _destroy_source_blobs(
        self, conn: sqlite3.Connection, *, tenant_id: str, source_id: str
    ) -> None:
        conn.execute(
            "UPDATE memory_source_versions SET "
            "snapshot_enc = CASE WHEN snapshot_enc IS NULL THEN NULL "
            "ELSE zeroblob(length(snapshot_enc)) END, "
            "locator_enc = CASE WHEN locator_enc IS NULL THEN NULL "
            "ELSE zeroblob(length(locator_enc)) END, "
            "metadata_enc = CASE WHEN metadata_enc IS NULL THEN NULL "
            "ELSE zeroblob(length(metadata_enc)) END "
            "WHERE source_id = ? AND tenant_id = ?",
            (source_id, tenant_id),
        )
        conn.execute(
            "UPDATE memory_source_versions SET snapshot_enc = NULL, locator_enc = NULL, "
            "metadata_enc = NULL WHERE source_id = ? AND tenant_id = ?",
            (source_id, tenant_id),
        )

    def _erasable_claim(
        self, conn: sqlite3.Connection, tenant_id: str, claim_id: str
    ) -> sqlite3.Row | None:
        if not isinstance(claim_id, str) or not claim_id:
            return None
        row = self._lookup_claim(conn, tenant_id, claim_id)
        if row is None or row["deleted_at"] is not None:
            return None
        newest = self._newest_claim_version(conn, tenant_id, str(row["id"]))
        if newest is None or str(newest["state"]) == MemoryState.DELETED:
            return None
        return row

    def _erasable_source(
        self, conn: sqlite3.Connection, tenant_id: str, source_id: str
    ) -> sqlite3.Row | None:
        if not isinstance(source_id, str) or not source_id:
            return None
        return conn.execute(
            "SELECT id, tenant_id FROM memory_sources "
            "WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (source_id, tenant_id),
        ).fetchone()

    def _deny_source(
        self, conn: sqlite3.Connection, *, tenant_id: str, action: str
    ) -> None:
        self._append_audit(
            conn,
            tenant_id=tenant_id,
            actor_id=tenant_id,
            action=action,
            target_kind="source",
            target_id="",
            outcome="denied",
            policy_reason="not_found",
        )

    def _erase_claim_on(
        self, conn: sqlite3.Connection, *, tenant_id: str, claim_id: str, _redact_sources: bool = True
    ) -> ErasureReceipt:
        from .fts_index import delete_claim_fts_rows

        now = utcnow_iso()
        from .journal import erase_evidence_on
        if _redact_sources:
            from .claim_authorization import confirmation_spans_on
            spans,_,_,unavailable=confirmation_spans_on(self,conn,tenant_id,claim_id)
            if unavailable: raise ConflictError('confirmation command span unavailable')
            erase_evidence_on(self, conn, tenant_id, claim_id, now,extra_spans=spans)
        else:
            conn.execute("DELETE FROM memory_evidence WHERE tenant_id=? AND claim_id=?", (tenant_id, claim_id))
            conn.execute("DELETE FROM memory_relations WHERE tenant_id=? AND (from_claim_id=? OR to_claim_id=?)", (tenant_id, claim_id, claim_id))
        conn.execute('DELETE FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=?',(tenant_id,claim_id))
        delete_claim_fts_rows(conn, tenant_id=tenant_id, claim_id=claim_id)
        self._destroy_claim_blobs(conn, tenant_id=tenant_id, claim_id=claim_id)
        conn.execute(
            "UPDATE memory_claim_versions SET state = ? "
            "WHERE claim_id = ? AND tenant_id = ?",
            (MemoryState.DELETED.value, claim_id, tenant_id),
        )
        self._destroy_keys(
            conn,
            tenant_id=tenant_id,
            entity_kind="claim",
            entity_id=claim_id,
            now=now,
        )
        conn.execute(
            "DELETE FROM memory_support WHERE tenant_id = ? AND claim_id = ?",
            (tenant_id, claim_id),
        )
        conn.execute(
            "DELETE FROM memory_claim_links WHERE tenant_id = ? "
            "AND (from_claim_id = ? OR to_claim_id = ?)",
            (tenant_id, claim_id, claim_id),
        )
        conn.execute(
            "UPDATE memory_claims SET deleted_at = ? WHERE id = ? AND tenant_id = ?",
            (now, claim_id, tenant_id),
        )
        return self._record_erasure(
            conn,
            tenant_id=tenant_id,
            operation="claim.erase",
            target_kind="claim",
            now=now,
        )

    def _erase_source_on(
        self, conn: sqlite3.Connection, *, tenant_id: str, source_id: str, _cascade_derived: bool = True,
        _redact_dependents: bool = True, _expiry_cutoff: str | None = None
    ) -> ErasureReceipt:
        from .layered_store import purge_projections_on
        from .journal import erase_derived_sources_on, invalidate_claim_authorizations_on
        invalidate_claim_authorizations_on(self,conn,tenant_id,source_id,purge=True)
        if _cascade_derived:
            erase_derived_sources_on(self, conn, tenant_id, source_id)
        conn.execute("DELETE FROM memory_source_lineage WHERE tenant_id=? AND source_id=?", (tenant_id, source_id))
        purge_projections_on(self, conn, tenant_id, utcnow_iso())
        conn.execute("UPDATE memory_journal SET redacted=1 WHERE tenant_id=? AND source_id=?", (tenant_id, source_id))
        conn.execute("DELETE FROM memory_maintenance_exclusions WHERE tenant_id=? AND source_id=?", (tenant_id, source_id))
        conn.execute("DELETE FROM memory_task_only_sources WHERE tenant_id=? AND source_id=?", (tenant_id, source_id))
        conn.execute("DELETE FROM memory_jobs WHERE tenant_id=? AND job_key IN (SELECT job_key FROM memory_semantic_jobs WHERE tenant_id=? AND (source_a=? OR source_b=?))", (tenant_id, tenant_id, source_id, source_id))
        conn.execute("DELETE FROM memory_semantic_jobs WHERE tenant_id=? AND (source_a=? OR source_b=?)", (tenant_id, source_id, source_id))
        conn.execute("DELETE FROM memory_relations WHERE tenant_id=? AND source_id=?", (tenant_id, source_id))
        dependents = [
            str(row["claim_id"])
            for row in conn.execute(
                "SELECT DISTINCT claim_id FROM memory_support "
                "WHERE tenant_id = ? AND source_id = ?",
                (tenant_id, source_id),
            )
        ]
        for claim_id in dependents:
            if self._erasable_claim(conn, tenant_id, claim_id) is not None:
                from .journal import has_exact_alternative_on
                if has_exact_alternative_on(self, conn, tenant_id, claim_id, source_id, _expiry_cutoff or utcnow_iso()):
                    continue
                self._erase_claim_on(conn, tenant_id=tenant_id, claim_id=claim_id, _redact_sources=_redact_dependents)
        now = utcnow_iso()
        from .preference_decisions import erase_dependent_decisions_on
        erase_dependent_decisions_on(self, conn, tenant_id, source_id)
        from .owner_attestation import destroy_owner_attestations_on
        destroy_owner_attestations_on(self, conn, tenant_id, source_id, now)
        self._destroy_source_blobs(conn, tenant_id=tenant_id, source_id=source_id)
        conn.execute(
            "UPDATE memory_source_versions SET content_hash = '', deletion_state = 'deleted' "
            "WHERE source_id = ? AND tenant_id = ?",
            (source_id, tenant_id),
        )
        self._destroy_keys(
            conn,
            tenant_id=tenant_id,
            entity_kind="source",
            entity_id=source_id,
            now=now,
        )
        conn.execute(
            "DELETE FROM memory_support WHERE tenant_id = ? AND source_id = ?",
            (tenant_id, source_id),
        )
        conn.execute(
            "UPDATE memory_sources SET deleted_at = ?, keyed_lookup_hash = '' "
            "WHERE id = ? AND tenant_id = ?",
            (now, source_id, tenant_id),
        )
        return self._record_erasure(
            conn,
            tenant_id=tenant_id,
            operation="source.erase",
            target_kind="source",
            now=now,
        )

    def _erasure_impact_on(self, conn: sqlite3.Connection, tenant_id: str, *, claim_ids=(), source_ids=()) -> ErasureImpact:
        # The erasure policy purges every active generated source and walks
        # lineage from both those sources and the selected roots. Bind all
        # actor lineage, because even an initially unrelated edge can become
        # relevant to a selected root or a recursively erased source.
        generated = [row[0] for row in conn.execute(
            "SELECT id FROM memory_sources WHERE tenant_id=? AND deleted_at IS NULL "
            "AND source_kind IN ('assistant_message','tool_result') ORDER BY id", (tenant_id,))]
        lineage = [tuple(row) for row in conn.execute(
            "SELECT source_id, parent_source_id, parent_source_version FROM memory_source_lineage "
            "WHERE tenant_id=? ORDER BY source_id, parent_source_id", (tenant_id,))]
        # Follow both support and evidence from generated sources and lineage
        # endpoints. A dependent claim can recursively erase other sources and
        # claims; unrelated claims do not change the reviewed purge scope.
        support_all = [tuple(row) for row in conn.execute(
            "SELECT id, claim_id, source_id FROM memory_support WHERE tenant_id=? "
            "ORDER BY claim_id, source_id, id", (tenant_id,))]
        evidence_all = [tuple(row) for row in conn.execute(
            "SELECT claim_id, claim_version, source_id, source_version, span_start, span_end "
            "FROM memory_evidence WHERE tenant_id=? "
            "ORDER BY claim_id, claim_version, source_id, source_version, span_start, span_end", (tenant_id,))]
        sources = set(generated)
        sources.update(source_id for child, parent, _ in lineage for source_id in (child, parent))
        sources.update(source_ids)
        # Claim erasure redacts evidence originals; legacy support alone does
        # not erase its source. Seed only evidence for selected claim roots.
        sources.update(row[2] for row in evidence_all if row[0] in claim_ids)
        sources_by_claim = defaultdict(set)
        claims_by_source = defaultdict(set)
        for claim, source in {(row[1], row[2]) for row in support_all} | {(row[0], row[2]) for row in evidence_all}:
            sources_by_claim[claim].add(source)
            claims_by_source[source].add(claim)
        reachable_claims = set()
        pending_sources = list(sources)
        while pending_sources:
            source = pending_sources.pop()
            for claim in claims_by_source[source] - reachable_claims:
                reachable_claims.add(claim)
                new_sources = sources_by_claim[claim] - sources
                pending_sources.extend(new_sources)
                sources.update(new_sources)
        authorizations=[tuple(row) for row in conn.execute(
            'SELECT claim_id,claim_version,source_id,source_version,active FROM memory_claim_authorizations WHERE tenant_id=? ORDER BY claim_id,claim_version,source_id,source_version',
            (tenant_id,)) if row[0] in reachable_claims or row[0] in claim_ids or row[2] in source_ids]
        sources.update(row[2] for row in authorizations)
        source_versions = [tuple(row) for row in conn.execute(
            "SELECT s.id, s.deleted_at, v.id, v.version, v.content_hash, v.deletion_state "
            "FROM memory_sources s LEFT JOIN memory_source_versions v "
            "ON v.tenant_id=s.tenant_id AND v.source_id=s.id "
            "WHERE s.tenant_id=? ORDER BY s.id, v.version, v.id", (tenant_id,))
            if row[0] in sources]
        claims = [tuple(row) for row in conn.execute(
            "SELECT c.id, c.deleted_at, v.id, v.version, v.state "
            "FROM memory_claims c LEFT JOIN memory_claim_versions v "
            "ON v.tenant_id=c.tenant_id AND v.claim_id=c.id "
            "WHERE c.tenant_id=? ORDER BY c.id, v.version, v.id", (tenant_id,))
            if row[0] in reachable_claims]
        support = [row for row in support_all if row[1] in reachable_claims]
        evidence = [row for row in evidence_all if row[0] in reachable_claims]
        impact=[2, tenant_id, sorted(set(claim_ids)), sorted(set(source_ids)), generated, lineage, source_versions, claims, support, evidence]
        if authorizations: impact.append(authorizations)
        data = json.dumps(impact,
                          ensure_ascii=False, separators=(",", ":"))
        from .claim_authorization import confirmation_spans_on
        confirmation_counts=[confirmation_spans_on(self,conn,tenant_id,claim)[1:] for claim in set(claim_ids)]
        return ErasureImpact(len(generated), len(lineage),
                             "v2:" + hashlib.sha256(data.encode("utf-8")).hexdigest(),
                             *(sum(count[i] for count in confirmation_counts) for i in range(3)))

    def preview_erasure_impact(self, actor: Actor, *, claim_ids=(), source_ids=()) -> ErasureImpact:
        """Return purge impact bound to optional actor-owned target IDs.

        For opt-in bound erasure, pass exactly the selected claim and source
        IDs here; the transaction recomputes impact for those same targets.
        """
        claim_ids, source_ids = tuple(claim_ids), tuple(source_ids)
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            if any(self._erasable_claim(conn, tenant_id, cid) is None for cid in claim_ids):
                raise NotFoundError("Claim not found")
            if any(self._erasable_source(conn, tenant_id, sid) is None for sid in source_ids):
                raise NotFoundError("Source not found")
            return self._erasure_impact_on(conn, tenant_id, claim_ids=claim_ids, source_ids=source_ids)

    def erase_bound_claims(self, actor: Actor, targets: list[dict[str, object]], *, require_state: str | None = None, require_impact_ack: bool = False, impact_fingerprint: str | None = None) -> list[ErasureReceipt]:
        """Backward-compatible trusted exact-claim deletion boundary."""
        return self.erase_bound_memory(actor, claim_targets=targets, require_state=require_state, require_impact_ack=require_impact_ack, impact_fingerprint=impact_fingerprint)

    def erase_bound_sources(self, actor: Actor, targets: list[dict[str, object]], *, require_impact_ack: bool = False, impact_fingerprint: str | None = None) -> list[ErasureReceipt]:
        """Trusted exact-source deletion, including journal-only events."""
        return self.erase_bound_memory(actor, source_targets=targets, require_impact_ack=require_impact_ack, impact_fingerprint=impact_fingerprint)

    def erase_bound_memory(
        self,
        actor: Actor,
        *,
        claim_targets: list[dict[str, object]] | tuple = (),
        source_targets: list[dict[str, object]] | tuple = (),
        require_state: str | None = None,
        require_impact_ack: bool = False,
        impact_fingerprint: str | None = None,
    ) -> list[ErasureReceipt]:
        """Erase an exact reviewed target set, or deny the entire batch.

        Rechecks claim id, version, version id, and content hash inside one
        BEGIN IMMEDIATE transaction. Compaction runs only after commit.
        """
        targets = claim_targets
        if not targets and not source_targets:
            raise ConflictError("Delete target set is empty")
        pending_error: Exception | None = None
        receipts: list[ErasureReceipt] = []
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            checked_ids: list[str] = []
            for raw in targets:
                claim_id = str(raw.get("claim_id") or "")
                expected_version_id = str(raw.get("claim_version_id") or "")
                expected_hash = str(raw.get("content_hash") or "")
                try:
                    expected_version = int(raw.get("version"))
                except (TypeError, ValueError):
                    self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                    pending_error = ConflictError("Delete target set changed")
                    break
                row = self._erasable_claim(conn, tenant_id, claim_id)
                newest = (
                    self._newest_claim_version(conn, tenant_id, str(row["id"]))
                    if row is not None
                    else None
                )
                if row is None or newest is None:
                    self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                    pending_error = ConflictError("Delete target set changed")
                    break
                legacy_review = (require_state == MemoryState.CANDIDATE.value
                    and self._legacy_unproven_auto_on(conn,tenant_id,claim_id,newest['version'])
                    and not conn.execute('SELECT 1 FROM memory_claim_authorizations WHERE tenant_id=? AND claim_id=? AND claim_version=?',
                                         (tenant_id,claim_id,newest['version'])).fetchone())
                if require_state is not None and str(newest["state"]) != require_state and not legacy_review:
                    self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                    pending_error = ConflictError("Delete target set changed")
                    break
                try:
                    content, _explanation = self._decrypt_claim_fields(
                        conn,
                        tenant_id=tenant_id,
                        claim_id=str(row["id"]),
                        version_row=newest,
                    )
                    actual_hash = content_hash_for(content)
                except (LookupError, CryptoError, TypeError, ValueError):
                    self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                    pending_error = ConflictError("Delete target set changed")
                    break
                if (
                    int(newest["version"]) != int(expected_version)
                    or str(newest["id"]) != expected_version_id
                    or actual_hash != expected_hash
                ):
                    self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                    pending_error = ConflictError("Delete target set changed")
                    break
                checked_ids.append(str(row["id"]))
            checked_sources: list[str] = []
            if pending_error is None:
                for raw in source_targets:
                    source_id = str(raw.get("source_id") or "")
                    row = self._erasable_source(conn, tenant_id, source_id)
                    newest = self._newest_active_version(conn, tenant_id, source_id) if row is not None else None
                    try:
                        if newest is None:
                            raise NotFoundError("Source not found")
                        snapshot, _, _ = self._decrypt_version(conn, tenant_id, source_id, newest)
                        valid = (type(raw.get("version")) is int and newest["version"] == raw["version"]
                            and newest["id"] == raw.get("source_version_id")
                            and content_hash_for(snapshot) == raw.get("content_hash"))
                    except (LookupError, CryptoError, TypeError, ValueError):
                        valid = False
                    if not valid:
                        self._deny_source(conn, tenant_id=tenant_id, action="source.erase")
                        pending_error = ConflictError("Delete target set changed")
                        break
                    if source_id not in checked_sources:
                        checked_sources.append(source_id)
            if pending_error is None and require_impact_ack:
                impact = self._erasure_impact_on(conn, tenant_id, claim_ids=checked_ids, source_ids=checked_sources)
                if not impact_fingerprint or impact_fingerprint != impact.fingerprint:
                    pending_error = ConflictError("Delete impact changed or was not acknowledged")
            if pending_error is None:
                for claim_id in dict.fromkeys(checked_ids):
                    if self._erasable_claim(conn, tenant_id, claim_id) is not None:
                        receipts.append(self._erase_claim_on(conn, tenant_id=tenant_id, claim_id=claim_id))
                for source_id in checked_sources:
                    receipts.append(self._erase_source_on(conn, tenant_id=tenant_id, source_id=source_id))
        if pending_error is not None:
            raise pending_error
        if receipts:
            self._compact_after_erasure()
        return receipts

    def erase_claim(self, actor: Actor, claim_id: str) -> ErasureReceipt:
        pending_error: Exception | None = None
        receipt: ErasureReceipt | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            row = self._erasable_claim(conn, tenant_id, claim_id)
            if row is None:
                self._deny_claim(conn, tenant_id=tenant_id, action="claim.erase")
                pending_error = NotFoundError("Claim not found")
            else:
                receipt = self._erase_claim_on(
                    conn, tenant_id=tenant_id, claim_id=str(row["id"])
                )
        if pending_error is not None:
            raise pending_error
        self._compact_after_erasure()
        if receipt is None:
            raise NotFoundError("Claim not found")
        return receipt

    def erase_source(self, actor: Actor, source_id: str) -> ErasureReceipt:
        pending_error: Exception | None = None
        receipt: ErasureReceipt | None = None
        with self._tx() as conn:
            tenant_id = self._ensure_principal_on(conn, actor)
            row = self._erasable_source(conn, tenant_id, source_id)
            if row is None:
                self._deny_source(conn, tenant_id=tenant_id, action="source.erase")
                pending_error = NotFoundError("Source not found")
            else:
                receipt = self._erase_source_on(
                    conn, tenant_id=tenant_id, source_id=str(row["id"])
                )
        if pending_error is not None:
            raise pending_error
        self._compact_after_erasure()
        if receipt is None:
            raise NotFoundError("Source not found")
        return receipt
