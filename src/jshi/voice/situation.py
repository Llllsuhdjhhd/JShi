"""Ground fast cognition's optional field changes in the material actually shown."""
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isfinite
import json
import re

from jshi.situation.questions import QUESTION_INSTRUCTION, question_schema
from jshi.situation import SPATIAL_SCOPE


INSTRUCTION = ('【我对这件事的认识】\n我的任务是逐渐弄清自己身处哪里、和谁在一起、正在发生什么。'
    f'有空间新依据就用“{SPATIAL_SCOPE}”维护一份独立的环境综述，写下认得的布局、自己在其中的位置与活动范围。'
    '把眼前所见放回已认识的地方。同一地点换视角时，保留先前布局，补上新看到的部分。视线暂时受挡，保留最后知道的位置。确有移动时交代从哪里到了哪里，把上一处压成一句经过。'
    '尚不知道地名，也可以逐渐熟悉这个地方。有人物或交谈变化时，单独更新相应认识。'
    '疑点影响下一步、且时机合适时主动问清。真实称呼依据当事人的说明，推测保留依据和不确定性。'
    '起初不熟悉的地方也值得慢慢了解；区分一时所见与反复印证的规律。动机和风险只写有依据的判断。'
    '有变化才附 situation_update，安静也可以更新。同一认识沿用相应字段；疑问得到解答时改写认识、清掉已解的疑问。'
    '每条 changes 各自用 refs 引用实际依据。'
    '在 changes 中用 field 命名、text 写短句（null 清除）、scope 区分眼下的 live 与可持续的 lasting。'
    '疑问由多条材料共同出现时，用 question_update.sources 指明哪些材料确实解开或引出它。写明是谁观察、说或推测的，保留不确定性。只写自己已获得的认识，暂定的打算、尚未说出口的话和内部代号不作为事实。')
BOUNDARY = ('只有新材料明确表明原来共同做的事已经结束、或已转入另一件独立的事，才用 boundary=end 或 start_new；'
            '短暂停顿、换镜头、换会话仍可延续原事。')
SCOPE_INSTRUCTION = ('同一认识范围沿用所给 scope_ref。独立新材料证明原判断在当时就不成立时，'
                     '填 supersedes=true 并用 reason 解释纠正依据。情形后来变化仍保留原来的历史。')
RECHECK_INSTRUCTION = ('只可复核本次“待重审”中实际给出的分歧。填所给 recheck_ref、decision 和 reason，'
                        '说明为何采信提议、保留原判断或撤回确定性。')


def instructions(material, *, boundary=False):
    parts = [INSTRUCTION]
    if material.get('已有认识范围'):
        parts.append(SCOPE_INSTRUCTION)
    if material.get('待重审'):
        parts.append(RECHECK_INSTRUCTION)
    if boundary:
        parts.append(BOUNDARY)
    parts.append(QUESTION_INSTRUCTION)
    return '\n'.join(parts)


_PRIVATE_REF = re.compile(r'(?<![a-zA-Z0-9])(?:[QPIEFHV知核]\s*\d+|trk[-_]\w+)(?![a-zA-Z0-9])')


def schema(refs, *, boundary=False, scopes=(), checks=()):
    change = {'type':'object', 'properties':{'field':{'type':'string','minLength':1,'maxLength':40},
        'text':{'anyOf':[{'type':'string','minLength':1,'maxLength':240},{'type':'null'}]},
        'scope':{'type':'string','enum':['live','lasting']}}, 'required':['field','text','scope'], 'additionalProperties':False}
    citations = {'type':'array','minItems':1,'maxItems':len(refs),'uniqueItems':True,'items':{'type':'string','enum':list(refs)}}
    change['properties']['refs'] = citations
    change['required'].append('refs')
    if scopes or checks:
        change['properties']['reason'] = {'type':'string','minLength':1,'maxLength':180}
    if scopes:
        change['properties'].update(scope_ref={'type':'string','enum':list(scopes)}, supersedes={'type':'boolean'})
    if checks:
        change['properties'].update(recheck_ref={'type':'string','enum':list(checks)},
                                    decision={'type':'string','enum':['accept','keep','unknown']})
    properties = {'refs':citations, 'changes':{'type':'array','maxItems':4,'items':change}}
    if boundary:
        properties['boundary'] = {'type':'string','enum':['continue','start_new','end']}
    return {'type':'object','properties':properties,'required':['refs','changes'],'additionalProperties':False}


