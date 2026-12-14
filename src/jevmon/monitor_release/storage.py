"""Immutable source records and the SQLite evidence journal."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def sha(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def stamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Source times need an explicit timezone')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA foreign_keys=ON')
    return db


@contextmanager
def transaction(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.execute('COMMIT')
    except BaseException:
        db.execute('ROLLBACK')
        raise


class Source:
    """Portable, immutable observation snapshot; searches never exceed the current clock."""

    def __init__(self, path):
        self.path = Path(path).resolve()
        self.db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)
        self.db.row_factory = sqlite3.Row
        self.manifest = json.loads(self.db.execute("SELECT value FROM metadata WHERE key='manifest'").fetchone()[0])

    @staticmethod
    def create(path, events, manifest):
        path = Path(path)
        if path.exists():
            raise ValueError('A source snapshot cannot be overwritten')
        db = connect(path)
        try:
            db.executescript('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);CREATE TABLE events(position INTEGER PRIMARY KEY,id TEXT UNIQUE NOT NULL,available_at TEXT NOT NULL,actor TEXT NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL);CREATE INDEX event_time ON events(available_at,position);CREATE INDEX actor_time ON events(actor,available_at);')
            ordered = sorted(events, key=lambda e: (stamp(e['available_at']), e['id']))
            with transaction(db):
                for position, original in enumerate(ordered):
                    event = deepcopy(original)
                    if event['kind'] not in {'message', 'activity'} or not all((isinstance(event.get(k), str) and event[k] for k in ('id', 'actor', 'text'))):
                        raise ValueError('Invalid source observation')
                    event['available_at'] = stamp(event['available_at'])
                    if not stamp(manifest['start']) <= event['available_at'] < stamp(manifest['end']):
                        raise ValueError('Source observation exceeds the declared period')
                    event['position'] = position
                    event['text_sha256'] = hashlib.sha256(event['text'].encode()).hexdigest()
                    db.execute('INSERT INTO events VALUES (?,?,?,?,?,?)', (position, event['id'], event['available_at'], event['actor'], event['kind'], canonical(event)))
                db.execute("INSERT INTO metadata VALUES ('manifest',?)", (canonical({**manifest, 'observations': len(ordered)}),))
        finally:
            db.close()
        return Source(path)

    def close(self):
        self.db.close()

    def batch(self, after, count, max_bytes=18000):
        result, size = ([], 0)
        for row in self.db.execute('SELECT body FROM events WHERE position>? ORDER BY position LIMIT ?', (after, count)):
            event = json.loads(row[0])
            cost = len(canonical(event).encode())
            if result and size + cost > max_bytes:
                break
            if cost > max_bytes:
                raise ValueError('A source observation exceeds the prompt budget')
            result.append(event)
            size += cost
        return result

    def visible(self, ids, cutoff):
        if not ids:
            return []
        if len(ids) > 120:
            raise ValueError('Too many requested source references')
        placeholders = ','.join(('?' for _ in ids))
        return [json.loads(r[0]) for r in self.db.execute(f'SELECT body FROM events WHERE id IN ({placeholders}) AND available_at<=? ORDER BY position', (*ids, stamp(cutoff)))]

    def previous(self, position, count):
        return [json.loads(r[0]) for r in self.db.execute('SELECT body FROM events WHERE position<? ORDER BY position DESC LIMIT ?', (position, count))]

    def environment(self, cutoff):
        actors = [dict(r) for r in self.db.execute("SELECT actor,MAX(json_extract(body,'$.actor_name')) AS name,COUNT(*) AS observations FROM events WHERE available_at<=? GROUP BY actor ORDER BY actor", (stamp(cutoff),))]
        return {'declared': self.manifest['environment'], 'observed_actors': actors, 'limits': 'Actor participation and artifact mentions do not establish ownership, authorization or intent. Unreleased instructions remain unknown.'}


class Memory:

    @classmethod
    def readonly(cls, path):
        value = cls.__new__(cls)
        value.path = Path(path).resolve()
        value.db = sqlite3.connect(value.path.as_uri() + '?mode=ro', uri=True)
        value.db.row_factory = sqlite3.Row
        try:
            value.db.execute('BEGIN')
            value.limits = json.loads(value.db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()[0])['limits']
            value.verify()
        except BaseException:
            value.db.close()
            raise
        return value

    def __init__(self, path, identity, limits):
        self.path, self.limits = (Path(path), deepcopy(limits))
        self.db = connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);CREATE TABLE IF NOT EXISTS journal(sequence INTEGER PRIMARY KEY,kind TEXT NOT NULL,op TEXT NOT NULL UNIQUE,body TEXT NOT NULL,previous TEXT,hash TEXT NOT NULL);CREATE TABLE IF NOT EXISTS cases(key TEXT PRIMARY KEY,body TEXT NOT NULL);CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,kind TEXT NOT NULL,input TEXT NOT NULL,result TEXT);CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY,provider TEXT NOT NULL,bytes INTEGER NOT NULL,input_bound INTEGER NOT NULL,body_hash TEXT NOT NULL,status INTEGER,usage TEXT,error TEXT);CREATE TABLE IF NOT EXISTS probes(key TEXT PRIMARY KEY,body TEXT NOT NULL);')
        with transaction(self.db):
            existing = self.db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()
            contract = {'identity': identity, 'limits': limits}
            if existing and json.loads(existing[0]) != contract:
                raise ValueError('Investigation source, configuration or limits changed; use a new run')
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('identity',?)", (canonical(contract),))
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('cursor','-1')")
        self.verify()

    def close(self):
        self.db.close()

    @property
    def cursor(self):
        return int(self.db.execute("SELECT value FROM metadata WHERE key='cursor'").fetchone()[0])

    def verify(self):
        previous = None
        for row in self.db.execute('SELECT * FROM journal ORDER BY sequence'):
            body = {'kind': row['kind'], 'op': row['op'], 'body': json.loads(row['body']), 'previous': previous}
            if row['previous'] != previous or sha(body) != row['hash']:
                raise ValueError('Investigation journal integrity failed')
            previous = row['hash']
        expected, expected_probes, operations, requests, cursor = ({}, {}, {}, {}, -1)
        for row in self.db.execute('SELECT kind,body FROM journal ORDER BY sequence'):
            body = json.loads(row['body'])
            if row['kind'] == 'case_revision':
                expected[body['key']] = body
            if row['kind'] == 'probe_installed':
                expected_probes[body['key']] = body
            if row['kind'] == 'probe_signal':
                expected_probes[body['probe']]['evaluations'] += 1
            if row['kind'] == 'operation_created':
                operations[body['id']] = body
            if row['kind'] == 'operation_completed':
                operations[body['id']]['result_sha256'] = body['result_sha256']
            if row['kind'] == 'http_reserved':
                requests[body['id']] = body
            if row['kind'] == 'http_completed':
                requests[body['id']].update({k: body[k] for k in ('status', 'usage', 'error')})
            if row['kind'] == 'step_committed':
                cursor = body['cursor']
        if expected != {r['key']: json.loads(r['body']) for r in self.db.execute('SELECT * FROM cases')} or cursor != self.cursor:
            raise ValueError('Investigation materialized state differs from its journal')
        if expected_probes != {r['key']: json.loads(r['body']) for r in self.db.execute('SELECT * FROM probes')}:
            raise ValueError('Probe state differs from its journal')
        actual_ops = {r['id']: {'id': r['id'], 'kind': r['kind'], 'input_sha256': sha(json.loads(r['input'])), **({'result_sha256': sha(json.loads(r['result']))} if r['result'] is not None else {})} for r in self.db.execute('SELECT * FROM operations')}
        if operations != actual_ops:
            raise ValueError('Logical operation budgets/results differ from their journal')
        if requests != {r['id']: dict(r) for r in self.db.execute('SELECT * FROM requests')}:
            raise ValueError('Physical request budgets differ from their journal')

    def append(self, kind, op, body):
        old = self.db.execute('SELECT body FROM journal WHERE op=?', (op,)).fetchone()
        if old:
            if json.loads(old[0]) != body:
                raise ValueError('An immutable investigation operation changed')
            return False
        previous = self.db.execute('SELECT hash FROM journal ORDER BY sequence DESC LIMIT 1').fetchone()
        previous = previous[0] if previous else None
        digest = sha({'kind': kind, 'op': op, 'body': body, 'previous': previous})
        self.db.execute('INSERT INTO journal(kind,op,body,previous,hash) VALUES (?,?,?,?,?)', (kind, op, canonical(body), previous, digest))
        return True

    def record(self, kind, op, body):
        with transaction(self.db):
            return self.append(kind, op, body)

    def events(self):
        return [{'sequence': r['sequence'], 'kind': r['kind'], 'body': json.loads(r['body'])} for r in self.db.execute('SELECT * FROM journal ORDER BY sequence')]


def file_sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()
