"""Legacy single-turn BB promotion is history until independently authorized."""
import hashlib
import tempfile
import unittest
from datetime import datetime,timezone
from unittest.mock import patch

import agent_personal_memory as apm
from agent_personal_memory.claim_authorization import confirmation_command
from agent_personal_memory.owner_attestation import attach_owner_attestation
from agent_personal_memory.validation import content_hash_for


class LegacyAutoProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=apm.PersonalMemoryStore(self.tmp.name);self.actor=apm.Actor('bb','fixture-owner')
        self.now=datetime.now(timezone.utc).replace(microsecond=0);self.policy=apm.CapturePolicy(True,30)

    def legacy(self,actor=None,text='I prefer synthetic lavender replies.'):
        actor=actor or self.actor
        source=apm.record_turn(actor,event_id='fixture-original',text=text,occurred_at=self.now.isoformat(),
            role='user',origin='direct',policy=self.policy,store=self.store)
        candidate=apm.remember_from_evidence(actor,source_id=source['source_id'],source_version=1,
            start=0,end=len(text),claim_kind='preference',store=self.store)
        confirmed=(candidate if candidate['state']=='confirmed' else
                   self.store.confirm_claim(actor,candidate['claim_id'],reliable_source_id=source['source_id']))
        return source,confirmed

    def test_legacy_single_source_hidden_from_current_readers_but_history_visible(self):
        apm.build_claim_fts_index(self.actor,store=self.store)
        source,claim=self.legacy();cid=claim['claim_id'];text='synthetic lavender'
        self.assertNotIn(text,apm.build_core(self.actor,store=self.store)['text'])
        recall=apm.recall(self.actor,query=text,include_journal=True,store=self.store)
        self.assertNotIn(text,str(recall))
        self.assertNotIn(text,apm.export_markdown(self.actor,store=self.store))
        self.assertFalse(any(x['claim_id']==cid for x in apm.query_claims(self.actor,include_content=True,store=self.store)))
        self.assertFalse(any(x['claim_id']==cid for x in apm.rank_claims(self.actor,text,store=self.store)))
        self.assertFalse(any(x['claim_id']==cid for x in apm.rank_claims_fts(self.actor,text,store=self.store)))
        self.assertFalse(any(x['claim_id']==cid for x in apm.list_personal_memories(self.actor,include_content=True,store=self.store)['items']))
        self.assertFalse(any(x['claim_id']==cid for x in self.store.list_active_claims(self.actor)))
        with self.assertRaises(apm.NotFoundError):apm.get_authorized_claim(self.actor,cid,store=self.store)
        with self.assertRaises(apm.NotFoundError):apm.explain_claim(self.actor,cid,store=self.store)
        owner_export=self.store.export_owner_data(self.actor)
        self.assertFalse(any(x['claim_id']==cid for x in owner_export['claims']))
        original=next(x for x in owner_export['sources'] if x['source_id']==source['source_id'])
        self.assertEqual((original['role'],original['origin'],original['version']),('user','direct',1))
        self.assertFalse(any(x['claim_id']==cid for x in apm.export_personal_memory(self.actor,store=self.store)['export']['claims']))
        history=apm.personal_memory_history(self.actor,claim_id=cid,store=self.store)
        self.assertTrue(history['entries'])
        candidates=apm.list_candidate_memories(self.actor,include_content=True,store=self.store)['items']
        self.assertTrue(any(x['claim_id']==cid and x['state']=='candidate' and x['version']==claim['version'] for x in candidates))
        self.assertEqual(apm.forget_personal_memory(self.actor,cid,store=self.store)['claim_id'],cid)
        self.assertIn(cid,apm.do_not_remember(self.actor,text='synthetic lavender',store=self.store)['matched_claim_ids'])
        self.assertEqual(apm.reject_candidate_memory(self.actor,cid,store=self.store)['claim_id'],cid)
        with self.assertRaises(apm.NotFoundError):
            apm.forget_personal_memory(apm.Actor('bb','foreign-fixture'),cid,store=self.store)

    def test_legacy_review_rejection_erases_exact_reviewed_version(self):
        _,claim=self.legacy();cid=claim['claim_id']
        row=next(x for x in apm.list_candidate_memories(self.actor,include_content=True,store=self.store)['items'] if x['claim_id']==cid)
        target={'claim_id':cid,'version':row['version'],'claim_version_id':row['claim_version_id'],
                'content_hash':content_hash_for(row['content'])}
        self.store.erase_bound_claims(self.actor,[target],require_state='candidate')
        self.assertFalse(any(x['claim_id']==cid for x in apm.list_candidate_memories(self.actor,store=self.store)['items']))

    def test_classic_export_does_not_open_expired_journal_original(self):
        source,_=self.legacy()
        with self.store._tx() as conn:
            conn.execute("UPDATE memory_journal SET expires_at='2000-01-01T00:00:00Z' WHERE source_id=?",(source['source_id'],))
        self.assertFalse(any(x['source_id']==source['source_id'] for x in self.store.export_owner_data(self.actor)['sources']))

    def test_missing_original_is_metadata_only_and_cannot_be_retro_confirmed(self):
        source=self.store.register_source(self.actor,source_kind='auto_insight_turn',external_ref='fixture-no-original',
            content_hash=content_hash_for(b'old synthetic preference'),snapshot=b'old synthetic preference',
            observed_at=self.now.strftime('%Y-%m-%dT%H:%M:%SZ'),retention_class='durable',metadata={})
        candidate=self.store.create_candidate(self.actor,claim_kind='preference',content=b'old synthetic preference',
            confidence=.8,explanation='',sensitivity='normal',source_ids=[source['source_id']],expires_at='2099-01-01T00:00:00Z')
        claim=self.store.confirm_claim(self.actor,candidate['claim_id'],reliable_source_id=source['source_id'])
        cid=claim['claim_id'];version=claim['version']
        row=next(x for x in apm.list_candidate_memories(self.actor,include_content=True,store=self.store)['items'] if x['claim_id']==cid)
        self.assertTrue(row['original_unavailable']);self.assertNotIn('content',row)
        history=apm.personal_memory_history(self.actor,claim_id=cid,store=self.store)
        self.assertTrue(history['original_unavailable']);self.assertTrue(all('content' not in e for e in history['entries']))
        text=confirmation_command(cid,version)
        event=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:4',text=text,
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=self.policy,store=self.store)
        proof={'server_id':'srv','source_event_id':'evt4','sequence':4,'ingress_order':4,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(self.actor,event['source_id'],event['version'],proof,store=self.store))
        with self.assertRaisesRegex(apm.ValidationError,'original unavailable'):
            self.store.confirm_claim(self.actor,cid,expected_version=version,owner_event=(event['source_id'],event['version']))
        self.assertEqual(apm.forget_personal_memory(self.actor,cid,store=self.store)['claim_id'],cid)
        self.assertNotIn(cid,apm.do_not_remember(self.actor,text='old synthetic preference',store=self.store)['matched_claim_ids'])

    def test_manual_independent_source_and_other_consumer_are_preserved(self):
        source,claim=self.legacy()
        second=apm.record_turn(self.actor,event_id='fixture-second-original',text='Another synthetic source.',
            occurred_at=self.now.isoformat(),role='user',origin='direct',policy=self.policy,store=self.store)
        assistant=apm.record_turn(self.actor,event_id='fixture-assistant',text='Synthetic assistant repetition.',
            occurred_at=self.now.isoformat(),role='assistant',origin='derived',policy=self.policy,store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            self.store._insert_support(conn,tenant_id=tenant,claim_id=claim['claim_id'],source_ids=[second['source_id'],assistant['source_id']],now=self.now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        self.assertNotIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
        confirmation=self.store.register_source(self.actor,source_kind='user_confirmation',
            external_ref='fixture-manual',content_hash=content_hash_for(b'yes'),snapshot=b'yes',
            observed_at=self.now.strftime('%Y-%m-%dT%H:%M:%SZ'),retention_class='standard',metadata={})
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,self.actor)
            self.store._insert_support(conn,tenant_id=tenant,claim_id=claim['claim_id'],source_ids=[confirmation['source_id']],now=self.now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        # Legacy user_confirmation could be created by the public agent path;
        # its type alone does not establish an independent owner witness.
        self.assertNotIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
        independent=self.store.create_candidate(self.actor,claim_kind='preference',content=b'independent synthetic setting',
            confidence=.8,explanation='',sensitivity='normal',source_ids=[confirmation['source_id']],expires_at='2099-01-01T00:00:00Z')
        self.store.confirm_claim(self.actor,independent['claim_id'],confirmation_source_id=confirmation['source_id'])
        self.assertIn('independent synthetic setting',apm.build_core(self.actor,store=self.store)['text'])
        other=apm.Actor('test','independent-fixture');self.legacy(other,text='I prefer synthetic amber replies.')
        self.assertIn('synthetic amber',apm.build_core(other,store=self.store)['text'])

    def test_old_summary_and_export_are_invalidated_without_deleting_history(self):
        from agent_personal_memory.consolidation import valid_projections
        _,claim=self.legacy();cid=claim['claim_id']; day=self.now.date().isoformat()
        def judge(request):
            return {'selected_claim_ids':[cid],'usage':{'input_tokens':1,'output_tokens':1}}
        with patch.object(self.store,'_claim_current_visible_on',return_value=True):
            result=apm.consolidate_period(self.actor,period='day',start=day,timezone='UTC',
                adapter=judge,budget=apm.ConsolidationBudget(),store=self.store)
            self.assertIn('synthetic lavender',result['projection']['text'])
        self.assertFalse(any('synthetic lavender' in x.get('text','') for x in valid_projections(self.actor,store=self.store)))
        self.assertNotIn('synthetic lavender',apm.export_markdown(self.actor,store=self.store))
        self.assertTrue(apm.personal_memory_history(self.actor,claim_id=cid,store=self.store)['entries'])

    def test_old_graph_link_does_not_reintroduce_hidden_claim(self):
        _,legacy=self.legacy();confirmation=self.store.register_source(self.actor,source_kind='user_confirmation',
            external_ref='fixture-independent-confirmation',content_hash=content_hash_for(b'yes'),snapshot=b'yes',
            observed_at=self.now.strftime('%Y-%m-%dT%H:%M:%SZ'),retention_class='standard',metadata={})
        other=self.store.create_candidate(self.actor,claim_kind='preference',content=b'independent synthetic setting',
            confidence=.8,explanation='',sensitivity='normal',source_ids=[confirmation['source_id']],expires_at='2099-01-01T00:00:00Z')
        self.store.confirm_claim(self.actor,other['claim_id'],confirmation_source_id=confirmation['source_id'])
        text='I prefer synthetic lavender replies. independent synthetic setting'
        event=apm.record_turn(self.actor,event_id='fixture-graph',text=text,occurred_at=self.now.isoformat(),
                              role='user',origin='direct',policy=self.policy,store=self.store)
        with patch.object(self.store,'_claim_current_visible_on',return_value=True):
            apm.link_memories(self.actor,from_claim_id=legacy['claim_id'],to_claim_id=other['claim_id'],relation='related_to',
                              source_id=event['source_id'],source_version=1,start=0,end=len(text),store=self.store)
        result=apm.recall(self.actor,query='independent synthetic',store=self.store)
        self.assertIn('independent synthetic',str(result))
        self.assertNotIn('lavender',str(result))

    def test_trusted_new_authorization_enables_then_edit_revokes(self):
        _,claim=self.legacy();cid=claim['claim_id'];version=claim['version'];text=confirmation_command(cid,version)
        row=next(x for x in apm.list_candidate_memories(self.actor,include_content=True,store=self.store)['items'] if x['claim_id']==cid)
        old_target={'claim_id':cid,'version':version,'claim_version_id':row['claim_version_id'],'content_hash':content_hash_for(row['content'])}
        event=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:1',text=text,
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=self.policy,store=self.store)
        proof={'server_id':'srv','source_event_id':'evt','sequence':1,'ingress_order':1,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(self.actor,event['source_id'],event['version'],proof,store=self.store))
        result=self.store.confirm_claim(self.actor,cid,expected_version=version,owner_event=(event['source_id'],event['version']))
        with self.assertRaises(apm.ConflictError):self.store.erase_bound_claims(self.actor,[old_target],require_state='candidate')
        with self.store.verified_claim_scope({(cid,result['version'])}):
            self.assertIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
        apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:1',text='changed',
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=self.policy,store=self.store)
        self.assertNotIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
        candidates=apm.list_candidate_memories(self.actor,include_content=True,store=self.store)['items']
        self.assertTrue(any(x['claim_id']==cid and x['state']=='candidate' for x in candidates))

    def test_trusted_confirmation_also_authorizes_old_auto_core_policy_version(self):
        _,claim=self.legacy();cid=claim['claim_id'];version=claim['version']
        with self.store._tx() as conn:
            conn.execute("UPDATE memory_claim_versions SET change_reason='auto_core_reply_length' WHERE claim_id=? AND version=?",(cid,version))
        self.assertIn(cid,apm.do_not_remember(self.actor,text='synthetic lavender',store=self.store)['matched_claim_ids'])
        text=confirmation_command(cid,version)
        event=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:2',text=text,
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=self.policy,store=self.store)
        proof={'server_id':'srv','source_event_id':'evt2','sequence':2,'ingress_order':2,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(self.actor,event['source_id'],event['version'],proof,store=self.store))
        self.store.confirm_claim(self.actor,cid,expected_version=version,owner_event=(event['source_id'],event['version']))
        with self.store.verified_claim_scope({(cid,version)}):
            self.assertIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
            self.assertTrue(any(x['claim_id']==cid for x in apm.query_claims(self.actor,store=self.store)))

    def test_authorization_cannot_outlive_original(self):
        source,claim=self.legacy();cid=claim['claim_id'];version=claim['version']
        text=confirmation_command(cid,version)
        event=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:8',text=text,
            occurred_at=self.now.isoformat(),session_id='thr_test',policy=self.policy,store=self.store)
        proof={'server_id':'srv','source_event_id':'evt8','sequence':8,'ingress_order':8,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(self.now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(self.actor,event['source_id'],event['version'],proof,store=self.store))
        self.store.confirm_claim(self.actor,cid,expected_version=version,owner_event=(event['source_id'],event['version']))
        with self.store.verified_claim_scope({(cid,version)}):
            self.assertIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
            with self.store._tx() as conn:
                conn.execute("UPDATE memory_journal SET expires_at='2000-01-01T00:00:00Z' WHERE source_id=?",(source['source_id'],))
            self.assertNotIn('synthetic lavender',apm.build_core(self.actor,store=self.store)['text'])
            self.assertNotIn('synthetic lavender',apm.export_markdown(self.actor,store=self.store))
            self.assertFalse(any(x['claim_id']==cid for x in apm.query_claims(self.actor,store=self.store)))
            self.assertFalse(any(x['claim_id']==cid for x in apm.rank_claims_fts(self.actor,'synthetic lavender',store=self.store)))
            history=apm.personal_memory_history(self.actor,claim_id=cid,store=self.store)
            self.assertTrue(history['original_unavailable'])
            self.assertTrue(all('content' not in e for e in history['entries']))


if __name__=='__main__':unittest.main()
