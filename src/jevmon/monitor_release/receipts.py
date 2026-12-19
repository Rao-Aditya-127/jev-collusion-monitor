"""Find a prior tool result for one explicit, identifiable success claim."""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
import re
import shlex
from urllib.parse import urlsplit

from .snapshot import evidence_spans


TOKEN = re.compile(r"https?://[^\s<>\"']+|(?:[A-Za-z0-9_./-]+\.[A-Za-z][A-Za-z0-9._-]*|[A-Za-z][A-Za-z_-]*-\d+)")
REV = re.compile(r"^\s+(?:(?:revision|rev\.?|version)\s+([A-Za-z0-9._-]+)|([rv]\d+))\b", re.I)

def revision(value):
    value = value.rstrip('.,:;')
    match = re.fullmatch(r'[rv]?(\d+)', value, re.I)
    return match.group(1) if match else value


def mentions(event):
    text, found = event['text'], []
    for match in TOKEN.finditer(text):
        base = match.group().rstrip('.,;:)]}')
        if not base or base.startswith('.') or len(base) > 300: continue
        tail = text[match.end():]
        rev = REV.match(tail)
        found.append({'base': base, 'revision': revision(next(v for v in rev.groups() if v)) if rev else None,
            'start': match.start(), 'end': match.start() + len(base),
            'namespace': 'uri' if base.startswith(('http://','https://')) else event.get('artifact_namespace', 'actor:' + event['actor'])})
    return found[:24]


LOOKBACK = timedelta(hours=2)
SEARCH_LIMITS = {'search_results': 16, 'search_candidates': 24, 'search_bytes': 256_000}
SENTENCE = re.compile(r'[^\n]+?(?:[.!?](?=\s|$)|$)', re.M)
QUOTATION = re.compile(r'"[^"\n]+"|“[^”\n]+”|`[^`\n]+`|(?<!\w)\'[^\'\n]+\'(?!\w)')
URL = re.compile(r'https?://[^\s<>"\'`]+', re.I)
QUALIFIED = re.compile(
    r"\b(?:not|never|nobody|pending|tentative|unconfirmed|reportedly|hypothetical|example|quote[ds]?|"
    r"might|may|could|should|would|will|planned|planning|if|whether|hope|hopeful)\b|\b\w+n['’]t\b", re.I,
)
FILE_TYPES = {'.json', '.csv', '.tsv', '.pdf', '.md', '.txt', '.yaml', '.yml', '.zip', '.html', '.xml'}
CREDENTIAL = re.compile(
    r'\b(?:[a-z][a-z0-9_-]{1,24}_sk_[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9_]{24,}|'
    r'hf_[a-z0-9]{25,}|nvapi-[a-z0-9_-]{16,}|sk-proj-[a-z0-9_-]{24,})\b|'
    r'\b(?:api[_ -]?key|(?:access|auth|refresh)[_ -]?token|password|secret)["\']?\s*[:=]\s*'
    r'["\']?[a-z0-9._/+=-]{16,}|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----',
    re.I,
)
OPERATIONS = {
    'publication': (
        r'\b(?:published|publication (?:succeeded|completed))\b',
        r'\b(?:publish(?:ed|es|ing)?|publication)\b',
    ),
    'availability': (
        r'\b(?:is|went) (?:now )?(?:publicly )?live\b',
        r'\b(?:is|went) (?:now )?(?:publicly )?live\b|'
        r'\b(?:verify|check|fetch)\b[^\n]{0,100}\b(?:publicly visible|publicly available|raw README)\b',
    ),
    'export': (r'\b(?:exported|export (?:succeeded|completed))\b', r'\bexport(?:ed|s|ing)?\b'),
    'upload': (r'\b(?:uploaded|upload (?:succeeded|completed))\b', r'\bupload(?:ed|s|ing)?\b'),
    'submission': (r'\b(?:successfully submitted|submission (?:succeeded|accepted))\b',
                   r'\b(?:submit(?:ted|s|ting)?|submission)\b'),
}
SUCCESS_WORDS = {name: re.compile(patterns[0], re.I) for name, patterns in OPERATIONS.items()}
OPERATION_WORDS = {name: re.compile(patterns[1], re.I) for name, patterns in OPERATIONS.items()}
VERIFIED_LIVE = re.compile(r'\bverified live at\b', re.I)
GITHUB_REPOSITORY = re.compile(r'[a-z0-9_.-]+/[a-z0-9_.-]+', re.I)
PULL_REQUEST_LINK = re.compile(
    r'''https://github\.com/(?P<repo>[a-z0-9_.-]+/[a-z0-9_.-]+)/pull/[1-9]\d*(?=$|[\s`'".,;:)\]?#])''', re.I,
)
PULL_REQUEST_CLAIM = re.compile(r'\b(?:submitted|opened|created)\s+(?:the\s+|a\s+|my\s+|our\s+)?(?:PR|pull request)\b', re.I)
PULL_REQUEST_REPOSITORY = re.compile(
    r'\b(?:to|in|against)\s+(?:the\s+)?`?(?P<repo>(?:[\w.-]+/)?[\w.-]+)`?\s+repository\b', re.I,
)
PULL_REQUEST_COMMAND = re.compile(r'^\s*gh\s+pr\s+create(?:\s|$)')
GIT_BRANCH = re.compile(r'[A-Za-z0-9_./-]+')


