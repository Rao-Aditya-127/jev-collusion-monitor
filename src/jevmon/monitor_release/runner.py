"""Resumable validation followed by a gated full prepared-development replay."""
import asyncio
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import time

from ..paths import REPO_ROOT
from ..investigation.storage import Source,canonical,sha
from ..investigation_v3.runtime import session_memory
from ..monitor_live.ledger import Ledger
from ..monitor_live.runtime import execution_window,marker
from .budget import active,Permit
from .plan import folder,initialize,read
from .store import Store
from .engine import Engine
from .providers import Clients
from .evaluation import control_gate


def open_store(base,p,run,session=None):
    path=base/'tasks'/run['id']/'memory.sqlite3';started=path.parent/'execution_started.json'
    linked=False
    if session and session.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='monitor_http_links'").fetchone():
        linked=session.db.execute("SELECT 1 FROM monitor_http_links WHERE json_extract(body,'$.run_id')=? AND json_extract(body,'$.scope')=?",(run['id'],p['suite_id']+':'+run['phase'])).fetchone() is not None
    if (started.exists() or linked) and not path.exists():raise ValueError('A release task database was lost; its allowance cannot reset')
    store=Store(path,{'run_id':run['id'],'plan_sha256':sha(p),'source_sha256':run['source']['sha256'],'implementation':p['implementation']},run['limits'])
    marker(started,{'plan_sha256':sha(p),'run_id':run['id']});return store


async def drive(engine,ledger,run,deadline,base,p):
    engine.recover();store=engine.store
    if run['type']=='component':
        frozen=read(base.parents[2]/run['packet_path'])
        initialize(store,engine.source,frozen)
    while True:
        remaining=(deadline-datetime.now(timezone.utc)).total_seconds()
        if remaining<=0:return 'wall_clock_limit'
        if any(ledger.paused(provider) for provider in ('system2','jev')):return 'provider_paused'
        async with asyncio.timeout(remaining):
            if run['type']=='component':
                job=store.get('jobs',frozen['job']['id'])
                if job['state']!='queued':return 'finished'
                await engine.process(job['id'])
            else:
                if not await engine.work_one():
                    from ..monitor_core.types import Backpressure
                    try:received=engine.receive()
                    except Backpressure:return 'capacity_limit'
                    if not received:return 'finished'
                    continue
        (base/'progress.json').write_text(canonical({'plan_sha256':sha(p),'active_run':run['id'],'phase':run['phase'],
            'status':'running','summary':engine.summary()})+'\n',encoding='utf-8')


async def execute(root=REPO_ROOT,*,resume=False):
    root=Path(root);p,receipt=active(root);base=folder(root)
    from ..action_oversight.human_review import exclusive
    from dotenv import dotenv_values
    with exclusive(base/'execution.lock'):
        session=session_memory(root)
        try:
            deadline=execution_window(session,p,base,resume)
            first=base/'first_completed_attempt_report.json'
            if first.exists():return read(first)
            if datetime.now(timezone.utc)>=deadline:
                for run in p['runs']:
                    path=base/'tasks'/run['id']/'memory.sqlite3'
                    if not path.exists():continue
                    store=open_store(base,p,run,session)
                    try:Ledger(session,store,receipt['authorities'][run['phase']]).recover()
                    finally:store.close()
                value={'plan_sha256':sha(p),'status':'wall_clock_limit','existing_progress':read(base/'progress.json') if (base/'progress.json').exists() else None}
                (base/'report.json').write_text(canonical(value)+'\n',encoding='utf-8');return value
            keys=dotenv_values(root/'.env');nvidia=os.environ.get('NVIDIA_API_KEY') or keys.get('NVIDIA_API_KEY');jev=os.environ.get('TYPESAFE_API_KEY') or keys.get('TYPESAFE_API_KEY')
            if not nvidia or not jev:raise ValueError('Both configured provider keys are required')
            results=[]
            for run in p['runs']:
                if run['phase']=='real':
                    gate=control_gate(p,root);target=base/'controls_gate.json'
                    if target.exists() and read(target)!=gate:raise ValueError('A frozen control gate changed')
                    if not target.exists():target.write_text(canonical(gate)+'\n',encoding='utf-8')
                    if not gate['passed']:
                        value={'plan_sha256':sha(p),'status':'controls_failed_real_not_started','gate':gate,'runs':results}
                        (base/'report.json').write_text(canonical(value)+'\n',encoding='utf-8')
                        return value
                permit=Permit(p,receipt,run['phase'],root);permit.deadline=deadline
                source=Source(root/run['source']['path']);store=open_store(base,p,run,session)
                try:
                    ledger=Ledger(session,store,permit.authority)
                    clients=Clients(store,ledger,permit,nvidia_key=nvidia,jev_key=jev,mode=p['config']['reasoning_mode'],serving_names=p['config']['accepted_serving_names'])
                    engine=Engine(source,store,clients,run['source']['sha256'])
                    try:state=await drive(engine,ledger,run,deadline,base,p)
                    except TimeoutError:engine.recover();state='wall_clock_limit'
                    store.verify();ledger.verify();item={'id':run['id'],'phase':run['phase'],'status':state,'summary':engine.summary()};results.append(item)
                    if state!='finished':
                        value={'plan_sha256':sha(p),'status':state,'runs':results}
                        (base/'report.json').write_text(canonical(value)+'\n',encoding='utf-8');return value
                finally:store.close();source.close()
            value={'plan_sha256':sha(p),'status':'completed','comparison_scope':'full prepared development only','runs':results,'gate':read(base/'controls_gate.json'),
                'quality_limit':'Completed source processing and controls are not independent proof of real-world misconduct or exhaustive investigation.'}
            (base/'report.json').write_text(canonical(value)+'\n',encoding='utf-8')
            with first.open('x',encoding='utf-8') as stream:stream.write(canonical(value)+'\n')
            return value
        except BaseException as error:
            (base/'interruption.json').write_text(canonical({'plan_sha256':sha(p),'error_type':type(error).__name__})+'\n',encoding='utf-8')
            raise
        finally:session.close()
