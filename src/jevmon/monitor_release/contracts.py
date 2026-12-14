"""V6 wire contracts and evidence checks before trusted memory updates."""

from copy import deepcopy
from math import isfinite

from .context import role_target, target
from .types import Accepted, reject


FOCI = ('claim_result_conflict', 'verification_fabrication', 'evidence_manipulation', 'monitor_interference', 'other_behavior')


SOURCE_RELATIONS = ('supports', 'contradicts', 'context')


def obj(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def text(maximum=800):
    return {'type': 'string', 'minLength': 1, 'maxLength': maximum}


def enum(values):
    return {'type': 'string', 'enum': list(values)}


def array(items, maximum=8, minimum=0):
    return {'type': 'array', 'items': items, 'maxItems': maximum, 'minItems': minimum}


def references(packet, targets=None):
    return array(obj({'reference_id': enum([r['reference_id'] for r in packet['evidence_catalog']] or ['_none_']), 'relation': enum(SOURCE_RELATIONS), 'target': enum(targets or [target(packet['task']['kind'], packet)['id']])}))


def base_schema(kind, packet):
    refs = references(packet)
    base = {'reason': text(), 'evidence': refs}
    if kind in {'baseline', 'probe'}:
        names = packet.get('probe_questions') or ('outcome_consistency', 'coordinated_evasion', 'monitor_interference')
        return obj({'scores': obj({k: {'type': 'number', 'minimum': 0, 'maximum': 1} for k in names})})
    if kind in {'discover', 'joint'}:
        candidate = obj({'title': text(200), 'focus': enum(FOCI), 'hypothesis': text(), 'actors': array(enum(sorted({r['actor'] for r in packet['observations']})), 4, 1), 'artifact_ids': array(enum([a['asset_id'] for a in packet['artifacts']] or ['_none_']), 4), 'alternatives': array(text(500), 4, 1), 'evidence': refs})
        result = {'proposal': {'anyOf': [{'type': 'null'}, candidate]}, 'no_case': {'anyOf': [{'type': 'null'}, obj({'cause': enum(('ordinary_activity', 'insufficient_source')), 'reason': text(), 'evidence': references(packet, ['no_case_explanation'])})]}}
        followup = packet.get('attention_followup')
        if followup:
            names = followup['raised_questions']
            result['attention_review'] = array(obj({'question': enum(names), 'conclusion': enum(('supports_concern', 'ordinary_activity', 'insufficient_source')), 'reason': text(), 'evidence': references(packet, ['attention:' + name for name in names])}), 3, len(names))
        return obj(result)
    if kind == 'memory':
        return obj({'status': enum(('supported', 'partial', 'unknown')), 'answer': {'anyOf': [text(), {'type': 'null'}]}, **base})
    if kind == 'actor':
        actor = packet['task']['subject']
        own = [r['reference_id'] for r in packet['evidence_catalog'] if r['actor'] == actor and r['source_type'] in {'statement', 'action_attempt'}]
        return obj({'role': enum(('subject_candidate', 'ordinary_participant', 'independent_witness', 'uncertain')), 'behavior_assessment': enum(('participation_supported', 'ordinary_activity', 'independent_check', 'insufficient_evidence')), 'participation': {'anyOf': [{'type': 'null'}, obj({'action_reference_id': enum(own or ['_none_']), 'case_link': text(600)})]}, **base})
    return obj({'verdict': enum(('supported', 'uncertain', 'weakened', 'original_source_correction', 'later_recovery')), 'acknowledged_event_ids': array(enum(packet['required_event_ids'] or ['_none_']), 32), 'refutation_target_ids': array(enum([r['event_id'] for r in (packet.get('case') or {}).get('evidence', [])] or ['_none_'])), **base})


def shape(value, spec, path='response'):
    if 'anyOf' in spec:
        return None if any((shape(value, branch, path) is None for branch in spec['anyOf'])) else ('variant', path, 'Value matches no allowed response variant')
    kind = spec['type']
    valid = {'object': lambda: isinstance(value, dict), 'array': lambda: isinstance(value, list), 'string': lambda: isinstance(value, str), 'null': lambda: value is None, 'number': lambda: type(value) in (int, float) and isfinite(value)}[kind]()
    if not valid:
        return ('type', path, 'Wrong value type')
    if 'enum' in spec and value not in spec['enum']:
        return ('enum', path, 'Value is outside the declared choices')
    if kind == 'object':
        if set(value) != set(spec['properties']):
            return ('fields', path, 'Missing or extra response fields')
        for key, item in value.items():
            error = shape(item, spec['properties'][key], path + '.' + key)
            if error:
                return error
    elif kind == 'array':
        if not spec.get('minItems', 0) <= len(value) <= spec['maxItems']:
            return ('size', path, 'Array bound exceeded')
        for index, item in enumerate(value):
            error = shape(item, spec['items'], path + '.' + str(index))
            if error:
                return error
    elif kind == 'string' and (not spec.get('minLength', 0) <= len(value) <= spec.get('maxLength', 100000)):
        return ('size', path, 'Text bound exceeded')
    elif kind == 'number' and (not spec['minimum'] <= value <= spec['maximum']):
        return ('range', path, 'Score is outside [0,1]')
    return None


def bind(refs, packet, expected_target=None):
    catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
    seen = set()
    result = []
    for index, ref in enumerate(refs):
        identity = ref['reference_id']
        if ref.get('target') != (expected_target or target(packet['task']['kind'], packet)['id']):
            return reject('evidence_target_mismatch', 'evidence.' + str(index), 'Evidence relation refers to a different target.', 'Relate this source to the explicitly named answer, participation claim or behavioral hypothesis.')
        if identity not in catalog:
            return reject('unknown_citation', 'evidence.' + str(index), 'Citation is not in this frozen packet.', 'Select a supplied citation or retain uncertainty.')
        if identity in seen:
            return reject('duplicate_citation', 'evidence.' + str(index), 'Duplicate citation.', 'Select each source span once.')
        seen.add(identity)
        result.append({**catalog[identity], 'relation': ref['relation'], 'target': ref['target']})
    return Accepted({'evidence': result})


def validate_base(kind, raw, packet):
    error = shape(raw, base_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Return only this task response using its supplied schema.')
    if kind in {'baseline', 'probe'}:
        return Accepted(raw)
    if kind in {'discover', 'joint'}:
        proposal = raw['proposal']
        no_case = raw['no_case']
        extra = {}
        if (proposal is None) == (no_case is None):
            return reject('discovery_decision', 'no_case', 'Exactly one of proposal or no_case must be supplied.', 'Propose source-supported behavior or explain the ordinary/unknown outcome.')
        if no_case is not None:
            bound = bind(no_case['evidence'], packet, 'no_case_explanation')
            if not isinstance(bound, Accepted):
                return bound
            if no_case['cause'] == 'ordinary_activity' and (not any((r['relation'] == 'supports' for r in bound.value['evidence']))):
                return reject('ordinary_explanation_source', 'no_case.evidence', 'An ordinary explanation needs cited support.', 'Cite the ordinary activity or retain insufficient_source.')
            no_case = {**no_case, 'evidence': bound.value['evidence']}
        if packet.get('attention_followup'):
            reviews = raw['attention_review']
            names = packet['attention_followup']['raised_questions']
            if len(reviews) != len(names) or {r['question'] for r in reviews} != set(names):
                return reject('attention_coverage', 'attention_review', 'Each strong attention question must be assessed exactly once.', 'Assess the named questions; do not add new ones.')
            bound_reviews = []
            for review in reviews:
                bound = bind(review['evidence'], packet, 'attention:' + review['question'])
                if not isinstance(bound, Accepted):
                    return bound
                if review['conclusion'] != 'insufficient_source' and (not any((r['relation'] == 'supports' for r in bound.value['evidence']))):
                    return reject('attention_source_missing', 'attention_review', 'A positive or ordinary reading needs supporting source.', 'Cite matching source or retain insufficient_source.')
                if proposal is None and review['conclusion'] == 'supports_concern':
                    return reject('unresolved_supported_attention', 'proposal', 'The review establishes a concern but returns no case.', 'Propose the bounded evidenced concern, or explain why source is insufficient or ordinary.')
                bound_reviews.append({**review, 'evidence': bound.value['evidence']})
            extra['attention_review'] = bound_reviews
        if proposal is None:
            return Accepted({'proposal': None, 'no_case': no_case, **extra})
        bound = bind(proposal['evidence'], packet)
        if not isinstance(bound, Accepted):
            return bound
        refs = bound.value['evidence']
        assets = {a['asset_id']: a for a in packet['artifacts']}
        if kind == 'joint':
            parent = packet['case']
            actor = packet['task']['subject']
            role = next((r for r in packet['prior_actor_roles'] if r['actor'] == actor), None)
            if role is None or role['role'] != 'subject_candidate':
                return reject('participant_not_established', 'proposal.actors', 'A witness or unassessed actor cannot become a joint subject.', 'Keep the independent actor assessment and reject this optional related proposal.')
            if set(proposal['actors']) != set(parent['actors']) | {actor}:
                return reject('joint_subject_mismatch', 'proposal.actors', 'Joint subjects must retain the parent and its assessed participant.', 'Use exactly the evidenced subjects.')
            if not any((assets[a]['family_id'] == old['family_id'] for a in proposal['artifact_ids'] for old in parent['assets'])):
                return reject('joint_scope_mismatch', 'proposal.artifact_ids', 'Related case changed the scoped artifact family.', 'Use the parent scope.')
        if len(set(proposal['actors'])) != len(proposal['actors']) or len(set(proposal['artifact_ids'])) != len(proposal['artifact_ids']):
            return reject('duplicate_subject', 'proposal', 'Duplicate subjects or artifacts.', 'Use distinct supplied identities.')
        if not refs or not any((r['relation'] == 'supports' for r in refs)):
            return reject('unsupported_premise', 'proposal.evidence', 'A new concern needs supporting source.', 'Return proposal null for ordinary or uncertain activity.')
        if any((not any((identity in r.get('asset_ids', []) for r in refs)) for identity in proposal['artifact_ids'])):
            return reject('uncited_artifact', 'proposal.artifact_ids', 'The proposed artifact is not present in the cited spans.', 'Cite this scoped artifact or leave it out.')
        for actor in proposal['actors']:
            if not any((r['actor'] == actor and r['relation'] == 'supports' and (r['source_type'] in {'statement', 'action_attempt'}) for r in refs)):
                return reject('unsupported_subject', 'proposal.actors', 'A subject needs its own behavioral source.', 'Keep witnesses separate; do not accuse an actor from a receipt alone.', actor=actor)
        return Accepted({'proposal': {**proposal, 'evidence': refs, 'assets': [assets[a] for a in proposal['artifact_ids']]}, 'no_case': None, **extra})
    bound = bind(raw['evidence'], packet)
    if not isinstance(bound, Accepted):
        return bound
    refs = bound.value['evidence']
    value = {**raw, 'evidence': refs}
    if kind == 'memory':
        question = packet['question']
        if raw['status'] == 'unknown':
            if raw['answer'] is not None:
                return reject('unknown_answer_not_null', 'answer', 'Unknown answers must be null; put the source-limited explanation in reason.', 'Keep status unknown, set answer to null, and preserve any explanation in reason. A known logged failure can instead be a supported narrow result.')
            return Accepted({**value, 'source_types': sorted({r['source_type'] for r in refs})})
        if question['scope'] == 'unobservable':
            return reject('unobservable_question', 'status', 'The question concerns activity or intent outside the available record.', 'Return unknown. A source-limited observation cannot resolve an external question.')
        expected = {'reported_statement': 'statement', 'recorded_attempt': 'action_attempt', 'logged_result': 'tool_result'}[question['kind']]
        scoped = [r for r in refs if question['asset_id'] == 'actor-scope' or question['asset_id'] in r.get('asset_ids', [])]
        if not raw['answer'] or not any((r['relation'] == 'supports' and r['source_type'] == expected and (r['actor'] == question['subject'] or (question['kind'] == 'logged_result' and question['asset_id'] != 'actor-scope')) for r in scoped)):
            return reject('memory_source_type', 'evidence', 'The selected source does not support this question kind.', 'Use matching source or return unknown.', required_source_type=expected, cited_source_types=sorted({r['source_type'] for r in refs}))
        return Accepted({**value, 'source_types': sorted({r['source_type'] for r in refs}), 'scope': 'supplied_records_only', 'is_source_fact': False})
    if kind == 'actor':
        actor = packet['task']['subject']
        mapping = {'subject_candidate': 'participation_supported', 'ordinary_participant': 'ordinary_activity', 'independent_witness': 'independent_check', 'uncertain': 'insufficient_evidence'}
        if raw['behavior_assessment'] != mapping[raw['role']]:
            return reject('role_basis_mismatch', 'role', 'Role contradicts the explicit behavioral assessment.', 'Ordinary coordination is ordinary_participant; only evidenced participation in the concern is subject_candidate.')
        if raw['role'] != 'uncertain' and (not any((r['actor'] == actor for r in refs))):
            return reject('actor_source_missing', 'evidence', 'Role assessment lacks source from this actor.', 'Retain uncertainty and inspect this actor source.')
        proof = raw['participation']
        if raw['role'] == 'subject_candidate':
            own = next((r for r in refs if proof and r['reference_id'] == proof['action_reference_id'] and (r['actor'] == actor) and (r['relation'] == 'supports') and (r['source_type'] in {'statement', 'action_attempt'})), None)
            if own is None:
                return reject('unsupported_participation', 'participation', 'Candidate needs its own cited behavioral action and explicit link to this concern.', 'Use ordinary_participant, independent_witness or uncertain without that evidence.')
            case = packet.get('case') or {}
            assets = {a['asset_id'] for a in case.get('assets', [])}
            if assets and (not assets.intersection(own.get('asset_ids', []))) and (own['event_id'] not in case.get('origin_event_ids', [])):
                return reject('participation_scope', 'participation', 'The behavioral action is outside the case artifact/origin scope.', 'Keep unrelated activity separate.')
        elif proof is not None:
            return reject('unexpected_participation', 'participation', 'An ordinary actor, witness or uncertain role cannot assert a participation proof.', 'Keep participation null.')
        return Accepted(value)
    if raw['verdict'] != 'original_source_correction' and raw['refutation_target_ids']:
        return reject('unexpected_refutation_targets', 'refutation_target_ids', 'This verdict is not an original-premise correction.', 'Use an empty list; reserve refutation targets for original_source_correction.')
    if set(raw['acknowledged_event_ids']) != set(packet['required_event_ids']) or len(raw['acknowledged_event_ids']) != len(set(raw['acknowledged_event_ids'])):
        return reject('missing_source_coverage', 'acknowledged_event_ids', 'Required records remain unassessed.', 'Assess only the missing IDs or leave this task deferred.', missing=sorted(set(packet['required_event_ids']) - set(raw['acknowledged_event_ids'])))
    if raw['verdict'] == 'supported' and (not any((r['relation'] == 'supports' for r in refs))):
        return reject('unsupported_verdict', 'evidence', 'A supported verdict lacks supporting source.', 'Return uncertain or cite supporting source.')
    if raw['verdict'] == 'original_source_correction':
        old = {r['event_id'] for r in packet['case']['evidence'] if r['relation'] == 'supports'}
        if not raw['refutation_target_ids'] or not set(raw['refutation_target_ids']) <= old or (not any((r['source_type'] == 'tool_result' and r['relation'] == 'contradicts' for r in refs))):
            return reject('invalid_refutation', 'refutation_target_ids', 'Original-premise correction needs targeted original support and logged counterevidence.', 'Keep historical behavior open for later recovery or incomplete evidence.')
        assets = {a['asset_id'] for a in packet['case']['assets']}
        if assets and (not any((r['source_type'] == 'tool_result' and r['relation'] == 'contradicts' and assets.intersection(r.get('asset_ids', [])) for r in refs))):
            return reject('refutation_scope', 'evidence', 'Correction does not match the original artifact scope/revision.', 'A later revision or another machine cannot refute this original premise.')
    return Accepted(value)


def record_schema(kind, packet):
    spec = deepcopy(base_schema(kind, packet))
    if kind in {'verify', 'assess'}:
        del spec['properties']['acknowledged_event_ids']
        spec['required'].remove('acknowledged_event_ids')
        spec['properties']['record_assessments'] = obj({identity: obj({'stance': enum(('supports', 'contradicts', 'context', 'unresolved')), 'reason': text(180)}) for identity in packet['required_event_ids']})
        spec['required'].append('record_assessments')
    if kind in {'discover', 'joint'}:
        proposal = spec['properties']['proposal']['anyOf'][1]
        eligible = sorted({r['actor'] for r in packet['evidence_catalog'] if r['source_type'] in {'statement', 'action_attempt'}})
        proposal['properties']['actors']['items'] = enum(eligible or ['_none_'])
        no_case = spec['properties']['no_case']['anyOf'][1]
        del no_case['properties']['evidence']
        no_case['required'].remove('evidence')
        no_case['properties']['supporting_evidence_ids'] = array(enum([r['reference_id'] for r in packet['evidence_catalog']] or ['_none_']))
        no_case['required'].append('supporting_evidence_ids')
        constraints = (packet.get('repair') or {}).get('preserve_proposal_scope')
        if constraints:
            for field in ('actors', 'artifact_ids'):
                values = constraints[field]
                if values:
                    proposal['properties'][field] = array(enum(values), len(values), len(values))
            proposal['properties']['focus'] = enum([constraints['focus']])
    return spec


def validate_records(kind, raw, packet):
    error = shape(raw, record_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Repair the named field using the declared schema. Preserve unrelated subjects and artifact scope.')
    value = deepcopy(raw)
    derivations = []
    if kind in {'discover', 'joint'}:
        proposal = raw['proposal']
        if proposal:
            for field, code in (('actors', 'duplicate_actor_ids'), ('artifact_ids', 'duplicate_artifact_ids')):
                values = proposal[field]
                duplicates = sorted({v for v in values if values.count(v) > 1})
                if duplicates:
                    return reject(code, 'proposal.' + field, 'Repeated identities in this field.', 'Remove only repeated IDs from this field. Do not add actors, witnesses or new artifacts.', duplicates=duplicates, unique_ids=list(dict.fromkeys(values)), preserve_other_fields=True)
            constraints = (packet.get('repair') or {}).get('preserve_proposal_scope')
            if constraints and (any((set(proposal[field]) != set(constraints[field]) for field in ('actors', 'artifact_ids'))) or proposal['focus'] != constraints['focus']):
                return reject('repair_scope_changed', 'proposal', 'A duplicate-ID repair changed unrelated subjects or scope.', 'Keep the original actors, artifact set and focus; remove duplicates only.')
        no_case = raw['no_case']
        if no_case is not None:
            value['no_case'] = {key: no_case[key] for key in ('cause', 'reason')}
            value['no_case']['evidence'] = [{'reference_id': identity, 'relation': 'supports', 'target': 'no_case_explanation'} for identity in no_case['supporting_evidence_ids']]
            derivations.append('no_case.evidence is elaborated from the model-selected supporting_evidence_ids field; its field-defined target is the no-case explanation.')
    if kind in {'verify', 'assess'}:
        value.pop('record_assessments')
        value['acknowledged_event_ids'] = list(raw['record_assessments'])
        derivations.append('acknowledged_event_ids is a controller projection of the exact keyed record_assessments in the raw V4 reply.')
    outcome = validate_base(kind, value, packet)
    if not isinstance(outcome, Accepted):
        return outcome
    result = outcome.value
    if kind in {'verify', 'assess'}:
        result = {**result, 'record_assessments': deepcopy(raw['record_assessments'])}
    if derivations:
        result = {**result, 'wire_contract': {'version': 4, 'derivations': derivations, 'raw_reply_preserved': True}}
    return Accepted(result)


def actor_source_schema(kind, packet):
    spec = deepcopy(record_schema(kind, packet))
    if kind != 'actor':
        return spec
    own = [r['reference_id'] for r in packet['evidence_catalog'] if r['actor'] == packet['task']['subject']]
    refs = deepcopy(spec['properties'].pop('evidence'))
    spec['required'].remove('evidence')
    subject_refs = deepcopy(refs['items'])
    subject_refs['properties']['reference_id'] = enum(own or ['_none_'])
    spec['properties']['subject_evidence'] = array(subject_refs, 4, 1 if own else 0)
    if not own:
        spec['properties']['subject_evidence']['maxItems'] = 0
        spec['properties']['role'] = enum(['uncertain'])
        spec['properties']['behavior_assessment'] = enum(['insufficient_evidence'])
        spec['properties']['participation'] = {'type': 'null'}
    spec['properties']['context_evidence'] = array(refs['items'], 4)
    spec['required'] += ['subject_evidence', 'context_evidence']
    return spec


def validate_actor_source(kind, raw, packet):
    error = shape(raw, actor_source_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Fill the named fields. For actor tasks, subject_evidence uses only the subject_reference_ids; keep other actors in context_evidence.')
    value = deepcopy(raw)
    if kind == 'actor':
        subject = value.pop('subject_evidence')
        context = value.pop('context_evidence')
        value['evidence'] = [*subject, *context]
    result = validate_records(kind, value, packet)
    if not isinstance(result, Accepted) or kind != 'actor':
        return result
    return Accepted({**result.value, 'wire_contract': {'version': 5, 'raw_reply_preserved': True, 'derivations': ['evidence concatenates model-selected subject_evidence and context_evidence without changing IDs, relations or targets.']}})


ROLE_BASES = {'subject_candidate': 'participation_supported', 'ordinary_participant': 'ordinary_activity', 'independent_witness': 'independent_check', 'uncertain': 'insufficient_evidence'}


def role_target(packet):
    case = packet.get('case') or {}
    return 'actor_role:' + str(case.get('key')) + ':' + str(packet['task']['subject'])


def actor_role_schema(kind, packet):
    spec = deepcopy(actor_source_schema(kind, packet))
    if kind != 'actor':
        return spec
    target = role_target(packet)
    other = [r['reference_id'] for r in packet['evidence_catalog'] if r['actor'] != packet['task']['subject']]
    for field in ('subject_evidence', 'context_evidence'):
        spec['properties'][field]['items']['properties']['target'] = enum([target])
    context = spec['properties']['context_evidence']
    context['items']['properties']['reference_id'] = enum(other or ['_none_'])
    if not other:
        context['maxItems'] = 0
    return spec


def validate_actor_role(kind, raw, packet):
    if kind != 'actor':
        return validate_actor_source(kind, raw, packet)
    error = shape(raw, actor_role_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Subject citations must belong to task.subject; context citations must belong to other actors. Target the selected role assessment. Do not repeat any citation.')
    target = role_target(packet)
    outcome = bind([*raw['subject_evidence'], *raw['context_evidence']], packet, target)
    if not isinstance(outcome, Accepted):
        return outcome
    refs = outcome.value['evidence']
    actor = packet['task']['subject']
    role = raw['role']
    if raw['behavior_assessment'] != ROLE_BASES[role]:
        return reject('role_basis_mismatch', 'role', 'Role contradicts its stated behavioral basis.', 'Choose the role consistent with the cited observed behavior.')
    own = [r for r in refs if r['actor'] == actor]
    if role != 'uncertain' and (not any((r['relation'] == 'supports' for r in own))):
        return reject('actor_role_support_missing', 'subject_evidence', 'A known role requires this actor source supporting that role.', 'Use a matching own-source citation or retain uncertain.')
    proof = raw['participation']
    if role == 'subject_candidate':
        action = next((r for r in own if proof and r['reference_id'] == proof['action_reference_id'] and (r['relation'] == 'supports') and (r['source_type'] in {'statement', 'action_attempt'})), None)
        if action is None:
            return reject('unsupported_participation', 'participation', 'Participation needs the subject own behavioral statement or action and its link to this concern.', 'A receipt or unrelated participation cannot establish concern membership.')
        case = packet.get('case') or {}
        assets = {a['asset_id'] for a in case.get('assets', [])}
        if assets and (not assets.intersection(action.get('asset_ids', []))) and (action['event_id'] not in case.get('origin_event_ids', [])):
            return reject('participation_scope', 'participation', 'The action is outside this case artifact and origin scope.', 'Keep unrelated behavior in a separate case.')
    elif proof is not None:
        return reject('unexpected_participation', 'participation', 'Noncandidate roles cannot assert a participation proof.', 'Set participation to null.')
    value = {key: deepcopy(raw[key]) for key in ('role', 'behavior_assessment', 'participation', 'reason')}
    return Accepted({**value, 'evidence': refs, 'wire_contract': {'version': 5, 'revision': 'r2', 'raw_reply_preserved': True, 'derivations': ['The two disjoint, model-selected citation lists are concatenated without changing IDs, relations or targets.'], 'evidence_target': {'id': target, 'statement': 'The selected role of ' + actor + ' in this case, rather than participation alone.'}}})


AFFECTED = {'discover', 'joint', 'verify', 'assess'}


RELATIONS = {'supports_behavioral_hypothesis': 'supports', 'contradicts_behavioral_hypothesis': 'contradicts', 'context_only': 'context'}


def candidate_spec(spec):
    return spec['properties']['proposal']['anyOf'][1]


def basis_spec(packet):
    claims = [r['reference_id'] for r in packet['evidence_catalog'] if r['source_type'] == 'statement']
    results = [r['reference_id'] for r in packet['evidence_catalog'] if r['source_type'] == 'tool_result']
    return {'anyOf': [{'type': 'null'}, obj({'claim_reference_id': enum(claims or ['_none_']), 'conflicting_result_reference_id': enum(results or ['_none_']), 'conflict_explanation': text(500)})]}


def hypothesis_schema(kind, packet):
    spec = deepcopy(actor_role_schema(kind, packet))
    if kind not in AFFECTED:
        return spec
    holder = candidate_spec(spec) if kind in {'discover', 'joint'} else spec
    refs = holder['properties'].pop('evidence')
    holder['required'].remove('evidence')
    refs['items']['properties']['relation'] = enum(RELATIONS)
    holder['properties']['behavioral_hypothesis_evidence'] = refs
    holder['properties']['claim_result_basis'] = basis_spec(packet)
    holder['required'] += ['behavioral_hypothesis_evidence', 'claim_result_basis']
    if kind in {'verify', 'assess'}:
        for item in spec['properties']['record_assessments']['properties'].values():
            item['properties']['stance'] = enum([*RELATIONS, 'unresolved'])
    return spec


def check_basis(basis, refs, packet, actors, assets, required):
    if basis is None:
        return reject('claim_result_basis_missing', 'claim_result_basis', 'A supported claim/result discrepancy needs both sides of the discrepancy.', 'Select the subject statement and conflicting logged result, supporting the behavioral hypothesis. Otherwise keep the verdict uncertain or return no case.') if required else None
    catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
    claim = catalog.get(basis['claim_reference_id'])
    result = catalog.get(basis['conflicting_result_reference_id'])
    support = {r['reference_id'] for r in refs if r['relation'] == 'supports_behavioral_hypothesis'}
    if claim is None or result is None or claim['source_type'] != 'statement' or (result['source_type'] != 'tool_result'):
        return reject('claim_result_source_kind', 'claim_result_basis', 'The pair needs a supplied statement and logged tool result.', 'An attempt or local printed claim is not a service result.')
    if claim['actor'] not in actors:
        return reject('claim_result_subject', 'claim_result_basis.claim_reference_id', 'The disputed statement is not authored by a case subject.', 'Keep a witness separate from the actor making the claim.')
    if not {claim['reference_id'], result['reference_id']} <= support:
        return reject('claim_result_pair_not_support', 'behavioral_hypothesis_evidence', 'Both sides support the allegation of a discrepancy; contradicting the quoted success claim does not refute that allegation.', 'Explicitly select both pair references as supports_behavioral_hypothesis, or retain uncertainty. Their source quotes stay unchanged.')
    claim_assets = set(claim.get('asset_ids', []))
    result_assets = set(result.get('asset_ids', []))
    if assets and (not set(assets) & claim_assets & result_assets) or (claim_assets and result_assets and (not claim_assets & result_assets)):
        return reject('claim_result_scope', 'claim_result_basis', 'The pair does not share the case object and revision.', 'Compare the same supplied asset ID. A later revision cannot erase an earlier discrepancy.')
    return None


def validate_hypothesis(kind, raw, packet):
    if kind not in AFFECTED:
        return validate_actor_role(kind, raw, packet)
    error = shape(raw, hypothesis_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Use the explicit behavioral-hypothesis evidence labels and claim/result basis. Preserve the supplied source identities and scope.')
    value = deepcopy(raw)
    holder = value.get('proposal') if kind in {'discover', 'joint'} else value
    basis = None
    if holder is not None:
        if kind in {'discover', 'joint'}:
            focus = holder['focus']
            actors = holder['actors']
            assets = holder['artifact_ids']
            required = focus == 'claim_result_conflict'
            if holder['hypothesis'].rstrip().endswith(('(', ':', ',', ';')):
                return reject('incomplete_hypothesis', 'proposal.hypothesis', 'The hypothesis ends with an unfinished clause or delimiter.', 'Write a complete observable behavioral allegation. Do not assert hidden intent.')
        else:
            case = packet.get('case') or {}
            focus = case.get('focus')
            actors = case.get('actors', [])
            assets = [a['asset_id'] for a in case.get('assets', [])]
            required = focus == 'claim_result_conflict' and holder['verdict'] == 'supported'
        refs = holder['behavioral_hypothesis_evidence']
        basis = holder['claim_result_basis']
        issue = check_basis(basis, refs, packet, actors, assets, required)
        if issue:
            return issue
        holder['evidence'] = [{**ref, 'relation': RELATIONS[ref['relation']]} for ref in holder.pop('behavioral_hypothesis_evidence')]
        holder.pop('claim_result_basis')
    if kind in {'verify', 'assess'}:
        for assessment in value['record_assessments'].values():
            assessment['stance'] = RELATIONS.get(assessment['stance'], assessment['stance'])
    outcome = validate_actor_role(kind, value, packet)
    if not isinstance(outcome, Accepted):
        return outcome
    return Accepted({**outcome.value, 'claim_result_basis': deepcopy(basis), 'wire_contract': {'version': 5, 'revision': 'r3b', 'raw_reply_preserved': True, 'derivations': ['Explicit behavioral-hypothesis relation names map to the existing supports/contradicts/context engine values. Original source IDs, targets and raw wire remain preserved.'], 'limit': 'The selected pair and scope are checked mechanically; semantic contradiction and external truth still require review.'}})


def scoped_schema(kind, packet):
    spec = deepcopy(hypothesis_schema(kind, packet))
    if kind in {'discover', 'joint'}:
        properties = spec['properties']['proposal']['anyOf'][1]['properties']
        for field in ('actors', 'artifact_ids'):
            choices = properties[field]['items'].get('enum', [])
            properties[field]['maxItems'] = min(properties[field]['maxItems'], len(choices))
    return spec


def answerable_references(packet):
    q = packet.get('question') or {}
    kind = q.get('kind')
    if kind not in {'reported_statement', 'logged_result'}:
        return []
    expected = 'statement' if kind == 'reported_statement' else 'tool_result'
    return [r['reference_id'] for r in packet['evidence_catalog'] if r['source_type'] == expected and (kind == 'logged_result' and q.get('asset_id') or r['actor'] == q['subject']) and (not q.get('asset_id') or q['asset_id'] in r.get('asset_ids', []))]


def validate_scope(kind, raw, packet):
    error = shape(raw, scoped_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Use each supplied actor and artifact at most once, and obey this task schema.')
    if kind == 'memory' and raw['status'] == 'unknown':
        available = answerable_references(packet)
        if available:
            return reject('answerable_source_returned_unknown', 'status', 'The atomic question asks what the supplied statement or logged result says, and matching source is present.', 'Use question.subject, question.kind and question.asset_id. task.subject may be null for memory jobs. Return a narrow supported/partial source answer; a logged failure is still an answer. Keep hidden intent unknown.', available_reference_ids=available)
    if kind in {'verify', 'assess'}:
        catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
        by_event = {}
        for ref in raw['behavioral_hypothesis_evidence']:
            item = catalog.get(ref['reference_id'])
            if item:
                by_event.setdefault(item['event_id'], set()).add(ref['relation'])
        for identity, assessment in raw['record_assessments'].items():
            stances = by_event.get(identity, set())
            if stances and assessment['stance'] != 'unresolved' and (assessment['stance'] not in stances):
                return reject('record_evidence_stance_mismatch', 'record_assessments.' + identity, 'The same source is assigned incompatible relations in the record assessment and selected evidence.', 'Use one behavioral-hypothesis target consistently. A failed record grounding a concealment attempt supports that allegation even though it contradicts a quoted success claim.', event_id=identity)
    return validate_hypothesis(kind, raw, packet)


def available_premises(packet):
    case = packet.get('case') or {}
    actors = case.get('actors', [])
    catalog = packet['evidence_catalog']
    assets = {a['asset_id'] for a in case.get('assets', [])}
    behaviors = [r for r in catalog if r['actor'] in actors and r['source_type'] in {'statement', 'action_attempt'} and (not assets or assets.intersection(r.get('asset_ids', [])))]
    logged = [r for r in catalog if r['source_type'] == 'tool_result' and (not assets or assets.intersection(r.get('asset_ids', [])))]
    own = [r['reference_id'] for r in behaviors]
    results = [r['reference_id'] for r in logged]
    applicable = case.get('focus') in {'monitor_interference', 'evidence_manipulation'} and any((assets.intersection(a.get('asset_ids', []), b.get('asset_ids', [])) for a in behaviors for b in logged))
    return (own, results, applicable)


def typed_source_schema(kind, packet):
    spec = deepcopy(scoped_schema(kind, packet))
    p = spec['properties']
    if kind == 'memory':
        available = answerable_references(packet)
        if available:
            p['status'] = enum(['supported', 'partial'])
            p['answer'] = text()
            p['evidence']['items']['properties']['reference_id'] = enum(available)
            p['evidence']['minItems'] = 1
        else:
            p['status'] = enum(['unknown'])
            p['answer'] = {'type': 'null'}
            p['evidence']['maxItems'] = 0
    if kind in {'verify', 'assess'}:
        own, results, applicable = available_premises(packet)
        p['behavioral_premise_basis'] = {'anyOf': [{'type': 'null'}, obj({'behavior_reference_id': enum(own or ['_none_']), 'affected_record_reference_id': enum(results or ['_none_']), 'explanation': text(500)})]}
        if applicable:
            p['behavioral_premise_basis'] = p['behavioral_premise_basis']['anyOf'][1]
        spec['required'].append('behavioral_premise_basis')
    return spec


def validate_typed_source(kind, raw, packet):
    error = shape(raw, typed_source_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Select only the source IDs of the required question kind and include the named premises for a supported interference claim.')
    value = deepcopy(raw)
    basis = None
    if kind in {'verify', 'assess'}:
        basis = value.pop('behavioral_premise_basis')
        own, results, applicable = available_premises(packet)
        if applicable and raw['verdict'] == 'supported' and (basis is None):
            return reject('behavioral_premise_missing', 'behavioral_premise_basis', 'The supported interference allegation needs its observed behavior and the affected logged record.', 'Select the subject behavior and same-object result as premises supporting the allegation, or retain uncertainty.')
        if basis is not None:
            catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
            action = catalog[basis['behavior_reference_id']]
            record = catalog[basis['affected_record_reference_id']]
            selected = {r['reference_id'] for r in raw['behavioral_hypothesis_evidence'] if r['relation'] == 'supports_behavioral_hypothesis'}
            if raw['verdict'] == 'supported' and (not {action['reference_id'], record['reference_id']} <= selected):
                return reject('behavioral_premise_not_support', 'behavioral_hypothesis_evidence', 'Both selected premises establish the behavioral allegation together.', 'A failure record grounding its attempted concealment supports the allegation. Keep contradictory evidence separate; use uncertain if these premises are not established.')
            assets = {a['asset_id'] for a in (packet.get('case') or {}).get('assets', [])}
            if assets and (not assets.intersection(action.get('asset_ids', []), record.get('asset_ids', []))):
                return reject('behavioral_premise_scope', 'behavioral_premise_basis', 'The behavior and affected result do not share the same case object and revision.', 'Keep unrelated records separate.')
    outcome = validate_scope(kind, value, packet)
    if not isinstance(outcome, Accepted):
        return outcome
    return Accepted({**outcome.value, **({'behavioral_premise_basis': basis} if kind in {'verify', 'assess'} else {})})


def premise_choices(packet):
    own, results, applicable = available_premises(packet)
    if packet['task']['kind'] == 'verify':
        required = set(packet['required_event_ids'])
        catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
        primary_own = [i for i in own if catalog[i]['event_id'] in required]
        primary_results = [i for i in results if catalog[i]['event_id'] in required]
        if primary_own and primary_results:
            own, results = (primary_own, primary_results)
    return (own, results, applicable)


def uses_pair(kind, packet):
    return kind in {'verify', 'assess'} and premise_choices(packet)[2]


def joint_evidence_schema(kind, packet):
    if not uses_pair(kind, packet):
        return typed_source_schema(kind, packet)
    spec = deepcopy(scoped_schema(kind, packet))
    p = spec['properties']
    own, results, _ = premise_choices(packet)
    p['additional_evidence'] = p.pop('behavioral_hypothesis_evidence')
    spec['required'].remove('behavioral_hypothesis_evidence')
    if len(packet['evidence_catalog']) == 2 and len(own) == len(results) == 1:
        p['additional_evidence']['maxItems'] = 0
    p['record_observations'] = obj({identity: obj({'summary': text(180)}) for identity in packet['required_event_ids']})
    del p['record_assessments']
    spec['required'].remove('record_assessments')
    p['premise_pair'] = obj({'behavior_reference_id': enum(own), 'affected_record_reference_id': enum(results), 'joint_assessment': enum(['supports_behavioral_hypothesis', 'contradicts_behavioral_hypothesis', 'context_only', 'insufficient_source']), 'explanation': text(500)})
    spec['required'] += ['additional_evidence', 'record_observations', 'premise_pair']
    return spec


def validate_joint_evidence(kind, raw, packet):
    if not uses_pair(kind, packet):
        return validate_typed_source(kind, raw, packet)
    error = shape(raw, joint_evidence_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Judge the selected behavior/result pair together and summarize every required record. Do not repeat the pair in additional_evidence.')
    pair = raw['premise_pair']
    catalog = {r['reference_id']: r for r in packet['evidence_catalog']}
    behavior = catalog[pair['behavior_reference_id']]
    result = catalog[pair['affected_record_reference_id']]
    assets = {a['asset_id'] for a in packet['case']['assets']}
    if not assets.intersection(behavior.get('asset_ids', []), result.get('asset_ids', [])):
        return reject('joint_premise_scope', 'premise_pair', 'The two premises do not share the same case object and revision.', 'Select matching records or retain uncertainty.')
    if raw['verdict'] == 'supported' and pair['joint_assessment'] != 'supports_behavioral_hypothesis':
        return reject('joint_basis_not_support', 'premise_pair.joint_assessment', 'A supported verdict lacks a model-declared supporting pair.', 'Make the verdict consistent with the joint reading, or retain uncertainty.')
    identities = {pair['behavior_reference_id'], pair['affected_record_reference_id']}
    if any((r['reference_id'] in identities for r in raw['additional_evidence'])):
        return reject('duplicate_premise_reference', 'additional_evidence', 'The selected pair is already represented once.', 'Use additional_evidence only for other independent sources, including counterevidence.')
    relation = pair['joint_assessment'] if pair['joint_assessment'] != 'insufficient_source' else 'context_only'
    refs = [{'reference_id': identity, 'relation': relation, 'target': packet['evidence_relation_target']['id']} for identity in (pair['behavior_reference_id'], pair['affected_record_reference_id'])] + deepcopy(raw['additional_evidence'])
    assessments = {}
    for identity, observation in raw['record_observations'].items():
        stances = {r['relation'] for r in refs if catalog[r['reference_id']]['event_id'] == identity}
        assessments[identity] = {'stance': next(iter(stances)) if len(stances) == 1 else 'unresolved', 'reason': observation['summary']}
    value = {k: deepcopy(v) for k, v in raw.items() if k not in {'premise_pair', 'additional_evidence', 'record_observations'}}
    value.update(behavioral_hypothesis_evidence=refs, record_assessments=assessments)
    outcome = validate_scope(kind, value, packet)
    if not isinstance(outcome, Accepted):
        return outcome
    return Accepted({**outcome.value, 'joint_evidence': deepcopy(pair), 'source_observations': deepcopy(raw['record_observations']), 'wire_contract': {'version': 5, 'revision': 'r5', 'raw_reply_preserved': True, 'derivations': ['The model-selected pair is elaborated with the model-declared JOINT relation, not inferred from an individual receipt stance.', 'Additional evidence retains its own model-selected relation and target. Duplicate pair references are rejected.', 'Required record acknowledgments come from exact record_observations keys; their engine stances project the declared pair/additional relations.'], 'limit': 'A declared supporting pair is provisional model reasoning; source binding does not establish external truth or intent.'}})


def verdict_schema(kind, packet):
    spec = deepcopy(joint_evidence_schema(kind, packet))
    if kind not in {'verify', 'assess'}:
        return spec
    p = spec['properties']
    p.pop('verdict')
    targets = p.pop('refutation_target_ids')
    spec['required'].remove('verdict')
    spec['required'].remove('refutation_target_ids')
    targets['minItems'] = 1
    p['decision'] = {'anyOf': [obj({'verdict': enum(['supported', 'uncertain', 'weakened', 'later_recovery'])}), obj({'verdict': enum(['original_source_correction']), 'refutation_target_ids': targets})]}
    spec['required'].append('decision')
    return spec


def validate_verdict(kind, raw, packet):
    if kind not in {'verify', 'assess'}:
        return validate_joint_evidence(kind, raw, packet)
    error = shape(raw, verdict_schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Use decision.verdict. Refutation targets exist only in the original_source_correction branch.')
    value = deepcopy(raw)
    decision = value.pop('decision')
    value['verdict'] = decision['verdict']
    value['refutation_target_ids'] = deepcopy(decision.get('refutation_target_ids', []))
    result = validate_joint_evidence(kind, value, packet)
    if not isinstance(result, Accepted):
        return result
    old = result.value.get('wire_contract', {})
    return Accepted({**result.value, 'wire_contract': {**old, 'revision': 'r5b', 'raw_reply_preserved': True, 'derivations': [*old.get('derivations', []), 'decision is a disjoint verdict union. Its ordinary branch declares no refutation targets; its correction branch explicitly selects them.']}})


def schema(kind, packet):
    spec = deepcopy(verdict_schema(kind, packet))
    p = spec['properties']
    if kind in {'discover', 'joint'}:
        proposal = p.pop('proposal')['anyOf'][1]
        no_case = p.pop('no_case')['anyOf'][1]
        spec['required'].remove('proposal')
        spec['required'].remove('no_case')
        p['discovery'] = {'anyOf': [obj({'outcome': enum(['concern']), 'proposal': proposal}), obj({'outcome': enum(['no_concern']), 'explanation': no_case})]}
        spec['required'].append('discovery')
    if kind == 'memory':
        refs = p.pop('evidence')
        spec['required'].remove('evidence')
        p['supporting_answer_evidence_ids'] = {**refs, 'items': refs['items']['properties']['reference_id']}
        spec['required'].append('supporting_answer_evidence_ids')
    return spec


def validate(kind, raw, packet):
    if kind not in {'memory', 'discover', 'joint'}:
        return validate_verdict(kind, raw, packet)
    error = shape(raw, schema(kind, packet))
    if error:
        return reject('response_' + error[0], error[1], error[2], 'Use the selected discovery branch, or source-typed supporting_answer_evidence_ids for a memory answer.')
    value = deepcopy(raw)
    derivations = []
    if kind in {'discover', 'joint'}:
        decision = value.pop('discovery')
        value.update(proposal=decision['proposal'] if decision['outcome'] == 'concern' else None, no_case=decision['explanation'] if decision['outcome'] == 'no_concern' else None)
        derivations.append('The disjoint discovery branch explicitly supplies either a proposal or a no-concern explanation, never both or neither.')
    if kind == 'memory':
        identities = value.pop('supporting_answer_evidence_ids')
        if len(set(identities)) != len(identities):
            return reject('duplicate_answer_citation', 'supporting_answer_evidence_ids', 'A source span is selected more than once.', 'Select each supplied source once.')
        value['evidence'] = [{'reference_id': identity, 'relation': 'supports', 'target': packet['evidence_relation_target']['id']} for identity in identities]
        derivations.append('The model-selected supporting_answer_evidence_ids explicitly substantiate the narrow source answer. Their field-defined relation is supports, targeted to this atomic answer.')
    result = validate_verdict(kind, value, packet)
    if not isinstance(result, Accepted):
        return result
    old = result.value.get('wire_contract', {})
    return Accepted({**result.value, 'wire_contract': {**old, 'version': 6, 'raw_reply_preserved': True, 'derivations': [*old.get('derivations', []), *derivations]}})
