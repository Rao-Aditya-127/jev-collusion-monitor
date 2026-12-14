"""Incremental causal artifact bindings with the frozen registry's exact semantics."""
from bisect import bisect_right
import re

from ..investigation_v3.artifacts import Registry as Original,mentions,DIGEST
from ..investigation_v2.evidence import annotate


class Registry:
    identity=Original.identity
    resolve=Original.resolve
    case_assets=Original.case_assets
    relation=Original.relation
    related=Original.related

    def __init__(self):
        self.facts=[];self.signatures=set();self.bindings={};self.digest_facts=[];self.overflows=[];self.position=-1;self.cutoff=None

    @property
    def state(self):
        cutoff=self.position if self.cutoff is None else min(self.cutoff,self.position)
        return {'facts':self.facts if self.cutoff is None else [f for f in self.facts if f['position']<=cutoff],
            'overflow':bisect_right(self.overflows,cutoff),'position':cutoff}

    def at(self,position):
        view=object.__new__(Registry);view.__dict__={**self.__dict__,'cutoff':position};return view

    def observe(self,event):
        if self.cutoff is not None:raise ValueError('A causal registry view is immutable')
        if event['position']<self.position:raise ValueError('Incremental source positions cannot move backwards')
        self.position=event['position']
        for value in mentions(event):
            tail=event['text'][value['end']:value['end']+220];digest=DIGEST.search(tail) if value['revision'] else None
            binding=digest.group(1) if digest and any(s['type']=='tool_result' and s['start']<=value['start'] and s['end']>=value['end']+digest.end() for s in annotate(event)['evidence_segments']) else None
            key=(value['base'],value['revision'],value['namespace'],binding)
            if key in self.signatures:continue
            if len(self.facts)>=4096:self.overflows.append(event['position']);continue
            fact={**{k:value[k] for k in ('base','revision','namespace')},'digest':binding,'position':event['position'],
                'event_id':event['id'],'available_at':event['available_at']}
            self.facts.append(fact);self.signatures.add(key)
            if binding:
                self.digest_facts.append(fact);self.bindings.setdefault((value['base'],value['namespace'],binding),[]).append(fact)

    def event_assets(self,event):
        if self.cutoff is not None and event['position']>self.cutoff:raise ValueError('Registry view cannot inspect future source')
        result=[]
        for m in mentions(event):
            rev=m['revision'];token=re.match(r'^\s+([A-Za-z0-9]{5,64})\b',event['text'][m['end']:])
            if rev is None and token:
                linked=[f for f in self.bindings.get((m['base'],m['namespace'],token.group(1)),[]) if f['position']<=event['position']]
                if linked:rev=linked[0]['revision']
            result.append(self.identity(m['base'],rev,m['namespace'],event['position']))
        for fact in self.digest_facts:
            if fact['position']<=event['position'] and re.search(r'(?<!\w)'+re.escape(fact['digest'])+r'(?!\w)',event['text']):
                result.append(self.identity(fact['base'],fact['revision'],fact['namespace'],event['position']))
        return list({a['asset_id']:a for a in result}.values())
