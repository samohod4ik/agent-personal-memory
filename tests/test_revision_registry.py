"""Independent registry rejects missing/truncated history before serving data."""
import shutil
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import agent_personal_memory as apm
from agent_personal_memory.revision_registry import RegistryError
from agent_personal_memory.revision_registry import restore_snapshot
from agent_personal_memory.exclusion_rehearsal import exclude_exact_sources
from agent_personal_memory.validation import content_hash_for


class RevisionRegistryTests(unittest.TestCase):
    def test_registry_lock_obeys_transaction_deadline_across_processes(self):
        import subprocess,sys,time
        script='''import os,sys\nf=open(sys.argv[1],"r+b",buffering=0)\nif os.name=="nt":\n import msvcrt; msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)\nelse:\n import fcntl; fcntl.flock(f.fileno(),fcntl.LOCK_EX)\nprint("locked",flush=True)\nsys.stdin.read(1)\n'''
        child=subprocess.Popen([sys.executable,'-c',script,str(self.store._registry.lock_path)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(),'locked')
            started=time.monotonic()
            with self.assertRaises((RegistryError,TimeoutError)):
                with self.store.transaction_deadline(started+.15):
                    apm.query_claims(self.actor,store=self.store)
            self.assertLess(time.monotonic()-started,.8)
        finally:
            child.stdin.write('x'); child.stdin.flush(); child.communicate(timeout=3)
        self.assertEqual(apm.query_claims(self.actor,store=self.store),[])

    def test_sqlite_write_lock_obeys_transaction_deadline_across_processes(self):
        import subprocess,sys,time
        script='import sqlite3,sys\nc=sqlite3.connect(sys.argv[1]);c.execute("BEGIN IMMEDIATE");print("locked",flush=True);sys.stdin.read(1)\n'
        child=subprocess.Popen([sys.executable,'-c',script,str(self.store.db_path)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(),'locked')
            started=time.monotonic()
            with self.assertRaises((sqlite3.OperationalError,TimeoutError)):
                with self.store.transaction_deadline(started+.15):
                    apm.query_claims(self.actor,store=self.store)
            self.assertLess(time.monotonic()-started,.8)
        finally:
            child.stdin.write('x'); child.stdin.flush(); child.communicate(timeout=3)
        self.assertEqual(apm.query_claims(self.actor,store=self.store),[])

    def test_restore_keeps_independent_owner_authorization_after_forget(self):
        from agent_personal_memory.owner_attestation import attach_owner_attestation
        from agent_personal_memory.claim_authorization import confirmation_command
        actor=apm.Actor('bb','restore-synthetic'); now=datetime.now(timezone.utc).replace(microsecond=0)
        source=apm.record_turn(actor,event_id='base',text='synthetic preference',occurred_at=now.isoformat(),
                               policy=apm.CapturePolicy(True),store=self.store)
        claim=self.store.create_candidate(actor,claim_kind='preference',content=b'synthetic preference',confidence=.8,
            explanation='',sensitivity='normal',source_ids=[source['source_id']],expires_at='2099-01-01T00:00:00Z')['claim_id']
        events=[]
        for seq in (1,2):
            text=confirmation_command(claim,seq); identity=f'bb-thr_test-thr_test:user-seed:{seq}'
            item=apm.record_turn(actor,event_id=identity,text=text,occurred_at=now.isoformat(),session_id='thr_test',
                                 policy=apm.CapturePolicy(True),store=self.store)
            proof={'server_id':'srv','source_event_id':f'event{seq}','sequence':seq,'ingress_order':seq,
                'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(now.timestamp()*1000)}
            self.assertTrue(attach_owner_attestation(actor,item['source_id'],item['version'],proof,store=self.store))
            self.store.confirm_claim(actor,claim,expected_version=seq,owner_event=(item['source_id'],item['version']))
            events.append(item)
        candidate=self.root/'two-authorizations'; shutil.copytree(self.data,candidate)
        self.store.erase_source(actor,events[0]['source_id'])
        shutil.rmtree(self.data); restore_snapshot(candidate,self.registry,self.data)
        restored=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        items=apm.query_claims(actor,states=['confirmed'],include_content=True,store=restored)
        self.assertFalse(any(item['claim_id']==claim for item in items))  # no live verifier
        with restored._tx() as conn:
            self.assertEqual(conn.execute('SELECT state FROM memory_claim_versions WHERE claim_id=? ORDER BY version DESC LIMIT 1',(claim,)).fetchone()[0],'confirmed')
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_claim_authorizations WHERE claim_id=?',(claim,)).fetchone()[0],1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'current'
        self.registry = self.root / 'registry'
        self.actor = apm.Actor('test', 'registry')
        self.store = apm.PersonalMemoryStore(self.data, registry_dir=self.registry, registry_initialize=True)

    def record(self, identity, text):
        return apm.record_turn(self.actor, event_id=identity, text=text, occurred_at='2026-10-01T00:00:00Z',
            policy=apm.CapturePolicy(True, 3650), store=self.store)

    def test_missing_registry_blocks_existing_database_before_read(self):
        self.record('old', 'Synthetic source.')
        shutil.rmtree(self.registry)
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data)

    def test_valid_prefix_truncation_is_detected_by_external_head(self):
        self.record('old', 'Synthetic original.')
        log = self.registry / 'ledger.jsonl'
        prefix = log.read_bytes()
        self.record('old', 'Synthetic edited original.')
        log.write_bytes(prefix)
        with self.assertRaises(RegistryError):
            apm.build_core(self.actor, store=self.store)
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)

    def test_direct_old_image_replacement_is_rejected_before_open(self):
        self.record('old', 'Synthetic old source.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        self.record('old', 'Synthetic newer source.')
        shutil.rmtree(self.data)
        candidate.rename(self.data)
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)

    def test_restore_without_terminal_metadata_does_not_hide_the_day(self):
        self.record('oversized', 'x' * 50000)
        candidate = self.root / 'before-terminal'
        shutil.copytree(self.data, candidate)
        budget = apm.ConsolidationBudget(max_input_tokens=8000)
        result = apm.consolidate_period(self.actor, period='day', start='2026-10-01',
                                        store=self.store, budget=budget,
                                        adapter=lambda _: self.fail('unexpected provider call'))
        self.assertEqual(result['reason'], 'event_too_large')
        self.assertNotIn({'period': 'day', 'start': '2026-10-01'},
                         apm.pending_periods(self.actor, store=self.store, budget=budget))
        shutil.rmtree(self.data)
        restore_snapshot(candidate, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertIn({'period': 'day', 'start': '2026-10-01'},
                      apm.pending_periods(self.actor, store=restored, budget=budget))

    def test_registry_contains_no_source_text(self):
        self.record('old', 'A synthetic secretless distinctive original.')
        self.assertNotIn(b'A synthetic secretless distinctive original.', (self.registry / 'ledger.jsonl').read_bytes())

    def test_owner_receipt_tampering_fails_closed_before_read(self):
        from agent_personal_memory.owner_attestation import attach_owner_attestation
        actor = apm.Actor('bb', 'registry-owner')
        when = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)
        text = 'Synthetic owner statement.'
        item = apm.record_turn(actor, event_id='bb-thr_test-thr_test:user-seed:5', text=text,
            occurred_at=when.isoformat().replace('+00:00', 'Z'), session_id='thr_test',
            policy=apm.CapturePolicy(True), store=self.store)
        proof = {'server_id': 'srv_test', 'source_event_id': 'evt_test', 'sequence': 5,
            'text_sha256': hashlib.sha256(text.encode()).hexdigest(), 'created_at_ms': int(when.timestamp()*1000), 'ingress_order':1}
        self.assertTrue(attach_owner_attestation(actor, item['source_id'], item['version'], proof, store=self.store))
        with closing(sqlite3.connect(self.data / 'personal_memory.db')) as conn, conn:
            conn.execute('DELETE FROM memory_owner_attestations WHERE source_id=?', (item['source_id'],))
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)

    def test_restore_does_not_resurrect_forgotten_owner_receipt(self):
        from agent_personal_memory.owner_attestation import attach_owner_attestation, get_owner_attestation
        actor = apm.Actor('bb', 'registry-owner')
        when = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)
        text = 'Synthetic owner statement.'
        item = apm.record_turn(actor, event_id='bb-thr_test-thr_test:user-seed:5', text=text,
            occurred_at=when.isoformat().replace('+00:00', 'Z'), session_id='thr_test',
            policy=apm.CapturePolicy(True), store=self.store)
        proof = {'server_id': 'srv_test', 'source_event_id': 'evt_test', 'sequence': 5,
            'text_sha256': hashlib.sha256(text.encode()).hexdigest(), 'created_at_ms': int(when.timestamp()*1000), 'ingress_order':1}
        self.assertTrue(attach_owner_attestation(actor, item['source_id'], item['version'], proof, store=self.store))
        snapshot = self.root / 'snapshot'
        shutil.copytree(self.data, snapshot)
        self.store.erase_source(actor, item['source_id'])
        shutil.rmtree(self.data)
        restore_snapshot(snapshot, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertIsNone(get_owner_attestation(actor, item['source_id'], item['version'], store=restored))
        with restored._tx() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_owner_attestations').fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM memory_keys WHERE entity_kind='owner_attestation' AND wrapped_dek IS NOT NULL").fetchone()[0], 0)

    def test_lost_head_or_key_blocks_running_store(self):
        self.record('old', 'Synthetic source.')
        for name in ('head.json', 'key'):
            path = self.registry / name
            saved = path.read_bytes()
            path.unlink()
            with self.assertRaises(RegistryError):
                apm.query_journal(self.actor, store=self.store, include_text=True)
            path.write_bytes(saved)
            path.chmod(0o600)

    def test_pre_enrollment_generic_forget_with_unknown_identity_fails_closed(self):
        from agent_personal_memory.validation import content_hash_for
        data, registry = self.root / 'legacy', self.root / 'legacy-registry'
        legacy = apm.PersonalMemoryStore(data)
        payload = b'Synthetic document.'
        args = dict(source_kind='document', external_ref='legacy-document', content_hash=content_hash_for(payload),
                    snapshot=payload, observed_at='2026-10-01T00:00:00Z', retention_class='standard')
        source = legacy.register_source(self.actor, **args)
        legacy.erase_source(self.actor, source['source_id'])
        protected = apm.PersonalMemoryStore(data, registry_dir=registry, registry_initialize=True)
        with self.assertRaises(apm.NotFoundError):
            protected.register_source(self.actor, **args)

    def test_crash_after_registry_before_db_commit_fails_closed(self):
        original = self.store._registry.append
        def crash(state):
            original(state)
            raise OSError('synthetic crash')
        with patch.object(self.store._registry, 'append', side_effect=crash):
            with self.assertRaises(OSError):
                self.record('unfinished', 'Synthetic value.')
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)

    def test_exclusion_v8_migrates_into_m3_and_restore_does_not_revive(self):
        item=self.record('target','Synthetic excluded value.')
        candidate=self.root/'before-exclusion'; shutil.copytree(self.data,candidate)
        exclude_exact_sources(self.actor,[{'source_id':item['source_id'],'version':item['version'],
            'source_version_id':item['source_version_id'],'content_hash':content_hash_for(b'Synthetic excluded value.')}],store=self.store)
        with closing(sqlite3.connect(self.data/'personal_memory.db')) as conn, conn:
            for table in ('memory_owner_attestations','memory_preference_watermarks','memory_preference_states','memory_preference_frontiers'):
                conn.execute(f'DROP TABLE {table}')
            conn.execute('UPDATE memory_schema SET version=8 WHERE id=1')
        reopened=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertIsNone(apm.get_journal_event(self.actor,event_id='target',store=reopened))
        self.assertEqual(apm.record_turn(self.actor,event_id='target',text='Synthetic excluded value.',
            occurred_at='2026-10-01T00:00:00Z',policy=apm.CapturePolicy(True,3650),store=reopened)['reason'],'history_only')
        shutil.rmtree(self.data); restore_snapshot(candidate,self.registry,self.data)
        restored=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertIsNone(apm.get_journal_event(self.actor,event_id='target',store=restored))

    def test_interrupted_ledger_head_update_fails_closed(self):
        with patch.object(self.store._registry, '_write_head', side_effect=OSError('synthetic failure')):
            with self.assertRaises(RegistryError):
                self.record('unfinished', 'Synthetic value.')
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data, registry_dir=self.registry)

    def test_concurrent_store_instances_serialize_registry_and_db(self):
        second = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        def capture(pair):
            store, identity = pair
            return apm.record_turn(self.actor, event_id=identity, text='Synthetic concurrent source.',
                occurred_at='2026-10-01T00:00:00Z', policy=apm.CapturePolicy(True, 3650), store=store)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(capture, [(self.store, 'one'), (second, 'two')]))
        self.assertEqual([result['status'] for result in outcomes], ['recorded', 'recorded'])
        reopened = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertEqual(len(apm.query_journal(self.actor, store=reopened)['items']), 2)

    def test_lost_main_restore_suppresses_stale_and_missing_new_versions(self):
        old = self.record('old', 'Old synthetic value.')
        with self.store._tx() as conn:
            old_key = bytes(conn.execute("SELECT wrapped_dek FROM memory_keys WHERE entity_kind='source' AND entity_id=?", (old['source_id'],)).fetchone()[0])
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        self.record('old', 'Revised synthetic value.')
        new = self.record('new', 'New synthetic value.')
        self.store.erase_source(self.actor, old['source_id'])
        shutil.rmtree(self.data)
        result = restore_snapshot(candidate, self.registry, self.data)
        self.assertGreaterEqual(result['unavailable_sources'], 1)
        self.assertGreaterEqual(result['unavailable_deletion_receipts'], 1)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertNotIn(old_key, (self.data / 'personal_memory.db').read_bytes())
        self.assertIsNone(apm.get_journal_event(self.actor, event_id='old', store=restored))
        self.assertIsNone(apm.get_journal_event(self.actor, event_id='new', store=restored))
        self.assertEqual(apm.record_turn(self.actor, event_id='new', text='New synthetic value.',
            occurred_at='2026-10-01T00:00:00Z', policy=apm.CapturePolicy(True, 3650), store=restored)['status'], 'forgotten')

    def test_restore_refuses_missing_registry_without_creating_output(self):
        self.record('old', 'Synthetic value.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        shutil.rmtree(self.data)
        shutil.rmtree(self.registry)
        with self.assertRaises(RegistryError):
            restore_snapshot(candidate, self.registry, self.data)
        self.assertFalse(self.data.exists())

    def test_restore_preserves_independent_current_source_and_claim(self):
        stable = self.record('stable', 'I prefer green tea.')
        captured_generation = apm.get_journal_event(self.actor, event_id='stable', store=self.store)['generation']
        remembered = apm.remember_from_evidence(self.actor, source_id=stable['source_id'],
            source_version=stable['version'], start=0, end=len('I prefer green tea.'), store=self.store)
        changed = self.record('changed', 'An older separate message.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        self.record('changed', 'A newer separate message.')
        shutil.rmtree(self.data)
        result = restore_snapshot(candidate, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertIn('I prefer green tea.', apm.build_core(self.actor, store=restored)['text'])
        self.assertIsNone(apm.get_journal_event(self.actor, event_id='changed', store=restored))
        self.assertGreaterEqual(result['unavailable_sources'], 1)
        with self.assertRaises(apm.ConflictError):
            apm.record_turn(self.actor, event_id='late-assistant', text='Synthetic late answer.',
                role='assistant', origin='derived', expected_capture_generation=captured_generation,
                occurred_at='2026-10-01T00:00:00Z', policy=apm.CapturePolicy(True, 3650), store=restored)

    def test_large_unicode_edit_is_not_recovered_from_old_image(self):
        original = 'ёж🙂' * 160000 + 'synthetic-old-tail'
        self.assertGreater(len(original.encode('utf-8')), 1_000_000)
        self.record('large', original)
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        self.record('large', original + 'synthetic-new-tail')
        shutil.rmtree(self.data)
        result = restore_snapshot(candidate, self.registry, self.data)
        self.assertEqual(result['unavailable_sources'], 1)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertIsNone(apm.get_journal_event(self.actor, event_id='large', store=restored))
        self.assertNotIn('synthetic-old-tail', str(apm.query_journal(self.actor, store=restored, include_text=True)))

    def test_recovery_preserves_untouched_other_tenant_projection(self):
        from agent_personal_memory.consolidation import valid_projections
        other = apm.Actor('test', 'other-tenant')
        apm.record_turn(other, event_id='other', text='Other synthetic source.',
            occurred_at='2026-10-01T00:00:00Z', policy=apm.CapturePolicy(True, 3650), store=self.store)
        apm.consolidate_period(other, period='day', start='2026-10-01', store=self.store)
        self.record('old', 'Synthetic original.')
        before = valid_projections(other, store=self.store)
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        self.record('old', 'Synthetic revision.')
        shutil.rmtree(self.data)
        restore_snapshot(candidate, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertEqual(valid_projections(other, store=restored), before)

    def test_restore_reports_claim_created_after_backup_as_unavailable(self):
        source = self.record('old', 'I prefer green tea.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        apm.remember_from_evidence(self.actor, source_id=source['source_id'], source_version=1,
                                   start=0, end=len('I prefer green tea.'), store=self.store)
        shutil.rmtree(self.data)
        result = restore_snapshot(candidate, self.registry, self.data)
        self.assertEqual(result['unavailable_claims'], 1)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertEqual(apm.build_core(self.actor, store=restored)['text'], '')

    def test_restore_never_publishes_evidence_expired_at_restore_time(self):
        from datetime import datetime, timezone
        source = self.record('old', 'I prefer green tea.')
        apm.remember_from_evidence(self.actor, source_id=source['source_id'], source_version=1,
                                   start=0, end=len('I prefer green tea.'), store=self.store)
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        shutil.rmtree(self.data)
        with patch('agent_personal_memory.revision_registry.datetime') as clock:
            clock.now.return_value = datetime(2040, 1, 1, tzinfo=timezone.utc)
            restore_snapshot(candidate, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        self.assertIsNone(apm.get_journal_event(self.actor, event_id='old', store=restored))
        self.assertEqual(apm.build_core(self.actor, store=restored)['text'], '')

    def test_restore_never_repeats_paid_uncertain_job(self):
        self.record('old', 'Synthetic original.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        calls = []
        def timed_out(_):
            calls.append(True)
            raise TimeoutError('synthetic')
        first = apm.consolidate_period(self.actor, period='day', start='2026-10-01', store=self.store, adapter=timed_out)
        self.assertEqual(first['status'], 'pending')
        self.assertEqual(len(calls), 1)
        shutil.rmtree(self.data)
        restore_snapshot(candidate, self.registry, self.data)
        restored = apm.PersonalMemoryStore(self.data, registry_dir=self.registry)
        retry = apm.consolidate_period(self.actor, period='day', start='2026-10-01', store=restored, adapter=timed_out)
        self.assertEqual(retry['reason'], 'uncertain_provider_outcome')
        self.assertEqual(len(calls), 1)

    def test_restore_refuses_valid_truncated_prefix_without_output(self):
        self.record('old', 'Synthetic value.')
        candidate = self.root / 'snapshot'
        shutil.copytree(self.data, candidate)
        log = self.registry / 'ledger.jsonl'
        prefix = log.read_bytes()
        self.record('new', 'Synthetic newer value.')
        log.write_bytes(prefix)
        shutil.rmtree(self.data)
        with self.assertRaises(RegistryError):
            restore_snapshot(candidate, self.registry, self.data)
        self.assertFalse(self.data.exists())


if __name__ == '__main__':
    unittest.main()