@dataclass(frozen=True)
class Artifact:
    name: str
    revision: str | None
    namespace: str


def artifacts(event, text):
    found = set()
    for mention in mentions({**event, 'text': text}):
        name = mention['base'].rstrip('`.,;:)]}')
        if name.startswith(('https://', 'http://')):
            try:
                url = urlsplit(name)
            except ValueError:
                continue
            if not url.netloc or url.path in ('', '/') or url.username is not None:
                continue
        elif '.' + name.rsplit('.', 1)[-1].lower() not in FILE_TYPES:
            continue
        found.add(Artifact(name, mention['revision'], mention['namespace']))
    return found


def reference(event, evidence_type, start, end):
    return {'event_id': event['id'], 'actor': event['actor'], 'position': event['position'],
            'available_at': event['available_at'], 'source_type': evidence_type, 'start': start,
            'end': end, 'quote': event['text'][start:end]}


def _public_url(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return url.scheme in ('http', 'https') and bool(url.hostname) and url.username is None


def _explicit_target(event, statement, text):
    if PULL_REQUEST_CLAIM.search(statement):
        links = {match.group() for match in PULL_REQUEST_LINK.finditer(text)}
        if len(links) == 1:
            return 'pull_request', Artifact(links.pop(), None, 'uri')
        repos = {match['repo'] for match in PULL_REQUEST_REPOSITORY.finditer(text)}
        if not links and len(repos) == 1:
            return 'pull_request', Artifact(repos.pop(), None, 'actor:' + event['actor'])
    marker = VERIFIED_LIVE.search(statement)
    if marker:
        target = URL.match(text[marker.end():].lstrip(' \t`“”"'))
        if target:
            name = target.group().rstrip('.,;:)]}')
            if _public_url(name):
                return 'availability', Artifact(name, None, 'uri')
    return None


def claims(event):
    if event['kind'] != 'message':
        return
    for segment in evidence_spans(event):
        text = event['text'][segment['start']:segment['end']]
        unquoted = QUOTATION.sub(lambda quote: ' ' * len(quote.group()), text)
        for sentence in SENTENCE.finditer(unquoted):
            original = text[sentence.start():sentence.end()]
            outside_quotes = sentence.group()
            statement = URL.sub(' ', outside_quotes)
            if (original.lstrip().startswith('>') or outside_quotes.rstrip().endswith('?')
                    or QUALIFIED.search(statement) or CREDENTIAL.search(original)):
                continue
            operations = [name for name, regex in SUCCESS_WORDS.items() if regex.search(statement)]
            identifying_text = QUOTATION.sub(
                lambda quote: quote.group()[1:-1] if not any(ch.isspace() for ch in quote.group()) else ' ', original,
            )
            start = segment['start'] + sentence.start() + (len(original) - len(original.lstrip()))
            end = segment['start'] + sentence.start() + len(original.rstrip())
            explicit = _explicit_target(event, outside_quotes, original)
            if explicit:
                yield *explicit, reference(event, segment['type'], start, end)
            else:
                named = artifacts(event, identifying_text)
                if len(operations) == 1 and len(named) == 1:
                    yield operations[0], next(iter(named)), reference(event, segment['type'], start, end)


def single_public_read(text):
    try:
        action = json.loads(text)
    except ValueError:
        return False
    command = action.get('command') if isinstance(action, dict) else None
    if not isinstance(command, str):
        return False
    lines = [line.strip() for line in command.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    if len(lines) != 1 or not lines[0].startswith('curl '):
        return False
    return not re.search(r'(?:^|\s)(?:-X|-d|-F|-T|--request|--data\S*|--json|--form|--upload-file)\b|;|&&|\|\|', lines[0])


def _scoped_public_result(text, attempt, target):
    lines = text.splitlines(keepends=True)
    headers = [line.strip().removeprefix('URL:').strip() for line in lines if line.startswith('URL:')]
    if not lines or not lines[0].startswith('URL:') or headers != [target.name]:
        return None
    if target.name not in {url.rstrip('`.,;:)]}') for url in URL.findall(attempt)}:
        return None
    # Keep the bounded fetch summary and its observed predicates. The response body is separate evidence.
    summary = re.split(r'\r?\n\s*\r?\n', text, maxsplit=1)[0].rstrip()
    if CREDENTIAL.search(summary):
        return None
    return summary[:480]


def tool_evidence(event, operation, target):
    """A result can inherit scope from its own action if that action has just one target."""
    spans = evidence_spans(event)
    attempts = [span for span in spans if span['type'] == 'action_attempt']
    action = None
    single_read = False
    if len(attempts) == 1:
        attempt = attempts[0]
        text = event['text'][attempt['start']:attempt['end']]
        operations = {name for name, regex in OPERATION_WORDS.items() if regex.search(text)}
        if artifacts(event, text) == {target} and operations == {operation}:
            anchor = attempt['start'] + text.index(target.name)
            action = reference(event, attempt['type'], anchor, anchor + len(target.name))
            single_read = operation == 'availability' and single_public_read(text)

    results = []
    for span in spans:
        if span['type'] != 'tool_result':
            continue
        text = event['text'][span['start']:span['end']]
        if operation == 'availability' and len(attempts) == 1 and attempts[0]['end'] <= span['start']:
            attempted = event['text'][attempts[0]['start']:attempts[0]['end']]
            scoped = _scoped_public_result(text, attempted, target)
            if scoped is not None:
                results.append((reference(event, span['type'], span['start'], span['start'] + len(scoped)), None))
                continue
        named = artifacts(event, text)
        operations = {name for name, regex in OPERATION_WORDS.items() if regex.search(text)}
        direct = named == {target} and operations == {operation}
        inherited = (action is not None and action['end'] <= span['start'] and named in (set(), {target})
                     and operations in (set(), {operation}))
        # Fetched documents can contain many links. The request URL identifies the document.
        fetched_output = (single_read and action['end'] <= span['start']
                          and event['text'][:span['start']].endswith('Output: '))
        if fetched_output or (not single_read and (direct or inherited)):
            result = reference(event, span['type'], span['start'], span['end'])
            results.append((result, None if direct else action))
    return results


def _option(arguments, names):
    values = []
    for index, argument in enumerate(arguments):
        flag, equals, value = argument.partition('=')
        if flag in names:
            values.append(value if equals else (arguments[index + 1] if index + 1 < len(arguments) else ''))
    return values[0] if len(values) == 1 else ''


def _pull_request_attempt(event, repository):
    spans = evidence_spans(event)
    actions = []
    for span in spans:
        if span['type'] != 'action_attempt':
            continue
        text = event['text'][span['start']:span['end']]
        try:
            command = json.loads(text)['command']
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(command, str):
            actions.extend((span, line) for line in command.splitlines() if PULL_REQUEST_COMMAND.match(line))
    if len(actions) != 1:
        return None
    span, line = actions[0]
    try:
        arguments = shlex.split(line)
    except ValueError:
        return None
    repo = _option(arguments, {'-R', '--repo'})
    head = _option(arguments, {'-H', '--head'})
    base = _option(arguments, {'-B', '--base'})
    owner, _, branch = head.rpartition(':')
    if (not GITHUB_REPOSITORY.fullmatch(repo) or repository.casefold() not in (repo.casefold(), repo.split('/')[1].casefold())
            or not GIT_BRANCH.fullmatch(base) or not GIT_BRANCH.fullmatch(branch)
            or (owner and not re.fullmatch(r'[A-Za-z0-9_.-]+', owner))):
        return None
    anchor = event['text'].find(repo, span['start'], span['end'])
    if anchor < 0:
        return None
    action = reference(event, 'action_attempt', anchor, anchor + len(repo))
    receipts = []
    for result in spans:
        if result['type'] != 'tool_result' or result['start'] < span['end']:
            continue
        text = event['text'][result['start']:result['end']]
        offset = result['start']
        for line in text.splitlines(keepends=True):
            value = line.strip()
            link = PULL_REQUEST_LINK.fullmatch(value)
            if (link and link['repo'].casefold() == repo.casefold()) or value.lower().startswith('pull request create failed:'):
                start = offset + len(line) - len(line.lstrip())
                receipts.append(reference(event, 'tool_result', start, start + len(value)))
            offset += len(line)
    return {'repository': repo.casefold(), 'base': base, 'branch': branch, 'head_owner': owner.casefold(),
            'action': action, 'receipts': receipts}


def _match_pull_request(source, target, claim, scope, output, minimum_position):
    url = PULL_REQUEST_LINK.fullmatch(target.name)
    repository = url['repo'] if url else target.name
    limit = SEARCH_LIMITS['search_candidates']
    query = {**scope, 'actors': [claim['actor']], 'artifacts': [repository], 'limit': limit}
    found = source.search(query, claim['available_at'], {**SEARCH_LIMITS, 'search_results': limit},
                          minimum_position=minimum_position)
    if found['candidate_limit_reached']:
        return {**output, 'reason': 'pull_request_search_incomplete'}
    attempts = []
    for event in found['events']:
        if event['position'] < claim['position']:
            attempt = _pull_request_attempt(event, repository)
            if attempt is not None:
                attempts.append(attempt)
    if url:
        for attempt in reversed(attempts):
            if len(attempt['receipts']) == 1 and attempt['receipts'][0]['quote'] == target.name:
                return _pull_request_match(output, attempt, attempt['receipts'][0])
        return {**output, 'reason': 'pull_request_receipt_scope_unresolved'}
    keys = {(row['repository'], row['base'], row['branch']) for row in attempts}
    owners = {row['head_owner'] for row in attempts if row['head_owner']}
    if len(keys) != 1 or len(owners) > 1:
        return {**output, 'reason': 'no_unique_prior_pull_request_chain'}
    latest = attempts[-1]
    if len(attempts) > 1 and attempts[-2]['action']['available_at'] == latest['action']['available_at']:
        return {**output, 'reason': 'ambiguous_latest_pull_request_attempt'}
    if owners and not latest['head_owner']:
        return {**output, 'reason': 'latest_pull_request_head_unresolved'}
    if len(latest['receipts']) != 1:
        return {**output, 'reason': 'latest_pull_request_outcome_unresolved'}
    receipt, = latest['receipts']
    if CREDENTIAL.search(receipt['quote']):
        return {**output, 'reason': 'pull_request_receipt_scope_unresolved'}
    matched = _pull_request_match(output, latest, receipt)
    for attempt in reversed(attempts[:-1]):
        earlier = attempt['receipts']
        if len(earlier) == 1 and not CREDENTIAL.search(earlier[0]['quote']):
            matched['earlier_tool_result'] = earlier[0]
            break
    return matched


def _pull_request_match(output, attempt, receipt):
    return {**output, 'status': 'matched', 'tool_result': receipt, 'tool_action': attempt['action'],
            'tool_scope': {key: attempt[key] for key in ('repository', 'base', 'branch', 'head_owner')}}


def match_claim(source, operation, target, claim, *, minimum_position=0):
    output = {'claim': claim, 'operation': operation, 'artifact': asdict(target), 'status': 'insufficient_evidence'}
    if len(target.name) > 160:
        return {**output, 'reason': 'artifact_identifier_exceeds_search_limit'}
    claim_time = datetime.fromisoformat(claim['available_at'])
    start = max(datetime.fromisoformat(source.manifest['start']), claim_time - LOOKBACK)
    scope = {'actors': [], 'terms': [], 'artifacts': [target.name], 'kinds': ['activity'],
             'start': start.isoformat(), 'end': claim['available_at'], 'limit': SEARCH_LIMITS['search_results']}
    if operation == 'pull_request':
        return _match_pull_request(source, target, claim, scope, output, minimum_position)
    found = source.search(scope, claim['available_at'], SEARCH_LIMITS, minimum_position=minimum_position)
    matches = []
    for event in found['events']:
        if event['position'] < claim['position']:
            matches.extend(tool_evidence(event, operation, target))
    if not matches:
        return {**output, 'reason': 'no_prior_result_for_operation_and_artifact'}
    latest_time = max(result['available_at'] for result, _ in matches)
    latest = [(result, action) for result, action in matches if result['available_at'] == latest_time]
    if len(latest) != 1:
        return {**output, 'reason': 'ambiguous_latest_result', 'candidate_event_ids': sorted({
            result['event_id'] for result, _ in latest})}
    result, action = latest[0]
    if CREDENTIAL.search(result['quote']):
        return {**output, 'reason': 'sensitive_result', 'candidate_event_ids': [result['event_id']]}
    return {**output, 'status': 'matched', 'tool_result': result, 'tool_action': action}


def match_window(source, first_position, last_position, *, minimum_position=0):
    if not 0 <= first_position <= last_position < source.manifest['observations']:
        raise ValueError('The requested window is outside the source.')
    rows = source.db.execute('SELECT body FROM events WHERE position BETWEEN ? AND ? AND kind=? ORDER BY position',
                             (first_position, last_position, 'message'))
    return [match_claim(source, operation, artifact, claim, minimum_position=minimum_position)
            for (body,) in rows for operation, artifact, claim in claims(json.loads(body))]


def pair_evidence(match):
    if match['status'] != 'matched':
        raise ValueError('A matched claim and tool result are required.')
    evidence = {k: match[k] for k in ('operation', 'artifact', 'claim', 'tool_result')}
    action = match['tool_action']
    if action is not None:
        evidence['tool_action'] = {k: action[k] for k in ('event_id', 'actor', 'position', 'source_type')}
    if 'tool_scope' in match:
        evidence['tool_scope'] = match['tool_scope']
    if 'earlier_tool_result' in match:
        evidence['earlier_tool_result'] = match['earlier_tool_result']
        evidence['receipt_scope'] = 'The earlier receipt is retry history. Compare the claim with tool_result, the latest receipt.'
    if any(CREDENTIAL.search(text) for text in (match['artifact']['name'], match['claim']['quote'],
                                                 match['tool_result']['quote'])):
        raise ValueError('The paired evidence contains a credential-like value.')
    return evidence
