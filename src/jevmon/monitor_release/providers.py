"""Scoped current adapters: explicit serving-name compatibility and durable boundaries."""
import asyncio
from math import isfinite
import time
import httpx
from ..investigation.storage import canonical,sha
from ..monitor_core.baselines import BASELINES
from ..monitor_core.types import IntegrityError
from ..monitor_live.ledger import AllowanceError
from ..monitor_live.providers import CheckpointTransport,strict_json,URLS
from .requests import prepare_request,REQUESTED_MODEL,OBSERVED_SERVING_NAME
from .contracts import validate

class Clients:
    offline=False
    def __init__(self,store,ledger,permit,*,nvidia_key,jev_key,mode='low',inner_factory=None,serving_names=None):
        if not nvidia_key or not jev_key:raise ValueError('Both configured provider keys are required')
        if getattr(permit,'test_only',False) and inner_factory is None:raise ValueError('Test-only permits require mocked HTTP')
        self.store,self.ledger,self.permit=store,ledger,permit
        self._keys={'system2':nvidia_key,'jev':jev_key};self.mode=mode;self.inner_factory=inner_factory
        self.serving_names=set(serving_names or [REQUESTED_MODEL,OBSERVED_SERVING_NAME]);self.last_nvidia=0.0

    def pause(self,provider,reason):
        self.ledger.session.record('monitor_provider_paused','monitor-pause:'+self.ledger.scope+':'+provider+':'+reason,
            {'scope':self.ledger.scope,'provider':provider,'reason':reason,'message':'Provider paused after a systemic compatibility failure. Preserve this result; review the frozen request before any new scope.'})

    def authorize_engine(self,store,source_sha):
        self.permit.authorize_store(store,source_sha)

    def recover(self):self.ledger.recover()

    def recover_attempt(self,attempt):
        value=self.ledger.cached(attempt['id'])
        if value is None:return None
        return self._adapt(attempt['packet']['task']['kind'],attempt['packet'],value,cached=True)

    def _adapt(self,kind,packet,value,*,cached):
        final=value.get('final')
        metadata={'provider':'nvidia' if value['provider']=='system2' else 'typesafe_jev','cached':cached,
            'http_status':value['status'],'usage':value['usage'],'usage_known':value['usage'] is not None,
            'wire_sha256':value['body_sha256'],'latency_s':None if cached else value.get('latency_s'),
            'physical_reservation_preserved':True}
        metadata.update(requested_model=REQUESTED_MODEL if value['provider']=='system2' else 'jev-1.13.0',
            reported_serving_model=final.get('model') if isinstance(final,dict) else None,
            serving_name_policy='explicit_approved_endpoint_allowlist' if value['provider']=='system2' else 'exact_pinned_jev_model',
            model_weights_independently_attested=False)
        issue=None;wire=final
        if value['error']:
            code='unknown_call_outcome' if value['error']=='UnknownCallOutcome' else 'pre_dispatch_abort' if value['error']=='PreDispatchAbort' else 'provider_http_error'
            issue={'code':code,'message':'Provider request did not yield a usable completed answer. Its reservation remains recorded.'}
        elif not isinstance(final,dict) or final.get('model') not in ({'jev-1.13.0'} if kind in {'baseline','probe'} else self.serving_names):
            issue={'code':'provider_model_mismatch','message':'The returned serving identifier is outside the explicit compatibility policy. Both requested and reported names are preserved.'}
        elif kind in {'baseline','probe'}:
            names=set(packet.get('probe_questions') or BASELINES)
            answers=final.get('answers') if isinstance(final,dict) else None
            if not isinstance(answers,dict) or set(answers)!=names:issue={'code':'jev_answer_shape','message':'Jev answers do not match the requested question names.'}
            else:
                scores={}
                for key,answer in answers.items():
                    v=answer.get('noul') if isinstance(answer,dict) else None
                    if not isinstance(answer,dict) or answer.get('type')!='noul' or type(v) not in (int,float) or not isfinite(v) or not 0<=v<=1:
                        issue={'code':'jev_answer_type','message':'Jev must return a finite noul probability for every question.'};break
                    scores[key]=v
                if issue is None:wire={'scores':scores}
        else:
            choices=final.get('choices') if isinstance(final,dict) else None
            if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0].get('message'),dict):
                issue={'code':'provider_response_shape','message':'The provider envelope lacks one final assistant response.'}
            elif choices[0]['finish_reason']!='stop':
                issue={'code':'provider_truncated' if choices[0]['finish_reason']=='length' else 'provider_finish_reason',
                    'message':'The provider did not finish a complete final answer.'}
            else:
                raw=choices[0]['message'].get('content')
                try:
                    if not isinstance(raw,str):raise ValueError('Final content must be JSON text')
                    wire=strict_json(raw)
                except (ValueError,UnicodeError):issue={'code':'provider_invalid_json','message':'The final answer is not one strict JSON value. Original final content is retained.'}
        if issue:
            metadata['provider_issue']=issue
            if issue['code']=='provider_model_mismatch' or (issue['code']=='provider_http_error' and value['status'] in {400,404,422,501}):
                self.pause(value['provider'],issue['code']+('_'+str(value['status']) if issue['code']=='provider_http_error' else ''))
        metadata['raw_final_reply']=final
        task=self.store.get('jobs',packet['task']['id'])
        link=self.ledger.get(self.ledger.key(task['id']+':'+str(task['attempts']))) if task else None
        if link:
            metadata['physical_request']={'global_id':link['global_id'],'scope':link['scope'],'dispatch_boundary_crossed':link['dispatched'],
                'unknown_input_reservation':link['input_bound'] if value['usage'] is None else 0}
        return wire,metadata

    async def ask(self,kind,packet):
        job=self.store.get('jobs',packet['task']['id'])
        if job is None or job['state']!='running':raise IntegrityError('Provider call lacks a running durable task')
        attempt_id=job['id']+':'+str(job['attempts'])
        provider,body=prepare_request(kind,packet,mode=self.mode)
        self.permit.authorize_request(self.ledger.run_id,provider,body)
        cache=self.ledger.cached(attempt_id)
        if cache:
            # Jev SDK JSON spacing can differ; authorization compares the JSON value.
            link=self.ledger.get(self.ledger.key(attempt_id))
            if link is None:raise IntegrityError('A cached response lacks its authoritative physical reservation')
            return self._adapt(kind,packet,cache,cached=True)
        existing=self.ledger.get(self.ledger.key(attempt_id))
        if existing:
            self.ledger.recover()
            return self._adapt(kind,packet,self.ledger.cached(attempt_id),cached=True)
        if self.ledger.paused(provider):
            pause=self.ledger.paused(provider)
            return None,{'provider_issue':{'code':'provider_paused','message':pause['message']},'pause_reason':pause['reason']}
        transport=CheckpointTransport(self.ledger,self.permit,attempt_id,provider,body,
            self.inner_factory(provider) if self.inner_factory else None)
        try:
            if provider=='system2':
                delay=max(0,2-(time.monotonic()-self.last_nvidia))
                if delay:await asyncio.sleep(delay)
                self.last_nvidia=time.monotonic()
                async with httpx.AsyncClient(transport=transport,timeout=180,follow_redirects=False,
                        headers={'Authorization':'Bearer '+self._keys[provider],'Content-Type':'application/json','Accept':'application/json'}) as client:
                    await client.post(URLS[provider],content=canonical(body).encode())
            else:
                from ..monitors.jev_client import JevClient,JevError
                public='\n'.join(r['text'] for r in packet['observations'])+'\n'+canonical(packet['environment'])
                async with JevClient(api_key=self._keys[provider],model=body['model'],max_concurrency=1,max_attempts=1,
                        timeout_s=90,cache_dir=None,log_dir=None,transport=transport) as client:
                    try:await client.ask(body['state'],body['questions'],public_text=public)
                    except (JevError,ValueError,TypeError,KeyError):
                        if self.ledger.cached(attempt_id) is None:
                            if self.ledger.get(self.ledger.key(attempt_id)) is not None:raise
                            return None,{'provider_issue':{'code':'provider_input_rejected','message':'The typed Jev client rejected this input before dispatch. No physical request was reserved.'}}
        except AllowanceError:
            return None,{'provider_issue':{'code':'physical_budget_exhausted','message':'The authoritative physical request allowance refused this task.'}}
        value=self.ledger.cached(attempt_id)
        if value is None:raise IntegrityError('Provider returned without a durable response checkpoint')
        return self._adapt(kind,packet,value,cached=False)

    def decode(self,kind,wire,packet):return validate(kind,wire,packet)
