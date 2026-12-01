"""Durable, grounded questions in a single ongoing situation."""
from contextlib import closing
from itertools import islice
from math import isfinite
from pathlib import Path
import json
import re
import sqlite3
from time import time
from uuid import uuid4


QUESTION_INSTRUCTION = ('【我想弄清的事】\n从自己和在场者的关系、已经知道的事、继续问或不问会怎样出发，决定这个疑问是否仍值得关心。'
    '先看后续见闻能否自然解开。对持续在场的人或地方，若仍有关键缺口，选对方方便的时机主动问清一点，把回答接回原来的认识。'
    '已无后续影响的疑点可随事情过去而结束。尊重别人不愿谈的事，已问过先留出回答的空间，已解决的不再追问。'
    '有变化才附 question_update。已有疑问用本次 Q 引用，新疑问用 new；question 写疑问原意，basis 写为什么值得保留、现在问或已可结束以及本轮依据。'
    'action 选 retain 留待了解、ask 随本轮实际说出、answered 对方已解答、observed 观察已解开、invalid 事情已失效、defer 暂缓、leave 不再打扰。'
    'action=ask 时用 wording 照录这次真正要说的完整问句。没说过的不能当作问过，候选回答也可能没有解开疑问。')
ACTIONS = ('retain','ask','answered','observed','invalid','defer','leave')
LABELS = dict(retain='待弄清',asked='已问，等待回答',answered='对方已解答',observed='观察已解开',
              invalid='已失效',defer='暂缓',leave='不再打扰')
CLOSED = {'answered','observed','invalid','leave'}


def question_schema(refs, *, materials=()):
    contract = {'type':'object','properties':{'ref':{'type':'string','enum':['new',*refs]},
        'question':{'type':'string','minLength':1,'maxLength':180},
        'basis':{'type':'string','minLength':1,'maxLength':220},
        'action':{'type':'string','enum':list(ACTIONS)}, 'wording':{'type':'string','minLength':1,'maxLength':300}},
        'required':['ref','question','basis','action'],'additionalProperties':False}
    if materials:
        contract['properties']['sources'] = {'type':'array','minItems':1,'maxItems':len(materials),'uniqueItems':True,
                                             'items':{'type':'string','enum':list(materials)}}
    return contract


def _words(text):
    return re.sub(r'[\s，。！？、；：,.!?;:]+', '', text or '').casefold()


def repeated_ask(frozen, update):
    if not isinstance(update,dict) or update.get('action')!='ask':
        return False
    context = (frozen or {}).get('context',{})
    ref = update.get('ref')
    if ref == 'new':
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
                create table if not exists situation_question_sources(
                    subject text not null, event text not null, source text not null,
                    primary key(subject,event,source));
                create index if not exists situation_question_scope on situation_questions(subject,process,at);
            """)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def open_items(db, subject_id, process_id):
        """Read pending questions in the same snapshot as the field displayed beside them."""
        rows = db.execute("""select original,state from situation_questions
            where subject=? and process=? and state in ('retain','asked','defer') order by at desc,id""",
            (subject_id, process_id))
        return [{'text': r['original'], 'state': LABELS[r['state']]} for r in rows]

    def read(self, subject_id, process_id, target_ids=()):
        targets = set(_targets(target_ids))
        with closing(self._db()) as db:
            rows = db.execute("""select * from situation_questions where subject=? and process=?
                order by case when state in ('answered','observed','invalid','leave') then 1 else 0 end, at desc,id""",
                              (subject_id,process_id))
            chosen = list(islice((r for r in rows if set(json.loads(r['targets'])) <= targets),12))
        return {'process_id':process_id, 'targets':tuple(sorted(targets)), 'refs':{f'Q{i}':r['id'] for i,r in enumerate(chosen,1)},
                'versions':{r['id']:r['version'] for r in chosen},
                'context':{f'Q{i}':{'疑问':r['original'],'状态':LABELS[r['state']], '依据':r['basis']} for i,r in enumerate(chosen,1)}}

    def accept(self, subject_id, process_id, frozen, update, *, evidence_id, occurred_at,
               target_ids=(), session_id='', spoken='', evidence_refs=()):
        from jshi.voice.jev_serial import validate
        if not process_id or not evidence_id or not isinstance(update,dict) or not isfinite(occurred_at) or occurred_at <= 0:
            return ''
        try:
            validate(update, question_schema(frozen['refs']))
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
                if row:  # A retry/paraphrase must explicitly refer to the displayed question before changing its state.
                    return ''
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
                db.execute('update situation_questions set state=?,basis=?,at=?,version=version+1,last_evidence=? where id=?',
                           (state,basis,occurred_at,evidence_id,key))
            db.execute('insert into situation_question_events values(?,?,?,?,?,?,?,?)',
                       (subject_id,evidence_id,key,action,occurred_at,basis,spoken.strip() if action=='ask' else '', ''))
            db.executemany('insert or ignore into situation_question_sources values(?,?,?)',
                           [(subject_id,evidence_id,ref) for ref in _targets((*evidence_refs,evidence_id))])
            return key

    def acknowledge(self, subject_id, activity_id, text, *, medium, receipt_id):
        if not activity_id or not receipt_id or medium not in {'audio','display'} or not text:
            return False
        with closing(self._db()) as db, db:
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
