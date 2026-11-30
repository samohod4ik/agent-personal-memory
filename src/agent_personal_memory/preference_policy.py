"""Pure decision policy over already verified, current evidence.

Callers must independently verify owner provenance, task association and the
classified statement against the original source before constructing evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby
import re


_VALUES = {'reply_length': frozenset({'brief', 'detailed'}), 'test_report': frozenset({'command', 'reason'})}

def is_task_only_clarification(text):
    if not isinstance(text,str):return False
    normalized=' '.join(text.casefold().replace('ё','е').strip().rstrip('.!?').split())
    return normalized in {
        'это было только для той задачи', 'эта поправка относилась только к той задаче',
        'эта поправка была только для той задачи', 'that was only for that task',
        'that correction applied only to that task', 'that correction was only for that task',
    }
_PHRASES = {
    ('reply_length', 'brief'): frozenset({'пиши кратко', 'отвечай кратко', 'покороче', 'отвечай короче', 'пожалуйста, отвечай короче', 'be brief', 'shorter'}),
    ('reply_length', 'detailed'): frozenset({'пиши подробно', 'отвечай подробно', 'подробнее', 'дай более подробный ответ', 'more detail', 'be detailed'}),
    ('test_report', 'command'): frozenset({'сначала команду', 'команду сначала', 'в отчете об ошибке теста сначала покажи команду', 'command first', 'put the reproduction command before the diagnosis'}),
    ('test_report', 'reason'): frozenset({'сначала причину', 'причину сначала', 'в отчете об ошибке теста сначала укажи причину', 'reason first', 'for failed-test reports, now put the diagnosis first'}),
}

# Complete direct utterances only.  Full matching rejects qualifications,
# quotation, negation and combined choices instead of guessing their scope.
_GRAMMAR = {
    ('reply_length','brief'): (
        r'(?:пожалуйста,? )?(?:пиши|отвечай) (?:кратко|короче|лаконично)',
        r'(?:пожалуйста,? )?давай (?:короткие|краткие) ответы',
        r'(?:please )?be (?:brief|concise)',
        r'(?:please )?keep (?:your )?(?:replies|responses) (?:concise|brief|short)',
        r'(?:please )?(?:reply|respond|answer) (?:concisely|briefly)',
    ),
    ('reply_length','detailed'): (
        r'(?:пожалуйста,? )?(?:пиши|отвечай) (?:подробно|развернуто)',
        r'(?:пожалуйста,? )?давай (?:подробные|развернутые) ответы',
        r'(?:please )?be detailed',
        r'(?:please )?keep (?:your )?(?:replies|responses) detailed',
        r'(?:please )?(?:reply|respond|answer) (?:in detail|thoroughly)',
    ),
    ('test_report','command'): (
        r'(?:for (?:failed-test|failed test|failing-test) reports, )?(?:please )?put (?:the )?reproduction command before (?:the )?diagnosis',
        r'(?:пожалуйста,? )?(?:сначала команду|команду сначала)',
        r'(?:пожалуйста,? )?сначала (?:покажи|укажи) команду воспроизведения, затем причину падения теста',
    ),
    ('test_report','reason'): (
        r'(?:for (?:failed-test|failed test|failing-test) reports, )?(?:please )?put (?:the )?diagnosis before (?:the )?reproduction command',
        r'(?:пожалуйста,? )?(?:сначала причину|причину сначала)',
        r'(?:пожалуйста,? )?сначала (?:покажи|укажи) причину падения теста, затем команду воспроизведения',
    ),
}


@dataclass(frozen=True)
class PreferenceEvidence:
    source: str
    source_version: int
    canonical_source: str
    task: str | None
    answer: str | None
    axis: str
    value: str | None
    occurred_at: int
    scope: str
    kind: str
    owner_attested: bool
    task_attested: bool
    source_text: str
    target_bound: bool = False
    project: str | None = None


def classify_preference_text(source_text: str) -> tuple[str, str, str] | None:
    if not isinstance(source_text, str):
        return None
    text = ' '.join(source_text.casefold().replace('ё', 'е').strip().rstrip('.!?').split())
    kind = 'correction'
    prefixes = ('теперь всегда: ', 'теперь всегда ', 'from now on always: ', 'from now on always ')
    prefix = next((prefix for prefix in prefixes if text.startswith(prefix)), None)
    if prefix is not None:
        kind = 'replace'
        text = text[len(prefix):]
    matches = {(axis, value, kind) for (axis, value), phrases in _PHRASES.items() if text in phrases}
    matches.update((axis,value,kind) for (axis,value),patterns in _GRAMMAR.items()
                   if any(re.fullmatch(pattern,text) for pattern in patterns))
    return next(iter(matches)) if len(matches) == 1 else None


def evidence_from_verified_source(source: str, version: int, text: str, proof: dict) -> PreferenceEvidence | None:
    """Build evidence from an already independently verified host receipt."""
    if (not isinstance(source, str) or not source or type(version) is not int or version < 1
            or not isinstance(text, str) or not isinstance(proof, dict)):
        return None
    server, event, order = proof.get('server_id'), proof.get('source_event_id'), proof.get('ingress_order')
    if not isinstance(server, str) or not server or not isinstance(event, str) or not event or type(order) is not int or order < 1:
        return None
    classified = classify_preference_text(text)
    if classified is None:
        normalized = ' '.join(text.casefold().replace('ё', 'е').strip().rstrip('.!?').split())
        revoke = proof.get('preference_revoke')
        if (normalized not in {'это больше не мое предпочтение', 'this is no longer my preference'}
                or not isinstance(revoke, dict) or set(revoke) != {'axis'} or revoke['axis'] not in _VALUES):
            return None
        axis, value, kind = revoke['axis'], None, 'revoke'
    else:
        axis, value, kind = classified
    task = proof.get('task')
    if kind == 'correction' and (not isinstance(task, dict) or not isinstance(task.get('rootEventId'), str)
            or not task['rootEventId'] or not isinstance(task.get('answerEventId'), str) or not task['answerEventId']):
        return None
    return PreferenceEvidence(source=source, source_version=version, canonical_source=f'{server}:{event}',
        task=f"{server}:{task['rootEventId']}" if isinstance(task, dict) and task.get('rootEventId') else None,
        answer=task.get('answerEventId') if isinstance(task, dict) else None, axis=axis, value=value,
        occurred_at=order, scope='global', kind=kind, owner_attested=True, task_attested=bool(task),
        source_text=text, target_bound=kind == 'revoke')


def _grounded_statement(item: PreferenceEvidence) -> bool:
    if not isinstance(item.source_text, str):
        return False
    text = ' '.join(item.source_text.casefold().replace('ё', 'е').strip().rstrip('.!?').split())
    if item.kind == 'revoke':
        return item.target_bound is True and text in {'это больше не мое предпочтение', 'this is no longer my preference'}
    return classify_preference_text(item.source_text) == (item.axis, item.value, item.kind)


def _decide_preference(axis: str, prior: str | None, evidence: list[PreferenceEvidence], *, prior_decided_at: int | None = None) -> tuple[str | None, int | None]:
    values = _VALUES.get(axis)
    if values is None or (prior is not None and prior not in values):
        raise ValueError('unsupported preference axis or prior')
    if (prior is not None and type(prior_decided_at) is not int) or (prior_decided_at is not None and type(prior_decided_at) is not int):
        raise ValueError('prior decision needs an authoritative ordering boundary')
    current: dict[str, PreferenceEvidence] = {}
    for item in evidence:
        if item.axis != axis or not isinstance(item.source, str) or not item.source or not isinstance(item.canonical_source, str) or not item.canonical_source or type(item.source_version) is not int or item.source_version < 1 or type(item.occurred_at) is not int:
            continue
        old = current.get(item.canonical_source)
        if old is None or (item.source_version, item.occurred_at) > (old.source_version, old.occurred_at):
            current[item.canonical_source] = item
    accepted = [item for item in current.values() if (prior_decided_at is None or item.occurred_at > prior_decided_at) and item.owner_attested is True and item.scope == 'global' and _grounded_statement(item) and
                ((item.kind == 'correction' and item.task_attested is True and isinstance(item.task, str) and item.task and isinstance(item.answer, str) and item.answer and item.value in values) or
                 (item.kind == 'replace' and item.value in values) or (item.kind == 'revoke' and item.value is None))]
    accepted.sort(key=lambda item: item.occurred_at)
    active = prior
    last_reset = None
    pending: dict[str, str | None] = {}
    counts = dict.fromkeys(values, 0)
    for order, grouped in groupby(accepted, key=lambda item: item.occurred_at):
        group = list(grouped)
        commands = {item.value for item in group if item.kind in {'replace', 'revoke'}}
        if commands:
            if len(commands) == 1:
                active = next(iter(commands))
                pending.clear()
                counts = dict.fromkeys(values, 0)
                last_reset = order
            continue
        batch: dict[str, set[str]] = {}
        for item in group:
            assert item.task is not None and item.value is not None
            batch.setdefault(item.task, set()).add(item.value)
        for task, task_values in batch.items():
            value = next(iter(task_values)) if len(task_values) == 1 else None
            previous = pending.pop(task, None)
            if previous is not None:
                counts[previous] -= 1
            if active is not None and value == active:
                continue
            else:
                pending[task] = value
                if value is not None:
                    counts[value] += 1
        if active is not None:
            opposite = next(value for value in values if value != active)
            same_batch = sum(task_values == {active} for task_values in batch.values())
            opposite_batch = sum(task_values == {opposite} for task_values in batch.values())
            if opposite_batch >= 2 and same_batch == opposite_batch:
                pending.clear()
                counts = dict.fromkeys(values, 0)
                continue
        winners = [value for value in values if counts[value] >= 2]
        if not winners:
            continue
        best = max(counts[value] for value in winners)
        winners = [value for value in winners if counts[value] == best]
        if len(winners) != 1:
            continue
        winner = winners[0]
        if winner != active:
            active = winner
            pending.clear()
            counts = dict.fromkeys(values, 0)
            last_reset = order
    return active, last_reset


def decide_preference(axis: str, prior: str | None, evidence: list[PreferenceEvidence], *, prior_decided_at: int | None = None) -> str | None:
    return _decide_preference(axis, prior, evidence, prior_decided_at=prior_decided_at)[0]


def propose_preference_decision(axis: str, prior: str | None, boundary: int | None,
                                evidence: list[PreferenceEvidence]) -> tuple[str | None, int | None]:
    """Return the resulting value and last reset order, without persisting either."""
    return _decide_preference(axis, prior, evidence, prior_decided_at=boundary)
