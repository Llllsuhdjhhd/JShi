"""Consolidate grounded field updates away from camera and speech entry."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import re
from threading import Lock
from time import time
from jshi.models.mlx_scheduler import LocalQueueBusy

from .field import SECTIONS, reading_facts
from .questions import LABELS, CLOSED


FIELD_TASK = (
    '整理一份持续更新的环境场。只据给出的独立材料和旧场，不用此前的判断证明自己。'
    '输出检查、现场人物、概况、栏目和疑问。新材料的栏目是观察者的投稿位置，按实际内容整理。'
    '\n\n按本次证据填写检查，状态取已确认、待确认、不适用。'
    '地点不清就待确认。有发话、接话等交谈证据但认不出对象就待确认。仅面朝镜头、注视或站在附近只说明在场；没有交谈证据时交谈对象填不适用。待确认的缺口直接问想弄清的事，如“镜头所在的是哪个房间？”。'
    '地点检查到具体房间。仅有家具和室内布局可以描述环境，具体房间仍待确认。房间回认或明确的地点陈述可支持确认。复核已确认所在房间且没有独立反证时沿用。'
    '每项检查的依据性质取直接依据、沿用、证据不足或反证。沿用指保持上次同项检查的状态。刚收到的房间复核能解开地点疑问时是直接依据。固定结构不符或实际跨门可作地点反证。普通观察没提房名、杯子移动都只能沿用原确认。'
    '\n\n分别记画面所见，不要求机位坐标。换人物不代表换地点。人不入镜可能仍在现场。'
    '现场人物数组按对象记录，字段为对象、在场（现在在场、只听见、暂未看见、确认离场）、最后所见、'
    '身份、候选、过去关系、交往（正在交谈、可能互动、在场未互动）、观察、推测、依据。'
    '画面人物为可见时，必须为本次看见的人返回“现在在场”的行，引用该次材料并写所见位置。对应得上才沿用此前对象，对应不清可记未辨认的人。后来未入镜的人标暂未看见，只有独立离场证据才标确认离场。仅有外观时身份填未知、候选留空。可能去向及理由放推测，未知留空。'
    '\n\n概况供人直接阅读。所处环境写能接续的布局和地点认识；现场人物与关系写本轮关系，具体人员已列人物表；近期过程只写影响现场的变化。'
    '环境栏只写空间和固定布局，人脸细节归人物栏。近期过程写现场发生的具体动作或转变；重新认出物品、增加材料、修订判断都不是现场事件，无事件留空。'
    '对照上版概况，把本轮同栏新增事实融入完整短段。仍在同一空间时，较早看清的布局即使暂时移出镜头也要保留。首次有依据就形成概况。每个变动栏目给一项，含栏目、内容、依据。'
    '同栏只有刷新或复述就省略该栏概况。此前内容已失效时内容留空。没有可写的关系或经过时省略该项，不填“无”。E、F、Q代号只能用于关联字段，人物用轨迹或可区分的现场描述。上次会话和较早采集的材料只在当前证据支持时接续。正文不列时间戳、来源和采样清单。'
    '\n\n快慢看的观察写的是一段时间里发生的事。顺着采样时间读到末图，人物是否在场以末图为准。'
    '有现场事件时，可以用这段观察更新近期过程。新发现由程序登记一次，栏目数组省略相应项。立即整理原因供你定位需要核对的事，依据仍取自观察。'
    '其他材料另输出栏目数组，每项含栏目、内容、归入、依据，栏目取所处环境、现场人物与关系、近期过程。'
    '用归入表示是否有新发现。旧事实能涵盖本次观察就选它的F代号，刷新有效时间。有独立的新事实就选“新增”，内容只写原先尚不知道的部分。'
    '例如旧事实F1为“窗旁有椅子”，又见“座椅靠着窗户”，应刷新F1，概况留空。随后首次看到门外有坡道才新增“门外有坡道”，环境概况同时保留椅子和坡道。两次都没有现场事件，近期过程不填。'
    '\n\n地点、交谈对象的疑问由对应检查登记一次。不适用时不提出该项疑问。其他疑问具体到所指的人或事。疑问数组每项含对象、问题、已有依据、缺口、优先级、处理、依据。处理取保留、部分解答、关闭或新建；'
    '思考反馈按所读版本、所指疑问或事实及新证据核实，部分解答写已知和仍待解；矛盾保留双方依据。'
    '旧问题带其问题代号，有新证据时补充或关闭。保留未被回答的旧问题，不用漏字段关闭。'
    '依据均为本轮新材料代号数组。同一画面的两份报告不构成两份独立证据。距末条秒数为正表示比这批材料更新，按对象和采集时点判断。只输出JSON对象。'
)
CHECKS = ('地点', '交谈对象')
CHECK_STATES = ('已确认', '待确认', '不适用')
BASIS_KINDS = ('直接依据','沿用','证据不足','反证')
PERSON_FIELDS = ('对象', '在场', '最后所见', '身份', '候选', '过去关系', '交往', '观察', '推测')
_REQUEST_REFERENCE = re.compile(r'(?<![A-Za-z0-9_])[EFQ]\d+(?![A-Za-z0-9_])')


def field_contract(new, old, questions, *, room_refs, appearance_only):
    def obj(fields, optional=()):
        return {'type':'object','properties':fields,'required':[k for k in fields if k not in optional],
                'additionalProperties':False}
    def enum(values):
        return {'type':'string','enum':list(values)}
    def array(items, maximum=8):
        return {'type':'array','items':items,'maxItems':maximum}
    text = {'type':'string','maxLength':100}
    basis = {**array(enum(new)), 'minItems':1}
    check_fields = {'依据性质':enum(BASIS_KINDS),'依据':basis}
    check = {'anyOf':[obj({'状态':enum(('待确认',)),**check_fields,
                           '缺口':{'type':'string','pattern':'^[^？?。]+[？?]$','maxLength':100}}),
                      obj({'状态':enum(('已确认','不适用')),**check_fields,'缺口':text})]}
    variants = [check['anyOf'][0],obj({'状态':enum(('不适用',)),**check_fields,'缺口':text})]
    if room_refs:
        variants.append(obj({'状态':enum(('已确认',)),**check_fields,
                             '依据':{**basis,'items':enum(room_refs)},'缺口':text}))
    place_check = {'anyOf':variants}
    person = obj({**dict.fromkeys(PERSON_FIELDS,text),'在场':enum(('现在在场','只听见','暂未看见','确认离场')),
                  '交往':enum(('正在交谈','可能互动','在场未互动','')),'依据':basis})
    if appearance_only:
        person['properties'].update(身份=enum(('未知',)),候选=enum(('',)))
    change = obj({'栏目':enum(SECTIONS[:3]),'内容':{**text,'minLength':1},'归入':enum(('新增',*old)), '依据':basis})
    overview = obj({'栏目':enum(SECTIONS[:3]),'内容':{'type':'string','maxLength':200},'依据':basis})
    question = obj({'对象':text,'问题':text,'已有依据':text,'缺口':text,'优先级':enum(('ordinary','urgent')),
                    '处理':enum(('保留','部分解答','关闭','新建')),'问题代号':enum(('new',*questions)),'依据':basis}, ('问题代号',))
    return {'name':'environment_field','strict':True,'schema':obj({
        '检查':obj({'地点':place_check,'交谈对象':check}),'现场人物':array(person),
        '概况':array(overview,3),'栏目':array(change),'疑问':array(question)})}


@dataclass(frozen=True)
class Observation:
    subject: str
    session: str
    source: str
    event: str
    at: float
    completed: float
    evidence: tuple
    text: dict
    suggestion: str
    conflicts: tuple
    capture: str
    feedback: dict | None = None
    room_anchor: bool | None = None
    look: dict | None = None


def mark_unseen(people, at, capture):
    """Apply a scoped camera result without changing anyone's last sighting."""
    changed = False
    for person in people:
        if (person['在场']=='现在在场' and at >= person.get('captured_at',0)
                and not (person.get('capture') and capture and person['capture']!=capture)):
            person.setdefault('last_seen_at',person.get('captured_at'))
            person.update(在场='暂未看见',captured_at=at)
            changed = True
    return changed


