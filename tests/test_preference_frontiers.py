import shutil
import tempfile
import unittest
from pathlib import Path

import agent_personal_memory as apm
from agent_personal_memory.preference_frontiers import begin_frontier, read_frontier, advance_frontier
from agent_personal_memory.preference_watermarks import read_watermark
from agent_personal_memory.revision_registry import RegistryError, restore_snapshot
from agent_personal_memory.journal import journal_event_status


class PreferenceFrontierTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.data=self.root/'data'; self.registry=self.root/'registry'
        self.actor=apm.Actor('bb','owner'); self.other=apm.Actor('bb','other')
        self.store=apm.PersonalMemoryStore(self.data,registry_dir=self.registry,registry_initialize=True)

    def test_epoch_requires_current_boundary_and_advance_is_compare_and_swap(self):
        with self.assertRaises(apm.ConflictError):
            begin_frontier(self.actor,'srv','epoch-1',1,3,5,store=self.store)
        begin_frontier(self.actor,'srv','epoch-1',1,5,5,store=self.store)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),5)
        self.assertEqual(read_watermark(self.actor,'test_report',server_id='srv',store=self.store),5)
        advance_frontier(self.actor,'srv','epoch-1',1,5,7,store=self.store)
        with self.assertRaises(apm.ConflictError):
            advance_frontier(self.actor,'srv','epoch-1',1,5,8,store=self.store)
        self.assertEqual(read_frontier(self.actor,'srv','epoch-1',1,store=self.store),7)
        with self.assertRaises(RegistryError): read_frontier(self.actor,'srv','epoch-1',2,store=self.store)
        with self.assertRaises(RegistryError): read_frontier(self.actor,'other','epoch-1',1,store=self.store)
        self.assertIsNone(read_frontier(self.other,'srv','epoch-1',1,store=self.store))
        with self.assertRaises(apm.ConflictError):
            begin_frontier(self.actor,'srv','epoch-1',2,9,9,store=self.store)
        with self.assertRaises(apm.ConflictError):
            begin_frontier(self.actor,'srv','epoch-2',2,6,6,store=self.store)
        begin_frontier(self.actor,'srv','epoch-2',2,9,9,store=self.store)
        self.assertEqual(read_frontier(self.actor,'srv','epoch-2',2,store=self.store),9)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),9)
        with self.store._tx() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_preference_frontiers').fetchone()[0],1)
        self.assertNotIn(b'epoch-2',(self.registry/'ledger.jsonl').read_bytes())

    def test_restore_behind_frontier_is_unavailable(self):
        begin_frontier(self.actor,'srv','epoch-1',1,0,0,store=self.store)
        snapshot=self.root/'snapshot'; shutil.copytree(self.data,snapshot)
        advance_frontier(self.actor,'srv','epoch-1',1,0,1,store=self.store)
        shutil.rmtree(self.data); restore_snapshot(snapshot,self.registry,self.data)
        restored=apm.PersonalMemoryStore(self.data,registry_dir=self.registry)
        with self.assertRaises(RegistryError): read_frontier(self.actor,'srv','epoch-1',1,store=restored)

    def test_epoch_binds_complete_all_event_boundary(self):
        with self.assertRaises(apm.ConflictError):
            begin_frontier(self.actor,'srv','epoch-1',1,0,0,store=self.store,event_start=4,current_event_max=5)
        begin_frontier(self.actor,'srv','epoch-1',1,0,0,store=self.store,event_start=5,current_event_max=5)
        with self.assertRaises(apm.ConflictError):
            begin_frontier(self.actor,'srv','epoch-1',1,0,0,store=self.store,event_start=4,current_event_max=4)

    def test_forgotten_original_is_detected_without_reopening_text(self):
        from datetime import datetime,timezone
        row=apm.record_turn(self.actor,event_id='synthetic-id',text='Synthetic private original.',
            occurred_at=datetime.now(timezone.utc).isoformat(),policy=apm.CapturePolicy(True),store=self.store)
        self.assertEqual(journal_event_status(self.actor,'synthetic-id',store=self.store)['status'],'active')
        self.store.erase_source(self.actor,row['source_id'])
        status=journal_event_status(self.actor,'synthetic-id',store=self.store)
        self.assertEqual(status,{'status':'inactive'})
