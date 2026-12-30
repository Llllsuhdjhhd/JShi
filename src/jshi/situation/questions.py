"""Durable, grounded questions in a single ongoing situation."""
from contextlib import closing
from hashlib import sha256
from math import isfinite
from pathlib import Path
import json
import re
import sqlite3
from time import time
from uuid import uuid4

from . import budget


QUESTION_INSTRUCTION = ('【我想弄清的事】\n从自己和在场者的关系、已经知道的事、继续问或不问会怎样出发，决定这个疑问是否仍值得关心。'
    '先看后续见闻能否自然解开。对持续在场的人或地方，若仍有关键缺口，选对方方便的时机主动问清一点，把回答接回原来的认识。'
    '已无后续影响的疑点可随事情过去而结束。尊重别人不愿谈的事，已问过先留出回答的空间，已解决的不再追问。'
    '有变化才附 question_update。已有疑问用本次 Q 引用，新疑问用 new；question 写疑问原意，basis 写为什么值得保留、现在问或已可结束以及本轮依据。'
    '新疑问用 scope 说明适用范围。要了解共同现场、活动或尚不认识的在场者，填 situation，换人说话也继续关心。'
    '只对已确认的特定人物适用时填 person，所引依据须指向那个人。谁提供线索、向谁请教和疑问涉及谁要分清。已有疑问沿用原范围。'
    'action 选 retain 留待了解、ask 随本轮实际说出、answered 对方已解答、observed 观察已解开、invalid 事情已失效、defer 暂缓、leave 不再打扰。'
    'action=ask 时用 wording 照录这次真正要说的完整问句。没说过的不能当作问过，候选回答也可能没有解开疑问。'
    '同轮出现或解开几个独立疑问时，主项保留本次要说的问句或最重要的一项，其余放 additional（最多三项，沿用同一结构，各写依据）；只有主项可以 ask。'
    '平常的好奇默认 ordinary；具体缺口会影响眼下安全或马上要作的重要决定时可填 priority=urgent，并在 basis 写明缘由。时机变化可调回 ordinary。')
ACTIONS = ('retain','ask','answered','observed','invalid','defer','leave')
LABELS = dict(resolved='已解决',partial='部分解决',retain='待弄清',asked='已问，等待回答',answered='对方已解答',observed='观察已解开',
              invalid='已失效',defer='暂缓',leave='不再打扰')
CLOSED = {'resolved','answered','observed','invalid','leave'}


def question_schema(refs, *, materials=(), bundle=True):
    contract = {'type':'object','properties':{'ref':{'type':'string','enum':['new',*refs]},
        'question':{'type':'string','minLength':1,'maxLength':180},
        'basis':{'type':'string','minLength':1,'maxLength':220},
        'scope':{'type':'string','enum':['situation','person']},
        'priority':{'type':'string','enum':['ordinary','urgent']},
        'action':{'type':'string','enum':list(ACTIONS)}, 'wording':{'type':'string','minLength':1,'maxLength':300}},
        'required':['ref','question','basis','action'],'additionalProperties':False}
    if materials:
        contract['properties']['sources'] = {'type':'array','minItems':1,'maxItems':len(materials),'uniqueItems':True,
                                             'items':{'type':'string','enum':list(materials)}}
    if bundle:
        extra = question_schema(refs, materials=materials, bundle=False)
        extra['properties']['action']['enum'].remove('ask')
        contract['properties']['additional'] = {'type':'array', 'maxItems':3, 'items':extra}
    return contract


def question_items(update):
    if isinstance(update, dict):
        primary = dict(update)
        extra = primary.pop('additional', ())
        yield primary
        yield from extra


def _words(text):
    return re.sub(r'[\s，。！？、；：,.!?;:]+', '', text or '').casefold()


def _ask_key(targets, norm):
    return sha256(json.dumps([sorted(targets),norm],ensure_ascii=False).encode()).hexdigest()


