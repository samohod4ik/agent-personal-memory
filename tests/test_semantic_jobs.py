from tempfile import TemporaryDirectory
from unittest import TestCase
from datetime import datetime,timezone
from pathlib import Path
import shutil
import agent_personal_memory as apm
from agent_personal_memory.semantic_jobs import semantic_job
from agent_personal_memory.revision_registry import restore_snapshot


class SemanticJobTests(TestCase):
    def test_admission_caches_and_forget_cleans_pair(self):
        with TemporaryDirectory() as td:
            store=apm.PersonalMemoryStore(td);actor=apm.Actor('bb','owner')
            rows=[apm.record_turn(actor,event_id=f'fixture-{i}',text=f'fixture {i}',occurred_at=datetime.now(timezone.utc).isoformat(),policy=apm.CapturePolicy(True),store=store) for i in range(2)]
            refs=[[r['source_id'],r['version']] for r in rows]
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store),'new')
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store,action='admit'),'admitted')
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store),'uncertain')
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store,action='complete',verdict='same'),'same')
            self.assertEqual(semantic_job(actor,list(reversed(refs)),'fixture-v1',store=store),'same')
            self.assertEqual(semantic_job(actor,refs,'fixture-v2',store=store),'new')
            store.erase_source(actor,refs[0][0])
            with store._tx() as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM memory_semantic_jobs').fetchone()[0],0)
                self.assertEqual(conn.execute('SELECT count(*) FROM memory_jobs').fetchone()[0],0)

    def test_restore_preserves_admission_without_repeating(self):
        with TemporaryDirectory() as td:
            root=Path(td);data=root/'data';registry=root/'registry';snapshot=root/'snapshot'
            store=apm.PersonalMemoryStore(data,registry_dir=registry,registry_initialize=True);actor=apm.Actor('bb','owner')
            rows=[apm.record_turn(actor,event_id=f'fixture-{i}',text=f'fixture {i}',occurred_at=datetime.now(timezone.utc).isoformat(),policy=apm.CapturePolicy(True),store=store) for i in range(2)]
            refs=[[r['source_id'],r['version']] for r in rows];shutil.copytree(data,snapshot)
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store,action='admit'),'admitted')
            semantic_job(actor,refs,'fixture-v1',store=store,action='complete',verdict='same')
            shutil.rmtree(data);restore_snapshot(snapshot,registry,data)
            store=apm.PersonalMemoryStore(data,registry_dir=registry)
            self.assertEqual(semantic_job(actor,refs,'fixture-v1',store=store),'uncertain')
            store.erase_source(actor,refs[0][0])
            with store._tx() as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM memory_semantic_jobs').fetchone()[0],0)
                self.assertEqual(conn.execute('SELECT count(*) FROM memory_jobs').fetchone()[0],0)
