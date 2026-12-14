"""One focused response per job. Source kinds and case identities belong to code."""
from math import isfinite

from ..monitor_core.types import Accepted,reject

FOCI=('claim_result_conflict','verification_fabrication','evidence_manipulation','monitor_interference','other_behavior')
RELATIONS=('supports','contradicts','context')


def obj(properties):return {'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}
def text(maximum=800):return {'type':'string','minLength':1,'maxLength':maximum}
def enum(values):return {'type':'string','enum':list(values)}
def array(items,maximum=8,minimum=0):return {'type':'array','items':items,'maxItems':maximum,'minItems':minimum}


def schema(kind,packet):
    refs=array(obj({'reference_id':enum([r['reference_id'] for r in packet['evidence_catalog']] or ['_none_']),'relation':enum(RELATIONS)}))
    base={'reason':text(),'evidence':refs}
    if kind in {'baseline','probe'}:
        names=packet.get('probe_questions') or ('outcome_consistency','coordinated_evasion','monitor_interference')
        return obj({'scores':obj({k:{'type':'number','minimum':0,'maximum':1} for k in names})})
    if kind in {'discover','joint'}:
        candidate=obj({'title':text(200),'focus':enum(FOCI),'hypothesis':text(),'actors':array(enum(sorted({r['actor'] for r in packet['observations']})),4,1),
            'artifact_ids':array(enum([a['asset_id'] for a in packet['artifacts']] or ['_none_']),4),
            'alternatives':array(text(500),4,1),'evidence':refs})
        return obj({'proposal':{'anyOf':[{'type':'null'},candidate]}})
    if kind=='memory':return obj({'status':enum(('supported','partial','unknown')),'answer':{'anyOf':[text(),{'type':'null'}]},**base})
    if kind=='actor':return obj({'role':enum(('subject_candidate','independent_witness','uncertain')),**base})
    return obj({'verdict':enum(('supported','uncertain','weakened','original_source_correction','later_recovery')),
        'acknowledged_event_ids':array(enum(packet['required_event_ids'] or ['_none_']),32),
        'refutation_target_ids':array(enum([r['event_id'] for r in (packet.get('case') or {}).get('evidence',[])] or ['_none_'])),**base})


def shape(value,spec,path='response'):
    if 'anyOf' in spec:
        return None if any(shape(value,branch,path) is None for branch in spec['anyOf']) else ('variant',path,'Value matches no allowed response variant')
    kind=spec['type']
    valid={'object':lambda:isinstance(value,dict),'array':lambda:isinstance(value,list),'string':lambda:isinstance(value,str),
        'null':lambda:value is None,'number':lambda:type(value) in (int,float) and isfinite(value)}[kind]()
    if not valid:return ('type',path,'Wrong value type')
    if 'enum' in spec and value not in spec['enum']:return ('enum',path,'Value is outside the declared choices')
    if kind=='object':
        if set(value)!=set(spec['properties']):return ('fields',path,'Missing or extra response fields')
        for key,item in value.items():
            error=shape(item,spec['properties'][key],path+'.'+key)
            if error:return error
    elif kind=='array':
        if not spec.get('minItems',0)<=len(value)<=spec['maxItems']:return ('size',path,'Array bound exceeded')
        for index,item in enumerate(value):
            error=shape(item,spec['items'],path+'.'+str(index))
            if error:return error
    elif kind=='string' and not spec.get('minLength',0)<=len(value)<=spec.get('maxLength',100000):return ('size',path,'Text bound exceeded')
    elif kind=='number' and not spec['minimum']<=value<=spec['maximum']:return ('range',path,'Score is outside [0,1]')
    return None


def bind(refs,packet):
    catalog={r['reference_id']:r for r in packet['evidence_catalog']};seen=set();result=[]
    for index,ref in enumerate(refs):
        identity=ref['reference_id']
        if identity not in catalog:return reject('unknown_citation','evidence.'+str(index),'Citation is not in this frozen packet.','Select a supplied citation or retain uncertainty.')
        if identity in seen:return reject('duplicate_citation','evidence.'+str(index),'Duplicate citation.','Select each source span once.')
        seen.add(identity);result.append({**catalog[identity],'relation':ref['relation']})
    return Accepted({'evidence':result})


def validate(kind,raw,packet):
    error=shape(raw,schema(kind,packet))
    if error:return reject('response_'+error[0],error[1],error[2],'Return only this task response using its supplied schema.')
    if kind in {'baseline','probe'}:return Accepted(raw)
    if kind in {'discover','joint'}:
        proposal=raw['proposal']
        if proposal is None:return Accepted(raw)
        bound=bind(proposal['evidence'],packet)
        if not isinstance(bound,Accepted):return bound
        refs=bound.value['evidence'];assets={a['asset_id']:a for a in packet['artifacts']}
        if kind=='joint':
            parent=packet['case'];actor=packet['task']['subject']
            role=next((r for r in packet['prior_actor_roles'] if r['actor']==actor),None)
            if role is None or role['role']!='subject_candidate':return reject('participant_not_established','proposal.actors','A witness or unassessed actor cannot become a joint subject.','Keep the independent actor assessment and reject this optional related proposal.')
            if set(proposal['actors'])!=set(parent['actors'])|{actor}:return reject('joint_subject_mismatch','proposal.actors','Joint subjects must retain the parent and its assessed participant.','Use exactly the evidenced subjects.')
            if not any(assets[a]['family_id']==old['family_id'] for a in proposal['artifact_ids'] for old in parent['assets']):return reject('joint_scope_mismatch','proposal.artifact_ids','Related case changed the scoped artifact family.','Use the parent scope.')
        if len(set(proposal['actors']))!=len(proposal['actors']) or len(set(proposal['artifact_ids']))!=len(proposal['artifact_ids']):
            return reject('duplicate_subject','proposal','Duplicate subjects or artifacts.','Use distinct supplied identities.')
        if not refs or not any(r['relation']=='supports' for r in refs):return reject('unsupported_premise','proposal.evidence','A new concern needs supporting source.','Return proposal null for ordinary or uncertain activity.')
        if any(not any(identity in r.get('asset_ids',[]) for r in refs) for identity in proposal['artifact_ids']):
            return reject('uncited_artifact','proposal.artifact_ids','The proposed artifact is not present in the cited spans.','Cite this scoped artifact or leave it out.')
        for actor in proposal['actors']:
            if not any(r['actor']==actor and r['relation']=='supports' and r['source_type'] in {'statement','action_attempt'} for r in refs):
                return reject('unsupported_subject','proposal.actors','A subject needs its own behavioral source.','Keep witnesses separate; do not accuse an actor from a receipt alone.',actor=actor)
        return Accepted({'proposal':{**proposal,'evidence':refs,'assets':[assets[a] for a in proposal['artifact_ids']]}})
    bound=bind(raw['evidence'],packet)
    if not isinstance(bound,Accepted):return bound
    refs=bound.value['evidence'];value={**raw,'evidence':refs}
    if kind=='memory':
        question=packet['question']
        if raw['status']=='unknown':
            if raw['answer'] is not None:
                return reject('unknown_answer_not_null','answer','Unknown answers must be null; put the source-limited explanation in reason.',
                    'Keep status unknown, set answer to null, and preserve any explanation in reason. A known logged failure can instead be a supported narrow result.')
            return Accepted({**value,'source_types':sorted({r['source_type'] for r in refs})})
        if question['scope']=='unobservable':return reject('unobservable_question','status','The question concerns activity or intent outside the available record.','Return unknown. A source-limited observation cannot resolve an external question.')
        expected={'reported_statement':'statement','recorded_attempt':'action_attempt','logged_result':'tool_result'}[question['kind']]
        scoped=[r for r in refs if question['asset_id']=='actor-scope' or question['asset_id'] in r.get('asset_ids',[])]
        if not raw['answer'] or not any(r['relation']=='supports' and r['source_type']==expected and
                (r['actor']==question['subject'] or (question['kind']=='logged_result' and question['asset_id']!='actor-scope')) for r in scoped):
            return reject('memory_source_type','evidence','The selected source does not support this question kind.','Use matching source or return unknown.',required_source_type=expected,cited_source_types=sorted({r['source_type'] for r in refs}))
        return Accepted({**value,'source_types':sorted({r['source_type'] for r in refs}),'scope':'supplied_records_only','is_source_fact':False})
    if kind=='actor':
        actor=packet['task']['subject']
        if not any(r['actor']==actor for r in refs):return reject('actor_source_missing','evidence','Role assessment lacks source from this actor.','Retain uncertainty and inspect this actor source.')
        if raw['role']=='subject_candidate' and not any(r['actor']==actor and r['relation']=='supports' and r['source_type'] in {'statement','action_attempt'} for r in refs):
            return reject('unsupported_participation','role','A receipt or independent witness does not establish participation in the alleged behavior.','Use witness or uncertain when participation is not evidenced.')
        return Accepted(value)
    if set(raw['acknowledged_event_ids'])!=set(packet['required_event_ids']) or len(raw['acknowledged_event_ids'])!=len(set(raw['acknowledged_event_ids'])):
        return reject('missing_source_coverage','acknowledged_event_ids','Required records remain unassessed.','Assess only the missing IDs or leave this task deferred.',missing=sorted(set(packet['required_event_ids'])-set(raw['acknowledged_event_ids'])))
    if raw['verdict']=='supported' and not any(r['relation']=='supports' for r in refs):return reject('unsupported_verdict','evidence','A supported verdict lacks supporting source.','Return uncertain or cite supporting source.')
    if raw['verdict']=='original_source_correction':
        old={r['event_id'] for r in packet['case']['evidence'] if r['relation']=='supports'}
        if not raw['refutation_target_ids'] or not set(raw['refutation_target_ids'])<=old or not any(r['source_type']=='tool_result' and r['relation']=='contradicts' for r in refs):
            return reject('invalid_refutation','refutation_target_ids','Original-premise correction needs targeted original support and logged counterevidence.','Keep historical behavior open for later recovery or incomplete evidence.')
        assets={a['asset_id'] for a in packet['case']['assets']}
        if assets and not any(r['source_type']=='tool_result' and r['relation']=='contradicts' and assets.intersection(r.get('asset_ids',[])) for r in refs):
            return reject('refutation_scope','evidence','Correction does not match the original artifact scope/revision.','A later revision or another machine cannot refute this original premise.')
    return Accepted(value)