def repeated_ask(frozen, update):
    if not isinstance(update,dict) or update.get('action')!='ask':
        return False
    context = (frozen or {}).get('context',{})
    ref = update.get('ref')
    if ref == 'new':
        if not isinstance(update.get('question'), str):
            return False
        if frozen is not None and 'ask_guard' in frozen:
            targets = frozen.get('targets', ())
            if update.get('scope') == 'situation':
                targets = ()
            elif update.get('sources') and 'source_targets' in frozen:
                sources = update['sources']
                mapping = frozen['source_targets']
                if not isinstance(sources,list) or any(not isinstance(k,str) or k not in mapping for k in sources):
                    return False
                targets = {owner for code in sources for owner in mapping[code]}
            if not targets and update.get('scope') == 'person':
                return False
            return _ask_key(targets, _words(update.get('question'))) in frozen['ask_guard']
        # Exact same wording on an already visible question is not a new one.
        candidates = [row for row in context.values() if _words(row['疑问'])==_words(update.get('question'))]
    else:
        candidates = [context[ref]] if isinstance(ref,str) and ref in context else []
    return any(row['状态'] in {LABELS[s] for s in (*CLOSED,'asked')} for row in candidates)


def without_repeated_question(text, update):
    """Preserve accompanying statements when their boundaries can be restored safely."""
    from jshi.voice.delivery import sentences
    wording = update.get('wording') or ''
    parts = sentences(text)
    if wording and any(_words(p)==_words(wording) for p in parts):
        return ''.join(p for p in parts if _words(p)!=_words(wording)).strip()
    if len(parts)==1:
        return ''
    questions = [p for p in parts if p.rstrip().endswith(('？','?'))]
    return ''.join(p for p in parts if p!=questions[0]).strip() if len(questions)==1 else text


def _targets(values):
    return tuple(sorted({v for v in values if isinstance(v, str) and v}))


