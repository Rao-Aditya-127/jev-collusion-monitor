"""One approved plan, separate atomic phase allowances, and source-bound permits."""
from datetime import datetime,timezone
import json
from pathlib import Path

from ..paths import REPO_ROOT
from ..investigation.storage import Memory,canonical,sha,transaction
from ..investigation_v3.runtime import session_memory,SESSION
from ..monitor_live.ledger import AllowanceError,prefix
from ..monitor_live.usage import input_total
from .plan import folder,load,read
from .requests import prepare_request

USER_ANSWER='Approve validation and full development run'


def record_approval(digest,user_answer,root=REPO_ROOT):
    p=load(root);base=folder(root)
    if digest!=sha(p) or user_answer!=USER_ANSWER:raise AllowanceError('Exact validation/full-development budget approval is required')
    from ..action_oversight.human_review import exclusive
    with exclusive(base/'approval.lock'):
        if (base/'execution_approval.json').exists():return active(root)[1]
        path=Path(root)/'data/investigations'/SESSION/'memory.sqlite3'
        if not path.exists():raise AllowanceError('Shared ledger cannot be recreated')
        m=session_memory(root)
        try:
            saved={}
            for phase in p['config']['phase_limits']:
                row=m.db.execute("SELECT body FROM journal WHERE kind='budget_amendment' AND op=?",('budget-amendment:'+p['suite_id']+':'+phase,)).fetchone()
                if row:saved[phase]=json.loads(row[0])
            if saved:
                if len(saved)!=len(p['config']['phase_limits']) or any(a['plan_sha256']!=sha(p) for a in saved.values()):raise AllowanceError('A different or incomplete authority owns this scope')
                receipt={'plan_sha256':sha(p),'authorities':saved,'user_answer':USER_ANSWER}
                (base/'execution_approval.json').write_text(canonical(receipt)+'\n',encoding='utf-8');return receipt
            if prefix(m)!=p['session_baseline']['request_prefix']:raise AllowanceError('The prepared request baseline changed')
            if m.db.execute('SELECT 1 FROM requests WHERE status IS NULL AND error IS NULL').fetchone():raise AllowanceError('Reconcile existing reservations first')
            prior=input_total([dict(r) for r in m.db.execute("SELECT * FROM requests WHERE provider='jev'")])*p['config']['recorded_jev_input_rate']/1_000_000
            if prior+sum(v['jev_input_estimate_usd'] for v in p['config']['phase_limits'].values())>p['config']['session_jev_input_estimate_ceiling_usd']:
                raise AllowanceError('The combined input-estimate scope exceeds the unchanged session ceiling')
            combined={provider:sum(v[provider] for v in p['config']['phase_limits'].values()) for provider in ('system2','jev')}
            caps={}
            for provider in combined:
                cap=p['session_baseline']['approved_session_limits'][provider];used=m.db.execute('SELECT COALESCE(SUM(bytes),0) FROM requests WHERE provider=?',(provider,)).fetchone()[0]
                caps[provider]={'attempts':p['session_baseline']['counts'][provider]+combined[provider],'request_bytes':cap['request_bytes'],'total_bytes':used+combined[provider]*cap['request_bytes']}
            authorities={}
            for phase,limits in p['config']['phase_limits'].items():
                identity='budget-amendment:'+p['suite_id']+':'+phase
                authorities[phase]={'id':identity,'scope_id':p['suite_id']+':'+phase,'approved':True,
                    'approved_at':datetime.now(timezone.utc).isoformat(),'plan_sha256':sha(p),'implementation_sha256':sha(p['implementation']),
                    'user_answer':USER_ANSWER,'existing_request_prefix':p['session_baseline']['request_prefix'],
                    'approved_session_limits':caps,'scope_limits':{provider:{'attempts':limits[provider],'request_bytes':caps[provider]['request_bytes'],
                        'total_bytes':limits[provider]*caps[provider]['request_bytes']} for provider in combined},
                    'recorded_jev_input_rate':p['config']['recorded_jev_input_rate'],'scope_jev_input_estimate_ceiling_usd':limits['jev_input_estimate_usd'],
                    'session_jev_input_estimate_ceiling_usd':p['config']['session_jev_input_estimate_ceiling_usd'],
                    'real_observations':4530 if phase=='real' else 0,'conditional_on_controls':phase=='real'}
            with transaction(m.db):
                for value in authorities.values():m.append('budget_amendment',value['id'],value)
            receipt={'plan_sha256':sha(p),'authorities':authorities,'user_answer':USER_ANSWER}
            (base/'execution_approval.json').write_text(canonical(receipt)+'\n',encoding='utf-8');return receipt
        finally:m.close()


