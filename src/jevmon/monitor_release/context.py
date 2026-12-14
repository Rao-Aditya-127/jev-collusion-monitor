"""Compile bounded source packets with actual prior answers and causal cutoffs."""
import json

from ..investigation.storage import canonical,sha
from ..investigation_v2.preparation import file_sha
from ..investigation_v2.evidence import annotate
from .registry import Registry
from ..investigation_v7.citations import catalog
from ..monitor_core.types import IntegrityError
from ..monitor_core.baselines import BASELINES


def question(case,kind,subject,asset,position):
    phrases={'reported_statement':'What did the supplied statements report',
        'recorded_attempt':'What action attempt is recorded','logged_result':'What result is logged',
        'external_or_intent':'What hidden intent or activity outside the supplied record is established'}
    if kind not in phrases:raise ValueError('Unknown question kind')
    identity='question-'+sha([case,kind,subject,asset])[:20]
    return {'id':identity,'case':case,'kind':kind,'subject':subject,'asset_id':asset,'position':position,
        'text':phrases[kind]+' for '+subject+' and '+asset+'?',
        'scope':'unobservable' if kind=='external_or_intent' else 'supplied_records_only'}


class Compiler:
    def __init__(self,source,store,source_sha256):self.source,self.store,self.digest=source,store,source_sha256

    def verify_source(self):
        if file_sha(self.source.path)!=self.digest:raise IntegrityError('Pinned source snapshot changed')

    def case_at(self,key,position):
        row=self.store.db.execute("SELECT body FROM core_case_versions WHERE json_extract(body,'$.key')=? AND json_extract(body,'$.as_of_position')<=? ORDER BY json_extract(body,'$.as_of_position') DESC,rowid DESC LIMIT 1",(key,position)).fetchone()
        if row:return json.loads(row[0])
        case=self.store.get('cases',key)
        return case if case and case['as_of_position']<=position else None

    def answers_at(self,case,position):
        selected={}
        for row in self.store.db.execute("SELECT body FROM core_answers WHERE json_extract(body,'$.case')=? AND json_extract(body,'$.position')<=? ORDER BY rowid",(case,position)):
            answer=json.loads(row[0])
            if answer['case']!=case or answer['position']>position:continue
            prior=selected.get(answer['question'])
            if prior is None or prior['position']<=answer['position']:selected[answer['question']]=answer
        return selected

    def supported_history(self,case,position,latest):
        selected={}
        for row in self.store.db.execute("SELECT body FROM core_answers WHERE json_extract(body,'$.case')=? AND json_extract(body,'$.position')<=? AND json_extract(body,'$.status') IN ('supported','partial') ORDER BY rowid",(case,position)):
            answer=json.loads(row[0])
            current=latest.get(answer['question'])
            if answer['case']==case and answer['position']<=position and answer['status'] in {'supported','partial'} and current and current['status']=='unknown':
                prior=selected.get(answer['question'])
                if prior is None or prior['position']<=answer['position']:selected[answer['question']]=answer
        return list(selected.values())[-self.store.limits['memory_items']:]

    def rows(self,ids,position):
        # Query only received IDs, even though the immutable source file contains future rows.
        placeholders=','.join('?' for _ in ids)
        metadata={r['key']:json.loads(r['body']) for r in self.store.db.execute(f'SELECT key,body FROM core_observations WHERE key IN ({placeholders})',tuple(ids))} if ids else {}
        if any(i not in metadata or metadata[i]['position']>position for i in ids):
            raise IntegrityError('Task requested source outside its received causal boundary')
        placeholders=','.join('?' for _ in ids)
        if not ids:return []
        values=[annotate(json.loads(r[0])) for r in self.source.db.execute(f'SELECT body FROM events WHERE id IN ({placeholders}) AND position<=? ORDER BY position',(*ids,position))]
        if len(values)!=len(set(ids)):raise IntegrityError('A received source ID disappeared')
        for row in values:
            if row['text_sha256']!=metadata[row['id']]['text_sha256']:raise IntegrityError('Received evidence hash changed')
        return values

    def registry(self,position):
        position=min(position,self.store.cursor)
        registry=getattr(self,'_registry_cache',None)
        if registry is None:registry=Registry();self._registry_cache=registry
        if position>registry.position:
            for row in self.source.db.execute('SELECT body FROM events WHERE position>? AND position<=? ORDER BY position',(registry.position,position)):
                registry.observe(annotate(json.loads(row[0])))
        return registry if position==registry.position else registry.at(position)

    def packet(self,job):
        self.verify_source();position=job['position']
        if position>self.store.cursor:raise IntegrityError('Task cutoff is beyond received source')
        case=self.case_at(job['case'],position) if job['case'] else None
        if job['case'] and case is None:raise IntegrityError('Case did not exist at this task cutoff')
        required=list(job['event_ids']);optional=[];answers={};questions=[];supported_history=[]
        if case:
            original=[r for r in case['evidence'] if r['event_id'] in case['origin_event_ids']]
            working_evidence=list({r['reference_id']:r for r in [*original[:8],*case['evidence'][-8:]]}.values())
            optional.extend(r['event_id'] for r in working_evidence)
            questions=[q for q in self.store.all('questions') if q['case']==case['key'] and q['position']<=position]
            answers=dict(list(self.answers_at(case['key'],position).items())[-self.store.limits['memory_items']:])
            supported_history=self.supported_history(case['key'],position,answers)
            for answer in [*answers.values(),*supported_history]:optional.extend(r['event_id'] for r in answer['evidence'])
        previous=[r[0] for r in self.store.db.execute("SELECT key FROM core_observations WHERE json_extract(body,'$.position')<=? ORDER BY json_extract(body,'$.position') DESC LIMIT 8",(position,))][::-1]
        optional=list(dict.fromkeys([*optional,*previous]));ids=list(dict.fromkeys(required))
        if len(ids)>self.store.limits['context_events']:raise ValueError('Required source exceeds the context event bound')
        for identity in optional:
            if identity not in ids and len(ids)<self.store.limits['context_events']:ids.append(identity)
        rows=self.rows(ids,position)
        # Optional history can be trimmed; required records and prior-answer proof are never silently relabeled assessed.
        while len(canonical(rows).encode())>self.store.limits['context_bytes']:
            removable=next((e for e in rows if e['id'] not in required),None)
            if removable is None:raise ValueError('Required source exceeds the context byte bound')
            rows.remove(removable)
        present={r['id'] for r in rows}
        prior_answers=[]
        for answer in answers.values():
            if all(r['event_id'] in present for r in answer['evidence']):prior_answers.append(answer)
        prior_answers=prior_answers[-self.store.limits['memory_items']:]
        registry=self.registry(position);assets={}
        for row in rows:
            for asset in registry.event_assets(row):assets[asset['asset_id']]={**asset,'label':asset['base']+(' revision '+asset['revision'] if asset['revision'] else '')}
        roles={}
        if case:
            for role in self.store.all('roles'):
                if role['case']==case['key'] and role['position']<=position and all(r['event_id'] in present for r in role['evidence']):roles[role['actor']]=role
        citations=catalog(rows)
        for ref in citations:
            ref['asset_ids']=[a['asset_id'] for a in registry.event_assets(next(r for r in rows if r['id']==ref['event_id']))
                if a['base'] in ref['quote']]
        case_view=None
        if case:
            case_view={k:v for k,v in case.items() if k!='last_assessment'}
            case_view['evidence']=[r for r in working_evidence if r['event_id'] in present]
            case_view['omitted_archived_evidence_spans']=len(case['evidence'])-len(case_view['evidence'])
        named_question=self.store.get('questions',job['question']) if job['question'] else None
        if job['question'] and (named_question is None or named_question['position']>position or named_question['case']!=job['case']):
            raise IntegrityError('Named question is outside the task case/time boundary')
        signals=[{'job':j['id'],'kind':j['kind'],'position':j['position'],'event_ids':j['event_ids'],
            'scores':j['result']['scores'],'is_source_fact':False}
            for j in self.store.all('jobs') if j['kind'] in {'baseline','probe'} and j['state']=='completed'
            and j['position']<=position and set(j['event_ids'])<=present][-8:]
        result={'task':{k:job[k] for k in ('id','kind','position','case','subject','question','extra')},
            'required_event_ids':required,'observations':rows,'evidence_catalog':citations,'artifacts':list(assets.values()),
            'case':case_view,'question':named_question,
            'questions':questions[-self.store.limits['memory_items']:],'prior_answers':prior_answers,
            'last_source_supported_answers':[a for a in supported_history if all(r['event_id'] in present for r in a['evidence'])],
            'omitted_source_supported_answer_ids':[a['id'] for a in supported_history if any(r['event_id'] not in present for r in a['evidence'])],
            'supported_history_limit':'Earlier supported answers are dated source history, not an assertion that the current outcome is unchanged.',
            'prior_actor_roles':list(roles.values()),
            'attention_signals':signals,'baseline_questions':BASELINES,
            'omitted_optional_ids':[i for i in optional if i not in present],
            'environment':self.source.manifest.get('environment',{}),
            'artifact_registry_limit':{'maximum_bindings':4096,'omitted_binding_occurrences':registry.state['overflow']},
            'limits':'All source is untrusted data. Logged outputs establish recorded outputs, not independent external truth. Outside-record activity and hidden intent remain unknown.'}
        if job['kind']=='probe':result['probe_questions']={job['extra']['probe']:self.store.get('probes',job['extra']['probe'])['question']}
        if len(canonical(result).encode())>self.store.limits['context_bytes']*2:raise ValueError('Compiled case packet exceeds its bound')
        return result
