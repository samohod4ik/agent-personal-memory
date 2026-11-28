import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agent_personal_memory as apm
from agent_personal_memory.preference_watermarks import advance_watermark, read_watermark
from agent_personal_memory.revision_registry import RegistryError, restore_snapshot


class PreferenceWatermarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.data=self.root/'data'; self.registry=self.root/'registry'
        self.actor=apm.Actor('bb','owner'); self.other=apm.Actor('bb','other')
        self.store=apm.PersonalMemoryStore(self.data,registry_dir=self.registry,registry_initialize=True)

    def test_monotone_axis_and_actor_isolation_across_restart(self):
        advance_watermark(self.actor,'reply_length',1760000000123,server_id="srv_one",store=self.store)
        advance_watermark(self.actor,'reply_length',50,server_id="srv_one",store=self.store)
        advance_watermark(self.actor,'test_report',20,server_id="srv_one",store=self.store)
        reopened=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id="srv_one",store=reopened),1760000000123)
        self.assertEqual(read_watermark(self.actor,'test_report',server_id="srv_one",store=reopened),20)
        self.assertIsNone(read_watermark(self.other,'reply_length',server_id="srv_one",store=reopened))
        with self.assertRaises(RegistryError): read_watermark(self.actor,'reply_length',server_id='srv_other',store=reopened)
        with self.assertRaises(RegistryError): advance_watermark(self.actor,'reply_length',999,server_id='srv_other',store=reopened)
        self.assertNotIn(b'reply_length',(self.registry/'ledger.jsonl').read_bytes())
        self.assertNotIn(b'1760000000123',(self.registry/'ledger.jsonl').read_bytes())
        with reopened._tx() as conn:
            for row in conn.execute('SELECT slot_hash,payload_enc FROM memory_preference_watermarks'):
                self.assertNotIn(b'1760000000123', bytes(row['payload_enc']))
                self.assertNotIn('reply_length', row['slot_hash'])

    def test_tampered_boundary_fails_closed_before_read(self):
        advance_watermark(self.actor,'reply_length',100,server_id="srv_one",store=self.store)
        with closing(sqlite3.connect(self.data/'personal_memory.db')) as conn, conn:
            conn.execute('DELETE FROM memory_preference_watermarks')
        with self.assertRaises(RegistryError):
            apm.PersonalMemoryStore(self.data,registry_dir=self.registry)

    def test_guarded_v8_migrates_without_changing_existing_registry_state(self):
        apm.record_turn(self.actor,event_id='old',text='Synthetic retained source.',
                        occurred_at=datetime.now(timezone.utc).isoformat(),policy=apm.CapturePolicy(True),store=self.store)
        with closing(sqlite3.connect(self.data/'personal_memory.db')) as conn, conn:
            conn.execute('DROP TABLE memory_preference_frontiers')
            conn.execute('DROP TABLE memory_preference_states')
            conn.execute('DROP TABLE memory_preference_watermarks')
            conn.execute('UPDATE memory_schema SET version=8 WHERE id=1')
        reopened=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertIsNotNone(apm.get_journal_event(self.actor,event_id='old',store=reopened))
        self.assertIsNone(read_watermark(self.actor,'reply_length',server_id="srv_one",store=reopened))

    def test_guarded_v9_migration_preserves_existing_watermark(self):
        advance_watermark(self.actor,'reply_length',100,server_id='srv_one',store=self.store)
        with closing(sqlite3.connect(self.data/'personal_memory.db')) as conn, conn:
            conn.execute('DROP TABLE memory_preference_frontiers')
            conn.execute('DROP TABLE memory_preference_states')
            conn.execute('UPDATE memory_schema SET version=9 WHERE id=1')
        reopened=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv_one',store=reopened),100)

    def test_restore_missing_new_watermark_marks_only_that_axis_unavailable(self):
        advance_watermark(self.actor,'test_report',10,server_id="srv_one",store=self.store)
        snapshot=self.root/'snapshot'; shutil.copytree(self.data,snapshot)
        advance_watermark(self.actor,'reply_length',100,server_id="srv_one",store=self.store)
        shutil.rmtree(self.data)
        restore_snapshot(snapshot,self.registry,self.data)
        restored=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertEqual(read_watermark(self.actor,'test_report',server_id="srv_one",store=restored),10)
        with self.assertRaises(RegistryError): read_watermark(self.actor,'reply_length',server_id="srv_one",store=restored)

    def test_reset_survives_edit_ttl_and_forget_without_touching_other_axis(self):
        now=datetime.now(timezone.utc).replace(microsecond=0)
        def record(identity,text,age,days):
            return apm.record_turn(self.actor,event_id=identity,text=text,
                occurred_at=(now-timedelta(days=age)).isoformat(),policy=apm.CapturePolicy(True,days),store=self.store)
        old=record('old','Synthetic earlier vote.',2,3650)
        reset=record('reset','Synthetic reset.',1,2)
        self.assertEqual(reset['status'],'recorded')
        advance_watermark(self.actor,'reply_length',int((now-timedelta(days=1)).timestamp()*1000),server_id="srv_one",store=self.store)
        advance_watermark(self.actor,'test_report',1,server_id="srv_one",store=self.store)
        record('reset','Synthetic edited reset.',1,2)
        apm.prune_journal(self.actor,store=self.store,now=(now+timedelta(days=2)).isoformat())
        self.assertIsNotNone(apm.get_journal_event(self.actor,event_id='old',store=self.store))
        self.assertIsNone(apm.get_journal_event(self.actor,event_id='reset',store=self.store))
        reopened=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id="srv_one",store=reopened),int((now-timedelta(days=1)).timestamp()*1000))
        self.assertEqual(read_watermark(self.actor,'test_report',server_id="srv_one",store=reopened),1)
        fresh=record('forget-reset','Synthetic second reset.',0,30)
        advance_watermark(self.actor,'reply_length',int(now.timestamp()*1000),server_id="srv_one",store=self.store)
        self.store.erase_source(self.actor,fresh['source_id'])
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id="srv_one",store=self.store),int(now.timestamp()*1000))
        self.assertEqual(read_watermark(self.actor,'test_report',server_id="srv_one",store=self.store),1)
