from unittest import TestCase

from agent_personal_memory.preference_policy import PreferenceEvidence, decide_preference, classify_preference_text, propose_preference_decision, evidence_from_verified_source


def evidence(source, task, value, *, axis='reply_length', at=1, version=1, scope='global', kind='correction',
             owner=True, association=True, answer='answer', project='same-project', canonical=None, text=None):
    phrases={'brief':'Пиши кратко','detailed':'Пиши подробно','command':'Сначала команду','reason':'Сначала причину'}
    if text is None:
        text = 'Это больше не моё предпочтение' if kind == 'revoke' else phrases[value]
        if kind == 'replace': text = 'Теперь всегда: ' + text
    return PreferenceEvidence(source=source, source_version=version, canonical_source=canonical or source,
        task=task, answer=answer, axis=axis, value=value, occurred_at=at, scope=scope, kind=kind,
        owner_attested=owner, task_attested=association, project=project, source_text=text, target_bound=kind=='revoke')


class PreferencePolicyTests(TestCase):
    def test_bounded_direct_grammar_for_two_axes_and_replacements(self):
        cases=[
            ('Please keep your replies concise',('reply_length','brief','correction')),
            ('Please be brief',('reply_length','brief','correction')),
            ('теперь всегда отвечай лаконично',('reply_length','brief','replace')),
            ('Теперь всегда давай короткие ответы',('reply_length','brief','replace')),
            ('Please keep responses detailed',('reply_length','detailed','correction')),
            ('Пожалуйста, пиши развёрнуто',('reply_length','detailed','correction')),
            ('For failed-test reports, please put the reproduction command before the diagnosis',('test_report','command','correction')),
            ('Сначала покажи команду воспроизведения, затем причину падения теста',('test_report','command','correction')),
            ('For failed-test reports, put the diagnosis before the reproduction command',('test_report','reason','correction')),
            ('Теперь всегда сначала команду',('test_report','command','replace')),
            ('From now on always: reason first',('test_report','reason','replace')),
        ]
        for text,expected in cases:
            with self.subTest(text=text):self.assertEqual(classify_preference_text(text),expected)
        for text in ('Do not keep your replies concise',
                     'Do not be brief',
                     'Please be brief only this time',
                     'Теперь всегда давай короткие ответы только в этом проекте',
                     'Не показывай сначала команду воспроизведения, затем причину падения теста',
                     'Please keep your replies concise only this time',
                     'For this project please keep your replies concise',
                     'She said: "Please keep your replies concise"',
                     'Please keep your replies concise or detailed',
                     'теперь всегда не отвечай лаконично',
                     'теперь всегда отвечай лаконично только здесь',
                     'For this project, put the diagnosis before the reproduction command',
                     'For failed-test reports, do not put the diagnosis before the reproduction command',
                     'For this report only, put the diagnosis before the reproduction command',
                     '"For failed-test reports, put the diagnosis before the reproduction command"'):
            with self.subTest(text=text):self.assertIsNone(classify_preference_text(text))

    def test_pilot_dev_report_order_phrases_are_narrow_and_task_bound(self):
        command='Put the reproduction command before the diagnosis.'
        reason='For failed-test reports, now put the diagnosis first.'
        self.assertEqual(classify_preference_text(command),('test_report','command','correction'))
        self.assertEqual(classify_preference_text(reason),('test_report','reason','correction'))
        for text in ('Put the reproduction command before the diagnosis only this time.',
                     'For this project, put the reproduction command before the diagnosis.',
                     'Do not put the reproduction command before the diagnosis.',
                     'She said: "Put the reproduction command before the diagnosis."',
                     'For failed-test reports, do not put the diagnosis first.',
                     'For failed-test reports in this project, now put the diagnosis first.',
                     'For this report only, put the diagnosis first.',
                     '"For failed-test reports, now put the diagnosis first."'):
            with self.subTest(text=text): self.assertIsNone(classify_preference_text(text))
        proof={'server_id':'srv','source_event_id':'evt','ingress_order':1}
        self.assertIsNone(evidence_from_verified_source('s',1,command,proof))
        task={'rootEventId':'root','answerEventId':'answer','rootSequence':1,'answerSequence':2}
        item=evidence_from_verified_source('s',1,command,{**proof,'task':task})
        self.assertEqual((item.axis,item.value,item.kind),('test_report','command','correction'))
    def test_mixed_eleven_candidates_only_clear_two_axis_corrections_vote(self):
        # Synthetic representatives of the previously observed mixed categories.
        cases = [
            ('Отвечай короче', ('reply_length','brief','correction')),
            ('Дай более подробный ответ', ('reply_length','detailed','correction')),
            ('В отчете об ошибке теста сначала покажи команду', ('test_report','command','correction')),
            ('В отчете об ошибке теста сначала укажи причину', ('test_report','reason','correction')),
            ('Пиши кратко только в этот раз', None),
            ('В этом проекте отвечай короче', None),
            ('Не отвечай короче', None),
            ('Она сказала: «Отвечай короче»', None),
            ('Люблю кофе', None),
            ('Обнови зависимости проекта', None),
            ('Отвечай кратко или подробно', None),
        ]
        self.assertEqual(len(cases),11)
        for text, expected in cases:
            with self.subTest(text=text): self.assertEqual(classify_preference_text(text), expected)
        votes=[evidence('a','one','brief',text=cases[0][0]),
               evidence('b','two','brief',at=2,text='Пожалуйста, отвечай короче')]
        self.assertEqual(decide_preference('reply_length',None,votes),'brief')
        for text in ('Пожалуйста, не отвечай короче','Не только отвечай короче',
                     'Пожалуйста, отвечай короче здесь','«Пожалуйста, отвечай короче»'):
            self.assertIsNone(classify_preference_text(text))

    def test_verified_source_converter_requires_task_or_bound_revoke(self):
        proof={'server_id':'srv','source_event_id':'event','ingress_order':9}
        self.assertIsNone(evidence_from_verified_source('s',1,'Пиши кратко',proof))
        task={'rootEventId':'root','answerEventId':'answer','rootSequence':1,'answerSequence':2}
        item=evidence_from_verified_source('s',1,'Пиши кратко',{**proof,'task':task})
        self.assertEqual((item.axis,item.value,item.task,item.occurred_at),('reply_length','brief','srv:root',9))
        self.assertIsNone(evidence_from_verified_source('s',1,'Это больше не моё предпочтение',proof))
        item=evidence_from_verified_source('s',1,'Это больше не моё предпочтение',
            {**proof,'preference_revoke':{'axis':'test_report'}})
        self.assertEqual((item.axis,item.kind,item.target_bound),('test_report','revoke',True))

    def test_proposal_reports_the_trusted_order_of_last_decision_or_reset(self):
        votes=[evidence('a','a','brief',at=1),evidence('b','b','brief',at=2),
               evidence('r',None,None,at=3,kind='revoke',answer=None,association=False)]
        self.assertEqual(propose_preference_decision('reply_length',None,None,votes),(None,3))
        self.assertEqual(propose_preference_decision('reply_length',None,3,votes),(None,None))
        self.assertEqual(propose_preference_decision('reply_length',None,None,votes[:2]),('brief',2))

    def test_classifier_requires_an_exact_supported_global_statement(self):
        self.assertEqual(classify_preference_text('Пиши кратко'), ('reply_length', 'brief', 'correction'))
        self.assertEqual(classify_preference_text('Теперь всегда: Сначала причину'), ('test_report', 'reason', 'replace'))
        for text in ('Пиши кратко только в этот раз', 'В этом проекте пиши кратко',
                     'Не пиши кратко', 'Он сказал: «Пиши кратко»', 'это больше не моё предпочтение'):
            self.assertIsNone(classify_preference_text(text))

    def test_two_independent_tasks_same_project_and_replays(self):
        for axis, one, two in [('reply_length','brief','detailed'),('test_report','command','reason')]:
            votes=[evidence('s1','task1',one,axis=axis), evidence('s1-copy','task1',one,axis=axis,canonical='s1'),
                   evidence('s2','task1',one,axis=axis,at=2)]
            self.assertIsNone(decide_preference(axis,None,votes))
            votes.append(evidence('s3','task2',one,axis=axis,at=3))
            self.assertEqual(decide_preference(axis,None,votes),one)
            votes += [evidence('s4','task3',two,axis=axis,at=4),evidence('s4-copy','task3',two,axis=axis,at=5,canonical='s4')]
            self.assertEqual(decide_preference(axis,one,votes,prior_decided_at=0),one)
            votes.append(evidence('s5','task4',two,axis=axis,at=6))
            self.assertEqual(decide_preference(axis,one,votes,prior_decided_at=0),two)

    def test_scope_provenance_and_answer_are_required(self):
        baseline=[evidence('a','a','brief'),evidence('b','b','brief')]
        for overrides in ({'scope':'once'},{'scope':'project'},{'owner':False},{'owner':'true'},{'association':False},{'association':'true'},{'answer':None}):
            bad=evidence('b','b','brief',**overrides)
            self.assertIsNone(decide_preference('reply_length',None,[baseline[0],bad]))

    def test_classification_cannot_hide_once_scope_negation_or_quotation(self):
        good=evidence('a','a','brief')
        for text in ('Пиши кратко только в этот раз', 'В этом проекте пиши кратко',
                     'Не пиши кратко', 'Он сказал: «Пиши кратко»'):
            self.assertIsNone(decide_preference('reply_length',None,[good,evidence('b','b','brief',text=text)]))

    def test_equal_conflict_retains_prior_and_explicit_changes_win(self):
        votes=[evidence('a','a','brief'),evidence('b','b','brief'),evidence('c','c','detailed'),evidence('d','d','detailed')]
        self.assertIsNone(decide_preference('reply_length',None,votes))
        self.assertEqual(decide_preference('reply_length','brief',votes,prior_decided_at=0),'brief')
        votes.append(evidence('e',None,'detailed',at=2,kind='replace',answer=None,association=False))
        self.assertEqual(decide_preference('reply_length','brief',votes,prior_decided_at=0),'detailed')
        votes.append(evidence('f',None,None,at=3,kind='revoke',answer=None,association=False))
        self.assertIsNone(decide_preference('reply_length','brief',votes,prior_decided_at=0))

    def test_current_revision_only_and_reset_after_change(self):
        votes=[evidence('a','a','brief',version=2,at=2),evidence('a','a','detailed',version=1,at=9),
               evidence('b','b','brief',at=3),evidence('c',None,'detailed',at=4,kind='replace',answer=None,association=False),
               evidence('d','c','brief',at=5)]
        self.assertEqual(decide_preference('reply_length',None,votes),'detailed')
        votes.append(evidence('e','d','brief',at=6))
        self.assertEqual(decide_preference('reply_length',None,votes),'brief')

    def test_previous_decision_bounds_counterevidence_after_restart(self):
        votes=[evidence('old1','a','detailed',at=1),evidence('old2','b','detailed',at=2),
               evidence('new1','c','detailed',at=11)]
        self.assertEqual(decide_preference('reply_length','brief',votes,prior_decided_at=10),'brief')
        votes.append(evidence('new2','d','detailed',at=12))
        self.assertEqual(decide_preference('reply_length','brief',votes,prior_decided_at=10),'detailed')

    def test_late_older_revisions_do_not_cross_reset_boundary(self):
        for axis,value in [('reply_length','brief'),('test_report','command')]:
            votes=[evidence('old1','a',value,axis=axis,at=9,version=2),
                   evidence('old2','b',value,axis=axis,at=10)]
            self.assertIsNone(decide_preference(axis,None,votes,prior_decided_at=10))
            votes.extend([evidence('new1','c',value,axis=axis,at=11),evidence('new2','d',value,axis=axis,at=12)])
            self.assertEqual(decide_preference(axis,None,votes,prior_decided_at=10),value)