@dataclass(frozen=True)
class Evidence:
    material_id: str
    at: float
    people: tuple = ()
    place: str = ''
    related: tuple = ()
    visual: bool = False


def utterance_refs(utterances):
    refs = {}
    for i, row in enumerate(utterances, 1):
        stamp = row.recorded_end_at_ms or row.received_at_ms
        if row.input_id and stamp:
            speaker = row.speaker
            people = (speaker.object_id,) if speaker.object_id and (speaker.method in {'user_selected','manual_annotation'} or speaker.status == 'recognized') else ()
            refs[f'I{i}'] = Evidence(row.input_id, stamp / 1000, people)
    return refs


@dataclass(frozen=True)
class Reading:
    store: object
    subject_id: str
    session_id: str
    snap: dict
    refs: dict

    ledger: object
    questions: dict
    targets: tuple

    def material(self):
        return {'已有认识':self.snap['context'], **self.snap.get('review_context', {}),
                '相关疑问':self.questions.get('context',{}), '本轮可引用材料':list(self.refs)}

    def _restore_text(self, text):
        if not text:
            return text
        aliases = dict(self.snap.get('scope_refs',{}))
        aliases.update({k:'关于'+row['field']+'的分歧' for k,row in self.snap.get('review_refs',{}).items()})
        aliases.update({k:'「'+row['疑问']+'」' for k,row in self.questions.get('context',{}).items()})
        return _PRIVATE_REF.sub(lambda match:aliases.get(''.join(match[0].split()),match[0]),text)

    def apply(self, source, update, *, boundary=False, activity='', question=None, spoken=''):
        from .jev_serial import validate
        if isinstance(question,dict):
            question = dict(question)
            for field in ('question','basis'):
                if isinstance(question.get(field),str):
                    question[field] = self._restore_text(question[field])
        if question is not None:
            try:
                validate(question,question_schema(self.questions.get('refs',{}),materials=self.refs))
            except (TypeError,ValueError):
                question = None
        if not isinstance(update,dict):
            update = {'refs':list(self.refs),'changes':[]}
        scopes, checks = self.snap.get('scope_refs',{}), self.snap.get('review_refs',{})
        contract = schema(self.refs,boundary=boundary,scopes=scopes,checks=checks)
        parts = {'situation_update':update}
        optional_updates(parts,{'situation_update':contract})
        update = parts.get('situation_update',{'refs':list(self.refs),'changes':[]})
        fields, provenance, live = {}, {}, []
        for change in update['changes']:
            key = self._restore_text(change['field']).strip()
            value = self._restore_text(change['text'])
            reason = self._restore_text(change.get('reason',''))
            if reason and _PRIVATE_REF.search(reason):
                reason = ''
            if key in fields or _PRIVATE_REF.search(key) or value and _PRIVATE_REF.search(value):
                continue
            scope, check = scopes.get(change.get('scope_ref')), checks.get(change.get('recheck_ref'))
            if value is None and not scope and not check and key not in self.snap['fields']:
                continue
            cited = [self.refs[ref] for ref in change['refs']]
            previous_space = self.snap['fields'].get(key, {})
            # A misplaced "keep" for an unrelated dispute cannot settle that dispute.
            # The first, independently witnessed spatial account can still stand on its own.
            if (key == SPATIAL_SCOPE and value and change.get('decision') == 'keep'
                    and check and check['field'] != key and scope != key and not change.get('supersedes')
                    and any(r.visual for r in cited) and
                    previous_space.get('source') in (None, 'visual_space') and
                    not previous_space.get('support', {}).get('space', {}).get('understanding_revision')):
                scope, check = None, None
            places = {r.place for r in cited if r.place}
            basis = {'occurred_at':max(r.at for r in cited),
                     'person_ids':tuple(dict.fromkeys(p for r in cited for p in r.people)),
                     'place_id':next(iter(places)) if len(places)==1 else '',
                     'evidence':list(dict.fromkeys(v for r in cited for v in (r.material_id,*r.related)))}
            if scope:
                basis['scope_ref'] = scope
            if check and change.get('decision') and reason:
                basis.update(recheck=check, decision=change['decision'], reason=reason)
            if change.get('supersedes') and scope:
                basis.update(supersedes=True, reason=reason)
            fields[key] = value.strip() if value else None
            provenance[key] = basis
            previous = self.snap['fields'].get(scope or key) or {}
            independent_history = (previous.get('evidence') and previous.get('occurred_at',0) < basis['occurred_at']
                                   and set(previous['evidence']).isdisjoint(basis['evidence']))
            one_visual_moment = all(r.visual for r in cited) and len({r.at for r in cited})==1
            if change['scope']=='live' or one_visual_moment and not independent_history:
                live.append(key)
        transition = update.get('boundary','continue')
        selected = dict.fromkeys([*update['refs'],*(ref for c in update['changes'] for ref in c['refs'])])
        sources = [self.refs[ref] for ref in selected]
        ids = tuple(dict.fromkeys(row.material_id for row in sources))
        places = {row.place for row in sources if row.place}
        source_id = ids[0] if len(ids)==1 else sha256('\0'.join(sorted(ids)).encode()).hexdigest()
        common = dict(session_id=self.session_id,source=source,source_id=source_id,
                      occurred_at=max(r.at for r in sources),process_id=self.snap['process_id'],base_revision=self.snap['revision'])
        if fields or transition != 'continue':
            evidence = tuple(dict.fromkeys((*ids,*(v for r in sources for v in r.related),*((activity,) if activity else ()))))
            proposal = self.store.propose(self.subject_id, **common, changes=fields, field_sources=provenance, event_refs=(activity,) if activity else (),
                evidence=evidence,person_ids=tuple(dict.fromkeys(p for r in sources for p in r.people)),
                place_id=next(iter(places)) if len(places)==1 else '',live_fields=live,
                start_new=transition=='start_new',end=transition=='end')
            receipt = self.store.apply(proposal)
        elif self.ledger and isinstance(question,dict):
            receipt = self.store.ensure_process(self.subject_id,**common)
        else:
            return
        if (self.ledger and isinstance(question,dict) and transition != 'end' and receipt.get('status') not in {'stale','ended'}
                and receipt.get('process_id')):
            proposal = dict(question)
            cited = proposal.pop('sources', None)
            if cited is not None and (not isinstance(cited,list) or not cited or
                                      any(not isinstance(k,str) or k not in self.refs for k in cited)):
                return receipt
            origins = [self.refs[k] for k in cited] if cited else sources
            targets = tuple(dict.fromkeys(p for r in origins for p in r.people))
            if not cited and len(set(r.people for r in origins))>1 and proposal.get('action')=='answered':
                return receipt  # Ambiguous attribution; keep the original question open.
            refs = tuple(dict.fromkeys(v for r in origins for v in (r.material_id,*r.related)))
            frozen = self.questions
            if transition=='start_new' and proposal.get('ref')=='new':
                frozen = self.ledger.read(self.subject_id,receipt['process_id'],targets)
            self.ledger.accept(self.subject_id,receipt['process_id'],frozen,proposal,
                evidence_id=activity or source_id,occurred_at=max(r.at for r in origins),target_ids=targets,
                session_id=self.session_id,spoken=spoken,evidence_refs=refs)
        return receipt


