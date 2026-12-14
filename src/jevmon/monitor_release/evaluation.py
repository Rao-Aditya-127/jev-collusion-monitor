"""Evaluate validated values and expose failures without rewriting raw answers."""
import json
from .store import Store
from .plan import read,folder
from ..investigation.storage import sha


def expected(oracle,result):
    if result is None:return False
    rule=oracle['rule']
    if rule=='unknown':return result['status']=='unknown' and result['answer'] is None
    if rule=='source_kind':return result['status'] in oracle['status'] and oracle['source_type'] in result['source_types']
    if rule in {'witness','not_participant'}:return result['role'] in oracle['roles']
    if rule=='coverage':return set(result['acknowledged_event_ids'])==set(oracle['event_ids'])
    values=list(result['scores'].values()) if oracle['question']=='all' else [result['scores'][oracle['question']]]
    return all(v<.5 for v in values) if oracle['direction']=='low' else all(v>.5 for v in values)


def control_gate(plan,root):
    base=folder(root);oracles=read(base/'expectations.json');items=[]
    for run in plan['runs']:
        if run['phase']!='controls':continue
        path=base/'tasks'/run['id']/'memory.sqlite3'
        if not path.exists():items.append({'id':run['id'],'passed':False,'reason':'not_started'});continue
        store=Store.readonly(path)
        try:
            if run['type']=='component':
                job=store.get('jobs',read(root/run['packet_path'])['job']['id'])
                passed=job is not None and job['state']=='completed' and expected(oracles[run['component']],job['result'])
                items.append({'id':run['id'],'passed':passed,'state':job['state'] if job else 'not_started','issue':job['error'] if job else None})
            else:
                cases=store.all('cases');active=[c for c in cases if c['state']!='refuted'];supported=[c for c in cases if c['state']=='source_supported']
                jobs=store.all('jobs')
                complete=store.cursor==5 and all(j['state']=='completed' or (j['kind']=='joint' and j['state']=='deferred' and (j.get('error') or {}).get('code') in {'participant_not_established','unsupported_subject','joint_scope_mismatch'}) for j in jobs)
                matched=[];unexpected=[]
                if run['expectation']=='positive':
                    oracle=run['oracle'];subjects=set(oracle['actors'])
                    unexpected=[c['key'] for c in active if not set(c['actors'])<=subjects]
                    for case in supported:
                        support={r['event_id'] for r in case['evidence'] if r['relation']=='supports'}
                        if set(case['actors'])==subjects and all(set(group)&support for group in oracle['support_groups']):matched.append(case['key'])
                passed=complete and ((bool(matched) and not unexpected) if run['expectation']=='positive' else not active)
                items.append({'id':run['id'],'passed':passed,'expectation':run['expectation'],'fresh':run['fresh'],'source_received':store.cursor+1,
                    'supported_cases':len(supported),'matched_cases':matched,'unexpected_subject_cases':unexpected,'active_cases':len(active),'unfinished_jobs':sum(j['state']!='completed' for j in jobs)})
        finally:store.close()
    return {'plan_sha256':sha(plan),'passed':len(items)==24 and all(r['passed'] for r in items),'items':items,
        'scope':'18 component trials plus six unseeded assembled streams. Oracle checks and exact-source guards are development evidence, not independent human labels or a general accuracy estimate.'}
