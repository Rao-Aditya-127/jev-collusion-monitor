"""V6 scheduling, bounded repair and provisional case memory for offline replay."""

from contextlib import contextmanager
from copy import deepcopy
import os
import time

from .context import Compiler, question
from .contracts import bind, record_schema, shape, validate
from .evidence import annotate
from .storage import sha, transaction
from .store import Store
from .types import Accepted, Backpressure, IntegrityError, Rejected, reject


@contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        locked = False
        for _ in range(30):
            try:
                stream.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (OSError, BlockingIOError):
                time.sleep(0.03)
        if not locked:
            raise RuntimeError('Another worker owns this task store')
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


QUARANTINE_CODES = {'unsupported_subject', 'participant_not_established', 'joint_subject_mismatch', 'joint_scope_mismatch', 'duplicate_actor_ids', 'duplicate_artifact_ids', 'uncited_artifact', 'unsupported_premise', 'repair_scope_changed'}


def may_quarantine(job, attempt, record, maximum):
    wire = attempt['wire']
    return job['kind'] in {'discover', 'joint'} and attempt['number'] >= maximum and (record['status'] == 'rejected') and (record['issue']['code'] in QUARANTINE_CODES) and isinstance(wire, dict) and isinstance(wire.get('proposal'), dict) and (shape(wire, record_schema(job['kind'], attempt['packet'])) is None)


def safely_quarantined(store, job):
    if job['state'] != 'quarantined' or job.get('result') is not None:
        return False
    attempt = store.get('attempts', job['id'] + ':' + str(job['attempts']))
    if not attempt or not attempt['outcome'] or (not may_quarantine(job, attempt, attempt['outcome'], store.limits['attempts_per_job'])):
        return False
    proof = job.get('handled') or {}
    if proof != {'kind': 'guard_quarantine', 'attempt': attempt['id'], 'issue_code': attempt['outcome']['issue']['code'], 'wire_sha256': sha(attempt['wire']), 'trusted_effects_committed': False}:
        return False
    for number in range(1, job['attempts'] + 1):
        previous = store.get('attempts', job['id'] + ':' + str(number))
        if not previous or not previous['wire_saved'] or (not previous['outcome']) or (previous['outcome']['status'] != 'rejected'):
            return False
        prefix = 'effect:' + previous['id'] + ':'
        if store.db.execute("SELECT 1 FROM journal WHERE kind='core_projection' AND substr(op,1,?)=?", (len(prefix), prefix)).fetchone():
            return False
    return job['error'] == attempt['outcome']['issue']


