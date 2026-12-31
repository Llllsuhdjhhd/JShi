"""Ground fast cognition's optional field changes in the material actually shown."""
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isfinite
import json
import re

from jshi.situation.questions import QUESTION_INSTRUCTION, question_items, question_schema
from jshi.situation import SPATIAL_SCOPE
from jshi.core.scene_context import FIELD_KINDS, SITUATION_OVERVIEW_TASK


INSTRUCTION = ('【我对这件事的认识】\n' + SITUATION_OVERVIEW_TASK +
    f'空间出现新依据时，沿用“{SPATIAL_SCOPE}”，写清位置、布局、观察范围和变化。换视角接着原处写，视线受挡保留最后知道的位置，确有移动才把上一处压成经过。区分已识别地点的以往经验与本次眼见。'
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
    if '当前环境场' in material or '环境场四部分' in material:
        from jshi.situation.field import FEEDBACK_NOTE, VERSIONED_FEEDBACK_NOTE
        if boundary:
            return '本轮只整理交往片场。'
        if '当前环境场' in material:
            from jshi.situation.field import FAST_FIELD_NOTE
            from jshi.situation.field_watches import WATCH_ACTION_NOTE
            return FAST_FIELD_NOTE + '\n' + WATCH_ACTION_NOTE
        version = material.get('环境场版本')
        return VERSIONED_FEEDBACK_NOTE if version is not None else FEEDBACK_NOTE
    if '本轮可引用材料' in material and not material['本轮可引用材料']:
        return '结合当前认识和仍待弄清的问题理解眼前的事。留意已经问过的事及其答复。本次仅读取这些认识。'
    parts = [INSTRUCTION]
    if material.get('已有认识范围'):
        parts.append(SCOPE_INSTRUCTION)
    if material.get('待重审'):
        parts.append(RECHECK_INSTRUCTION)
    if boundary:
        parts.append(BOUNDARY)
    elif material.get('待辨所指的原话'):
        parts.append('当事人主动介绍或回答时，判断其所指。原话明确给出我此刻所在地点的名称或归属，可在“所处空间”的更新中用 names_current_place 填这句原话的 I 号，refs 引入帮助确定所指的现场或交往依据。若所指是展示的东西、别处或仍有歧义，就省略此项。')
    parts.append(QUESTION_INSTRUCTION)
    return '\n'.join(parts)


_PRIVATE_REF = re.compile(r'(?<![a-zA-Z0-9])(?:[QPIEFHV知核]\s*\d+|trk[-_]\w+)(?![a-zA-Z0-9])')


def schema(refs, *, boundary=False, scopes=(), checks=(), place_inputs=()):
    change = {'type':'object', 'properties':{'field':{'type':'string','minLength':1,'maxLength':40},
        'text':{'anyOf':[{'type':'string','minLength':1,'maxLength':240},{'type':'null'}]},
        'scope':{'type':'string','enum':['live','lasting']}, 'kind':{'type':'string','enum':list(FIELD_KINDS)}}, 'required':['field','text','scope'], 'additionalProperties':False}
    citations = {'type':'array','minItems':1,'maxItems':len(refs),'uniqueItems':True,'items':{'type':'string','enum':list(refs)}}
    change['properties']['refs'] = citations
    change['required'].append('refs')
    if place_inputs and not boundary:
        change['properties']['names_current_place'] = {'type':'string','enum':list(place_inputs)}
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
    text: str = ''


def utterance_refs(utterances):
    refs = {}
    for i, row in enumerate(utterances, 1):
        stamp = row.recorded_end_at_ms or row.received_at_ms
        if row.input_id and stamp:
            speaker = row.speaker
            people = (speaker.object_id,) if speaker.object_id and (speaker.method in {'user_selected','manual_annotation'} or speaker.status == 'recognized') else ()
            refs[f'I{i}'] = Evidence(row.input_id, stamp / 1000, people,text=row.text)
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
    place_inputs: tuple = ()
    person_experiences: tuple = ()
    place_experiences: tuple = ()
    organizer: object = None

    def material(self, *, scene_text='', inputs=None, labels_by_id=None, four_sections=False):
        from jshi.situation import thinking_fields, question_context
        fields = thinking_fields(self.snap, scene_text=scene_text, inputs=inputs)
        if four_sections:
            from jshi.situation.field import sections, visible_facts
            if 'field_state' in self.snap:
                from jshi.situation.field_experience import filter_experience
                from jshi.situation.field_journal import uncovered, view as field_view
                from jshi.situation.place_read import field_for_question, sight_scope
                query = ' '.join(r.text for k, r in self.refs.items() if k.startswith('I') and r.text)
                frame = self.snap.get('visual_anchor') or next(iter(getattr(self.refs.get('V1'), 'related', ())), '')
                scope = sight_scope(query)
                state, observations = field_for_question(self.snap['field_state'], scope, frame)
                fast_view = field_view(state, min(self.snap['view_limit'], 2000), max_events=4)
                if self.organizer:
                    self.snap['environment_fact_refs'] = visible_facts(fast_view)
                field_exp = filter_experience(state.get('experience'), layer='field')
                initialized = bool(state.get('version', 0))
                raw_period = state.get('period') or {}
                raw_changes = raw_period.get('变化') or {}
                if raw_changes:
                    recent_items = list(raw_changes.items())[-4:]
                    compact_changes = {
                        k: ({**v, '变化': (v['变化'][:80] + '…') if len(str(v.get('变化') or '')) > 80 else v['变化']}
                            if isinstance(v, dict) else v)
                        for k, v in recent_items
                    }
                    compact_period = {
                        **raw_period,
                        '变化': compact_changes,
                        '另存变化数': int(raw_period.get('另存变化数') or 0) + max(0, len(raw_changes) - len(recent_items)),
                    }
                else:
                    compact_period = None
                pending = uncovered(state, getattr(self.refs.get('V1'),'related',()),
                                    max_items=5 if initialized else 8, max_chars=800 if initialized else 1200)
                shown = {row.get('引用') for row in pending}
                codes = [code for code in self.refs if not scope or not code.startswith('D') or code in shown]
                return {'当前环境场':fast_view,'环境场版本':state['version'], **observations,
                        '待整理证据':pending, '本轮可引用材料':codes,
                        **({'近半小时变化':compact_period} if compact_period else {}),
                        **({'历史经验':field_exp} if field_exp else {}),
                        **({'相关人物的以往经验':list(self.person_experiences)} if self.person_experiences else {})}
            view = sections({**self.snap,'context':fields},question_context(self.questions,labels_by_id or {}),limit=self.snap['view_limit'])
            if self.organizer:
                self.snap['environment_fact_refs'] = visible_facts(view)
            return {'环境场四部分':view,'本轮可引用材料':list(self.refs),
                    **({'环境场版本':self.snap.get('environment_assessment',{}).get('version',0)} if self.organizer else {}),
                    **({'地点经验（历史参照）':list(self.place_experiences)} if self.place_experiences else {}),
                    **({'相关人物的以往经验':list(self.person_experiences)} if self.person_experiences else {})}
        return {'环境场可读预算':self.snap['view_limit'], '已有认识':fields, '相关疑问':question_context(self.questions, labels_by_id or {}),
                **(self.snap.get('review_context', {}) if self.refs else {}), '本轮可引用材料':list(self.refs),
                **({'已确认发言人的相处经验':list(self.person_experiences)} if self.person_experiences else {}),
                **({'待辨所指的原话':list(self.place_inputs)} if self.place_inputs else {})}

    def register_feedback(self, feedback, source, event):
        from jshi.situation.field import register
        if event:
            from time import time
            if self.organizer:
                self.organizer.feedback(self.subject_id, self.session_id, source, event, self.snap,
                                        self.questions, self.refs, feedback)
                return
            register(self.store,self.ledger,self.subject_id,self.snap,self.questions,feedback,source=source,event=event,
                     at=max((r.at for r in self.refs.values()), default=time()),evidence=[r.material_id for r in self.refs.values()])

    def register_watches(self, actions, origin):
        if self.organizer and actions:
            return self.organizer.apply_watches(self.subject_id, self.session_id, actions, origin=origin)
        return False

    def question_guard(self, labels_by_id=None):
        return {**self.questions, 'source_targets':{ref:e.people for ref,e in self.refs.items()},
                'labels_by_id':labels_by_id or {}}

    def _restore_text(self, text):
        if not text:
            return text
        aliases = dict(self.snap.get('scope_refs',{}))
        aliases.update({k:'关于'+row['field']+'的分歧' for k,row in self.snap.get('review_refs',{}).items()})
        aliases.update({k:'「'+row['疑问']+'」' for k,row in self.questions.get('context',{}).items()})
        return _PRIVATE_REF.sub(lambda match:aliases.get(''.join(match[0].split()),match[0]),text)

    def apply(self, source, update, *, boundary=False, activity='', question=None, spoken=''):
        from .jev_serial import validate
        if not self.refs:
            return
        if question is not None:
            try:
                validate(question,question_schema(self.questions.get('refs',{}),materials=self.refs))
            except (TypeError,ValueError):
                question = None
        if not isinstance(update,dict):
            update = {'refs':list(self.refs),'changes':[]}
        scopes, checks = self.snap.get('scope_refs',{}), self.snap.get('review_refs',{})
        contract = schema(self.refs,boundary=boundary,scopes=scopes,checks=checks,place_inputs=self.place_inputs)
        parts = {'situation_update':update}
        optional_updates(parts,{'situation_update':contract})
        update = parts.get('situation_update',{'refs':list(self.refs),'changes':[]})
        fields, provenance, live = {}, {}, []
        place_input = ''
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
            reported = change.get('names_current_place')
            if key == SPATIAL_SCOPE and value and reported in change['refs']:
                place_input = self.refs[reported].material_id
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
            if 'kind' in change:
                basis['kind'] = change['kind']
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
        spatial_result = receipt.get('field_results',{}).get(SPATIAL_SCOPE,{})
        if (place_input and spatial_result.get('field') == SPATIAL_SCOPE and spatial_result.get('value')
                and spatial_result.get('decision') not in ('keep','unknown') and not spatial_result.get('historical_only')
                and SPATIAL_SCOPE in receipt['applied_fields']):
            receipt['place_statement_input'] = place_input
        if (self.ledger and isinstance(question,dict) and transition != 'end' and receipt.get('status') != 'ended'
                and receipt.get('process_id')):
            for index, proposal in enumerate(question_items(question)):
                question_event = activity or source_id
                if index:
                    question_event += f':question:{index}'
                for field in ('question','basis'):
                    proposal[field] = self._restore_text(proposal[field])
                cited = proposal.pop('sources', None)
                if cited is not None and (not isinstance(cited,list) or not cited or
                                          any(not isinstance(k,str) or k not in self.refs for k in cited)):
                    continue
                origins = [self.refs[k] for k in cited] if cited else sources
                targets = tuple(dict.fromkeys(p for r in origins for p in r.people))
                if not cited and len(set(r.people for r in origins))>1 and proposal.get('action')=='answered':
                    continue  # Ambiguous attribution; keep the original question open.
                question_at = max(r.at for r in origins)
                if receipt['status'] == 'stale':
                    # Another thinker may have updated the same summary in the meantime.
                    # A separately sourced new question still belongs to the frozen process.
                    if (transition != 'continue' or proposal.get('ref') != 'new' or not cited or
                            not set(cited).isdisjoint(ref for c in update['changes'] for ref in c['refs'])):
                        continue
                    check = self.store.ensure_process(self.subject_id,
                        **{**common, 'source':source + '_question', 'occurred_at':question_at})
                    if check['status'] == 'stale' or check['process_id'] != receipt['process_id']:
                        continue
                refs = tuple(dict.fromkeys(v for r in origins for v in (r.material_id,*r.related)))
                frozen = self.questions
                if transition=='start_new' and proposal.get('ref')=='new':
                    frozen = self.ledger.read(self.subject_id,receipt['process_id'],targets)
                self.ledger.accept(self.subject_id,receipt['process_id'],frozen,proposal,
                    evidence_id=question_event,occurred_at=question_at,target_ids=targets,
                    session_id=self.session_id,spoken=spoken if index == 0 else '',evidence_refs=refs)
        return receipt


def read(process, subject_id, session_id, refs, *, interaction_frame=None, visual_initiative=False):
    store = getattr(process, 'situation', None)
    refs = {key: row for key, row in refs.items() if row.material_id and isfinite(row.at) and row.at > 0}
    if store is not None and (refs or session_id):
        targets = tuple(dict.fromkeys(p for row in refs.values() for p in row.people))
        places = {row.place for row in refs.values() if row.place}
        from jshi.situation.place_read import room_recall_request
        snap = store.current(subject_id, session_id, people=targets, places=places, review_chars=1000,
                             interaction_frame=interaction_frame, visual_initiative=visual_initiative,
                             room_history=any(room_recall_request(r.text) for k,r in refs.items() if k.startswith('I')),
                             evidence_refs={v for ref in refs.values() for v in (ref.material_id,*ref.related)})
        ledger = getattr(process,'situation_questions',None)
        questions = ledger.read(subject_id,snap['process_id'],targets,
                                visual_session=session_id if visual_initiative else None) if ledger else {}
        from jshi.situation.budget import freeze_view
        profiles = getattr(process, 'profiles', None)
        labels = {p:profile.label for p in targets if profiles and (profile := profiles.get(p))}
        snap, questions = freeze_view(snap, questions, labels=labels)
        from jshi.situation.environment import field_port
        organizer = field_port(process,snap)
        if organizer:
            represented = set(snap.get('environment_assessment',{}).get('evidence', ()))
            represented.update(value for row in refs.values() for value in row.related)
            snap['environment_live'] = organizer.live(subject_id, session=session_id, exclude=represented)
        if 'field_state' in snap:
            from jshi.situation.field_journal import pending_evidence
            refs.update(pending_evidence(snap['field_state']))
        from jshi.reflection.experience_intake import for_turn
        query = ' '.join(row.text for row in refs.values() if row.text and not row.visual)
        notes = []
        memory = getattr(process,'reflection_memory',None)
        if memory and 'field_state' not in snap:
            for place in sorted(places):
                selected = memory.situation_experiences(subject_id, 'place', place, people=(), places=(place,))
                for item in for_turn(selected, query):
                    if item.get('content'):
                        notes.append({'关联材料':[code for code,row in refs.items() if row.place==place],
                                      '以往经验':item.get('brief') or item['content']})
                        break
        from jshi.longtermexperience.port import stored_person_brief
        people_notes = []
        for owner in targets:
            if len(people_notes) == 2:
                break
            profile = profiles.get(owner) if profiles else None
            if profile and profile.status != 'rejected' and (brief := stored_person_brief(process,subject_id,owner,query=query)):
                words = [code for code,row in refs.items() if owner in row.people and not row.visual]
                pictures = [code for code,row in refs.items() if owner in row.people and row.visual]
                people_notes.append({'人物':profile.label,'相处经验':brief,**({'原话':words} if words else {}),
                                     **({'观察':pictures} if pictures else {})})
        return Reading(store,subject_id,session_id,snap,refs,ledger,questions,targets,
                       place_experiences=tuple(notes[:2]),person_experiences=tuple(people_notes),organizer=organizer)


def visual_ref(snapshot, process, *, direct_faces=False):
    if not snapshot or not snapshot.get('captured') or not snapshot.get('frame') or not snapshot.get('id'):
        return {}
    from jshi.vision.evidence import visible_people
    profiles = getattr(process, 'profiles', None)
    people = tuple(oid for oid in visible_people(snapshot, direct_only=direct_faces) if profiles and
                   (profile := profiles.get(oid)) and profile.status != 'rejected')
    from jshi.vision.scene import current_place_id
    return {'V1': Evidence(snapshot['id'], snapshot['captured'], people,
                           current_place_id(snapshot),
                           (snapshot['frame'],),True,text=snapshot.get('description',''))}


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
        refs['I1'] = Evidence(envelope.input_id, envelope.entry_timing['received_at_ms']/1000, people,text=envelope.text)
    observed = visual_ref(environment, process)
    if refs and observed:
        # Only identify someone as present for this exchange if the independent observation is recent.
        at = max(row.at for row in refs.values())
        vision = getattr(process,'vision',None)
        interval = getattr(getattr(vision,'config',None),'recent_scene_seconds',90)
        if abs(at-observed['V1'].at)>interval:
            observed = {}
    reading = read(process, subject, envelope.session_id, {**refs, **observed})
    if reading and getattr(envelope, 'visual_field_anchor', None):
        reading.snap['visual_anchor'] = envelope.visual_field_anchor
    if reading and reading.organizer and refs and envelope.source in ('microphone','web_text'):
        at = max(ref.at for ref in refs.values())
        people = {owner for ref in refs.values() for owner in ref.people}
        heard = next(iter(people)) if len(people) == 1 else ''
        if not heard and len(refs) == 1 and envelope.speaker.method == 'user_selected':
            heard = envelope.speaker.object_id
        profile = getattr(process, 'profiles', None)
        speaker = profile.get(heard) if profile and heard else None
        if not speaker or speaker.status == 'rejected':
            speaker = None
        text = '收到当轮交谈。交谈对象已确认：' + speaker.label if speaker else '收到当轮交谈，发言者身份待确认。'
        reading.organizer.conversation(subject, envelope.session_id, envelope.input_id, at, text,
                                       tuple(ref.material_id for ref in refs.values()))
    if (reading and 'field_state' not in reading.snap and observed
            and (environment.get('environment_experience') or {}).get('status') == 'candidate'):
        candidate = environment.get('previous_place_candidate') or environment.get('place_scope_id')
        memory = getattr(process,'reflection_memory',None)
        if candidate and memory and candidate != observed['V1'].place:
            matches = [item for item in memory.situation_experiences(
                subject, 'place', candidate, people=(), places=(candidate,)) if not item.get('cues')]
            if matches:
                clue = {'关联材料':['V1'],'匹配':'候选地点，待确认','以往经验':matches[0].get('brief') or matches[0]['content']}
                reading = replace(reading,place_experiences=(*reading.place_experiences,clue))
    if reading and envelope.source == 'microphone':
        from jshi.vision.scene import explicitly_locates, place_answer
        inputs = tuple(f'I{i}' for i,row in enumerate(utterances,1)
            if f'I{i}' in refs and not row.overlap and row.speaker.method != 'visual_scene'
            and row.recorded_start_at_ms and row.recorded_end_at_ms and place_answer(row.text)
            and not explicitly_locates(row.text))
        return replace(reading, place_inputs=inputs)
    return reading


def apply_entry(reading, result, activity, *, stale=False, owners=None):
    if reading and not stale and result.judged and not result.model_error and not result.routing_error and result.field_feedback:
        reading.register_feedback(result.field_feedback,'快思考',activity)
    if reading and not stale and result.judged and not result.model_error and not result.routing_error and getattr(result, 'watch_updates', ()):
        reading.register_watches(result.watch_updates, '快思考')
    if (reading and not stale and result.judged and not result.model_error and not result.routing_error
            and (result.situation_update or result.question_update)):
        if owners:
            reading = replace(reading,refs=with_owners(reading.refs,owners))
        return reading.apply('quick_speech', result.situation_update, activity=activity, question=result.question_update,
                             spoken=result.direct_reply if result.route=='self_reply' else '')

def pending_question_material(material, update=None, *, guard=None):
    """Question-only reading for later stages of the same decision; they cannot edit the ledger."""
    from jshi.situation.questions import CLOSED, LABELS
    closed = {LABELS[key] for key in CLOSED}
    from jshi.situation.field import question_rows
    questions = question_rows(material)
    rows = {ref:dict(row) for ref,row in questions.items()
            if row['状态'] not in closed}
    for index, update in enumerate(question_items(update)):
        ref, action = update['ref'], update['action']
        # This stage can see what the entry has learned even before persistence
        # or delivery. A proposed question is not a question the listener heard.
        if ref == 'new' and action in {'ask','retain','defer'}:
            proposal = {'疑问':update['question'], '状态':LABELS['defer' if action == 'defer' else 'retain'],
                        '依据':update['basis'], '本轮入口判断':'新提出，待写回',
                        **({'紧迫程度':'眼下优先'} if update.get('priority')=='urgent' else {})}
            if guard and 'source_targets' in guard:
                sources = guard['source_targets']
                owners = () if update.get('scope') == 'situation' else tuple(sorted({
                    owner for code in update.get('sources', sources) for owner in sources.get(code, ())}))
                existing = next((code for code,row in rows.items() if row['疑问'].strip() == update['question'].strip()
                                 and guard.get('targets_by_ref', {}).get(code) == owners), None)
                if existing:
                    continue
                from jshi.situation import question_context
                proposal = question_context({'context':{ref:proposal},'targets_by_ref':{ref:owners}},
                                            guard.get('labels_by_id',{}))[ref]
            rows[f'new{index}'] = proposal
        elif ref in rows and action in CLOSED | {'defer'}:
            rows[ref]['本轮入口判断'] = LABELS[action]
    return list(rows.values())


def output_properties(material, *, boundary=False):
    refs = material['本轮可引用材料']
    if '当前环境场' in material or '环境场四部分' in material:
        from jshi.situation.field import feedback_schema, visible_facts, QUESTIONS
        from jshi.situation.field_watches import watch_action_schema
        field = material.get('当前环境场',material.get('环境场四部分',{}))
        if boundary:
            return {}
        props = {'反馈':feedback_schema(field[QUESTIONS],
                            version=material.get('环境场版本'), evidence=refs, facts=visible_facts(field), native='当前环境场' in material)}
        if '当前环境场' in material:
            props['留心'] = watch_action_schema(tuple((field.get('当前留心事项') or {}).keys()))
        return props
    if not refs:
        return {}
    return {'situation_update':schema(refs,boundary=boundary, scopes=material.get('已有认识范围',{}),
            checks=material.get('待重审',{}),place_inputs=material.get('待辨所指的原话',())),
            'question_update':question_schema(material.get('相关疑问',{}),materials=refs)}


def optional_updates(data, properties):
    """Keep a valid response or scene when an independent optional annotation is invalid."""
    from .jev_serial import validate
    for name in ('situation_update','question_update','反馈','留心'):
        if isinstance(data,dict) and name in data and name in properties:
            value = data[name]
            if name == '留心' and isinstance(value, list) and isinstance(properties[name].get('items'), dict):
                row_schema = properties[name]['items']
                max_items = properties[name].get('maxItems', len(value))
                rows = []
                for row in value[:max_items]:
                    if not isinstance(row, dict):
                        continue
                    try:
                        validate(row, row_schema)
                    except ValueError:
                        continue
                    rows.append(row)
                data[name] = rows
                continue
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