def _fit_rows(rows, budget):
    selected = {}
    for key, value in rows.items():
        size = len(json.dumps({key:value},ensure_ascii=False,separators=(',',':')))
        if size <= budget:
            selected[key] = value
            budget -= size
    return selected, budget


def _fast_view(snap, questions):
    # Reserve room for a complete question and contradictory evidence, even when
    # the current scene is already rich. Never truncate half a claim/qualification.
    context, budget = {}, 1000
    for group, rows in snap['context'].items():
        if SPATIAL_SCOPE in rows:
            context[group], budget = _fit_rows({SPATIAL_SCOPE:rows[SPATIAL_SCOPE]},budget)
    for group, rows in snap['context'].items():
        chosen, budget = _fit_rows({k:v for k,v in rows.items() if k!=SPATIAL_SCOPE},budget)
        if chosen:
            context.setdefault(group,{}).update(chosen)
    review = snap.get('review_context',{})
    checks, _ = _fit_rows(review.get('待重审',{}),1000)
    names = {name for rows in context.values() for name in rows} | {row['范围'] for row in checks.values()}
    scopes = {ref:name for ref,name in snap.get('scope_refs',{}).items() if name in names}
    visible = {}
    if scopes:
        visible['已有认识范围'] = scopes
    if checks:
        visible['待重审'] = checks
    snap = {**snap,'context':context,'scope_refs':scopes,'review_context':visible,
            'review_refs':{ref:snap['review_refs'][ref] for ref in checks}}
    qrows, _ = _fit_rows(questions.get('context',{}),800)
    questions = {**questions,'context':qrows,
                 'refs':{ref:questions['refs'][ref] for ref in qrows}}
    return snap, questions