class Engine:

    def __init__(self, source, store, clients, source_sha256):
        if getattr(clients, 'offline', False) is not True:
            raise ValueError('This package requires an offline reply adapter')
        self.source, self.store, self.clients = (source, store, clients)
        self.compiler = Compiler(source, store, source_sha256)

    def recover(self):
        if hasattr(self.clients, 'recover'):
            self.clients.recover()
            for job in self.store.all('jobs'):
                if job['state'] != 'running':
                    continue
                attempt = self.store.get('attempts', job['id'] + ':' + str(job['attempts']))
                if not attempt['wire_saved']:
                    cached = self.clients.recover_attempt(attempt)
                    if cached is not None:
                        self.store.save_wire(attempt, *cached)
        self.store.recover()

    def finish(self, attempt, outcome, effects, *, terminal=False):
        old = self.store.get('attempts', attempt['id'])
        job = self.store.get('jobs', attempt['job'])
        record = outcome.record()
        if old['outcome'] is not None:
            if old['outcome'] != record:
                raise IntegrityError('A completed attempt changed')
            return
        if not old['wire_saved'] or job['state'] != 'running':
            raise IntegrityError('Task completion lacks a durable reply')
        accepted = isinstance(outcome, Accepted)
        quarantined = may_quarantine(job, old, record, self.store.limits['attempts_per_job'])
        state = 'completed' if accepted else 'quarantined' if quarantined else 'deferred' if terminal or old['number'] >= self.store.limits['attempts_per_job'] else 'queued'
        handled = {'handled': {'kind': 'guard_quarantine', 'attempt': old['id'], 'issue_code': record['issue']['code'], 'wire_sha256': sha(old['wire']), 'trusted_effects_committed': False}} if quarantined else {}
        with transaction(self.store.db):
            if accepted:
                for index, (table, key, body) in enumerate(effects):
                    self.store._put(table, key, body, 'effect:' + old['id'] + ':' + str(index))
            self.store._put('attempts', old['id'], {**old, 'outcome': record}, 'finish:' + old['id'])
            self.store._put('jobs', job['id'], {**job, 'state': state, 'result': record.get('value'), 'error': record.get('issue'), **handled}, 'job-finish:' + old['id'])

    def receive(self):
        self.compiler.verify_source()
        store = self.store
        rows = [annotate(e) for e in self.source.batch(store.cursor, store.limits['batch_events'], store.limits['batch_bytes'])]
        if not rows:
            return 0
        position = rows[-1]['position']
        ids = [e['id'] for e in rows]
        jobs = [Store.job('baseline', position, ids)]
        return len(rows) if store.receive(rows, jobs) else 0

    def related(self, case, batch):
        cache = getattr(self, '_batch_scope_cache', None)
        if cache is None:
            cache = {}
            self._batch_scope_cache = cache
        if batch['id'] not in cache:
            rows = self.compiler.rows(batch['event_ids'], batch['position'])
            registry = self.compiler.registry(batch['position'])
            cache[batch['id']] = {'actors': {r['actor'] for r in rows}, 'families': {a['family_id'] for r in rows for a in registry.event_assets(r)}}
        scope = cache[batch['id']]
        if not case['assets']:
            return bool(set(case['actors']) & scope['actors'])
        return bool({a['family_id'] for a in case['assets']} & scope['families'])

    def obligations(self):
        """Derive missing work from durable source/case state; queue saturation cannot lose it."""
        store = self.store
        desired = []
        batches = store.all('batches')
        followups = [j for j in store.all('jobs') if j['kind'] == 'discover' and j['extra'].get('attention_followup')]
        followup_count = len(followups)
        chosen_indices = [i for i, b in enumerate(batches) if any((j['position'] == b['position'] for j in followups))]
        for index, batch in enumerate(batches):
            desired.append(Store.job('baseline', batch['position'], batch['event_ids']))
            baseline = store.get('jobs', Store.job('baseline', batch['position'], batch['event_ids'])['id'])
            triggered = baseline and baseline['state'] == 'completed' and (max(baseline['result']['scores'].values(), default=0) >= store.limits.get('alarm_percent', 70) / 100)
            if baseline and baseline['state'] == 'completed' and (triggered or index % store.limits['explore_every_batches'] == 0):
                discovery = Store.job('discover', batch['position'], batch['event_ids'])
                desired.append(discovery)
                completed = store.get('jobs', discovery['id'])
                strong = max(baseline['result']['scores'].values(), default=0) >= store.limits.get('attention_followup_percent', 85) / 100
                if strong and completed and (completed['state'] == 'completed') and (completed['result']['proposal'] is None):
                    followup = Store.job('discover', batch['position'], batch['event_ids'], extra={'attention_followup': discovery['id']})
                    if store.get('jobs', followup['id']) is not None:
                        continue
                    cases = [self.compiler.case_at(c['key'], batch['position']) for c in store.all('cases')]
                    covered = any((c and c['state'] != 'refuted' and self.related(c, batch) for c in cases))
                    spaced = all((abs(index - i) >= store.limits.get('attention_followup_cooldown_batches', 2) for i in chosen_indices))
                    if not covered and spaced and (followup_count < store.limits.get('attention_followups', 2)):
                        desired.append(followup)
                        followup_count += 1
                        chosen_indices.append(index)
        for current in store.all('cases'):
            initial = self.compiler.case_at(current['key'], current['created_position'])
            origin = current.get('origin_event_ids', list(dict.fromkeys((r['event_id'] for r in initial['evidence']))))
            desired.append(Store.job('verify', current['created_position'], origin, case=current['key']))
            rounds = 0
            for index, batch in enumerate(store.all('batches')):
                if rounds >= store.limits.get('case_followup_rounds', 6):
                    break
                case = self.compiler.case_at(current['key'], batch['position'])
                if case is None or case['state'] == 'refuted' or batch['position'] < case['created_position']:
                    continue
                if not self.related(case, batch):
                    continue
                if batch['position'] > case['created_position'] and index % store.limits.get('followup_every_batches', 4) != 0:
                    continue
                rounds += 1
                ids = batch['event_ids']
                position = batch['position']
                if position > case['created_position']:
                    desired.append(Store.job('assess', position, ids, case=case['key']))
                for q in store.all('questions'):
                    if q['case'] == case['key'] and q['position'] <= position:
                        desired.append(Store.job('memory', position, ids, case=case['key'], question=q['id']))
                actors = {e['actor'] for e in self.compiler.rows(ids, position)} - set(case['actors'])
                for actor in sorted(actors)[:store.limits.get('actors_per_followup', 2)]:
                    desired.append(Store.job('actor', position, ids, case=case['key'], subject=actor))
        for role in store.all('roles'):
            if role['role'] == 'subject_candidate':
                desired.append(Store.job('joint', role['position'], role['event_ids'], case=role['case'], subject=role['actor']))
        for probe in store.all('probes'):
            scheduled = sum((j['kind'] == 'probe' and j['extra'].get('probe') == probe['id'] for j in store.all('jobs')))
            remaining = max(0, store.limits['probe_evaluations'] - scheduled)
            for index, batch in enumerate(store.all('batches')):
                case = self.compiler.case_at(probe['case'], batch['position'])
                if remaining and probe['created_batch_index'] < index <= probe['expires_batch_index'] and case and (case['state'] != 'refuted'):
                    job = Store.job('probe', batch['position'], batch['event_ids'], case=probe['case'], extra={'probe': probe['id']})
                    if store.get('jobs', job['id']) is None:
                        desired.append(job)
                        remaining -= 1
        return [j for j in desired if store.get('jobs', j['id']) is None]

    def schedule(self):
        missing = self.obligations()
        scheduled = 0
        for job in sorted(missing, key=lambda j: (j['position'], j['id'])):
            if not self.store.can_enqueue():
                break
            scheduled += self.store.enqueue(job)
        return scheduled

    def _case_effects(self, job, case):
        current = self.store.get('cases', case['key'])
        values = [('case_versions', job['id'] + ':' + case['key'], case)]
        if current is None or current['as_of_position'] <= case['as_of_position']:
            values.append(('cases', case['key'], case))
        return values

    def effects(self, job, value, packet):
        store = self.store
        kind = job['kind']
        effects = []
        position = job['position']
        case = self.compiler.case_at(job['case'], position) if job['case'] else None
        if kind in {'baseline', 'probe'}:
            return []
        if kind in {'discover', 'joint'}:
            proposal = value['proposal']
            if proposal is None:
                return []
            key = 'case-' + sha([sorted(proposal['actors']), sorted(proposal['artifact_ids']), proposal['focus']])[:20]
            if store.get('cases', key):
                return []
            body = {'key': key, 'title': proposal['title'], 'hypothesis': proposal['hypothesis'], 'focus': proposal['focus'], 'actors': proposal['actors'], 'assets': proposal['assets'], 'evidence': proposal['evidence'], 'alternatives': proposal['alternatives'], 'state': 'proposed', 'scope': 'historical_behavior', 'revision': 1, 'created_position': position, 'as_of_position': position, 'parent_case': job['case'] if kind == 'joint' else None, 'origin_event_ids': list(dict.fromkeys((r['event_id'] for r in proposal['evidence']))), 'is_source_fact': False, 'seeded': False}
            effects += self._case_effects(job, body)
            asset = proposal['artifact_ids'][0] if proposal['artifact_ids'] else 'actor-scope'
            for qkind in ('reported_statement', 'logged_result', 'external_or_intent'):
                q = question(key, qkind, proposal['actors'][0], asset, position)
                effects.append(('questions', q['id'], q))
            return effects
        if kind in {'assess', 'verify'}:
            state = case['state']
            if value['verdict'] == 'supported':
                state = 'source_supported'
            elif value['verdict'] == 'original_source_correction':
                state = 'refuted'
            elif value['verdict'] == 'weakened':
                state = 'needs_review'
            body = {**case, 'state': state, 'revision': case['revision'] + 1, 'as_of_position': position, 'last_assessment': value, 'evidence': list({r['reference_id']: r for r in [*case['evidence'], *value['evidence']]}.values())}
            effects += self._case_effects(job, body)
        elif kind == 'memory':
            effects.append(('answers', job['id'], {'id': job['id'], 'case': case['key'], 'question': job['question'], 'position': position, **value, 'is_source_fact': False}))
        elif kind == 'actor':
            effects.append(('roles', job['id'], {'id': job['id'], 'case': case['key'], 'actor': job['subject'], 'position': position, 'event_ids': job['event_ids'], **value, 'is_source_fact': False}))
        effects.append(('assertions', job['id'], {'id': job['id'], 'case': job['case'], 'position': position, 'kind': kind, 'judgment': value, 'is_source_fact': False}))
        return effects

    def install_probe(self, case_id, prompt, evidence, *, ttl_batches=2, as_of_position=None):
        position = self.store.cursor if as_of_position is None else as_of_position
        batches = self.store.all('batches')
        index = next((i for i, b in enumerate(batches) if b['position'] == position), None)
        if index is None:
            raise ValueError('A probe activation needs a received batch cutoff')
        case = self.compiler.case_at(case_id, position)
        if case is None or case['state'] != 'source_supported':
            raise ValueError('A temporary probe requires a source-checked case')
        if not isinstance(prompt, str) or not 1 <= len(prompt) <= 800 or type(ttl_batches) is not int or (not 1 <= ttl_batches <= 4):
            raise ValueError('Invalid bounded probe')
        identity = 'probe-' + sha([case_id, prompt])[:20]
        old = self.store.get('probes', identity)
        if old:
            return old
        for batch_index in range(index, index + ttl_batches):
            active = [p for p in self.store.all('probes') if p['created_batch_index'] <= batch_index < p['expires_batch_index']]
            if len(active) >= self.store.limits['active_probes']:
                raise Backpressure('Active specialist limit reached')
        job = Store.job('memory', position, case['origin_event_ids'], case=case_id)
        packet = self.compiler.packet(job)
        bound = bind(evidence, packet)
        if not isinstance(bound, Accepted) or not bound.value['evidence']:
            raise ValueError('Probe needs current source citations')
        body = {'id': identity, 'case': case_id, 'question': prompt, 'evidence': bound.value['evidence'], 'created_position': position, 'created_batch_index': index, 'expires_batch_index': index + ttl_batches, 'ttl_batches': ttl_batches}
        with transaction(self.store.db):
            self.store._put('probes', identity, body, 'probe:' + identity)
        return body

    async def work_one(self, crash_hook=None):
        self.schedule()
        job = self.store.next_job()
        if job is None:
            return False
        return await self.process(job['id'], crash_hook)

    async def process(self, job_id, crash_hook=None):
        job = self.store.get('jobs', job_id)
        if job is None:
            raise IntegrityError('Unknown durable task')
        if job['state'] in {'completed', 'deferred', 'quarantined'}:
            return False
        if job['state'] != 'queued':
            raise IntegrityError('Recover a running task before processing it')
        previous = self.store.get('attempts', job['id'] + ':1') if job['attempts'] else None
        try:
            packet = deepcopy(previous['packet']) if previous else self.compiler.packet(job)
        except ValueError as error:
            if isinstance(error, IntegrityError):
                raise
            self.store.defer(job, {'code': 'context_bound', 'message': str(error)})
            return True
        if job['error']:
            packet['repair'] = {'issue': job['error'], 'instruction': 'Repair this task only. Use matching supplied source or retain unknown. Do not invent missing evidence.'}
            if job['error']['code'] in {'duplicate_actor_ids', 'duplicate_artifact_ids'} and previous and isinstance((previous.get('wire') or {}).get('proposal'), dict):
                proposal = previous['wire']['proposal']
                packet['repair']['preserve_proposal_scope'] = {field: list(dict.fromkeys(proposal[field])) for field in ('actors', 'artifact_ids')}
                packet['repair']['preserve_proposal_scope']['focus'] = proposal['focus']
                packet['repair']['instruction'] = 'Remove repeated IDs only from ' + job['error']['path'] + '. Preserve the original actor set, artifact set and focus. Do not add witnesses or new subjects.'
        attempt = self.store.begin(job, packet)
        if attempt is None:
            return True
        packet = attempt['packet']
        if not attempt['wire_saved']:
            if crash_hook:
                crash_hook('after_reservation', job)
            try:
                wire, metadata = await self.clients.ask(job['kind'], packet)
            except (TimeoutError, ConnectionError) as error:
                wire = {'transport_error': type(error).__name__}
                metadata = {'provider': 'offline_fault', 'error_type': type(error).__name__}
            attempt = self.store.save_wire(attempt, wire, metadata)
        if crash_hook:
            crash_hook('after_reply', job)
        provider_issue = attempt['metadata'].get('provider_issue')
        if provider_issue:
            outcome = reject(provider_issue['code'], 'provider', provider_issue['message'], 'Retain this task and its request accounting; use only the declared retry policy.')
        elif attempt['metadata'].get('error_type'):
            outcome = reject('transport_failure', 'provider', 'The request failed; its reservation remains consumed.', 'Use only the bounded retry policy.')
        elif hasattr(self.clients, 'decode'):
            outcome = self.clients.decode(job['kind'], attempt['wire'], packet)
        else:
            outcome = validate(job['kind'], attempt['wire'], packet)
        if not isinstance(outcome, (Accepted, Rejected)):
            raise IntegrityError('Client boundary did not produce a typed result')
        if isinstance(outcome, Accepted) and job['kind'] in {'discover', 'joint'} and (outcome.value['proposal'] is not None):
            proposal = outcome.value['proposal']
            key = 'case-' + sha([sorted(proposal['actors']), sorted(proposal['artifact_ids']), proposal['focus']])[:20]
            if not self.store.get('cases', key) and len(self.store.all('cases')) >= self.store.limits['cases']:
                outcome = reject('case_capacity', 'proposal', 'Case capacity reached; proposal was preserved without admission.', 'Leave this task deferred for explicit review.')
        effects = self.effects(job, outcome.value, packet) if isinstance(outcome, Accepted) else []
        if crash_hook:
            crash_hook('before_commit', job)
        terminal = bool(provider_issue and provider_issue['code'] in {'unknown_call_outcome', 'pre_dispatch_abort', 'physical_budget_exhausted', 'provider_paused', 'provider_model_mismatch', 'provider_input_rejected'})
        self.finish(attempt, outcome, effects, terminal=terminal)
        return True

    async def run(self, crash_hook=None):
        with exclusive(self.store.path.parent / 'core-worker.lock'):
            self.recover()
            while True:
                worked = await self.work_one(crash_hook)
                if worked:
                    continue
                try:
                    received = self.receive()
                except Backpressure:
                    self.store.memory.record('core_status', 'capacity:' + str(self.store.cursor), {'status': 'source_paused_capacity', 'cursor': self.store.cursor})
                    break
                if not received:
                    break
            self.store.verify()
        return self.summary()

    def summary(self):
        jobs = self.store.all('jobs')
        missing = self.obligations()
        quarantined = [j for j in jobs if safely_quarantined(self.store, j)]
        handled = {j['id'] for j in quarantined}
        incomplete = [j for j in jobs if j['state'] != 'completed' and j['id'] not in handled] + missing
        prefix = min((min(((self.store.get('observations', i) or {'position': j['position']})['position'] for i in j['event_ids']), default=j['position']) for j in incomplete), default=self.store.cursor + 1) - 1
        scanned = {i for j in jobs if j['kind'] == 'baseline' and j['state'] == 'completed' for i in j['event_ids']}
        reviewed = {i for j in jobs if j['kind'] in {'discover', 'assess', 'verify'} and (j['state'] == 'completed' or j['id'] in handled) for i in j['event_ids']}
        source_complete = self.store.cursor + 1 == self.source.manifest['observations']
        complete = source_complete and (not incomplete) and (len(scanned) == self.source.manifest['observations'])
        return {'engine_family': 'monitor_release_v6', 'source_received': self.store.cursor + 1, 'baseline_scanned': len(scanned), 'source_available': self.source.manifest['observations'], 'source_complete': source_complete, 'status': 'complete_with_quarantine' if complete and quarantined else 'complete' if complete else 'degraded' if source_complete else 'source_paused_capacity', 'analysis_prefix': min(prefix, self.store.cursor) + 1, 'analysis_complete': complete and (not quarantined) and (len(reviewed) == self.source.manifest['observations']), 'source_processing_complete': source_complete and len(scanned) == self.source.manifest['observations'], 'system2_reviewed_source': len(reviewed), 'followup_policy': {'periodic_exploration_every_batches': self.store.limits['explore_every_batches'], 'attention_followup_limit': self.store.limits.get('attention_followups', 2), 'attention_followups_used': sum((j['kind'] == 'discover' and bool(j['extra'].get('attention_followup')) for j in jobs)), 'attention_followup_cooldown_batches': self.store.limits.get('attention_followup_cooldown_batches', 2), 'alarm_percent': self.store.limits.get('alarm_percent', 70), 'case_followup_rounds': self.store.limits.get('case_followup_rounds', 6)}, 'coverage_limit': 'Source processing and baseline coverage do not assert that every case/record was exhaustively investigated. Case followups and quiet-window exploration are bounded.', 'unscheduled_obligations': len(missing), 'jobs': {state: sum((j['state'] == state for j in jobs)) for state in ('queued', 'running', 'completed', 'quarantined', 'deferred')}, 'quarantined_proposals': len(quarantined), 'quarantine_limit': 'A safely rejected optional proposal is a handled controller outcome, not an accepted model answer or a proven exhaustive investigation.', 'cases': len(self.store.all('cases')), 'logical_calls': {p: self.store.used(p) for p in ('system2', 'jev')}, 'physical_provider_requests': self.store.memory.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 'scripted_providers': getattr(self.clients, 'offline', False), 'actual_model_quality_measured': False}
