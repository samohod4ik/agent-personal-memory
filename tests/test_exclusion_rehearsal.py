from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase

import agent_personal_memory as apm
from agent_personal_memory.exclusion_rehearsal import exclude_exact_sources
from agent_personal_memory.journal import get_journal_event
from agent_personal_memory.validation import content_hash_for


class ExclusionRehearsalTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = apm.PersonalMemoryStore(data_dir=self.directory.name)
        self.actor = apm.Actor('bb', 'isolated-exclusion-test')
        self.occurred = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.policy = apm.CapturePolicy(enabled=True)

    def capture(self, event, text, **kwargs):
        return apm.record_turn(self.actor, event_id=event, text=text, occurred_at=self.occurred,
                               store=self.store, policy=self.policy, **kwargs)

    def target(self, result, text):
        return {'source_id': result['source_id'], 'version': result['version'],
                'source_version_id': result['source_version_id'], 'content_hash': content_hash_for(text.encode())}

    def test_history_only_survives_replay_and_consolidation_with_neighbor(self):
        target = self.capture('target', 'synthetic excluded message')
        neighbor = self.capture('neighbor', 'independent neighbor')
        self.capture('other-reply', 'independent assistant', role='assistant', origin='imported')
        exclude_exact_sources(self.actor, [self.target(target, 'synthetic excluded message')], store=self.store)
        self.assertEqual(self.capture('target', 'synthetic excluded message')['reason'], 'history_only')
        with self.assertRaises(apm.ConflictError):
            self.capture('target', 'changed attempt')
        with self.assertRaises(apm.ConflictError):
            self.capture('target', 'synthetic excluded message', origin='imported')
        self.assertIsNone(get_journal_event(self.actor, event_id='target', store=self.store))
        active = apm.query_journal(self.actor, include_text=True, store=self.store)['items']
        self.assertEqual({x['text'] for x in active}, {'independent neighbor', 'independent assistant'})
        history = apm.query_journal(self.actor, include_text=True, include_history=True, store=self.store)['items']
        self.assertTrue(next(x for x in history if x['text']=='synthetic excluded message')['history_only'])
        self.assertIsNotNone(get_journal_event(self.actor, event_id='neighbor', store=self.store))
        seen = []
        def judge(request):
            seen.extend(e['text'] for e in request['events'])
            return {'selected_claim_ids': [], 'proposals': [], 'usage': {'input_tokens': 1, 'output_tokens': 1}}
        apm.consolidate_period(self.actor, period='day', start=self.occurred[:10], store=self.store,
            adapter=judge, budget=apm.ConsolidationBudget(max_input_tokens=65536))
        self.assertNotIn('synthetic excluded message', seen)
        self.assertIn('independent neighbor', seen)

    def test_changed_version_and_dependency_abort_all_targets(self):
        one = self.capture('one', 'one unique')
        two = self.capture('two', 'two unique')
        stale = self.target(one, 'one unique')
        second = self.target(two, 'two unique')
        self.capture('one', 'one changed')
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor, [stale, second], store=self.store)
        self.assertIsNotNone(get_journal_event(self.actor, event_id='two', store=self.store))
        apm.remember_from_evidence(self.actor, source_id=two['source_id'], source_version=two['version'],
                                   start=0, end=len('two unique'), store=self.store)
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor, [second], store=self.store)
        self.assertIsNotNone(get_journal_event(self.actor, event_id='two', store=self.store))

    def test_running_job_or_new_projection_blocks_exclusion(self):
        item = self.capture('target', 'synthetic excluded message')
        target = self.target(item, 'synthetic excluded message')
        with self.store._tx() as conn:
            tenant = self.store._ensure_principal_on(conn, self.actor)
            conn.execute("INSERT INTO memory_jobs VALUES(?,?,?,?,?,?,?,?,?)",
                         (tenant, 'test', 'fingerprint', 'running', 1, 'owner', 0, 0, 0))
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor, [target], store=self.store)
        with self.store._tx() as conn:
            conn.execute("DELETE FROM memory_jobs WHERE tenant_id=?", (tenant,))
            conn.execute("INSERT INTO memory_projections VALUES(?,?,?,?,?,?,?,?)",
                         ('projection', tenant, 'day', '2099-01-01', 'UTC', 'fingerprint', b'x', '2099-01-01T00:00:00Z'))
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor, [target], store=self.store)
        self.assertIsNotNone(get_journal_event(self.actor, event_id='target', store=self.store))

    def test_reviewed_empty_manifest_projection_is_excluded_atomically(self):
        target=self.capture('target','synthetic excluded message')
        neighbor=self.capture('neighbor','independent neighbor')
        day=self.occurred[:10]
        apm.consolidate_period(self.actor,period='day',start=day,store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            row=conn.execute('SELECT id,fingerprint FROM memory_projections WHERE tenant_id=? AND period=? AND start=?',
                             (tenant,'day',day)).fetchone()
            reviewed={row['id']:row['fingerprint']}
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor,[self.target(target,'synthetic excluded message')],store=self.store,
                                  reviewed_projections={row['id']:'wrong-fingerprint'})
        exclude_exact_sources(self.actor,[self.target(target,'synthetic excluded message')],store=self.store,
                              reviewed_projections=reviewed)
        from agent_personal_memory.consolidation import valid_projections
        self.assertFalse(valid_projections(self.actor,store=self.store))
        self.assertEqual(self.capture('target','synthetic excluded message')['reason'],'history_only')
        result=apm.consolidate_period(self.actor,period='day',start=day,store=self.store)
        self.assertEqual(result['status'],'completed')
        self.assertNotIn(target['source_id'],str(result['projection']['evidence']))
        self.assertIsNotNone(get_journal_event(self.actor,event_id='neighbor',store=self.store))
        reopened=apm.PersonalMemoryStore(data_dir=self.directory.name)
        self.assertIsNone(get_journal_event(self.actor,event_id='target',store=reopened))

    def test_reviewed_projection_with_substantive_content_still_blocks(self):
        from agent_personal_memory.layered_store import read_projection,put_projection
        item=self.capture('target','synthetic excluded message');day=self.occurred[:10]
        apm.consolidate_period(self.actor,period='day',start=day,store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            row=conn.execute('SELECT * FROM memory_projections WHERE tenant_id=? AND period=? AND start=?',
                             (tenant,'day',day)).fetchone()
            payload=read_projection(self.store,conn,tenant,row);payload['text']='unreviewed substantive text'
            new_id=put_projection(self.store,conn,tenant,period='day',start=day,timezone='UTC',
                           fingerprint=row['fingerprint'],payload=payload,now=row['created_at'])
            reviewed={new_id:row['fingerprint']}
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor,[self.target(item,'synthetic excluded message')],store=self.store,
                                  reviewed_projections=reviewed)
        self.assertIsNotNone(get_journal_event(self.actor,event_id='target',store=self.store))

    def test_reviewed_projection_with_unknown_evidence_field_blocks(self):
        from agent_personal_memory.layered_store import read_projection,put_projection
        item=self.capture('target','synthetic excluded message');day=self.occurred[:10]
        apm.consolidate_period(self.actor,period='day',start=day,store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            row=conn.execute('SELECT * FROM memory_projections WHERE tenant_id=? AND period=? AND start=?',
                             (tenant,'day',day)).fetchone()
            payload=read_projection(self.store,conn,tenant,row);payload['evidence']['unknown']=item['source_id']
            new_id=put_projection(self.store,conn,tenant,period='day',start=day,timezone='UTC',
                           fingerprint=row['fingerprint'],payload=payload,now=row['created_at'])
            reviewed={new_id:row['fingerprint']}
        with self.assertRaises(apm.ConflictError):
            exclude_exact_sources(self.actor,[self.target(item,'synthetic excluded message')],store=self.store,
                                  reviewed_projections=reviewed)

    def test_replay_of_assistant_after_excluded_parent_stays_history_only(self):
        parent = self.capture('parent', 'synthetic user')
        assistant = self.capture('assistant', 'synthetic answer', role='assistant', origin='derived',
                                 parent_source_id=parent['source_id'], parent_source_version=parent['version'])
        exclude_exact_sources(self.actor, [self.target(parent, 'synthetic user'), self.target(assistant, 'synthetic answer')], store=self.store)
        self.assertEqual(self.capture('parent', 'synthetic user')['reason'], 'history_only')
        self.assertEqual(self.capture('assistant', 'synthetic answer', role='assistant', origin='imported')['reason'], 'history_only')

    def test_replay_can_drop_untrusted_legacy_owner_flag(self):
        item = self.capture('legacy', 'synthetic user', whole_owner_turn=True)
        exclude_exact_sources(self.actor, [self.target(item, 'synthetic user')], store=self.store)
        self.assertEqual(self.capture('legacy', 'synthetic user')['reason'], 'history_only')

    def test_erasure_removes_exclusion_metadata_and_keeps_tombstone(self):
        item=self.capture('erased','synthetic private')
        exclude_exact_sources(self.actor,[self.target(item,'synthetic private')],store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            self.store._erase_source_on(conn,tenant_id=tenant,source_id=item['source_id'])
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_maintenance_exclusions WHERE source_id=?',(item['source_id'],)).fetchone()[0],0)
        self.assertEqual(self.capture('erased','synthetic private')['status'],'forgotten')
