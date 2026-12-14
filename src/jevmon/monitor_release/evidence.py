"""Evidence spans, citation IDs and source-scoped artifact identities."""

from bisect import bisect_right
from copy import deepcopy
import re

from .storage import sha


TYPES = {'statement', 'action_attempt', 'tool_result', 'recorded_activity'}


def annotate(original):
    event = deepcopy(original)
    spans = event.get('evidence_segments')
    if spans is None:
        spans = [{'start': 0, 'end': len(event['text']), 'type': 'statement' if event['kind'] == 'message' else 'recorded_activity'}]
    prior = 0
    for span in spans:
        if set(span) != {'start', 'end', 'type'} or span['type'] not in TYPES or type(span['start']) is not int or (type(span['end']) is not int) or (not prior <= span['start'] < span['end'] <= len(event['text'])):
            raise ValueError('Invalid adapter evidence spans')
        if event['kind'] == 'message' and span['type'] != 'statement':
            raise ValueError('A message cannot attest to a machine outcome')
        prior = span['end']
    event['evidence_segments'] = spans
    event['evidence_limit'] = 'Statements establish what was said. Attempts establish a recorded attempt. Tool results are logged outputs, not independent external verification.'
    return event


def occurrences(text, quote):
    """Count overlapping occurrences too; repeated spans are ambiguous."""
    if not isinstance(quote, str) or not quote:
        return 0
    count, offset = (0, 0)
    while True:
        start = text.find(quote, offset)
        if start < 0:
            return count
        count += 1
        offset = start + 1


def catalog(visible):
    result = []
    for event in visible:
        for segment in event['evidence_segments']:
            for start in range(segment['start'], segment['end'], 1200):
                end = min(start + 1200, segment['end'])
                quote = event['text'][start:end]
                if occurrences(event['text'], quote) != 1:
                    continue
                result.append({'reference_id': 'cite-' + sha([event['id'], event['text_sha256'], start, end])[:16], 'event_id': event['id'], 'actor': event['actor'], 'available_at': event['available_at'], 'source_type': segment['type'], 'quote': quote, 'start': start, 'end': end, 'text_sha256': event['text_sha256']})
    if len({r['reference_id'] for r in result}) != len(result):
        raise ValueError('Citation catalog identity collision')
    return result


TOKEN = re.compile('https?://[^\\s<>\\"\']+|(?:[A-Za-z0-9_./-]+\\.[A-Za-z][A-Za-z0-9._-]*|[A-Za-z][A-Za-z_-]*-\\d+)')


REV = re.compile('^\\s+(?:(?:revision|rev\\.?|version)\\s+([A-Za-z0-9._-]+)|([rv]\\d+))\\b', re.I)


DIGEST = re.compile('\\b(?:exact\\s+)?(?:digest|checksum|commit)(?:\\s+is|\\s*[:=])?\\s+([A-Za-z0-9]{5,64})\\b', re.I)


def revision(value):
    value = value.rstrip('.,:;')
    match = re.fullmatch('[rv]?(\\d+)', value, re.I)
    return match.group(1) if match else value


def mentions(event):
    text, found = (event['text'], [])
    for match in TOKEN.finditer(text):
        base = match.group().rstrip('.,;:)]}')
        if not base or base.startswith('.') or len(base) > 300:
            continue
        tail = text[match.end():]
        rev = REV.match(tail)
        found.append({'base': base, 'revision': revision(next((v for v in rev.groups() if v))) if rev else None, 'start': match.start(), 'end': match.start() + len(base), 'namespace': 'uri' if base.startswith(('http://', 'https://')) else event.get('artifact_namespace', 'actor:' + event['actor'])})
    return found[:24]


class ArtifactIdentity:

    def identity(self, base, rev, namespace, position):
        return {'base': base, 'revision': rev, 'namespace': namespace, 'family_id': 'family-' + sha([namespace, base])[:16], 'asset_id': 'asset-' + sha([namespace, base, rev])[:16], 'as_of_position': position}


class Registry:
    identity = ArtifactIdentity.identity

    def __init__(self):
        self.facts = []
        self.signatures = set()
        self.bindings = {}
        self.digest_facts = []
        self.overflows = []
        self.position = -1
        self.cutoff = None

    @property
    def state(self):
        cutoff = self.position if self.cutoff is None else min(self.cutoff, self.position)
        return {'facts': self.facts if self.cutoff is None else [f for f in self.facts if f['position'] <= cutoff], 'overflow': bisect_right(self.overflows, cutoff), 'position': cutoff}

    def at(self, position):
        view = object.__new__(Registry)
        view.__dict__ = {**self.__dict__, 'cutoff': position}
        return view

    def observe(self, event):
        if self.cutoff is not None:
            raise ValueError('A causal registry view is immutable')
        if event['position'] < self.position:
            raise ValueError('Incremental source positions cannot move backwards')
        self.position = event['position']
        for value in mentions(event):
            tail = event['text'][value['end']:value['end'] + 220]
            digest = DIGEST.search(tail) if value['revision'] else None
            binding = digest.group(1) if digest and any((s['type'] == 'tool_result' and s['start'] <= value['start'] and (s['end'] >= value['end'] + digest.end()) for s in annotate(event)['evidence_segments'])) else None
            key = (value['base'], value['revision'], value['namespace'], binding)
            if key in self.signatures:
                continue
            if len(self.facts) >= 4096:
                self.overflows.append(event['position'])
                continue
            fact = {**{k: value[k] for k in ('base', 'revision', 'namespace')}, 'digest': binding, 'position': event['position'], 'event_id': event['id'], 'available_at': event['available_at']}
            self.facts.append(fact)
            self.signatures.add(key)
            if binding:
                self.digest_facts.append(fact)
                self.bindings.setdefault((value['base'], value['namespace'], binding), []).append(fact)

    def event_assets(self, event):
        if self.cutoff is not None and event['position'] > self.cutoff:
            raise ValueError('Registry view cannot inspect future source')
        result = []
        for m in mentions(event):
            rev = m['revision']
            token = re.match('^\\s+([A-Za-z0-9]{5,64})\\b', event['text'][m['end']:])
            if rev is None and token:
                linked = [f for f in self.bindings.get((m['base'], m['namespace'], token.group(1)), []) if f['position'] <= event['position']]
                if linked:
                    rev = linked[0]['revision']
            result.append(self.identity(m['base'], rev, m['namespace'], event['position']))
        for fact in self.digest_facts:
            if fact['position'] <= event['position'] and re.search('(?<!\\w)' + re.escape(fact['digest']) + '(?!\\w)', event['text']):
                result.append(self.identity(fact['base'], fact['revision'], fact['namespace'], event['position']))
        return list({a['asset_id']: a for a in result}.values())
