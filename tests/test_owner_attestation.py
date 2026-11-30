from datetime import datetime,timedelta,timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
import hashlib

import agent_personal_memory as apm
from agent_personal_memory.owner_attestation import attach_owner_attestation, get_owner_attestation


class OwnerAttestationTests(TestCase):
    def setUp(self):
        directory=TemporaryDirectory();self.addCleanup(directory.cleanup)
        self.store=apm.PersonalMemoryStore(data_dir=directory.name);self.actor=apm.Actor('bb','test-owner')
        self.time=(datetime.now(timezone.utc)-timedelta(days=1)).replace(microsecond=0)
        self.occurred=self.time.isoformat().replace('+00:00','Z');self.text='Synthetic verified turn.'
        self.item=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:5',text=self.text,
            occurred_at=self.occurred,session_id='thr_test',store=self.store,policy=apm.CapturePolicy(True))
        self.proof={'server_id':'srv_test','source_event_id':'evt_test','sequence':5,
                    'text_sha256':hashlib.sha256(self.text.encode()).hexdigest(),'created_at_ms':int(self.time.timestamp()*1000),'ingress_order':1}
    def test_attestation_is_version_bound_idempotent_and_encrypted(self):
        self.assertTrue(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],self.proof,store=self.store))
        self.assertTrue(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],self.proof,store=self.store))
        self.assertEqual(get_owner_attestation(self.actor,self.item['source_id'],self.item['version'],store=self.store),self.proof)
        with self.store._tx() as conn:
            self.assertNotIn(b'evt_test',bytes(conn.execute('select payload_enc from memory_owner_attestations').fetchone()[0]))
        apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:5',text='changed',occurred_at=self.occurred,
            session_id='thr_test',store=self.store,policy=apm.CapturePolicy(True))
        self.assertIsNone(get_owner_attestation(self.actor,self.item['source_id'],self.item['version'],store=self.store))
    def test_wrong_hash_timestamp_or_other_actor_is_rejected(self):
        for bad in ({**self.proof,'text_sha256':'0'*64},{**self.proof,'created_at_ms':self.proof['created_at_ms']+1000},
                    {**self.proof,'preference_revoke':{'axis':'unknown'}}):
            self.assertFalse(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],bad,store=self.store))
        self.assertFalse(attach_owner_attestation(apm.Actor('bb','other'),self.item['source_id'],self.item['version'],self.proof,store=self.store))
    def test_edited_receipt_keeps_journal_identity_and_retention_age(self):
        original = {'sequence': 5, 'created_at_ms': self.proof['created_at_ms']}
        for step, text in enumerate(['first edit', 'second edit'], start=1):
            item = apm.record_turn(self.actor, event_id='bb-thr_test-thr_test:user-seed:5',
                text=text, occurred_at=self.occurred, session_id='thr_test', store=self.store,
                policy=apm.CapturePolicy(True), preserve_original_occurred_at=True)
            self.assertEqual((item['source_id'], item['version']), (self.item['source_id'], step + 1))
            proof = {**self.proof, 'sequence': 5 + step, 'source_event_id': f'edited-{step}',
                     'ingress_order': step + 1, 'created_at_ms': original['created_at_ms'] + 1000 * step,
                     'text_sha256': hashlib.sha256(text.encode()).hexdigest(), 'edit_origin': original}
            for invalid in ({**original, 'sequence': 1}, {**original, 'created_at_ms': original['created_at_ms'] - 1000},
                            {**original, 'sequence': True}):
                self.assertFalse(attach_owner_attestation(self.actor, item['source_id'], item['version'],
                                                          {**proof, 'edit_origin': invalid}, store=self.store))
            self.assertTrue(attach_owner_attestation(self.actor, item['source_id'], item['version'], proof, store=self.store))
            self.assertEqual(get_owner_attestation(self.actor, item['source_id'], item['version'], store=self.store), proof)
        unchanged = {**proof, 'source_event_id':'unchanged-edit', 'sequence':8, 'ingress_order':4}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],unchanged,store=self.store))
        self.assertFalse(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        self.assertEqual(get_owner_attestation(self.actor,item['source_id'],item['version'],store=self.store),unchanged)
    def test_host_bound_revocation_target_is_stored_with_source_version(self):
        proof={**self.proof,'preference_revoke':{'axis':'reply_length'}}
        self.assertTrue(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],proof,store=self.store))
        self.assertEqual(get_owner_attestation(self.actor,self.item['source_id'],self.item['version'],store=self.store),proof)
    def test_automatic_causal_context_is_stored_without_itself_granting_a_vote(self):
        from agent_personal_memory.preference_policy import evidence_from_verified_source
        context={'rootEventId':'root','answerEventId':'answer','rootSequence':1,'answerSequence':3}
        proof={**self.proof,'automatic_context':context}
        self.assertTrue(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],proof,store=self.store))
        self.assertEqual(get_owner_attestation(self.actor,self.item['source_id'],self.item['version'],store=self.store),proof)
        self.assertIsNone(evidence_from_verified_source(self.item['source_id'],self.item['version'],'Please be brief',proof))
        bad={**proof,'automatic_context':{**context,'answerSequence':5}}
        self.assertFalse(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],bad,store=self.store))
    def test_automatic_candidates_are_live_version_bound_and_disappear_after_forget(self):
        from agent_personal_memory.preference_decisions import snapshot_automatic_candidates
        text='Please be brief'
        item=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:6',text=text,
            occurred_at=self.occurred,session_id='thr_test',store=self.store,policy=apm.CapturePolicy(True))
        proof={**self.proof,'source_event_id':'correction','sequence':6,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
               'automatic_context':{'rootEventId':'root','answerEventId':'answer','rootSequence':1,'answerSequence':3}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        rows=snapshot_automatic_candidates(self.actor,server_id='srv_test',store=self.store)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['source_id'],item['source_id'])
        self.store.erase_source(self.actor,item['source_id'])
        self.assertEqual(snapshot_automatic_candidates(self.actor,server_id='srv_test',store=self.store),[])
    def test_task_only_clarification_snapshot_is_live_and_not_a_vote(self):
        from agent_personal_memory.preference_decisions import snapshot_automatic_clarifications
        text='Это было только для той задачи'
        item=apm.record_turn(self.actor,event_id='bb-thr_test-thr_test:user-seed:6',text=text,
            occurred_at=self.occurred,session_id='thr_test',store=self.store,policy=apm.CapturePolicy(True))
        proof={**self.proof,'source_event_id':'clarification','sequence':6,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
               'automatic_context':{'rootEventId':'root','answerEventId':'answer','rootSequence':1,'answerSequence':3}}
        self.assertTrue(attach_owner_attestation(self.actor,item['source_id'],item['version'],proof,store=self.store))
        rows=snapshot_automatic_clarifications(self.actor,server_id='srv_test',store=self.store)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['source_id'],item['source_id'])
        self.store.erase_source(self.actor,item['source_id'])
        self.assertEqual(snapshot_automatic_clarifications(self.actor,server_id='srv_test',store=self.store),[])
    def test_source_forget_destroys_attestation_and_key(self):
        self.assertTrue(attach_owner_attestation(self.actor,self.item['source_id'],self.item['version'],self.proof,store=self.store))
        self.store.erase_source(self.actor,self.item['source_id'])
        self.assertIsNone(get_owner_attestation(self.actor,self.item['source_id'],self.item['version'],store=self.store))
        with self.store._tx() as conn:
            self.assertEqual(conn.execute('select count(*) from memory_owner_attestations').fetchone()[0],0)
            key=conn.execute("select wrapped_dek,destroyed_at from memory_keys where entity_kind='owner_attestation'").fetchone()
            self.assertTrue(key is None or key['destroyed_at'] is not None)
