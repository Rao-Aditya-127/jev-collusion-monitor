"""Bounded read-only live projections; no provider SDKs, credentials or execution."""
import hashlib
import json
from pathlib import Path
import sqlite3

from ..paths import REPO_ROOT
from ..investigation.storage import sha,Memory
from .requests import prepare_request


def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))


def locations(root):
    root=Path(root).resolve();cfg=read(root/'configs/monitor_release_v2.json');base=(root/'data/investigations'/cfg['run_id']).resolve()
    if not base.is_relative_to(root/'data/investigations'):raise ValueError('Invalid release path')
    return root,base,cfg


def view(root):
    root,base,cfg=locations(root);path=base/'plan.json'
    if not path.exists():return root,base,cfg,None
    plan=read(path)
    if plan['config']!=cfg:raise ValueError('Release projection configuration changed')
    for relative,digest in plan['implementation'].items():
        snapshot=(base/'implementation_snapshot'/relative).resolve()
        if not snapshot.is_relative_to(base/'implementation_snapshot') or hashlib.sha256(snapshot.read_bytes()).hexdigest()!=digest:raise ValueError('Release snapshot changed')
    return root,base,cfg,plan


def connect(base,plan,run):
    path=base/'tasks'/run['id']/'memory.sqlite3'
    if not path.exists():return None
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row;db.execute('BEGIN')
    identity=json.loads(db.execute("SELECT value FROM metadata WHERE key='identity'").fetchone()[0])['identity']
    if identity.get('run_id')!=run['id'] or identity.get('plan_sha256')!=sha(plan):db.close();raise ValueError('Task projection belongs to another release')
    return db


def overview(root=REPO_ROOT):
    root,base,cfg,plan=view(root)
    value={'engine_family':'monitor_release','cases':[],'mode':'release','status':'not_prepared','inference_enabled':False,'config':cfg,'runs':[]}
    if not plan:return value
    gate=read(base/'controls_gate.json') if (base/'controls_gate.json').exists() else None
    progress=read(base/'progress.json') if (base/'progress.json').exists() else None
    report=read(base/'report.json') if (base/'report.json').exists() else None
    approval=read(base/'execution_approval.json') if (base/'execution_approval.json').exists() else None
    checkpoint=read(base/'validation_checkpoint.json') if (base/'validation_checkpoint.json').exists() else None
    worker=read(base/'worker_status.json') if (base/'worker_status.json').exists() else None
    window=read(base/'execution_started.json') if (base/'execution_started.json').exists() else None
    for record in (gate,progress,report,approval,checkpoint,worker,window):
        if record and record['plan_sha256']!=sha(plan):raise ValueError('A release artifact refers to a different plan')
    value.update(plan_sha256=sha(plan),payload=plan['payload'],proposal=read(base/'proposal.json'),gate=gate,progress=progress,report=report,
        approved=approval is not None,validation_checkpoint=checkpoint,worker_status=worker,execution_window=window,
        status=report['status'] if report else worker['status'] if worker else 'running' if progress else 'approved' if approval else 'awaiting_budget_approval',
        offline_verification=read(base/'offline_verification.json') if (base/'offline_verification.json').exists() else None)
    for run in plan['runs']:
        entry={k:run[k] for k in ('id','phase','type','title')};entry.update(source_received=0,baseline_scanned=0,jobs={},physical_requests={},cases=[])
        db=connect(base,plan,run)
        if db:
            try:
                entry['source_received']=int(db.execute("SELECT value FROM metadata WHERE key='cursor'").fetchone()[0])+1
                entry['baseline_scanned']=db.execute("SELECT COALESCE(SUM(json_array_length(json_extract(body,'$.event_ids'))),0) FROM core_jobs WHERE json_extract(body,'$.kind')='baseline' AND json_extract(body,'$.state')='completed'").fetchone()[0]
                entry['jobs']={r[0]:r[1] for r in db.execute("SELECT json_extract(body,'$.state'),COUNT(*) FROM core_jobs GROUP BY json_extract(body,'$.state')")}
                entry['physical_requests']={r[0]:r[1] for r in db.execute('SELECT provider,COUNT(*) FROM requests GROUP BY provider')}
                entry['cases']=[json.loads(r[0]) for r in db.execute('SELECT body FROM core_cases ORDER BY rowid LIMIT 8')]
            finally:db.close()
        value['runs'].append(entry)
    value['totals']={provider:sum(r['physical_requests'].get(provider,0) for r in value['runs']) for provider in ('system2','jev')}
    session=Memory.readonly(root/'data/investigations'/plan['session_baseline']['session']/'memory.sqlite3')
    try:
        value['session_counts']={p:session.db.execute('SELECT COUNT(*) FROM requests WHERE provider=?',(p,)).fetchone()[0] for p in ('system2','jev')}
        if approval:
            if set(approval.get('authorities',{}))!=set(cfg['phase_limits']):raise ValueError('Incomplete release approval')
            for a in approval['authorities'].values():
                saved=session.db.execute("SELECT body FROM journal WHERE kind='budget_amendment' AND op=?",(a['id'],)).fetchone()
                if not saved or json.loads(saved[0])!=a:raise ValueError('Release approval differs from the shared ledger')
    finally:session.close()
    return value


def exchange(identity,root=REPO_ROOT):
    root,base,cfg,plan=view(root)
    if not plan or '~' not in identity:raise KeyError('Choose a release run and task')
    run_id,job_id=identity.split('~',1);run=next((r for r in plan['runs'] if r['id']==run_id),None)
    if not run:raise KeyError('Unknown release run')
    db=connect(base,plan,run)
    try:
        if job_id=='prepared' and run['type']=='component':
            path=(root/run['packet_path']).resolve()
            if not path.is_relative_to(base) or hashlib.sha256(path.read_bytes()).hexdigest()!=run['packet_sha256']:raise ValueError('Prepared task packet changed')
            packet=read(path)['packet'];provider,request=prepare_request(packet['task']['kind'],packet)
            return {'prepared_only':True,'packet':packet,'request':{'provider':provider,'body':request},'physical_requests':0}
        if job_id.startswith('page-'):
            offset=int(job_id[5:])
            if not 0<=offset<=8192:raise KeyError('Invalid task page')
            total=db.execute('SELECT COUNT(*) FROM core_jobs').fetchone()[0] if db else 0
            rows=[json.loads(r[0]) for r in db.execute('SELECT body FROM core_jobs ORDER BY rowid LIMIT 25 OFFSET ?',(offset,))] if db else []
            return {'jobs':rows,'total':total,'offset':offset,'page_size':25}
        if db is None:raise KeyError('No task has executed for this run')
        row=db.execute('SELECT body FROM core_jobs WHERE key=?',(job_id,)).fetchone()
        if row is None:raise KeyError('Unknown release task')
        job=json.loads(row[0]);attempts=[json.loads(r[0]) for r in db.execute("SELECT body FROM core_attempts WHERE json_extract(body,'$.job')=? ORDER BY rowid",(job_id,))]
        requests=[{'provider':prepare_request(job['kind'],a['packet'])[0],'body':prepare_request(job['kind'],a['packet'])[1]} for a in attempts]
        return {'job':job,'attempts':attempts,'requests':requests,'run':{k:run[k] for k in ('id','phase','title')},
            'projection_note':'A consistent live projection. The worker checks the full journal at checkpoints and phase completion. Provisional judgments are not human findings.'}
    finally:
        if db:db.close()