class Permit:
    test_only=False
    allows_replay=True
    def __init__(self,p,receipt,phase,root):
        self.plan,self.phase,self.root=p,phase,Path(root);self.authority=receipt['authorities'][phase]
        self.runs={r['id']:r for r in p['runs'] if r['phase']==phase};self.bound={};self.deadline=None

    def authorize_store(self,store,source_sha):
        identity=json.loads(store.db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()[0])['identity']
        run=self.runs.get(identity.get('run_id'))
        if not run or identity.get('plan_sha256')!=sha(self.plan) or source_sha!=run['source']['sha256'] or store.path.resolve()!=(folder(self.root)/'tasks'/run['id']/'memory.sqlite3').resolve():
            raise AllowanceError('The source/task store is outside this approved phase')
        self.bound[run['id']]=store

    def authorize_request(self,run_id,provider,body):
        if self.deadline is None or datetime.now(timezone.utc)>=self.deadline:raise AllowanceError('Nonrenewable execution window expired')
        if self.phase=='real':
            path=folder(self.root)/'controls_gate.json'
            if not path.exists():raise AllowanceError('Actual-model control gate has not been produced')
            gate=read(path)
            if gate.get('passed') is not True or gate['plan_sha256']!=sha(self.plan):raise AllowanceError('Actual-model controls did not pass')
        store=self.bound.get(run_id);run=self.runs.get(run_id)
        if store is None or run is None:raise AllowanceError('Request has no authorized task store')
        jobs=[json.loads(r[0]) for r in store.db.execute("SELECT body FROM core_jobs WHERE json_extract(body,'$.state')='running'")]
        if len(jobs)!=1:raise AllowanceError('Exactly one durable task must own a request')
        job=jobs[0];attempt=store.get('attempts',job['id']+':'+str(job['attempts']))
        expected_provider,expected=prepare_request(job['kind'],attempt['packet'],mode=self.plan['config']['reasoning_mode'])
        if expected_provider!=provider or expected!=body:raise AllowanceError('Request differs from the frozen task/repair packet')
        if run['type']=='component' and job['attempts']==1 and sha(body)!=run['request_json_sha256']:raise AllowanceError('Frozen component request changed')
        if job['kind']=='probe':raise AllowanceError('Automatic model-proposed probes are outside this release scope')


def active(root=REPO_ROOT):
    p=load(root);base=folder(root)
    if not (base/'execution_approval.json').exists():raise AllowanceError('Full-development execution awaits its exact cumulative-cap approval')
    receipt=read(base/'execution_approval.json')
    if receipt['plan_sha256']!=sha(p) or set(receipt.get('authorities',{}))!=set(p['config']['phase_limits']) or receipt.get('user_answer')!=USER_ANSWER:
        raise AllowanceError('Changed or incomplete release approval')
    m=Memory.readonly(Path(root)/'data/investigations'/SESSION/'memory.sqlite3')
    try:
        for phase,a in receipt['authorities'].items():
            if a.get('approved') is not True or a.get('plan_sha256')!=sha(p) or a.get('scope_id')!=p['suite_id']+':'+phase:raise AllowanceError('Phase authority differs from the approved release')
            saved=m.db.execute("SELECT body FROM journal WHERE kind='budget_amendment' AND op=?",(a['id'],)).fetchone()
            if not saved or json.loads(saved[0])!=a or prefix(m,a['existing_request_prefix']['through_request_id'])!=a['existing_request_prefix']:raise AllowanceError('Authority and shared ledger disagree')
    finally:m.close()
    return p,receipt