class FieldOrganizer:
    def __init__(self, store, ledger, ask, *, on_error=None, session_for_time=None):
        self.store, self.ledger, self.ask = store, ledger, ask
        self.on_error = on_error
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='environment-field')
        self.lock = Lock()
        self.latest = {}
        self.summaries = {}
        self.look_facts = {}
        self.session_for_time = session_for_time
        self.urgent = {}
        self.pending = {}
        self.refreshes = {}
        self.fact_targets = {}
        self.seen = {}
        self.conversations = {}
        self.running = self.closed = False

    def submit(self, subject, session, source, event, at, material):
        text = {k:v[:300] for k,v in material.items() if k in SECTIONS[:3] and isinstance(v,str) and v}
        suggestion = material.get('suggestion', '新增')
        look = material.get('look') if source in ('慢看','快看') else None
        if not session or not text or suggestion == '无' and not look:
            return
        raw_event = event
        event = material.get('material_id', event)
        row = Observation(subject, session, source, event, at, time(),
                          tuple(dict.fromkeys(material.get('evidence') or (raw_event,))), text, suggestion,
                          tuple(material.get('conflicts',())), material.get('capture_id',''), material.get('feedback'),
                          material.get('room_anchor'),look)
        token = (subject, session, source, event)
        with self.lock:
            if self.closed or token in self.seen:
                return
            self.seen[token] = None
            if look and look['delta']:
                scope = (subject,session,row.capture,look.get('place_start',0))
                facts = self.look_facts.pop(scope,[])
                facts.append({'event':'look:'+source+':'+event,'at':at,'text':look['delta'],'section':look['section']})
                self.look_facts[scope] = sorted(facts,key=lambda r:r['at'])[-8:]
                if len(self.look_facts)>16:
                    del self.look_facts[next(iter(self.look_facts))]
            if len(self.seen) > 512:
                del self.seen[next(iter(self.seen))]
            for section in (() if row.feedback else text):
                key = (subject, session, source, section)
                old = self.latest.get(key)
                if not old or at >= old.at:
                    self.latest[key] = row
            if len(self.latest) > 64:
                self.latest = {k:v for k,v in self.latest.items() if time()-v.at <= 30}
            if look and look.get('urgent_reason'):
                self.urgent.setdefault(subject, []).append(row)
            elif suggestion == '刷新' or look and not look['delta']:
                key = (subject, session, source, row.capture, tuple(text), look and look['target'], look and look['visibility'])
                if key not in self.refreshes or at >= self.refreshes[key].at:
                    self.refreshes[key] = row
            else:
                for section in text:
                    self.fact_targets.pop((subject,session,source,section), None)
                self.pending.setdefault(subject, []).append(row)
            if not self.running:
                self.running = True
                self.executor.submit(self._drain)

    def live(self, subject, *, at=None, exclude=(), session=None):
        at = time() if at is None else at
        covered = set(exclude)
        with self.lock:
            rows = {(row.source,row.event):row for key,row in self.latest.items()
                    if key[0] == subject and (session is None or row.session == session) and 0 <= at - row.at <= 30}
        result = []
        per_section = {}
        for row in sorted(rows.values(), key=lambda row:(row.at,bool(row.conflicts)), reverse=True):
            evidence = set(row.evidence)
            text = {s:value for s,value in row.text.items()
                    if (s==SECTIONS[1] and row.conflicts) or not evidence <= (covered | per_section.get(s,set()))}
            if text:
                result.append(row if len(text)==len(row.text) else replace(row,text=text))
                for section in text:
                    per_section.setdefault(section,set()).update(evidence)
        return result

    def conversation(self, subject, session, event, at, text, evidence):
        from .field import PEOPLE
        with self.lock:
            previous = self.conversations.get(subject)
            if previous and at < previous[2]:
                return
            repeated = previous and previous[:2] == (session,text) and at - previous[2] <= 30
            self.conversations[subject] = (session,text,at)
        self.submit(subject,session,'交谈',event,at,{PEOPLE:text,'evidence':evidence,
                                                      'suggestion':'刷新' if repeated else '新增'})

    def feedback(self, subject, session, source, event, snap, frozen, refs, feedback):
        from .field import EVENTS, feedback_schema, open_refs
        from jshi.models.schema_check import validate

        if not isinstance(feedback,(list,tuple)) or not refs:
            return
        version = snap.get('environment_assessment', {}).get('version', 0)
        contract = feedback_schema(open_refs(frozen['context']), version=version, evidence=refs,
                                   facts=snap.get('environment_fact_refs',()))
        if not contract['maxItems']:
            return
        schema = contract['items']
        established = set(snap.get('environment_assessment', {}).get('evidence', ()))
        for index, row in enumerate(feedback[:4]):
            try:
                validate(row, schema)
            except (ValueError,TypeError):
                continue
            if row['类型'] == '暂无线索':
                continue
            cited = [refs[code] for code in row['新证据']]
            evidence = tuple(dict.fromkeys(i for r in cited for i in (r.related if r.visual and r.related else (r.material_id,))))
            if not set(evidence) - established:
                continue
            at = max(r.at for r in cited)
            proposal = {'version':version,'process':snap['process_id'],'kind':row.get('进度',row['类型'])}
            if '问题' in row:
                proposal['question_id'] = frozen['refs'][row['问题']]
                proposal['question_version'] = frozen['versions'][proposal['question_id']]
            if row['类型'] == '回答':
                question = frozen['context'][row['问题']]['疑问']
                text = question + '。' + row['进度'] + '：' + row['内容']
                if row.get('仍待解'):
                    text += '。仍待解：' + row['仍待解']
            else:
                old = reading_facts(snap)[int(row['事实'][1:])-1] if '事实' in row else None
                if old:
                    proposal.update(fact=row['事实'], section=old['section'], fact_at=old['at'])
                text = row['对象'] + '。原说法：' + (old['text'] if old else row['原说法']) + '。新线索：' + row['新线索']
            self.submit(subject,session,source,f'{event}:{index}',at,{EVENTS:text,'evidence':evidence,'feedback':proposal})

    def summary(self, subject, at, capture='', place_start=0):
        from jshi.vision.look_result import LookSummary
        session = self.session_for_time(at) if self.session_for_time else None
        with self.lock:
            row = self.summaries.get(subject)
            checks = row[1] if (row and 0 <= at-row[0]<=90 and session in (None,row[2])
                                and capture==row[3] and place_start==row[4]) else {}
            facts = next((rows for (sid,visit,camera,start),rows in reversed(self.look_facts.items())
                          if sid==subject and session in (None,visit) and capture==camera and start==place_start),[])
            return LookSummary(checks,[r for r in facts if r['at']<=at],place_start)

    def _drain(self):
        while True:
            with self.lock:
                if self.closed or not (self.urgent or self.pending or self.refreshes):
                    self.running = False
                    return
                targets = []
                queue = self.urgent or self.pending
                if queue:
                    subject = next(iter(queue))
                    waiting = queue[subject]
                    batch = []
                    for row in waiting[:8]:
                        if row.session != waiting[0].session:
                            break
                        batch.append(row)
                    del waiting[:len(batch)]
                    if not waiting:
                        del queue[subject]
                else:
                    row = self.refreshes.pop(next(iter(self.refreshes)))
                    subject, batch = row.subject, [row]
                    targets = [self.fact_targets.get((subject,row.session,row.source,section)) for section in row.text]
            try:
                if len(batch)==1 and batch[0].look and not batch[0].look['delta'] and not batch[0].look.get('urgent_reason'):
                    if self.store.refresh_look(batch[0]):
                        continue
                if not batch[0].look and targets and all(targets):
                    self.store.refresh_field_facts(subject, targets, row.at)
                else:
                    self._organize(subject, sorted(batch, key=lambda row:row.at))
            except LocalQueueBusy:
                # Admission expired before inference. Keep new evidence and allow
                # newer observations to join the same short request on retry.
                with self.lock:
                    if not self.closed:
                        queue = self.urgent if batch[0].look and batch[0].look.get('urgent_reason') else self.pending
                        queue.setdefault(subject, [])[:0] = batch
            except Exception as exc:
                if self.on_error:
                    self.on_error(subject, exc)

    def _organize(self, subject, batch):
        now = batch[-1]
        base = self.store.current(subject, now.session)
        if not base['process_id']:
            if all(r.feedback for r in batch):
                return
            self.store.ensure_process(subject, session_id=now.session, source='环境场', source_id=now.event,
                                      occurred_at=now.at)
            base = self.store.current(subject, now.session)
        pid = base['process_id']
        if not pid:
            return
        frozen = self.ledger.read(subject, pid)
        version = base.get('environment_assessment',{}).get('version',0)
        def current_feedback(row):
            f = row.feedback
            if not f:
                return True
            return (f['process']==pid and f['version']==version and
                    ('question_id' not in f or frozen['versions'].get(f['question_id'])==f['question_version']))
        batch = [r for r in batch if current_feedback(r)]
        if not batch:
            return
        now = batch[-1]
        new = {f'E{i}':row for i,row in enumerate(batch,1)}
        # Raw looks remain in the evidence history. Only a settled fact can be
        # the target of a semantic refresh. Reserve room for each section.
        facts = [row for section in SECTIONS[:3] for row in
                 [r for r in base.get('environment_material', ()) if r['source']=='环境场'
                  and r['section']==section and r['session']==now.session][:4]]
        old = {f'F{i}':row for i,row in enumerate(facts,1)}
        frames = {ref:f'图{index}' for index,ref in enumerate(dict.fromkeys(
            ref for row in batch for ref in row.evidence),1)}
        previous = base.get('environment_assessment', {})
        if previous and previous.get('session') != now.session:
            if now.at < previous['timestamp']:
                return
            previous = {}
        summaries = dict(previous.get('概况', {}))
        disputes = dict(previous.get('身份争议时点', {}))
        pending_identity = previous.get('待复核身份', {})
        people_at = previous.get('人物核对时点',0)
        for row in batch:
            for key in row.conflicts:
                disputes[key] = max(disputes.get(key,0),row.at)
            if row.source == '人物' and row.at >= people_at:
                people_at = row.at
                pending_identity = ({'at':row.at,'text':row.text.get(SECTIONS[1],''),'capture':row.capture,
                                     'evidence':list(row.evidence)} if row.conflicts else {})
        def disputed(person, at):
            return any(disputes.get(person.get(k),0) >= at for k in ('对象','身份','候选'))
        prior_people = [r for r in previous.get('现场人物', ()) if not disputed(
            r, r.get('captured_at',previous['timestamp']))]
        material = {
            '上版概况':{section:{'内容':r['text'],'距末条秒数':round(r['at']-now.at,1),
                               '采集接续':not (r.get('capture') and now.capture and r['capture']!=now.capture)}
                       for section,r in summaries.items() if r['text']},
            '上次检查':{name:{'状态':row['状态'],'缺口':row['缺口'],'依据摘录':row.get('依据摘录',''),
                            '采集接续':not (row.get('capture') and now.capture and row['capture'] != now.capture),
                            '距末条秒数':round(row.get('captured_at',previous['timestamp'])-now.at,1)}
                        for name,row in previous.get('检查', {}).items()},
            '此前人物':[{**{key:row[key] for key in PERSON_FIELDS},
                        '距末条秒数':round(row.get('captured_at',previous['timestamp'])-now.at,1)}
                       for row in prior_people[:8]],
            '待解疑问':frozen['context'],
            '旧事实':{key:{'栏目':row['section'],'内容':row['text']} for key,row in old.items()},
            '新材料':{key:{'来源':row.source,'距末条秒数':round(row.at-now.at,1),
                          '建议':row.suggestion,'共同原始材料':[frames[ref] for ref in row.evidence],**row.text} for key,row in new.items()}
        }
        for code, row in new.items():
            if row.look:
                material['新材料'][code]['视觉增量'] = {'判定':row.suggestion,'新发现':row.look['delta'],
                    '画面人物':row.look['visibility'],'所见位置':row.look['position']}
                if 'since' in row.look:
                    material['新材料'][code]['观察时长秒'] = round(row.at-row.look['since'], 2)
                if row.look.get('urgent_reason'):
                    material['新材料'][code]['立即整理原因'] = row.look['urgent_reason']
            if row.feedback:
                f = row.feedback
                target = next((q for q,uid in frozen['refs'].items() if uid==f.get('question_id')), None)
                material['新材料'][code]['反馈'] = {'所读场版本':f['version'],'类型':f['kind'],
                    **({'问题':target} if target else {'所读版本的事实':f['fact'],'栏目':f['section']})}
        # Unregistered camera observations can describe a layout. Confirmation
        # needs a room reference, independent testimony or a continuing check.
        prior_room = previous.get('检查', {}).get('地点', {})
        room_refs = []
        for code, row in new.items():
            continuing = (prior_room.get('状态') == '已确认' and
                          not (row.capture and prior_room.get('capture') and row.capture != prior_room['capture']))
            if row.room_anchor is not None:
                material['新材料'][code]['已关联所在房间'] = row.room_anchor
            if (continuing or row.room_anchor or
                    row.room_anchor is None and row.source not in ('快看','慢看','人物')):
                room_refs.append(code)
        appearance_only = (all(r.source in ('快看','慢看','固定场景') for r in batch)
                           and not any(r['身份'] not in ('未知','') or r['候选'] for r in previous.get('现场人物',())))
        answer = self.ask(FIELD_TASK, material=material,response_schema=field_contract(
            new,old,frozen['refs'],room_refs=room_refs,appearance_only=appearance_only))
        checks, people, updates, questions = _validate(answer, new, old, frozen['refs'])
        updates = [u for u in updates if any(not new[c].look for c in u['依据'])]
        for code,row in new.items():
            if row.look and row.look['delta']:
                updates.append({'栏目':row.look['section'],'处理':'新增','内容':row.look['delta'],'at':row.at,
                                'event':'look:'+row.source+':'+row.event,'依据':[code]})
        place_check = checks['地点']
        if place_check['状态'] == '已确认' and not set(place_check['依据']).issubset(room_refs):
            raise ValueError('地点确认缺少可引用的所在房间依据')
        if now.capture:
            summaries = {s:r for s,r in summaries.items()
                         if not r.get('capture') or r['capture']==now.capture or r['at']>now.at}
        overviews = answer.get('概况')
        if not isinstance(overviews,list) or len(overviews)>3:
            raise ValueError('环境场缺少可读概况')
        seen_sections = set()
        for overview in overviews:
            section = overview.get('栏目') if isinstance(overview,dict) else None
            if (section not in SECTIONS[:3] or section in seen_sections or not isinstance(overview.get('内容'),str)
                    or not isinstance(overview.get('依据'),list) or not overview['依据']
                    or not all(isinstance(code,str) and code in new for code in overview['依据'])):
                raise ValueError('环境场概况缺少有效栏目、内容或本轮依据')
            seen_sections.add(section)
            cited = [new[code] for code in overview['依据']]
            latest = max(cited,key=lambda r:r.at)
            text = overview['内容'].strip()
            event_in_window = section == SECTIONS[2] and any(
                r.look and r.look.get('since',r.at) < r.at and (r.look['delta'] or r.look.get('urgent_reason'))
                for r in cited)
            if all(r.look for r in cited) and not event_in_window and not any(
                    r.look['section']==section and r.look['delta'] for r in cited):
                continue
            new_fact = any(update['栏目']==section and update['处理']=='新增'
                           and set(overview['依据']).intersection(update['依据']) for update in updates)
            if text and (_REQUEST_REFERENCE.search(text) or section==SECTIONS[2] and not (new_fact or event_in_window)):
                continue
            if section not in summaries or latest.at >= summaries[section]['at']:
                prior_basis = summaries.get(section,{}).get('basis',[])
                basis = {(r['source'],r['event']):r for r in prior_basis}
                for row in cited:
                    basis[row.source,row.event] = {'source':row.source,'event':row.event,'at':row.at,
                        'text':'。'.join(row.text.values()),'evidence':row.evidence,'session':row.session}
                basis = sorted(basis.values(),key=lambda r:r['at'],reverse=True)[:8]
                summaries[section] = {'text':text[:200],'section':section,
                                      'session':latest.session,'at':latest.at,'capture':latest.capture,
                                      'basis':basis,'evidence':list(dict.fromkeys(ref for r in basis for ref in r['evidence']))}
        if self.closed:
            return
        citations = tuple(dict.fromkeys([*(ref for row in reversed(batch) for ref in row.evidence),
                                         *previous.get('evidence',())]))[:64]
        event = 'field:' + now.source + ':' + now.event
        changed_checks = []
        for check, value in list(checks.items()):
            prior = previous.get('检查', {}).get(check)
            captured = max(new[code].at for code in value['依据'])
            cited = [new[code] for code in value['依据']]
            capture = next((r.capture for r in reversed(cited) if r.capture), '')
            if prior:
                same_capture = not (capture and prior.get('capture') and prior['capture'] != capture)
                late = captured < prior.get('captured_at',previous['timestamp'])
                room_confirmation = (check == '地点' and value['状态'] == '已确认'
                                     and any(r.source == '固定场景' for r in cited))
                fills_gap = (same_capture and check == '地点' and prior['状态'] == '待确认'
                             and prior.get('依据性质') in ('证据不足','沿用') and value['状态'] == '已确认'
                             and (value['依据性质'] == '直接依据' or room_confirmation))
                retains_prior = (same_capture and value['依据性质'] == '沿用'
                                 and not (room_confirmation and prior['状态'] != value['状态']))
                keep_place = (same_capture and check == '地点' and prior['状态'] == '已确认'
                              and value['状态'] == '待确认' and value['依据性质'] != '反证')
                if (late and not fills_gap) or retains_prior or keep_place:
                    checks[check] = prior
                    continue
            value['captured_at'] = captured
            value['capture'] = capture
            section = SECTIONS[0 if check == '地点' else 1]
            value['依据摘录'] = '。'.join(r.text[section] for r in cited if section in r.text)[:140]
            value['evidence'] = list(dict.fromkeys(ref for code in value['依据'] for ref in new[code].evidence))
            if prior and prior['状态'] == '待确认':
                value['问题'] = prior['问题']
            changed_checks.append(check)
        place = checks['地点']
        if ('地点' in changed_checks and place['依据性质']=='反证' and place['状态']=='待确认'
                and SECTIONS[0] in summaries and summaries[SECTIONS[0]]['at']<place['captured_at']):
            summaries[SECTIONS[0]] = {**summaries[SECTIONS[0]], 'text':'', 'at':place['captured_at']}
        person_overview = summaries.get(SECTIONS[1])
        if person_overview and disputes and person_overview['at'] <= max(disputes.values()):
            summaries[SECTIONS[1]] = {**person_overview,'at':max(disputes.values()),'text':''}
        by_person = {row['对象']:row for row in prior_people}
        visible_refs = {c for person in people if person['在场']=='现在在场' for c in person['依据']}
        for code,r in new.items():
            if r.look and r.look['visibility']=='可见' and code not in visible_refs:
                people.append({**dict.fromkeys(PERSON_FIELDS,''),'对象':'未辨认的人','在场':'现在在场',
                               '身份':'未知','最后所见':r.look['position'],'依据':[code]})
        visible_counts = Counter(code for p in people if p['在场']=='现在在场' for code in p['依据'])
        for row in people:
            captured = max(new[code].at for code in row['依据'])
            if disputed(row,captured):
                continue
            prior = by_person.get(row['对象'])
            if not prior or captured >= prior.get('captured_at',previous.get('timestamp',0)):
                cited = [new[code] for code in row['依据']]
                seen = [r for r in cited if r.look and r.look['visibility']=='可见']
                if all(r.look for r in cited) and not seen and row['在场'] in ('现在在场','确认离场'):
                    continue
                visual = [c for c in row['依据'] if new[c].source in ('人物','慢看','快看') and
                          (not new[c].look or new[c].look['visibility']=='可见')]
                if row['在场']=='现在在场' and visual:
                    code = max(visual,key=lambda c:new[c].at)
                    sighting = new[code]
                    row['last_seen_at'] = sighting.at
                    row['capture'] = sighting.capture
                    if (sighting.look and sighting.look['position'] and
                            visible_counts[code]==1):
                        row['最后所见'] = sighting.look['position']
                elif prior:
                    row['last_seen_at'] = prior.get('last_seen_at',prior.get('captured_at') if prior['在场']=='现在在场' else None)
                    row['最后所见'] = prior['最后所见']
                    row['capture'] = prior.get('capture','')
                else:
                    row['last_seen_at'] = None
                    row['最后所见'] = ''
                row['captured_at'] = captured
                row['evidence'] = list(dict.fromkeys(ref for code in row['依据'] for ref in new[code].evidence))
                by_person[row['对象']] = row
        people = sorted(by_person.values(), key=lambda row:row.get('captured_at',0), reverse=True)[:8]
        visibility = previous.get('画面人物时点',{})
        for r in batch:
            if r.look and r.look['visibility']!='看不清' and r.at>=visibility.get('at',0):
                visibility = {'at':r.at,'capture':r.capture,'visibility':r.look['visibility']}
            if r.look and r.look['visibility']=='未见':
                mark_unseen(people,r.at,r.capture)
        if visibility.get('visibility')=='未见':
            mark_unseen(people,visibility['at'],visibility['capture'])
            if SECTIONS[1] in summaries and summaries[SECTIONS[1]]['at']<=visibility['at']:
                summaries.pop(SECTIONS[1])
        latest_at = max(now.at, previous.get('timestamp',0))
        assessment = {'检查':checks, '现场人物':people, '概况':summaries,'timestamp':latest_at, 'evidence':citations,
                      '身份争议时点':dict(sorted(disputes.items(),key=lambda item:item[1],reverse=True)[:64]),
                      '待复核身份':pending_identity, '人物核对时点':people_at,'画面人物时点':visibility,
                      'sources':{key:row.evidence for key,row in new.items()}}
        targets = [(r.at,*r.look['target']) for r in batch if r.look and r.look['target']]
        if not self.store.save_field_assessment(subject, base, event, assessment, updates, old, targets):
            return
        with self.lock:
            self.summaries[subject] = (latest_at, {name:row['状态'] for name,row in checks.items()},now.session,now.capture,
                                       next((r.look.get('place_start',0) for r in reversed(batch) if r.look),0))
            for index, update in enumerate(updates):
                fact = old[update['旧事实代号']] if update['处理'] == '刷新' else {
                    'event':update.get('event',f'{event}:{index}'), 'source':'环境场'}
                for code in update['依据']:
                    row = new[code]
                    if update['栏目'] in row.text:
                        self.fact_targets[(subject,row.session,row.source,update['栏目'])] = (
                            pid,fact['source'],fact['event'],update['栏目'])
        for check in changed_checks:
            value = checks[check]
            existing = next((q for q,r in frozen['context'].items() if r.get('对象')==check
                             and r['状态'] not in {LABELS[x] for x in CLOSED}), None)
            question = frozen['context'][existing]['疑问'] if existing else value['问题']
            if not question:
                continue
            ref = existing or next((key for key,row in frozen['context'].items() if row['疑问'] == question), 'new')
            if value['状态'] == '待确认' or ref != 'new':
                partial = next((r for r in questions if ref!='new' and r.get('问题代号')==ref
                                and r['处理']=='部分解答' and value['状态']=='待确认'),None)
                if partial:
                    # The question row carries the progress and the remaining
                    # gap. Apply it once against the version frozen above.
                    continue
                self._question(subject, pid, frozen, now, check, ref, question, value['缺口'],
                               '保留' if value['状态'] == '待确认' else '关闭', value['依据'], new)
        for index, row in enumerate(questions):
            target = frozen['context'].get(row.get('问题代号'),{}).get('对象') or row['对象']
            if target in CHECKS and not (row['处理']=='部分解答' and checks[target]['状态']=='待确认'
                                         and row.get('问题代号') in frozen['refs']):
                continue
            self._question(subject, pid, frozen, now, row['对象'], row.get('问题代号','new'), row['问题'],
                           row['缺口'], row['处理'], row['依据'], new, row.get('优先级'), row.get('已有依据',''), str(index))

    def _question(self, subject, pid, frozen, now, key, ref, question, gap, action, evidence, new,
                  priority=None, known='', slot=None):
        if action == '关闭' and (ref == 'new' or frozen['context'][ref]['状态'] in {LABELS[x] for x in CLOSED}):
            return
        if ref != 'new' and frozen['context'][ref]['状态'] in {LABELS[x] for x in CLOSED}:
            ref = 'new'
        refs = tuple(dict.fromkeys(item for code in evidence for item in new[code].evidence))
        at = max(new[code].at for code in evidence)
        basis = known if isinstance(known,str) and known.strip() else '。'.join(
            part for code in evidence for part in new[code].text.values())
        self.ledger.accept(subject,pid,frozen, {'ref':ref,'scope':'situation','question':question[:180],
            'basis':(basis or gap)[:220], 'action':'observed' if action == '关闭' else 'retain',
            **({'priority':priority} if priority in ('ordinary','urgent') else {})},
            evidence_id=f'field:{now.source}:{now.event}:{slot or key}', occurred_at=at, session_id=now.session,
            evidence_refs=refs, reported_conflict=True, field_question={'对象':key,'缺口':gap,'处理':action})

    def close(self):
        with self.lock:
            self.closed = True
            self.pending.clear()
            self.urgent.clear()
            self.refreshes.clear()
        self.executor.shutdown(wait=True, cancel_futures=True)