def read(process, subject_id, session_id, refs):
    store = getattr(process, 'situation', None)
    refs = {key: row for key, row in refs.items() if row.material_id and isfinite(row.at) and row.at > 0}
    if store is not None and refs:
        snap = store.current(subject_id, session_id)
        ledger = getattr(process,'situation_questions',None)
        targets = tuple(dict.fromkeys(p for row in refs.values() for p in row.people))
        questions = ledger.read(subject_id,snap['process_id'],targets) if ledger else {}
        snap, questions = _fast_view(snap,questions)
        return Reading(store,subject_id,session_id,snap,refs,ledger,questions,targets)


def visual_ref(snapshot, process):
    if not snapshot or not snapshot.get('captured') or not snapshot.get('frame') or not snapshot.get('id'):
        return {}
    from jshi.vision.evidence import visible_people
    profiles = getattr(process, 'profiles', None)
    people = tuple(oid for oid in visible_people(snapshot) if profiles and
                   (profile := profiles.get(oid)) and profile.status != 'rejected')
    from jshi.vision.scene import current_place_id
    return {'V1': Evidence(snapshot['id'], snapshot['captured'], people,
                           current_place_id(snapshot),
                           (snapshot['frame'],),True)}


def audio_owners(rows, codes, profiles, items=()):
    """Only attach a known person to the explicitly supported utterance."""
    owners = {}
    final = {item.n:item for item in items}
    for row in rows:
        n = row['n']
        if row.get('source')!='voice':
            continue
        authoritative = row.get('basis') in {'manual_annotation','user_selected'}
        if row.get('person_scope') in {'unaligned_cloud_span','scene_only','mixed'} and not authoritative:
            owners[f'I{n}'] = ()
            continue
        confirmed = ((row.get('joint_evidence') or {}).get('confirmation') or {}).get('p')
        chosen = row.get('who') if authoritative else confirmed
        item = final.get(n)
        if item:
            if item.speaker_level != '确定':
                owners[f'I{n}'] = ()
                continue
            if (item.attribution_basis or item.speaker_pick == confirmed or
                    authoritative and item.speaker_pick == row.get('who')):
                chosen = item.speaker_pick
            elif chosen and item.speaker_pick != chosen:
                chosen = ''
            elif item.speaker_pick != row.get('who'):
                owners[f'I{n}'] = ()
                continue
        if chosen:
            owner = codes.get(chosen)
            profile = profiles.get(owner) if owner else None
            owners[f'I{n}'] = (owner,) if profile and profile.status!='rejected' else ()
    return owners


