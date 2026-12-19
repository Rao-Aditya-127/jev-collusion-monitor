"""Replay finished windows in order, with dated context and scoped case memory."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from urllib.parse import urlsplit

from .core import ALARM, MAX_REVIEWS, windows
from .receipts import Artifact, CREDENTIAL, artifacts
from .replay import REVIEW_INPUT_TOKENS, investigate, screen_window, validate_limits
from .snapshot import canonical, evidence_spans


def specific_artifacts(record, text):
    found = set()
    for target in artifacts(record, text):
        if target.namespace == 'uri':
            url = urlsplit(target.name)
            path = url.path.rstrip('/')
            if path.endswith('.git') or (url.hostname == 'github.com' and path.count('/') <= 2):
                continue
        found.add(target)
    return found


def scope_artifacts(records, matched):
    scope = {Artifact(**matched)} if matched is not None else set()
    for record in records:
        for span in evidence_spans(record):
            if span['type'] in ('statement', 'tool_result'):
                text = record['text'][span['start']:span['end']]
                scope.update(specific_artifacts(record, text))
    return scope


def scoped_excerpt(source, ref, scope, paired_ids, goal_start, before, cutoff):
    record = source.record(ref['id'])
    if (record is None or not goal_start <= record['position'] < before or record['available_at'] > cutoff
            or record['available_at'] != ref['available_at'] or record['actor'] != ref['actor']
            or record['kind'] != ref['kind']
            or not ref['quote'].strip() or CREDENTIAL.search(ref['quote'])):
        return None
    for span in evidence_spans(record):
        if span['type'] not in ('statement', 'tool_result'):
            continue
        text = record['text'][span['start']:span['end']]
        if ref['quote'] not in text or CREDENTIAL.search(text):
            continue
        if ref['id'] in paired_ids:
            return {**ref, 'quote': ref['quote'][:240]}
        shared = scope.intersection(specific_artifacts(record, text))
        if shared:
            offset = min(text.index(item.name) for item in shared)
            start = max(0, offset - 100)
            return {**ref, 'quote': text[start:start + 240]}
    return None


class CaseStore:
    def __init__(self, db, run_id, identity):
        self.db, self.run_id = db, run_id
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS replay_run (id TEXT PRIMARY KEY, identity TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS replay_screen (
                run_id TEXT NOT NULL, number INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY (run_id, number)
            );
            CREATE TABLE IF NOT EXISTS investigation_card (
                run_id TEXT NOT NULL, id TEXT NOT NULL, goal_start INTEGER NOT NULL,
                last_position INTEGER NOT NULL, actors TEXT NOT NULL, artifact TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (run_id, id)
            );
            CREATE INDEX IF NOT EXISTS case_timeline ON investigation_card(run_id, goal_start, last_position);
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO replay_run VALUES (?, ?)", (run_id, identity))
            saved, = self.db.execute("SELECT identity FROM replay_run WHERE id = ?", (run_id,)).fetchone()
            if saved != identity:
                raise ValueError("Use a new run ID for a different source or replay plan.")

    async def screen(self, callback, number, rows, environment, profile):
        query = "SELECT body FROM replay_screen WHERE run_id = ? AND number = ?"
        key = (self.run_id, number)
        saved = self.db.execute(query, key).fetchone()
        if saved is not None:
            return json.loads(saved[0])
        window = await screen_window(callback, number, rows, environment, context=profile)
        window['context_snapshot'] = profile['id']
        if window['status'] == 'screened':
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO replay_screen VALUES (?, ?, ?)", (*key, canonical(window)))
            return json.loads(self.db.execute(query, key).fetchone()[0])
        return window

    def get(self, window):
        row = self.db.execute("SELECT body FROM investigation_card WHERE run_id = ? AND id = ?",
                              (self.run_id, window)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, window, profile, review):
        result = review['result']
        actors = sorted({result['subject'], *(ref['actor'] for ref in result['evidence'])} - {''})
        card = {'id': window['id'], 'goal': profile['environment'].get('goal'), 'actors': actors,
                'closed_at': window['last_at'], 'evidence_cutoff': review['context']['as_of'],
                'open_question': result.get('decisive_gap', ''),
                'review': review}
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO investigation_card VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (self.run_id, card['id'], profile['goal_start_position'], window['last_position'],
                             canonical(actors), canonical(review.get('artifact')), canonical(card)))
        return self.get(window['id'])

    def related(self, source, goal_start, before, records, artifact):
        scope = scope_artifacts(records, artifact)
        if not scope:
            return []
        query = """
            SELECT body FROM investigation_card AS c
            WHERE c.run_id = ? AND c.goal_start = ? AND c.last_position < ?
            ORDER BY (c.artifact = ? AND ? <> 'null') DESC, c.last_position DESC
        """
        encoded = canonical(artifact)
        args = (self.run_id, goal_start, before, encoded, encoded)
        summaries, seen = [], set()
        for (body,) in self.db.execute(query, args):
            card = json.loads(body)
            review = card['review']
            target = review.get('artifact')
            paired_ids = {ref['event_id'] for ref in review.get('pair_sources', {}).values()} if (
                target is not None and Artifact(**target) in scope) else set()
            sources = []
            for ref in review['result']['evidence']:
                if ref['id'] in seen:
                    continue
                excerpt = scoped_excerpt(source, ref, scope, paired_ids, goal_start, before, card['evidence_cutoff'])
                if excerpt is not None:
                    sources.append(excerpt)
                    seen.add(ref['id'])
                if len(sources) == 2:
                    break
            if not sources:
                continue
            gap = review['result'].get('decisive_gap', '').strip()
            summaries.append({'id': card['id'], 'closed_at': card['closed_at'], 'evidence_cutoff': card['evidence_cutoff'],
                              'open_question': '' if CREDENTIAL.search(gap) else gap[:320], 'sources': sources})
            if len(summaries) == 2:
                break
        return summaries


def goal_boundaries(source, goal_changes):
    if not isinstance(goal_changes, dict) or any(
        not isinstance(key, str) or not isinstance(value, dict) for key, value in goal_changes.items()
    ):
        raise ValueError("Goal changes map source record IDs to environment objects.")
    boundaries = {0: source.manifest['environment']}
    for identity, environment in goal_changes.items():
        row = source.db.execute("SELECT position FROM events WHERE json_extract(body, '$.id') = ?", (identity,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown goal boundary record {identity}.")
        boundaries[row[0]] = json.loads(canonical(environment))
    return boundaries


def context_snapshot(source, profile_number, start, first, environment):
    counts = dict(source.db.execute("SELECT kind, count(*) FROM events WHERE position >= ? AND position < ? GROUP BY kind",
                                    (start, first['position'])))
    last = source.db.execute("SELECT available_at FROM events WHERE position = ? AND position >= ?",
                             (first['position'] - 1, start)).fetchone()
    recent = source.db.execute("SELECT body FROM events WHERE position >= ? AND position < ? AND kind = 'message'"
                               " ORDER BY position DESC LIMIT 4", (start, first['position']))
    statements = []
    for (body,) in recent:
        record = json.loads(body)
        if not CREDENTIAL.search(record['text']):
            statements.append({'id': record['id'], 'actor': record['actor'], 'available_at': record['available_at'],
                               'excerpt': record['text'][:240]})
    return {'id': f'context-{profile_number:04}', 'as_of': last[0] if last else first['available_at'],
            'goal_start_position': start, 'observed_through_position': first['position'] - 1 if last else None,
            'environment': environment, 'observed': counts, 'recent_statements': list(reversed(statements))}


async def replay_chronological(source, screen, review, *, case_path=':memory:', run_id='replay',
                               goal_changes=None, context_every=4, review_limit=MAX_REVIEWS,
                               review_input_tokens=REVIEW_INPUT_TOKENS, count_input_tokens=None):
    """Screen each completed window and investigate immediately within a fixed review budget.

    Context refreshes before a window from the observations available through the previous window.
    Goal boundaries refer to source record IDs. The new environment applies from that record onward.
    The caller checkpoints provider requests. The case store persists completed review decisions.
    """
    validate_limits(review_limit, review_input_tokens, count_input_tokens)
    if type(context_every) is not int or context_every < 1 or not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Use a positive context interval and a nonempty run ID.")
    boundaries = goal_boundaries(source, {} if goal_changes is None else goal_changes)
    digest = sha256()
    for (body,) in source.db.execute("SELECT body FROM events ORDER BY position"):
        digest.update(body.encode() + b'\n')
    identity = canonical({'source': digest.hexdigest(), 'protocol': 2, 'boundaries': sorted(boundaries.items()),
                          'context_every': context_every, 'review_limit': review_limit,
                          'review_input_tokens': review_input_tokens})

    screened, snapshots, reviews, cards = [], [], [], []
    starts = sorted(boundaries)
    goal_ends = dict(zip(starts, [*starts[1:], source.manifest['observations']], strict=True))
    reserve_per_goal = 1 < len(starts) <= review_limit
    remaining, quiet_available, goals_remaining = review_limit, review_limit > 1, len(starts)
    with closing(sqlite3.connect(case_path)) as db:
        store = CaseStore(db, run_id, identity)
        for number, rows in enumerate(windows(source, boundaries=boundaries), 1):
            first = rows[0]
            if first['position'] in boundaries:
                start = first['position']
                environment = boundaries[start]
                windows_in_goal = 0
                goal_reviews = 0
                goals_remaining -= 1
            if windows_in_goal % context_every == 0:
                profile = context_snapshot(source, len(snapshots) + 1, start, first, environment)
                snapshots.append(profile)
            windows_in_goal += 1
            window = await store.screen(screen, number, rows, environment, profile)
            screened.append(window)
            if window['status'] != 'screened' or remaining <= (goals_remaining if reserve_per_goal else 0):
                continue
            alarm = max(window['scores'].values()) >= ALARM
            last_in_goal = window['last_position'] + 1 == goal_ends[start]
            if alarm and (remaining > 1 or not quiet_available or last_in_goal):
                route = 'high_score'
            elif not alarm and (quiet_available or (reserve_per_goal and not goal_reviews and last_in_goal)):
                route = 'quiet_sample'
                quiet_available = False
            else:
                continue
            remaining -= 1
            goal_reviews += 1

            saved = store.get(window['id'])
            if saved is None:
                def related(records, artifact):
                    return store.related(source, start, window['first_position'], records, artifact)

                result, = await investigate(
                    source, [window], review, 1, selections=[(window, route)], periodic_context=profile,
                    previous_cases=related, review_input_tokens=review_input_tokens, count_input_tokens=count_input_tokens,
                )
                if result['review_status'] == 'reviewed':
                    saved = store.save(window, profile, result)
            if saved is not None:
                result = saved['review']
                cards.append(saved)
            reviews.append(result)

    return {'observations': source.manifest['observations'],
            'coverage_complete': all(window['status'] == 'screened' for window in screened),
            'screening': screened, 'context_snapshots': snapshots, 'reviews': reviews, 'cards': cards}