def _validate(answer, new, old, questions):
    def cited(row):
        refs = row.get('依据')
        return (isinstance(refs,list) and bool(refs)
                and all(isinstance(ref,str) and ref in new for ref in refs))

    checks = answer.get('检查')
    if not isinstance(checks,dict) or set(checks) != set(CHECKS):
        raise ValueError('环境场缺少地点或交谈对象的检查')
    for check in CHECKS:
        row = checks[check]
        if (not isinstance(row,dict) or row.get('状态') not in CHECK_STATES or row.get('依据性质') not in BASIS_KINDS or not cited(row)
                or not isinstance(row.get('缺口'),str) or row['状态'] == '待确认' and not row['缺口'].strip()):
            raise ValueError('环境场检查缺少状态、证据或具体缺口')
        row['缺口'] = row['缺口'][:180]
        row['问题'] = row['缺口'] if row['状态'] == '待确认' else ''
    people = answer.get('现场人物', [])
    changes = answer.get('栏目')
    proposals = answer.get('疑问')
    if not all(isinstance(rows,list) for rows in (people, changes, proposals)):
        raise ValueError('环境场输出格式无效')
    people = [{**{key:row[key][:100] for key in PERSON_FIELDS}, '依据':row['依据']}
              for row in people[:8] if isinstance(row,dict) and cited(row)
              and all(isinstance(row.get(key),str) for key in PERSON_FIELDS)
              and not any(_REQUEST_REFERENCE.search(row[key]) for key in PERSON_FIELDS)
              and row['在场'] in ('现在在场','只听见','暂未看见','确认离场')
              and row['交往'] in ('正在交谈','可能互动','在场未互动','')]
    accepted = []
    for row in changes[:8]:
        if (isinstance(row,dict) and cited(row) and row.get('栏目') in SECTIONS[:3]
                and isinstance(row.get('内容'),str) and row['内容'].strip()
                and (row.get('归入') == '新增' or isinstance(row.get('归入'),str) and
                     row['归入'] in old and old[row['归入']]['section'] == row['栏目'])):
            action = {'处理':'新增'} if row['归入']=='新增' else {'处理':'刷新','旧事实代号':row['归入']}
            accepted.append({**row,**action,'内容':row['内容'][:300],
                             'at':max(new[code].at for code in row['依据'])})
    proposals = [row for row in proposals[:8] if isinstance(row,dict) and cited(row)
                 and row.get('处理') in ('保留','部分解答','关闭','新建') and row.get('问题代号','new') in ('new',*questions)
                 and (row['处理']!='部分解答' or row.get('问题代号') in questions)
                 and all(isinstance(row.get(k),str) and row[k].strip() for k in ('对象','问题','缺口'))]
    return checks, people, accepted, proposals
