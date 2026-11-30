from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
import hashlib
import shutil
from pathlib import Path

import agent_personal_memory as apm
from agent_personal_memory.owner_attestation import attach_owner_attestation
from agent_personal_memory.preference_decisions import commit_decision, read_decision_history, refresh_decision_verification, snapshot_preferences
from agent_personal_memory.preference_frontiers import begin_frontier
from agent_personal_memory.preference_watermarks import read_watermark
from agent_personal_memory.revision_registry import RegistryError, restore_snapshot


class PreferenceDecisionTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=apm.PersonalMemoryStore(self.tmp.name); self.actor=apm.Actor('bb','owner')
        self.now=datetime.now(timezone.utc).replace(microsecond=0)
        self.auto_contexts={}

    def event(self, seq, order, text, task=None, revoke=None, retention=30):
        row=apm.record_turn(self.actor,event_id=f'bb-thr_test-thr_test:user-seed:{seq}',text=text,
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=apm.CapturePolicy(True,retention),store=self.store)
        proof={'server_id':'srv','source_event_id':f'event-{seq}','sequence':seq,'ingress_order':order,
            'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000)}
        if task: proof['task']={'rootEventId':task,'answerEventId':'answer','rootSequence':1,'answerSequence':2}
        if revoke: proof['preference_revoke']={'axis':revoke}
        self.assertTrue(attach_owner_attestation(self.actor,row['source_id'],row['version'],proof,store=self.store))
        return (row['source_id'],row['version'],proof)

    def automatic(self, seq, order, task):
        text='Please be brief'
        thread=f'thr_t{seq}'
        root=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:1',text=f'Synthetic task {seq}',
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        answer=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:assistant:item',text=f'Synthetic answer {seq}',role='assistant',origin='imported',
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        row=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:{seq}',text=text,
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':f'event-{seq}','sequence':seq,'ingress_order':order,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000),
               'automatic_context':{'rootEventId':task,'answerEventId':f'answer-{seq}','rootSequence':1,'answerSequence':2}}
        self.assertTrue(attach_owner_attestation(self.actor,row['source_id'],row['version'],proof,store=self.store))
        self.auto_contexts[(row['source_id'],row['version'])]={'root':[root['source_id'],root['version']],
                                                                'answer':[answer['source_id'],answer['version']]}
        return (row['source_id'],row['version'],proof)

    def test_distinct_semantic_pair_qualifies_exact_versions_and_forget_revokes(self):
        one=self.automatic(5,1,'task-one');two=self.automatic(6,2,'task-two')
        refs=[[one[0],one[1]],[two[0],two[1]]]
        contexts=[self.auto_contexts[tuple(ref)] for ref in refs]
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,
                            automatic_pairs=[{'verdict':'same','sources':refs,'contexts':contexts,'trace_sha256':'a'*64}],store=self.store)
        result=commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,
                               automatic_pairs=[{'verdict':'distinct','sources':refs,'contexts':contexts,'trace_sha256':'a'*64}],store=self.store)
        self.assertEqual(result['value'],'brief')
        snapshot=snapshot_preferences(self.actor,server_id='srv',store=self.store)
        self.assertEqual(len(snapshot['reply_length']['entries']),2)
        self.store.erase_source(self.actor,one[0])
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state'])

    def test_only_proven_alternative_pair_survives_targeted_invalidation(self):
        from agent_personal_memory.preference_decisions import erase_dependent_decisions_on
        a,b,c,d=[self.automatic(seq,seq,f'task-{seq}') for seq in (5,6,7,8)]
        pair=lambda x,y:{'verdict':'distinct','sources':[[x[0],x[1]],[y[0],y[1]]],
                         'contexts':[self.auto_contexts[(x[0],x[1])],self.auto_contexts[(y[0],y[1])]],'trace_sha256':'a'*64}
        result=commit_decision(self.actor,'reply_length','srv',[a,b,c,d],expected_boundary=None,
                               automatic_pairs=[pair(a,b),pair(c,d)],store=self.store)
        self.assertEqual(result['value'],'brief')
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            erase_dependent_decisions_on(self.store,conn,tenant,a[0],preserve_history=True)
        state=snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state']
        self.assertEqual(state['value'],'brief');self.assertEqual(len(state['automatic_pairs']),1)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            erase_dependent_decisions_on(self.store,conn,tenant,c[0],preserve_history=True)
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state'])

    def test_semantic_pair_requires_current_context_versions_and_forget(self):
        one=self.automatic(5,1,'task-one');two=self.automatic(6,2,'task-two')
        refs=[[one[0],one[1]],[two[0],two[1]]];contexts=[self.auto_contexts[tuple(ref)] for ref in refs]
        pair={'verdict':'distinct','sources':refs,'contexts':contexts,'trace_sha256':'a'*64}
        bad={**pair,'contexts':[contexts[1],contexts[0]]}
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,automatic_pairs=[bad],store=self.store)
        result=commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,automatic_pairs=[pair],store=self.store)
        self.assertEqual(result['value'],'brief')
        self.store.erase_source(self.actor,contexts[0]['root'][0])
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state'])

    def test_task_only_clarification_invalidates_exact_support_and_survives_restart(self):
        from agent_personal_memory.preference_decisions import invalidate_automatic_clarification
        one=self.automatic(5,1,'task-one');two=self.automatic(6,2,'task-two')
        refs=[[one[0],one[1]],[two[0],two[1]]]
        pair={'verdict':'distinct','sources':refs,'contexts':[self.auto_contexts[tuple(ref)] for ref in refs],'trace_sha256':'a'*64}
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,automatic_pairs=[pair],store=self.store)
        text='Это было только для той задачи';thread='thr_t5'
        item=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:9',text=text,
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':'clarification','sequence':9,'ingress_order':9,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000),
               'automatic_context':{'rootEventId':one[2]['source_event_id'],'answerEventId':'clarification-answer','rootSequence':5,'answerSequence':7}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        result=invalidate_automatic_clarification(self.actor,'srv',one[0],one[1],item['source_id'],item['version'],proof,store=self.store)
        self.assertEqual(result['status'],'invalidated')
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),9)
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state'])
        self.store=apm.PersonalMemoryStore(self.tmp.name)
        self.store.erase_source(self.actor,item['source_id'])
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),9)
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state'])

    def test_task_only_clarification_preserves_other_proven_pair(self):
        from agent_personal_memory.preference_decisions import invalidate_automatic_clarification
        a,b,c,d=[self.automatic(seq,seq,f'task-{seq}') for seq in (5,6,7,8)]
        pair=lambda x,y:{'verdict':'distinct','sources':[[x[0],x[1]],[y[0],y[1]]],
                         'contexts':[self.auto_contexts[(x[0],x[1])],self.auto_contexts[(y[0],y[1])]],'trace_sha256':'a'*64}
        commit_decision(self.actor,'reply_length','srv',[a,b,c,d],expected_boundary=None,
                        automatic_pairs=[pair(a,b),pair(c,d)],store=self.store)
        text='Это было только для той задачи';thread='thr_t5'
        item=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:10',text=text,
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':'clarification','sequence':10,'ingress_order':10,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000),
               'automatic_context':{'rootEventId':a[2]['source_event_id'],'answerEventId':'clarification-answer','rootSequence':5,'answerSequence':7}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        result=invalidate_automatic_clarification(self.actor,'srv',a[0],a[1],item['source_id'],item['version'],proof,store=self.store)
        self.assertEqual(result['status'],'invalidated')
        state=snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state']
        self.assertEqual(state['value'],'brief');self.assertEqual(state['boundary'],10)
        self.assertEqual(state['automatic_pairs'],[pair(c,d)])
        self.store=apm.PersonalMemoryStore(self.tmp.name)
        self.assertEqual(snapshot_preferences(self.actor,server_id='srv',store=self.store)['reply_length']['state']['value'],'brief')

    def test_task_only_before_promotion_stays_excluded_after_clarification_forget(self):
        from agent_personal_memory.preference_decisions import invalidate_automatic_clarification
        one=self.automatic(5,1,'task-one');two=self.automatic(6,2,'task-two')
        text='Это было только для той задачи';thread='thr_t5'
        item=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:9',text=text,
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':'clarification','sequence':9,'ingress_order':9,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000),
               'automatic_context':{'rootEventId':one[2]['source_event_id'],'answerEventId':'answer','rootSequence':5,'answerSequence':7}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        self.assertEqual(invalidate_automatic_clarification(self.actor,'srv',one[0],one[1],item['source_id'],item['version'],proof,store=self.store)['status'],'invalidated')
        self.store.erase_source(self.actor,item['source_id']);self.store=apm.PersonalMemoryStore(self.tmp.name)
        refs=[[one[0],one[1]],[two[0],two[1]]]
        pair={'verdict':'distinct','sources':refs,'contexts':[self.auto_contexts[tuple(ref)] for ref in refs],'trace_sha256':'a'*64}
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,automatic_pairs=[pair],store=self.store)
        self.store.erase_source(self.actor,one[0])
        with self.store._tx() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_task_only_sources WHERE source_id=?',(one[0],)).fetchone()[0],0)

    def test_task_only_marker_reconciles_stale_restore(self):
        from agent_personal_memory.preference_decisions import invalidate_automatic_clarification,snapshot_automatic_candidates
        root=Path(self.tmp.name);data=root/'guarded';registry=root/'registry';snapshot=root/'snapshot'
        self.store=apm.PersonalMemoryStore(data,registry_dir=registry,registry_initialize=True)
        one=self.automatic(5,1,'task-one');two=self.automatic(6,2,'task-two')
        text='Это было только для той задачи';thread='thr_t5'
        item=apm.record_turn(self.actor,event_id=f'bb-{thread}-{thread}:user-seed:9',text=text,
            occurred_at=self.now.isoformat(),session_id=thread,policy=apm.CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':'clarification','sequence':9,'ingress_order':9,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000),
               'automatic_context':{'rootEventId':one[2]['source_event_id'],'answerEventId':'answer','rootSequence':5,'answerSequence':7}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        shutil.copytree(data,snapshot)
        invalidate_automatic_clarification(self.actor,'srv',one[0],one[1],item['source_id'],item['version'],proof,store=self.store)
        shutil.rmtree(data);restore_snapshot(snapshot,registry,data)
        restored=apm.PersonalMemoryStore(data,registry_dir=registry)
        refs={(r['source_id'],r['version']) for r in snapshot_automatic_candidates(self.actor,server_id='srv',store=restored)}
        self.assertNotIn((one[0],one[1]),refs);self.assertIn((two[0],two[1]),refs)

    def test_atomic_decision_reset_and_history(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        result=commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        self.assertEqual((result['value'],result['boundary']),('brief',2))
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),2)
        revoke=self.event(7,3,'Это больше не моё предпочтение',revoke='reply_length')
        result=commit_decision(self.actor,'reply_length','srv',[revoke],expected_boundary=2,store=self.store)
        self.assertIsNone(result['value']); self.assertEqual(result['boundary'],3)
        self.assertEqual([x['value'] for x in read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)],['brief',None])
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=2,store=self.store)
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),3)
        self.store.erase_source(self.actor,revoke[0])
        self.assertEqual([x['value'] for x in read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)],['brief'])
        result=commit_decision(self.actor,'reply_length','srv',[],expected_boundary=3,store=self.store)
        self.assertIsNone(result['value'])
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),3)

    def test_forget_preserves_sufficient_independent_alternative(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2'); three=self.event(7,3,'Пиши кратко','task-3')
        result=commit_decision(self.actor,'reply_length','srv',[one,two,three],expected_boundary=None,store=self.store)
        self.assertEqual(result['value'],'brief')
        other1=self.event(8,4,'Сначала команду','other-1'); other2=self.event(9,5,'Сначала команду','other-2')
        commit_decision(self.actor,'test_report','srv',[other1,other2],expected_boundary=None,store=self.store)
        self.store.erase_source(self.actor,one[0])
        history=read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)
        self.assertEqual(history[-1]['value'],'brief')
        self.assertNotIn(one[0],str(history))
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),3)
        self.assertEqual(read_decision_history(self.actor,'test_report',server_id='srv',store=self.store)[-1]['value'],'command')

    def test_edit_preserves_history_but_disables_insufficient_current_evidence(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        edited=self.event(5,3,'Пиши подробно','task-1')
        history=read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)
        self.assertEqual(history[-1]['value'],'brief'); self.assertFalse(history[-1]['active'])
        self.assertIsNone(commit_decision(self.actor,'reply_length','srv',[edited],expected_boundary=2,store=self.store)['value'])

    def test_ttl_keeps_independent_alternatives(self):
        from datetime import timedelta
        one=self.event(5,1,'Пиши кратко','task-1',retention=1)
        two=self.event(6,2,'Пиши кратко','task-2'); three=self.event(7,3,'Пиши кратко','task-3')
        commit_decision(self.actor,'reply_length','srv',[one,two,three],expected_boundary=None,store=self.store)
        apm.prune_journal(self.actor,store=self.store,now=(self.now+timedelta(days=2)).isoformat())
        state=read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)[-1]
        self.assertEqual(state['value'],'brief'); self.assertTrue(state['active']); self.assertNotIn(one[0],str(state))

    def test_history_read_prunes_expired_source_before_exposure(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        with self.store._tx() as conn:
            conn.execute('UPDATE memory_journal SET expires_at=? WHERE source_id=?',('2000-01-01T00:00:00Z',one[0]))
        self.assertEqual(read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store),[])
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),2)

    def test_forget_old_vote_does_not_remove_independent_revoke(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        revoke=self.event(7,3,'Это больше не моё предпочтение',revoke='reply_length')
        commit_decision(self.actor,'reply_length','srv',[one,two,revoke],expected_boundary=2,store=self.store)
        self.store.erase_source(self.actor,one[0])
        latest=read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)[-1]
        self.assertIsNone(latest['value']); self.assertTrue(latest.get('active',True)); self.assertNotIn(one[0],str(latest))

    def test_restore_before_revoke_never_publishes_old_decision(self):
        root=Path(self.tmp.name); data=root/'guarded'; registry=root/'registry'; snapshot=root/'snapshot'
        self.store=apm.PersonalMemoryStore(data,registry_dir=registry,registry_initialize=True)
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        shutil.copytree(data,snapshot)
        revoke=self.event(7,3,'Это больше не моё предпочтение',revoke='reply_length')
        commit_decision(self.actor,'reply_length','srv',[revoke],expected_boundary=2,store=self.store)
        shutil.rmtree(data); restore_snapshot(snapshot,registry,data)
        restored=apm.PersonalMemoryStore(data,registry_dir=registry)
        with self.assertRaises(RegistryError):
            read_decision_history(self.actor,'reply_length',server_id='srv',store=restored)
        with restored._tx() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM memory_preference_states').fetchone()[0],0)

    def test_new_attested_source_between_scan_and_commit_forces_retry(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        self.event(7,3,'Пиши подробно','task-3')
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        self.assertIsNone(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store))

    def test_refresh_revision_requires_sufficient_unchanged_support(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,
                        host_epoch='epoch-a',host_revision=10,store=self.store)
        state=read_decision_history(self.actor,'reply_length',server_id='srv',store=self.store)[-1]
        self.assertEqual((state['host_epoch'],state['host_revision']),('epoch-a',10))
        with self.assertRaises(apm.ConflictError):
            refresh_decision_verification(self.actor,'reply_length','srv',[one],expected_boundary=2,
                expected_version=state['version'],host_epoch='epoch-b',host_revision=1,store=self.store)
        refreshed=refresh_decision_verification(self.actor,'reply_length','srv',[one,two],expected_boundary=2,
            expected_version=state['version'],host_epoch='epoch-b',host_revision=1,store=self.store)
        self.assertEqual((refreshed['host_epoch'],refreshed['host_revision']),('epoch-b',1))

    def test_new_consent_epoch_never_reuses_old_current_decision(self):
        begin_frontier(self.actor,'srv','old',0,0,0,store=self.store)
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=0,consent_epoch='old',store=self.store)
        self.assertIsNotNone(snapshot_preferences(self.actor,server_id='srv',consent_epoch='old',store=self.store)['reply_length']['state'])
        begin_frontier(self.actor,'srv','new',1,2,2,store=self.store)
        self.assertIsNone(snapshot_preferences(self.actor,server_id='srv',consent_epoch='new',store=self.store)['reply_length']['state'])
        self.assertEqual(read_watermark(self.actor,'reply_length',server_id='srv',store=self.store),2)

    def test_same_value_fresh_votes_are_only_needed_to_cancel_same_task_opposition(self):
        one=self.event(5,1,'Пиши кратко','task-1'); two=self.event(6,2,'Пиши кратко','task-2')
        commit_decision(self.actor,'reply_length','srv',[one,two],expected_boundary=None,store=self.store)
        self.event(7,3,'Пиши кратко','unrelated')
        opposite=self.event(8,4,'Пиши подробно','task-3')
        self.assertFalse(commit_decision(self.actor,'reply_length','srv',[opposite],expected_boundary=2,store=self.store)['changed'])
        cancel=self.event(9,5,'Пиши кратко','task-3')
        with self.assertRaises(apm.ConflictError):
            commit_decision(self.actor,'reply_length','srv',[opposite],expected_boundary=2,store=self.store)
        self.assertFalse(commit_decision(self.actor,'reply_length','srv',[opposite,cancel],expected_boundary=2,store=self.store)['changed'])
