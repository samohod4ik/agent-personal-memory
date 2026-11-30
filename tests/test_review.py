"""Bilingual candidate-review owner flows."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_personal_memory.lifecycle import MemoryState
from agent_personal_memory.query import query_claims
from agent_personal_memory.review import (
    confirm_candidate_memory,
    list_candidate_memories,
    reject_candidate_memory,
)
from agent_personal_memory.schemas import (
    CONFIRM_CANDIDATE_MEMORY_SCHEMA,
    LIST_CANDIDATE_MEMORIES_SCHEMA,
    REJECT_CANDIDATE_MEMORY_SCHEMA,
)
from agent_personal_memory.store import NotFoundError, PersonalMemoryStore
from agent_personal_memory.types import Actor
from agent_personal_memory.validation import ValidationError, content_hash_for

ALICE = Actor(platform="t", user_id="51", display_name="")
BOB = Actor(platform="t", user_id="52", display_name="")
NOW = "2026-08-31T10:00:00Z"
EXPIRES = "2099-01-01T00:00:00Z"
FORBIDDEN_SELECTORS = ("tenant_id", "tenant", "user_id", "platform")


class PersonalMemoryReviewTests(unittest.TestCase):
    def test_read_deadline_bounds_store_lock_contention(self):
        import threading,time
        entered=threading.Event(); release=threading.Event()
        def holder():
            with self.store._lock:
                entered.set(); release.wait(2)
        thread=threading.Thread(target=holder); thread.start(); self.assertTrue(entered.wait(1))
        try:
            start=time.monotonic()
            with self.assertRaises(TimeoutError):
                with self.store.transaction_deadline(start+.1):
                    query_claims(ALICE,store=self.store)
            self.assertLess(time.monotonic()-start,.5)
        finally:
            release.set(); thread.join()

    def test_confirmation_command_opaque_identifier_does_not_trigger_secret_filter(self):
        from agent_personal_memory.claim_authorization import confirmation_command,parse_confirmation_command
        from agent_personal_memory.insight_extract import turn_has_blocked_secret
        self.assertTrue(turn_has_blocked_secret('/memory confirm 12345678-1234-1234-1234-123456789012 1'))
        command=confirmation_command('12345678-1234-1234-1234-123456789012',123456789012345)
        self.assertFalse(turn_has_blocked_secret(command))
        self.assertNotIn('123456789012',command)
        self.assertEqual(parse_confirmation_command(command),('12345678-1234-1234-1234-123456789012',123456789012345))
        self.assertIsNone(parse_confirmation_command(command+' extra'))

    def test_forget_refuses_unverifiable_confirmation_span(self):
        from agent_personal_memory.store import ConflictError
        from agent_personal_memory.confirmation import _canonical_preview_text
        from types import SimpleNamespace
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,ALICE)
            source=conn.execute('SELECT source_id FROM memory_support WHERE tenant_id=? AND claim_id=?',
                                (tenant,self.candidate_id)).fetchone()[0]
            conn.execute('INSERT INTO memory_claim_authorizations VALUES(?,?,?,?,?,0)',
                         (tenant,self.candidate_id,1,source,1))
        impact=self.store.preview_erasure_impact(ALICE,claim_ids=[self.candidate_id])
        self.assertEqual(impact.confirmation_unavailable,1)
        preview=_canonical_preview_text(SimpleNamespace(language='ru',action='reject_candidate_memory',targets=(self.candidate_id,),
            items=[],impact=impact,request_id='synthetic'),'synthetic')
        self.assertIn('Непроверяемых команд: 1',preview)
        with self.assertRaises(ConflictError): self.store.erase_claim(ALICE,self.candidate_id)
        self.assertTrue(any(item['claim_id']==self.candidate_id for item in query_claims(ALICE,states=['candidate'],store=self.store)))

    def test_expired_confirmation_is_not_decrypted_for_preview(self):
        from datetime import datetime,timezone
        from unittest.mock import patch
        from agent_personal_memory import record_turn,CapturePolicy
        from agent_personal_memory.claim_authorization import confirmation_spans_on
        now=datetime.now(timezone.utc).replace(microsecond=0)
        event=record_turn(ALICE,event_id='expired-auth',text='synthetic',occurred_at=now.isoformat(),
                          policy=CapturePolicy(True),store=self.store)
        with self.store._tx() as conn:
            tenant=self.store._ensure_principal_on(conn,ALICE)
            conn.execute('INSERT INTO memory_claim_authorizations VALUES(?,?,?,?,?,0)',(tenant,self.candidate_id,1,event['source_id'],event['version']))
            conn.execute("UPDATE memory_journal SET expires_at='2000-01-01T00:00:00Z' WHERE source_id=?",(event['source_id'],))
            with patch.object(self.store,'_decrypt_version',side_effect=AssertionError('expired source opened')):
                spans,count,changed,unavailable=confirmation_spans_on(self.store,conn,tenant,self.candidate_id)
            self.assertEqual((spans,count,changed,unavailable),([],1,0,1))

    def test_owner_event_authorization_edit_returns_claim_to_candidate(self):
        from datetime import datetime, timezone
        from agent_personal_memory import record_turn, CapturePolicy
        from agent_personal_memory.owner_attestation import attach_owner_attestation
        from agent_personal_memory.claim_authorization import confirmation_command
        actor=Actor('bb','synthetic-owner'); now=datetime.now(timezone.utc).replace(microsecond=0)
        source=self.store.register_source(actor,source_kind='document',external_ref='bb-review-source',
            content_hash=content_hash_for(b'synthetic preference'),snapshot=b'synthetic preference',
            observed_at=NOW,retention_class='standard',metadata={})
        candidate=self.store.create_candidate(actor,claim_kind='preference',content=b'synthetic preference',
            confidence=.8,explanation='',sensitivity='normal',source_ids=[source['source_id']],expires_at=EXPIRES)
        claim=candidate['claim_id']; text=confirmation_command(claim,1)
        identity='bb-thr_test-thr_test:user-seed:1'
        event=record_turn(actor,event_id=identity,text=text,occurred_at=now.isoformat(),session_id='thr_test',
                          policy=CapturePolicy(True),store=self.store)
        self.assertEqual(event['status'],'recorded',event)
        import hashlib
        proof={'server_id':'srv','source_event_id':'event','sequence':1,'ingress_order':1,
               'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(actor,event['source_id'],event['version'],proof,store=self.store))
        result=self.store.confirm_claim(actor,claim,expected_version=1,
            owner_event=(event['source_id'],event['version']))
        self.assertEqual(result['state'],'confirmed')
        second_id='bb-thr_test-thr_test:user-seed:2'; second_text=confirmation_command(claim,2)
        second=record_turn(actor,event_id=second_id,text=second_text,occurred_at=now.isoformat(),session_id='thr_test',
                           policy=CapturePolicy(True),store=self.store)
        proof2={**proof,'source_event_id':'event2','sequence':2,'ingress_order':2,
                'text_sha256':hashlib.sha256(second_text.encode()).hexdigest()}
        self.assertTrue(attach_owner_attestation(actor,second['source_id'],second['version'],proof2,store=self.store))
        before=self.store.preview_erasure_impact(actor,claim_ids=[claim]).fingerprint
        self.store.confirm_claim(actor,claim,expected_version=2,owner_event=(second['source_id'],second['version']))
        self.assertNotEqual(before,self.store.preview_erasure_impact(actor,claim_ids=[claim]).fingerprint)
        changed=record_turn(actor,event_id=identity,text='changed instruction',occurred_at=now.isoformat(),session_id='thr_test',
                    policy=CapturePolicy(True),store=self.store)
        self.assertEqual(changed['status'],'recorded',changed)
        confirmed=query_claims(actor,states=['confirmed'],include_content=True,store=self.store)
        self.assertFalse(any(item['claim_id']==claim for item in confirmed))  # no live verifier
        with self.store.verified_claim_scope({(claim,2)}):
            confirmed=query_claims(actor,states=['confirmed'],include_content=True,store=self.store)
            self.assertTrue(any(item['claim_id']==claim for item in confirmed))
        with self.store._tx() as conn:
            self.assertEqual(conn.execute('SELECT state FROM memory_claim_versions WHERE claim_id=? ORDER BY version DESC LIMIT 1',(claim,)).fetchone()[0],'confirmed')
        self.store.erase_source(actor,second['source_id'])
        current=next(item for item in list_candidate_memories(actor,include_content=True,store=self.store)['items']
                     if item['claim_id']==claim)
        self.assertEqual(current['state'],'candidate')
        self.assertEqual(current['content'],b'synthetic preference')
        independent=record_turn(actor,event_id='independent',text='unrelated retained text',occurred_at=now.isoformat(),
                                policy=CapturePolicy(True),store=self.store)
        impact=self.store.preview_erasure_impact(actor,claim_ids=[claim])
        self.assertEqual((impact.confirmation_sources,impact.confirmation_changed,impact.confirmation_unavailable),(1,1,0))
        from types import SimpleNamespace
        from agent_personal_memory.confirmation import _canonical_preview_text
        preview=_canonical_preview_text(SimpleNamespace(language='ru',action='reject_candidate_memory',targets=(claim,),
            items=[],impact=impact,request_id='synthetic'), 'synthetic')
        self.assertIn('изменены: 1',preview)
        self.assertIn('изменённый текст может быть скрыт или удалён',preview)
        self.store.erase_claim(actor,claim)
        from agent_personal_memory import query_journal
        items=query_journal(actor,store=self.store,include_text=True)['items']
        self.assertTrue(any(item['source_id']==independent['source_id'] and item['text']=='unrelated retained text' for item in items))
        self.assertFalse(any(text in item['text'] for item in items))

    def test_changed_claim_version_cannot_escape_event_verification(self):
        from datetime import datetime,timezone
        from agent_personal_memory import record_turn,CapturePolicy
        from agent_personal_memory.claim_authorization import confirmation_command
        from agent_personal_memory.owner_attestation import attach_owner_attestation
        import hashlib
        actor=Actor('bb','version-synthetic'); now=datetime.now(timezone.utc).replace(microsecond=0)
        source=self.store.register_source(actor,source_kind='document',external_ref='version-source',
            content_hash=content_hash_for(b'before'),snapshot=b'before',observed_at=NOW,retention_class='standard',metadata={})
        claim=self.store.create_candidate(actor,claim_kind='preference',content=b'before',confidence=.8,
            explanation='',sensitivity='normal',source_ids=[source['source_id']],expires_at=EXPIRES)['claim_id']
        text=confirmation_command(claim,1); identity='bb-thr_test-thr_test:user-seed:1'
        event=record_turn(actor,event_id=identity,text=text,occurred_at=now.isoformat(),session_id='thr_test',
                          policy=CapturePolicy(True),store=self.store)
        proof={'server_id':'srv','source_event_id':'event','sequence':1,'ingress_order':1,
            'text_sha256':hashlib.sha256(text.encode()).hexdigest(),'created_at_ms':int(now.timestamp()*1000)}
        self.assertTrue(attach_owner_attestation(actor,event['source_id'],event['version'],proof,store=self.store))
        self.store.confirm_claim(actor,claim,expected_version=1,owner_event=(event['source_id'],event['version']))
        changed=self.store.correct_claim(actor,claim,content=b'after',explanation='',source_ids=[source['source_id']])
        self.assertEqual(changed['state'],'candidate')
        self.assertEqual(changed['expires_at'],EXPIRES)
        self.assertFalse(any(item['claim_id']==claim for item in query_claims(actor,states=['confirmed'],store=self.store)))
        self.assertTrue(any(item['claim_id']==claim for item in query_claims(actor,states=['candidate'],store=self.store)))
        with self.store.verified_claim_scope({(claim,2)}):
            self.assertFalse(any(item['claim_id']==claim for item in query_claims(actor,states=['confirmed'],store=self.store)))
        text2=confirmation_command(claim,3)
        event2=record_turn(actor,event_id='bb-thr_test-thr_test:user-seed:2',text=text2,occurred_at=now.isoformat(),
            session_id='thr_test',policy=CapturePolicy(True),store=self.store)
        proof2={**proof,'source_event_id':'event2','sequence':2,'ingress_order':2,
                'text_sha256':hashlib.sha256(text2.encode()).hexdigest()}
        self.assertTrue(attach_owner_attestation(actor,event2['source_id'],event2['version'],proof2,store=self.store))
        confirmed=self.store.confirm_claim(actor,claim,expected_version=3,owner_event=(event2['source_id'],event2['version']))
        self.assertEqual((confirmed['state'],confirmed['version']),('confirmed',4))
        with self.store.verified_claim_scope({(claim,4)}):
            self.assertTrue(any(item['claim_id']==claim for item in query_claims(actor,states=['confirmed'],store=self.store)))

    def test_confirm_rejects_a_different_candidate_version_atomically(self):
        source = self.store.register_source(ALICE, source_kind='user_confirmation', external_ref='version-check',
            content_hash=content_hash_for(b'yes'), snapshot=b'yes', observed_at=NOW,
            retention_class='standard', metadata={'title': 'confirm'})
        with self.assertRaises(ValidationError):
            self.store.confirm_claim(ALICE, self.candidate_id, confirmation_source_id=source['source_id'],
                                     expected_version=2)
        candidates=list_candidate_memories(ALICE, include_content=True, store=self.store)['items']
        current=next(item for item in candidates if item['claim_id']==self.candidate_id)
        self.assertEqual((current['state'],current['version']),('candidate',1))
        result=self.store.confirm_claim(ALICE,self.candidate_id,confirmation_source_id=source['source_id'],
                                        expected_version=1)
        self.assertEqual((result['state'],result['version']),('confirmed',2))

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-pm-review-")
        self.data_dir = Path(self.tmp.name)
        self.store = PersonalMemoryStore(data_dir=self.data_dir)
        snapshot = b"pmA"
        source = self.store.register_source(
            ALICE,
            source_kind="document",
            external_ref="ref-1",
            content_hash=content_hash_for(snapshot),
            snapshot=snapshot,
            observed_at=NOW,
            retention_class="standard",
            metadata={"title": "A"},
        )
        candidate = self.store.create_candidate(
            ALICE,
            claim_kind="candidate_insight",
            content=b"maybe likes jazz",
            confidence=0.55,
            explanation="inferred",
            sensitivity="normal",
            source_ids=[str(source["source_id"])],
            valid_from="2026-08-01T00:00:00Z",
            valid_to="2026-12-31T23:59:59Z",
            expires_at=EXPIRES,
        )
        self.candidate_id = str(candidate["claim_id"])
        confirmed = self.store.create_candidate(
            ALICE,
            claim_kind="preference",
            content=b"confirmed pref",
            confidence=0.8,
            explanation="",
            sensitivity="normal",
            source_ids=[str(source["source_id"])],
            valid_from="2026-08-01T00:00:00Z",
            valid_to="2026-12-31T23:59:59Z",
            expires_at=EXPIRES,
        )
        confirmation = self.store.register_source(
            ALICE,
            source_kind="user_confirmation",
            external_ref="ref-c",
            content_hash=content_hash_for(b"yes"),
            snapshot=b"yes",
            observed_at=NOW,
            retention_class="standard",
            metadata={"title": "confirm"},
        )
        self.store.confirm_claim(
            ALICE,
            str(confirmed["claim_id"]),
            confirmation_source_id=str(confirmation["source_id"]),
        )
        self.confirmed_id = str(confirmed["claim_id"])
        bob_source = self.store.register_source(
            BOB,
            source_kind="document",
            external_ref="ref-2",
            content_hash=content_hash_for(b"pmB"),
            snapshot=b"pmB",
            observed_at=NOW,
            retention_class="standard",
            metadata={"title": "B"},
        )
        bob_candidate = self.store.create_candidate(
            BOB,
            claim_kind="candidate_insight",
            content=b"bob candidate",
            confidence=0.4,
            explanation="",
            sensitivity="normal",
            source_ids=[str(bob_source["source_id"])],
            valid_from="2026-08-01T00:00:00Z",
            valid_to="2026-12-31T23:59:59Z",
            expires_at=EXPIRES,
        )
        self.bob_candidate_id = str(bob_candidate["claim_id"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_review_schemas_have_no_tenant_selectors(self) -> None:
        for schema in (
            LIST_CANDIDATE_MEMORIES_SCHEMA,
            CONFIRM_CANDIDATE_MEMORY_SCHEMA,
            REJECT_CANDIDATE_MEMORY_SCHEMA,
        ):
            packed = json.dumps(schema, ensure_ascii=False)
            for selector in FORBIDDEN_SELECTORS:
                self.assertNotIn(selector, packed)

    def test_list_returns_candidates_only_with_localized_summaries(self) -> None:
        en = list_candidate_memories(ALICE, language="en", store=self.store)
        ru = list_candidate_memories(ALICE, language="ru", store=self.store)
        en_ids = {str(item["claim_id"]) for item in en["items"]}
        self.assertEqual(en_ids, {self.candidate_id})
        self.assertNotIn(self.confirmed_id, en_ids)
        self.assertIn("candidate", en["items"][0]["summary"].lower())
        self.assertIn("кандидат", ru["items"][0]["summary"].lower())
        self.assertNotEqual(en["heading"], ru["heading"])

    def test_confirm_transitions_candidate_to_confirmed(self) -> None:
        result = confirm_candidate_memory(
            ALICE,
            self.candidate_id,
            language="en",
            store=self.store,
        )
        self.assertEqual(result["state"], MemoryState.CONFIRMED.value)
        self.assertIn("confirmed", result["confirmation"].lower())
        candidates = query_claims(
            ALICE,
            states=[MemoryState.CANDIDATE.value],
            store=self.store,
        )
        self.assertNotIn(self.candidate_id, {str(row["claim_id"]) for row in candidates})

    def test_reject_preview_then_confirm_erases_candidate(self) -> None:
        preview = reject_candidate_memory(
            ALICE,
            self.candidate_id,
            language="en",
            store=self.store,
        )
        self.assertTrue(preview["preview"])
        self.assertIn("Preview", preview["confirmation"])
        candidates = query_claims(
            ALICE,
            states=[MemoryState.CANDIDATE.value],
            store=self.store,
        )
        self.assertIn(self.candidate_id, {str(row["claim_id"]) for row in candidates})
        with self.assertRaises(ValidationError):
            reject_candidate_memory(
                ALICE,
                self.candidate_id,
                confirm=True,
                language="ru",
                store=self.store,
            )
        candidates = query_claims(
            ALICE,
            states=[MemoryState.CANDIDATE.value],
            store=self.store,
        )
        self.assertIn(self.candidate_id, {str(row["claim_id"]) for row in candidates})

    def test_reject_non_candidate_raises_validation_error(self) -> None:
        with self.assertRaises(ValidationError):
            reject_candidate_memory(
                ALICE,
                self.confirmed_id,
                language="en",
                store=self.store,
            )

    def test_cross_tenant_review_denied(self) -> None:
        with self.assertRaises(NotFoundError):
            confirm_candidate_memory(
                ALICE,
                self.bob_candidate_id,
                language="en",
                store=self.store,
            )
        with self.assertRaises(NotFoundError):
            reject_candidate_memory(
                ALICE,
                self.bob_candidate_id,
                language="en",
                store=self.store,
            )


if __name__ == "__main__":
    unittest.main()