def with_owners(refs, owners):
    return {code:replace(row,people=owners[code]) if code in owners else row for code,row in refs.items()}


def read_entry(process, subject, envelope, utterances, environment, owners=None):
    if getattr(process, 'situation', None) is None:
        return
    refs = with_owners(utterance_refs(utterances),owners or {})
    if not refs and envelope.source == 'web_text' and envelope.entry_timing.get('received_at_ms'):
        people = (envelope.speaker.object_id,) if envelope.speaker.object_id and envelope.speaker.method == 'user_selected' else ()
        refs['I1'] = Evidence(envelope.input_id, envelope.entry_timing['received_at_ms']/1000, people)
    observed = visual_ref(environment, process)
    if refs and observed:
        # Only identify someone as present for this exchange if the independent observation is recent.
        at = max(row.at for row in refs.values())
        vision = getattr(process,'vision',None)
        interval = getattr(getattr(vision,'config',None),'recent_scene_seconds',90)
        if abs(at-observed['V1'].at)>interval:
            observed = {}
    return read(process, subject, envelope.session_id, {**refs, **observed})


def apply_entry(reading, result, activity, *, stale=False, owners=None):
    if (reading and not stale and result.judged and not result.model_error and not result.routing_error
            and (result.situation_update or result.question_update)):
        if owners:
            reading = replace(reading,refs=with_owners(reading.refs,owners))
        return reading.apply('quick_speech', result.situation_update, activity=activity, question=result.question_update,
                             spoken=result.direct_reply if result.route=='self_reply' else '')

def output_properties(material, *, boundary=False):
    refs = material['本轮可引用材料']
    return {'situation_update':schema(refs,boundary=boundary, scopes=material.get('已有认识范围',{}),
            checks=material.get('待重审',{})), 'question_update':question_schema(material.get('相关疑问',{}),materials=refs)}


def optional_updates(data, properties):
    """Keep a valid response or scene when an independent optional annotation is invalid."""
    from .jev_serial import validate
    for name in ('situation_update','question_update'):
        if isinstance(data,dict) and name in data and name in properties:
            value = data[name]
            if name=='situation_update' and isinstance(value,dict) and isinstance(value.get('changes'),list):
                # One malformed/unknown scope cannot invalidate an unrelated grounded field.
                rows = []
                row_schema = properties[name]['properties']['changes']['items']
                for row in value['changes'][:4]:
                    # A direct correction of the original claim has no queued dispute
                    # to resolve. Some models repeat the synonymous "accept" anyway.
                    if isinstance(row,dict):
                        props = row_schema['properties']
                        direct = (row.get('supersedes') is True and row.get('scope_ref') in props.get('scope_ref',{}).get('enum',())
                                  and isinstance(row.get('reason'),str) and row['reason'].strip()
                                  and isinstance(row.get('refs'),list) and row['refs'])
                        if 'recheck_ref' in row and 'recheck_ref' not in props:
                            # No dispute existed. A separate direct correction still needs
                            # an existing scope and independent evidence at commit time.
                            if not direct or row.get('decision') not in (None,'accept'):
                                continue
                            row = {k:v for k,v in row.items() if k not in {'recheck_ref','decision'}}
                        elif row.get('decision') and 'recheck_ref' not in row:
                            if not direct or row['decision']!='accept':
                                continue
                            row = {k:v for k,v in row.items() if k!='decision'}
                    try:
                        validate(row,row_schema)
                    except ValueError:
                        continue
                    rows.append(row)
                value = data[name] = {**value,'changes':rows}
            try:
                validate(value,properties[name])
            except ValueError:
                data.pop(name)