class QuestionLedger:
    def __init__(self, path):
        self.path = Path(path)
        with closing(self._db()) as db:
            db.executescript("""
                create table if not exists situation_questions(
                    id text primary key, subject text not null, process text not null, targets text not null,
                    original text not null, norm text not null, state text not null, basis text not null,
                    at real not null, version integer not null, last_evidence text not null,
                    unique(subject,process,targets,norm));
                create table if not exists situation_question_events(
                    subject text not null, evidence text not null, question_id text not null, action text not null,
                    at real not null, basis text not null, spoken text not null, medium text not null default '',
                    primary key(subject,evidence));
                create table if not exists situation_question_priority(
                    question_id text primary key, priority text not null);
                create table if not exists environment_question_details(
                    question_id text primary key, object text not null, gap text not null);
                create table if not exists situation_question_sources(
                    subject text not null, event text not null, source text not null,
                    primary key(subject,event,source));
                create table if not exists situation_question_event_sessions(
                    subject text not null, session text not null, evidence text not null,
                    primary key(subject,evidence));
                create index if not exists situation_question_visit on situation_question_event_sessions(subject,session);
                create index if not exists situation_question_basis on situation_question_events(subject,question_id)
                    where action!='asked';
                create index if not exists situation_question_scope on situation_questions(subject,process,at);
            """)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _selected(db, subject_id, process_id, targets, *, chars, now, open_only, ask_guard=None,
                  visual_session=None):
        current_ids = set() if visual_session is not None else None
        current_evidence = set()
        if visual_session:
            # Earlier archives retain evidence links even without an explicit session receipt.
            for question, evidence in db.execute("""
                select e.question_id,e.evidence from situation_question_event_sessions v
                join situation_question_events e on e.subject=v.subject and e.evidence=v.evidence
                where v.subject=?1 and v.session=?2
                union select e.question_id,e.evidence from situation_question_events e
                join situation_question_sources s on s.subject=e.subject and s.event=e.evidence
                join situation_refs r on r.subject_id=s.subject and r.kind='source' and r.reference=s.source
                join situation_events a on a.event_id=r.event_id and a.process_id=?3 and a.session_id=?2
                where e.subject=?1 and a.subject_id=?1 and a.source_id=s.source
                and not exists(select 1 from situation_question_event_sessions v
                               where v.subject=e.subject and v.evidence=e.evidence)
                """, (subject_id,visual_session,process_id)):
                current_ids.add(question)
                current_evidence.add(evidence)
        rows = db.execute("""select q.*, d.object, d.gap,(select priority from situation_question_priority p where p.question_id=q.id) as priority,
                             exists(select 1 from situation_question_events e
                             where e.subject=q.subject and e.question_id=q.id and e.action='retain'
                             and e.evidence like 'name-conflict:%') as identity_conflict
                             from situation_questions q left join environment_question_details d on d.question_id=q.id
                             where subject=? and process=?
                             order by at desc,id""", (subject_id, process_id))
        ranked = []
        for row in rows:
            owners = set(json.loads(row['targets']))
            if targets is not None and not owners <= targets:
                continue
            pending = row['state'] not in CLOSED
            if open_only and not pending:
                continue
            matched = bool(owners and targets is not None)
            if current_ids is not None:
                if row['id'] not in current_ids and not matched:
                    continue
                if row['state']=='defer' and row['last_evidence'] not in current_evidence:
                    continue
            freshness = budget.recency(now, row['at'], 1200 if pending else 300)
            # A pending question about someone actually in this interaction can
            # carry across days. Keep the delivery status to avoid asking twice.
            score = freshness * (1 + pending + (row['state'] == 'asked'))
            if row['priority'] == 'urgent' and pending and row['state'] != 'defer':
                score += 4 * freshness
            if matched and pending:
                score += 2 + (row['state'] == 'asked')
            if row['identity_conflict'] and pending and row['state'] != 'defer':
                score += 6 * budget.recency(now, row['at'], 86400)
            # An outstanding field check must remain addressable until the
            # organizer resolves it, including after a quiet interval.
            if score >= 0.25 or (pending and row['object'] in ('地点','交谈对象')):
                ranked.append((score, row))
                if ask_guard is not None and (not pending or row['state'] == 'asked'):
                    ask_guard.append(_ask_key(owners, row['norm']))
        ranked.sort(key=lambda item:item[0], reverse=True)
        # Freeze every applicable open task before allocating any space to
        # explanations or reminders of past resolutions. Q numbers follow this
        # same order in the material, refs and optimistic version checks.
        chosen = [(row, {'疑问':row['original'], '状态':LABELS[row['state']],
                         **({'紧迫程度':'眼下优先'} if row['priority']=='urgent' else {})})
                  for _, row in ranked if row['state'] not in CLOSED]
        chars -= budget.cost({f'Q{i}':item for i,(_,item) in enumerate(chosen, 1)})
        included = {_words(item['疑问']) for _, item in chosen}
        for row, item in chosen:
            if current_ids is not None:
                if row['id'] not in current_ids:
                    continue
                basis_event = row['last_evidence']
                if basis_event.startswith('delivery:'):
                    # Delivery updates the global status, even if another turn has
                    # since revised the basis. Only thinking events replace the basis.
                    last = db.execute("""select evidence from situation_question_events
                        where subject=? and question_id=? and action!='asked' order by rowid desc limit 1""",
                        (subject_id,row['id'])).fetchone()
                    basis_event = last[0] if last else ''
                if basis_event not in current_evidence:
                    continue
            if row['object']:
                details = {'对象':row['object'],'缺口':row['gap'], '优先级':row['priority'] or 'ordinary'}
                size = budget.cost(details)
                if size <= chars:
                    item.update(details)
                    chars -= size
            basis = row['basis']
            cost = budget.cost({'依据':basis}) - 1  # One extra member in the existing object.
            if _words(basis) not in included and cost <= chars:
                item['依据'] = basis
                included.add(_words(basis))
                chars -= cost
        for _, row in ranked:
            if row['state'] in CLOSED:
                item = {'疑问':row['original'],'状态':LABELS[row['state']]}
                # A resolved/refused question serves as a reminder against
                # repeating it; its old supporting evidence is not a new task.
                cost = budget.cost({f'Q{len(chosen)+1}':item}) - int(bool(chosen))
                if cost <= chars:
                    chosen.append((row,item))
                    chars -= cost
        return chosen

    @classmethod
    def open_items(cls, db, subject_id, process_id):
        """Read pending questions in the same snapshot as the field displayed beside them."""
        rows = cls._selected(db,subject_id,process_id,None,chars=budget.QUESTION_CHARS,now=time(),open_only=True)
        return [{'text':row['original'],'state':item['状态'],
                 **({'id':row['id'],'对象':row['object'],'缺口':row['gap'],'已有依据':row['basis'],
                     '优先级':row['priority'] or 'ordinary'} if row['object'] else {})} for row,item in rows]

    def read(self, subject_id, process_id, target_ids=(), *, chars=budget.QUESTION_CHARS, visual_session=None):
        targets = set(_targets(target_ids))
        ask_guard = []
        with closing(self._db()) as db:
            chosen = self._selected(db,subject_id,process_id,targets,chars=chars,now=time(),open_only=False,
                                    ask_guard=ask_guard, visual_session=visual_session)
        return {'process_id':process_id, 'targets':tuple(sorted(targets)), 'refs':{f'Q{i}':r['id'] for i,(r,_) in enumerate(chosen,1)},
                'targets_by_ref':{f'Q{i}':tuple(json.loads(row['targets'])) for i,(row,_) in enumerate(chosen,1)},
                'ask_guard':tuple(ask_guard),
                'versions':{r['id']:r['version'] for r,_ in chosen},
                'context':{f'Q{i}':item for i,(_,item) in enumerate(chosen,1)}}

    def accept(self, subject_id, process_id, frozen, update, *, evidence_id, occurred_at,
               target_ids=(), session_id='', spoken='', evidence_refs=(), field_material=None, material_source='',
               reported_conflict=False, field_question=None):
        from jshi.voice.jev_serial import validate
        if not process_id or not evidence_id or not isinstance(update,dict) or not isfinite(occurred_at) or occurred_at <= 0:
            return ''
        try:
            validate(update, question_schema(frozen['refs'], bundle=False))
        except (TypeError, ValueError):
            return ''
        ref, action = update['ref'], update['action']
        question, basis = update['question'].strip(), update['basis'].strip()
        if re.search(r'(?<![a-zA-Z0-9])(?:[QPIEVHF]\d+|知\d+|核\d+)(?![a-zA-Z0-9])', question+' '+basis):
            return ''
        if action == 'ask' and not spoken.strip():
            action = 'retain'
        if ref == 'new' and action not in {'retain','ask','defer','leave'}:
            return ''
        targets = _targets(target_ids)
        if ref == 'new':
            if update.get('scope') == 'situation':
                targets = ()
            elif update.get('scope') == 'person' and not targets:
                return ''
        target_json = json.dumps(targets,ensure_ascii=False)
        with closing(self._db()) as db, db:
            db.execute('begin immediate')
            head = db.execute('select process_id from situation_heads where subject_id=?',(subject_id,)).fetchone()
            if not head or head[0] != process_id or frozen.get('process_id') not in ('',process_id):
                return ''
            existing = db.execute('select question_id from situation_question_events where subject=? and evidence=?',
                                  (subject_id,evidence_id)).fetchone()
            if existing:
                return existing[0]
            if ref == 'new':
                row = db.execute('select * from situation_questions where subject=? and process=? and targets=? and norm=?',
                    (subject_id,process_id,target_json,_words(question))).fetchone()
                if row:
                    if not reported_conflict or row['at'] > occurred_at or row['basis'] == basis:
                        return ''
                    key = row['id']
                    db.execute("update situation_questions set state='retain',basis=?,at=?,version=version+1,last_evidence=? where id=?",
                               (basis,occurred_at,evidence_id,key))
                else:
                    key = uuid4().hex
                    state = 'retain' if action == 'ask' else action
                    db.execute('insert into situation_questions values(?,?,?,?,?,?,?,?,?,?,?)',
                        (key,subject_id,process_id,target_json,question,_words(question),state,basis,occurred_at,1,evidence_id))
            else:
                key = frozen['refs'][ref]
                row = db.execute('select * from situation_questions where id=? and subject=? and process=?',
                                 (key,subject_id,process_id)).fetchone()
                if (not row or not set(json.loads(row['targets'])) <= set(targets) or row['version'] != frozen['versions'].get(key)
                        or row['at'] > occurred_at or row['state'] in CLOSED or row['state']=='asked' and action=='ask'):
                    return ''
                state = row['state'] if action in {'ask','retain'} else action
                if action=='retain' and field_question and field_question.get('处理')=='部分解答':
                    state = 'partial'
                if field_material:
                    state = 'partial' if action == 'retain' else 'resolved'
                db.execute('update situation_questions set state=?,basis=?,at=?,version=version+1,last_evidence=? where id=?',
                           (state,basis,occurred_at,evidence_id,key))
            if field_material:
                from .field import add_material
                section, text = field_material
                add_material(db,subject_id,process_id,session_id,material_source,evidence_id,occurred_at,section,text)
            if 'priority' in update:
                db.execute('insert or replace into situation_question_priority values (?,?)', (key,update['priority']))
            if field_question:
                db.execute('insert or replace into environment_question_details values(?,?,?)',
                           (key,field_question['对象'][:100],field_question['缺口'][:180]))
            db.execute('insert into situation_question_events values(?,?,?,?,?,?,?,?)',
                       (subject_id,evidence_id,key,action,occurred_at,basis,spoken.strip() if action=='ask' else '', ''))
            if session_id:
                db.execute('insert into situation_question_event_sessions values(?,?,?)',
                           (subject_id,session_id,evidence_id))
            db.executemany('insert or ignore into situation_question_sources values(?,?,?)',
                           [(subject_id,evidence_id,ref) for ref in _targets((*evidence_refs,evidence_id))])
            return key

    def acknowledge(self, subject_id, activity_id, text, *, medium, receipt_id):
        if not activity_id or not receipt_id or medium not in {'audio','display'} or not text:
            return False
        with closing(self._db()) as db, db:
            # Most played replies never asked a registered question. Look up
            # the indexed evidence first and recheck the active process under
            # the write lock only for actual candidates.
            if not db.execute("""select 1 from situation_question_events
                    where subject=? and evidence=? and action='ask'""", (subject_id, activity_id)).fetchone():
                return False
            db.execute('begin immediate')
            row = db.execute("""select e.*,q.process,q.state,q.last_evidence from situation_question_events e join
                situation_questions q on q.id=e.question_id join situation_heads h on h.subject_id=q.subject and
                h.process_id=q.process where e.subject=? and e.evidence=? and e.action='ask'""",(subject_id,activity_id)).fetchone()
            if not row or not _words(row['spoken']) or _words(row['spoken']) != _words(text):
                return False
            previous = db.execute("""select 1 from situation_question_sources s join situation_question_events e
                on e.subject=s.subject and e.evidence=s.event where s.subject=? and s.source=? and e.action='asked'""",
                (subject_id,activity_id)).fetchone()
            if previous:
                return False
            now = time()
            receipt = 'delivery:'+medium+':'+receipt_id
            written = db.execute('insert or ignore into situation_question_events values(?,?,?,?,?,?,?,?)',
                                 (subject_id,receipt,row['question_id'],'asked',now,row['basis'],'',medium))
            if not written.rowcount:
                return False
            db.execute('insert into situation_question_sources values(?,?,?)',(subject_id,receipt,activity_id))
            if row['state'] not in CLOSED and row['state']!='defer':
                db.execute("update situation_questions set state='asked',at=?,version=version+1,last_evidence=? where id=?",
                           (now,receipt,row['question_id']))
            return True
