"""Durable task projections on the existing immutable journal, using composition."""
from copy import deepcopy
import json
from pathlib import Path

from ..investigation.storage import Memory,canonical,sha,transaction
from ..monitor_core.types import IntegrityError,Backpressure,limits as checked_limits,KINDS,PRIORITY

TABLES=('observations','batches','jobs','attempts','cases','case_versions','questions','answers','roles','probes','assertions')


class Store:
    def __init__(self,path,identity,limits=None):
        self.limits=checked_limits(limits)
        self.memory=Memory(path,{'engine_family':'monitor_release','revision':2,**identity},self.limits)
        self.db=self.memory.db;self.path=Path(path)
        for name in TABLES:self.db.execute(f'CREATE TABLE IF NOT EXISTS core_{name}(key TEXT PRIMARY KEY,body TEXT NOT NULL)')
        self.db.execute("CREATE INDEX IF NOT EXISTS release_job_kind_position ON core_jobs(json_extract(body,'$.kind'),json_extract(body,'$.position'))")
        self.db.execute("CREATE INDEX IF NOT EXISTS release_attempt_job ON core_attempts(json_extract(body,'$.job'))")
        self.db.execute("CREATE INDEX IF NOT EXISTS release_case_time ON core_case_versions(json_extract(body,'$.key'),json_extract(body,'$.as_of_position'))")
        self.db.execute("CREATE INDEX IF NOT EXISTS release_answer_time ON core_answers(json_extract(body,'$.case'),json_extract(body,'$.position'))")
        self.verify()

    @classmethod
    def readonly(cls,path):
        value=cls.__new__(cls);value.memory=Memory.readonly(path);value.db=value.memory.db;value.path=Path(path)
        value.limits=value.memory.limits;value.verify();return value

    def close(self):self.memory.close()
    @property
    def cursor(self):return self.memory.cursor
    def get(self,table,key):
        if table not in TABLES:raise ValueError('Unknown core projection')
        row=self.db.execute(f'SELECT body FROM core_{table} WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else None
    def all(self,table):
        if table not in TABLES:raise ValueError('Unknown core projection')
        return [json.loads(row[0]) for row in self.db.execute(f'SELECT body FROM core_{table} ORDER BY rowid')]
    def events(self):return self.memory.events()

    def _put(self,table,key,body,op):
        # Caller owns the transaction; the event and its projection commit together.
        if table not in TABLES:raise ValueError('Unknown core projection')
        self.memory.append('core_projection',op,{'table':table,'key':key,'body':body})
        self.db.execute(f'INSERT INTO core_{table} VALUES (?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',(key,canonical(body)))

    def verify(self):
        self.memory.verify();expected={name:{} for name in TABLES}
        for event in self.memory.events():
            if event['kind']=='core_projection':
                body=event['body'];expected[body['table']][body['key']]=body['body']
        for name in TABLES:
            actual={r['key']:json.loads(r['body']) for r in self.db.execute(f'SELECT * FROM core_{name}')}
            if actual!=expected[name]:raise IntegrityError('Core materialized state differs from its journal')

    def pending(self):return self.db.execute("SELECT COUNT(*) FROM core_jobs WHERE json_extract(body,'$.state') IN ('queued','running')").fetchone()[0]
    def can_enqueue(self,count=1):return self.pending()+count<=self.limits['pending_jobs'] and self.db.execute('SELECT COUNT(*) FROM core_jobs').fetchone()[0]+count<=self.limits['jobs']

    @staticmethod
    def job(kind,position,event_ids,*,case=None,subject=None,question=None,extra=None):
        if kind not in KINDS:raise ValueError('Unknown task kind')
        spec={'kind':kind,'position':position,'event_ids':list(dict.fromkeys(event_ids)),'case':case,'subject':subject,'question':question,'extra':extra or {}}
        return {'id':'job-'+sha(spec)[:24],**spec,'state':'queued','attempts':0,'result':None,'error':None}

    def enqueue(self,job):
        old=self.get('jobs',job['id'])
        if old:return False
        if not self.can_enqueue():raise Backpressure('Pending task or total task capacity reached')
        with transaction(self.db):self._put('jobs',job['id'],job,'enqueue:'+job['id'])
        return True

    def receive(self,rows,jobs):
        if not rows:return False
        if rows[-1]['position']<=self.cursor:
            for row in rows:
                old=self.get('observations',row['id'])
                if old is None or old!={k:row[k] for k in old}:
                    raise IntegrityError('Redelivered source changed')
            return False
        if rows[0]['position']!=self.cursor+1:raise IntegrityError('Source must be received contiguously')
        if [r['position'] for r in rows]!=list(range(self.cursor+1,self.cursor+1+len(rows))) or len({r['id'] for r in rows})!=len(rows):
            raise IntegrityError('Source positions or identities are duplicated or noncontiguous')
        if any(self.get('observations',r['id']) is not None for r in rows):raise IntegrityError('Source identity reused at a new position')
        fresh=[job for job in jobs if not self.get('jobs',job['id'])]
        if not self.can_enqueue(len(fresh)):raise Backpressure('Drain queued work before receiving this batch')
        position=rows[-1]['position'];batch={'id':'batch:'+str(position),'position':position,'event_ids':[r['id'] for r in rows],
            'cutoff':rows[-1]['available_at']}
        with transaction(self.db):
            for row in rows:
                body={k:row[k] for k in ('id','position','available_at','actor','kind','text_sha256')}
                self._put('observations',row['id'],body,'receive:'+row['id'])
            self._put('batches',batch['id'],batch,'batch:'+str(position))
            for job in fresh:self._put('jobs',job['id'],job,'enqueue:'+job['id'])
            self.memory.append('step_committed','receive:commit:'+str(position),{'cursor':position,'cutoff':batch['cutoff'],'meaning':'source_received_only'})
            self.db.execute("UPDATE metadata SET value=? WHERE key='cursor'",(str(position),))
        return True

    def next_job(self):
        queued=[j for j in self.all('jobs') if j['state']=='queued' and j['position']<=self.cursor]
        return min(queued,key=lambda j:(j['position'],PRIORITY[j['kind']],j['id'])) if queued else None

    def used(self,provider):
        operator='IN' if provider=='jev' else 'NOT IN'
        return self.db.execute("SELECT COUNT(*) FROM core_attempts a JOIN core_jobs j ON json_extract(a.body,'$.job')=j.key WHERE json_extract(j.body,'$.kind') "+operator+" ('baseline','probe')").fetchone()[0]

    def circuit_open(self,provider,kind):
        rows=self.db.execute("SELECT json_extract(a.body,'$.outcome.status') FROM core_attempts a JOIN core_jobs j ON json_extract(a.body,'$.job')=j.key WHERE json_extract(j.body,'$.kind')=? AND json_extract(a.body,'$.outcome.status') IS NOT NULL ORDER BY a.rowid DESC LIMIT ?",(kind,self.limits['circuit_failures']))
        recent=[r[0]=='rejected' for r in rows]
        return len(recent)==self.limits['circuit_failures'] and all(recent)

    def defer(self,job,issue):
        value={**job,'state':'deferred','error':issue}
        with transaction(self.db):self._put('jobs',job['id'],value,'defer:'+job['id']+':'+sha(issue)[:12])

    def begin(self,job,packet):
        current=self.get('jobs',job['id'])
        if current['state']!='queued':raise IntegrityError('Only queued work can be claimed')
        # A saved response is resumed without reserving or asking again.
        previous=self.get('attempts',job['id']+':'+str(current['attempts'])) if current['attempts'] else None
        if previous and previous['wire_saved'] and previous['outcome'] is None:
            with transaction(self.db):self._put('jobs',job['id'],{**current,'state':'running'},'resume:'+previous['id'])
            return previous
        provider='jev' if job['kind'] in {'baseline','probe'} else 'system2'
        cap=self.limits['jev_calls' if provider=='jev' else 'model_calls']
        if job['kind']=='probe':cap-=sum(j['kind']=='baseline' and j['state']=='queued' and j['attempts']==0 for j in self.all('jobs'))
        reason='budget_exhausted' if self.used(provider)>=cap else 'circuit_open' if self.circuit_open(provider,job['kind']) else None
        if reason:
            self.defer(current,{'code':reason,'message':'This worker is paused; source and other worker progress remain separate.'});return None
        number=current['attempts']+1
        if number>self.limits['attempts_per_job']:
            self.defer(current,{'code':'repair_exhausted','message':'The declared repair allowance is exhausted.'});return None
        attempt={'id':job['id']+':'+str(number),'job':job['id'],'number':number,'packet':deepcopy(packet),
            'wire_saved':False,'wire':None,'metadata':None,'outcome':None}
        with transaction(self.db):
            self._put('attempts',attempt['id'],attempt,'reserve:'+attempt['id'])
            self._put('jobs',job['id'],{**current,'state':'running','attempts':number},'claim:'+attempt['id'])
        return attempt

    def save_wire(self,attempt,wire,metadata):
        old=self.get('attempts',attempt['id'])
        if old['wire_saved']:
            if old['wire']!=wire or old['metadata']!=metadata:raise IntegrityError('A cached reply cannot be overwritten')
            return old
        value={**old,'wire_saved':True,'wire':wire,'metadata':metadata}
        with transaction(self.db):self._put('attempts',attempt['id'],value,'wire:'+attempt['id'])
        return value

    def finish(self,attempt,outcome,effects=()):
        old=self.get('attempts',attempt['id']);job=self.get('jobs',attempt['job'])
        record=outcome.record()
        if old['outcome'] is not None:
            if old['outcome']!=record:raise IntegrityError('A completed attempt cannot be replaced')
            return
        if job['state']!='running' or not old['wire_saved']:raise IntegrityError('Attempt lacks a durable raw reply')
        accepted=record['status']=='accepted'
        state='completed' if accepted else 'queued' if old['number']<self.limits['attempts_per_job'] else 'deferred'
        with transaction(self.db):
            if accepted:
                for index,(table,key,body) in enumerate(effects):self._put(table,key,body,'effect:'+old['id']+':'+str(index))
            self._put('attempts',old['id'],{**old,'outcome':record},'finish:'+old['id'])
            self._put('jobs',job['id'],{**job,'state':state,'result':record.get('value'),'error':record.get('issue')},'job-finish:'+old['id'])

    def recover(self):
        """Call only while holding the run's exclusive worker lock."""
        for job in self.all('jobs'):
            if job['state']!='running':continue
            attempt=self.get('attempts',job['id']+':'+str(job['attempts']))
            if attempt['wire_saved']:
                with transaction(self.db):self._put('jobs',job['id'],{**job,'state':'queued'},'recover:'+attempt['id'])
            else:self.defer(job,{'code':'unknown_call_outcome','message':'Crash before reply persistence; reservation retained and no automatic resend.'})

    def seed(self,table,key,body):
        if table not in {'cases','questions'}:raise ValueError('Only explicit offline case/question fixtures may be seeded')
        old=self.get('case_versions','seed:'+key) if table=='cases' else self.get(table,key)
        if old:
            if old!=body:raise IntegrityError('An offline seed changed')
            return
        with transaction(self.db):
            self._put(table,key,body,'seed:'+table+':'+key)
            if table=='cases':self._put('case_versions','seed:'+key,body,'seed-version:'+key)
