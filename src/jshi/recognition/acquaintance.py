"""Evidence-backed acquaintance and scoped identity links; source events stay immutable."""
from contextlib import closing
import json
import re
import sqlite3
from time import time
from uuid import uuid4
from pathlib import Path
from functools import wraps
from threading import RLock, Lock
from .spoken_names import SCHEMA as SPOKEN_NAME_SCHEMA, WRITTEN_OR_SPELLED, refresh_spellings


_LOCKS={}
_LOCKS_GUARD=Lock()

def serialized(method):
    @wraps(method)
    def run(self,*args,**kwargs):
        key=str(Path(self.path).resolve()).casefold()
        with _LOCKS_GUARD:
            lock=_LOCKS.setdefault(key,RLock())
        with lock: return method(self,*args,**kwargs)
    return run


class AcquaintanceStore:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.executescript(SPOKEN_NAME_SCHEMA + """
                CREATE TABLE IF NOT EXISTS acquaintance_events(
                    subject TEXT NOT NULL, id TEXT NOT NULL, person TEXT NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY(subject,id));
                CREATE TABLE IF NOT EXISTS person_links(
                    id TEXT PRIMARY KEY, subject TEXT NOT NULL, source TEXT NOT NULL,
                    target TEXT NOT NULL, inputs TEXT NOT NULL, basis TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS person_provenance(
                    subject TEXT NOT NULL, id TEXT NOT NULL, sources TEXT NOT NULL, PRIMARY KEY(subject,id));
                CREATE TABLE IF NOT EXISTS person_link_facts(
                    link TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS person_link_jobs(
                    link TEXT NOT NULL, module TEXT NOT NULL, version INTEGER NOT NULL,
                    status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(link,module));
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, subject, event_id, person, kind, payload, *, at=None):
        if not person or person.startswith(('input:', 'unassigned')):
            return
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO acquaintance_events VALUES(?,?,?,?,?,?)',
                (subject,event_id,person,kind,json.dumps(payload,ensure_ascii=False),time() if at is None else at))

    def reply_delivered(self, subject, person, event_id, text, *, medium):
        if re.search(r'[？?]',text) and re.search(r'怎么称呼|如何称呼|叫什么(?:名字)?|你的名字|您叫什么',text):
            self.record(subject,event_id,person,'name_question_played' if medium=='audio' else 'name_question_sent',
                {'text':text,'medium':medium})

    def observe_text(self, subject, person, event_id, text, *, session, encounter=True):
        if encounter:
            self.record(subject,'encounter:'+session+':'+person,person,'encounter',
                {'text':text,'input_id':event_id,'session':session})
        if re.fullmatch(r'(?:我)?(?:不想说|不告诉你|不方便说|先不说|不想透露)[。！! ]*',text.strip()) and self.context(subject,person)['name_asked']:
            self.record(subject,event_id,person,'name_declined',{'text':text,'input_id':event_id})

    def events(self, subject, person):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id,kind,payload,at FROM acquaintance_events WHERE subject=? AND person=? ORDER BY at,id',
                (subject,person)).fetchall()
        result=[dict(id=i,kind=k,payload=json.loads(p),at=t) for i,k,p,t in rows]
        for link in self.links(subject):
            if link['target']!=person: continue
            with closing(self.connect()) as db:
                extra=db.execute('SELECT id,kind,payload,at FROM acquaintance_events WHERE subject=? AND person=?',
                    (subject,link['source'])).fetchall()
            for ident,kind,raw,at in extra:
                payload=json.loads(raw)
                if payload.get('input_id') in link['inputs']:
                    result.append(dict(id=ident,kind=kind,payload=payload,at=at))
        return sorted({r['id']:r for r in result}.values(),key=lambda r:(r['at'],r['id']))

    def context(self, subject, person):
        rows = self.events(subject,person)
        names = [(r['at'], r['payload']['name']) for r in rows if r['kind']=='reported_name']
        with closing(self.connect()) as db:
            claims = db.execute('SELECT name,certainty,at,basis FROM usable_spoken_names WHERE subject=? AND person=? '
                                'AND person!="" ORDER BY at DESC', (subject, person)).fetchall()
            names.extend((at, name) for name, certainty, at, basis in claims
                         if certainty == 'confirmed' and basis not in ('spoken_nickname','manual_rename'))
            verified = [(at,name) for name,certainty,at,basis in claims
                        if certainty=='confirmed' and basis in WRITTEN_OR_SPELLED and basis!='manual_rename']
            reported = max(verified or names)[1] if names else ''
            spelling = max(verified)[1] if verified else ''
            if reported and not spelling:
                from .name_sound import similar_spoken_name
                manual = next((name for name,certainty,_,basis in claims if basis=='manual_rename'
                               and certainty=='confirmed' and similar_spoken_name(name,reported)), '')
                if manual:
                    reported = spelling = manual
            possible = list(dict.fromkeys(name for name, certainty, _, _ in claims if certainty == 'possible'))
            if (possible or reported and not spelling) and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='object_profiles'").fetchone():
                profile = db.execute('SELECT label,aliases,source FROM object_profiles WHERE object_id=?', (person,)).fetchone()
                if profile:
                    registered = {name.casefold() for name in (profile[0], *json.loads(profile[1]))}
                    if reported.casefold() in registered and profile[2] not in ('voice_anonymous', 'voice_self_introduction'):
                        spelling = reported
                    possible = [name for name in possible if name.casefold() not in registered]
            established = {name.casefold() for _, name in names}
            possible = [name for name in possible if name.casefold() not in established]
            options = self._spelling_options(db, subject, person)
        questions = [r for r in rows if r['kind'] in {'name_question_played','name_question_sent'}]
        visits = {r['payload'].get('session') for r in rows if r['kind']=='encounter'}
        return {'recorded_encounters':len(visits), 'reported_name': reported,
                **({'confirmed_name_spelling':spelling} if spelling else {}),
                **({'possible_reported_names': possible[:3]} if possible else {}),
                **({'name_spelling_question':f'同一称呼在语音里听出了不同的字。已有写法“{options[0]}”，字形待核。适合时主动问一次名字用的是哪个字。'} if options else {}),
                'name_asked':bool(questions), 'name_declined':any(r['kind']=='name_declined' for r in rows), 'first_encounter_recorded':bool(visits),
                'basis':'已记录的交往；无记录不证明从未相识'}

    def record_name_claim(self, subject, session, input_id, name, original, basis, *, person='', certainty=''):
        # Retries preserve subsequent speaker revisions. Preserve the actual utterance, too.
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            saved = db.execute('INSERT OR IGNORE INTO spoken_name_claims '
                       '(subject,session,input_id,name,original_text,basis,person,certainty,at) '
                       'VALUES(?,?,?,?,?,?,?,?,?)',
                       (subject, session, input_id, name, original, basis, person, certainty, time()))
            if not saved.rowcount and basis=='spelling_confirmation' and person and certainty=='confirmed':
                old = db.execute("""SELECT basis FROM spoken_name_claims WHERE subject=? AND session=? AND input_id=?
                                    AND original_text=? AND person=?""",(subject,session,input_id,original,person)).fetchone()
                if old and old[0] not in WRITTEN_OR_SPELLED:
                    db.execute('UPDATE spoken_name_claims SET name=?,basis=?,certainty=? WHERE subject=? AND session=? AND input_id=?',
                               (name,basis,certainty,subject,session,input_id))
                    refresh_spellings(db,subject,person)
            if saved.rowcount and person:
                refresh_spellings(db, subject, person)

    def attribute_name_claim(self, subject, session, input_id, person, certainty):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            before = self._utterance_name_owners(db, subject, session, [input_id])
            self._set_name_owners(db, subject, session, before, dict.fromkeys(before, (person, certainty)))

    @staticmethod
    def _utterance_name_owners(db, subject, session, inputs):
        owners = {}
        for iid in inputs:
            prefix = iid + ':nickname:'
            rows = db.execute(
                'SELECT input_id,person,certainty FROM spoken_name_claims WHERE subject=? AND session=? '
                "AND (input_id=? OR (basis='spoken_nickname' AND substr(input_id,1,?)=?))",
                (subject, session, iid, len(prefix), prefix))
            owners.update((claim, (person, certainty)) for claim, person, certainty in rows)
        return owners

    @staticmethod
    def _set_name_owners(db, subject, session, before, after):
        people = set()
        for claim, (person, certainty) in after.items():
            if claim not in before or before[claim] == (person, certainty):
                continue
            db.execute('DELETE FROM spoken_spelling_holds WHERE subject=? AND session=? AND input_id=?',
                       (subject, session, claim))
            db.execute('UPDATE spoken_name_claims SET person=?,certainty=? WHERE subject=? AND session=? AND input_id=?',
                       (person, certainty, subject, session, claim))
            people.update((before[claim][0], person))
        for owner in people - {''}:
            refresh_spellings(db, subject, owner)

    def link_name_claims(self, link, subject, session, inputs, target, *, active):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            payload = json.loads(db.execute('SELECT payload FROM person_link_facts WHERE link=?', (link,)).fetchone()[0])
            before = self._utterance_name_owners(db, subject, session, inputs)
            saved = payload.get('prior_name_claims')
            if saved is None:
                # A revocation can reach a pending job before its first application.
                if not active and 'prior_name_claims' in payload:
                    return
                saved = dict(before) if active else {}
                # Earlier receipts grouped names under the main claim. If that
                # write already ran, its recorded prior is all that survives.
                for iid, previous in payload.get('prior_name_owners', {}).items():
                    for claim, current in before.items():
                        if claim == iid or claim.startswith(iid + ':nickname:'):
                            saved[claim] = previous if claim == iid or current == (target, 'confirmed') else current
                payload['prior_name_claims'] = saved
                db.execute('UPDATE person_link_facts SET payload=? WHERE link=?',
                           (json.dumps(payload, ensure_ascii=False), link))
            after = dict.fromkeys(saved, (target, 'confirmed')) if active else saved
            self._set_name_owners(db, subject, session, before, after)

    @staticmethod
    def _spelling_options(db, subject, person):
        rows = db.execute("""SELECT h.established,c.name FROM spoken_spelling_holds h
            JOIN spoken_name_claims c USING(subject,session,input_id)
            WHERE c.subject=? AND c.person=? AND h.needs_check=1 ORDER BY c.at DESC,c.rowid DESC""",
            (subject,person)).fetchall()
        if not rows:
            return ()
        anchor = rows[0][0]
        return tuple(dict.fromkeys([anchor, *(name for established,name in rows if established==anchor)]))[:3]

    def spelling_options(self, subject, person):
        with closing(self.connect()) as db:
            return self._spelling_options(db, subject, person)

    def established_spelling(self, subject, session, input_id):
        with closing(self.connect()) as db:
            row = db.execute('SELECT established FROM spoken_spelling_holds WHERE subject=? AND session=? AND input_id=?',
                             (subject,session,input_id)).fetchone()
        return row[0] if row else ''

    def name_claim(self, subject, session, input_id):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM spoken_name_claims WHERE subject=? AND session=? AND input_id=?',
                             (subject, session, input_id)).fetchone()
        return dict(row) if row else None

    def possible_names_for(self, subject, people):
        people = tuple(set(filter(None, people)))
        if not people:
            return {}
        placeholders = ','.join('?' for _ in people)
        with closing(self.connect()) as db:
            candidates = db.execute("SELECT DISTINCT person FROM spoken_name_claims WHERE subject=? "
                                    f"AND certainty='possible' AND person IN ({placeholders})",
                                    (subject, *people)).fetchall()
        return {person: names for (person,) in candidates
                if (names := self.context(subject, person).get('possible_reported_names'))}

    @serialized
    def link(self, subject, source, target, input_ids, *, basis, modules=(), link_id=None, facts=None):
        ids = tuple(dict.fromkeys(input_ids))
        if not source or not target or source==target or not ids or any(not isinstance(i,str) or not i for i in ids):
            raise ValueError('人物关联需要不同对象及明确输入范围')
        if basis not in {'manual_selection','manual_annotation','verified_voice'}:
            raise ValueError('自报姓名或语义猜测不能合并人物')
        if basis == 'verified_voice':
            evidence = (facts or {}).get('verified_voice_evidence') or {}
            trigger = evidence.get('trigger') or {}
            proofs = evidence.get('utterances') or {}
            if (evidence.get('version') != 1 or trigger.get('method') != 'voiceprint_match'
                    or trigger.get('target_person') != target or not trigger.get('input_id')
                    or trigger['input_id'] in ids or set(proofs) != set(ids)):
                raise ValueError('声纹关联需要触发句和每条旧句的独立归属依据')
            for iid in ids:
                proof = proofs[iid]
                if (proof.get('input_id') != iid or proof.get('source_person') != source
                        or proof.get('target_person') != target or not proof.get('original_text')
                        or not proof.get('confirmation_rule') or not proof.get('voice_candidates')
                        or proof.get('attribution_method') not in ('score_confirmation', 'jev_attribution')
                        or proof['attribution_method'] == 'jev_attribution' and not proof.get('judgment')):
                    raise ValueError('声纹关联的旧句缺少自己的声音或综合归属依据')
        key = link_id or uuid4().hex
        values = (key,subject,source,target,json.dumps(ids),basis)
        with self.connect() as db:
            for prior_target,prior_inputs in db.execute('SELECT target,inputs FROM person_links WHERE subject=? AND source=? AND active=1 AND id!=?',(subject,source,key)):
                if prior_target!=target and set(ids).intersection(json.loads(prior_inputs)):
                    raise ValueError('同一发言已有不同人物关联，请先撤销原关联')
            old = db.execute('SELECT id,subject,source,target,inputs,basis FROM person_links WHERE id=?',(key,)).fetchone()
            if old and old != values:
                raise ValueError('关联ID不能用于另一组证据')
            db.execute('INSERT OR IGNORE INTO person_links VALUES(?,?,?,?,?,?,1,?)',(*values,time()))
            if facts is not None:
                db.execute('INSERT OR IGNORE INTO person_link_facts VALUES(?,?)',
                           (key, json.dumps(facts, ensure_ascii=False)))
            for module in modules:
                db.execute("INSERT OR IGNORE INTO person_link_jobs VALUES(?,?,1,'pending','')",(key,module))
        return key

    def facts(self, link_id, payload=None):
        with self.connect() as db:
            if payload is not None:
                db.execute('INSERT OR IGNORE INTO person_link_facts VALUES(?,?)',
                    (link_id,json.dumps(payload,ensure_ascii=False)))
            row=db.execute('SELECT payload FROM person_link_facts WHERE link=?',(link_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def provenance(self, subject, ident, sources):
        refs=set(filter(None,sources))
        if not ident or not refs: return
        with self.connect() as db:
            old=db.execute('SELECT sources FROM person_provenance WHERE subject=? AND id=?',(subject,ident)).fetchone()
            if old: refs.update(json.loads(old[0]))
            db.execute('INSERT OR REPLACE INTO person_provenance VALUES(?,?,?)',(subject,ident,json.dumps(sorted(refs))))

    def proven_sources(self, subject, roots):
        """Expand host event IDs only through wholly covered provenance."""
        known=set(roots)
        with closing(self.connect()) as db:
            rows=[(i,refs,'{}') for i,refs in db.execute('SELECT id,sources FROM person_provenance WHERE subject=?',(subject,))]
        while True:
            before=len(known)
            for ident,raw,content in rows:
                refs=set(json.loads(raw))
                data=json.loads(content)
                if data.get('input_id'): refs.add(data['input_id'])
                if refs and refs.issubset(known): known.add(ident)
            if len(known)==before: return known

    def links(self, subject, *, active_only=True):
        with closing(self.connect()) as db:
            db.row_factory=sqlite3.Row
            rows=[dict(r) for r in db.execute('SELECT * FROM person_links WHERE subject=?'+
                (' AND active=1' if active_only else '')+' ORDER BY at,id',(subject,))]
        for row in rows: row['inputs']=json.loads(row['inputs'])
        return rows

    def pending(self, subject):
        with closing(self.connect()) as db:
            return [r[0] for r in db.execute("SELECT DISTINCT l.id FROM person_links l JOIN person_link_jobs j ON j.link=l.id WHERE l.subject=? AND j.status!='done'",(subject,))]

    def project(self, subject, person, sources):
        """Project only when ALL provenance units support the same identity link."""
        evidence=set(sources)
        if not evidence: return person
        targets={r['target'] for r in self.links(subject) if r['source']==person and evidence.issubset(self.proven_sources(subject,r['inputs']))}
        if len(targets)>1: raise ValueError('历史材料存在冲突的人物关联')
        return next(iter(targets),person)

    def recall_scope(self, subject, requested):
        """One link snapshot per recall; never widen a partial link's provenance."""
        rows = self.links(subject)
        requested = tuple(dict.fromkeys(filter(None, requested)))
        expanded = tuple(dict.fromkeys((*requested, *(r['source'] for r in rows
            if r['target'] in requested))))
        return expanded, self.projector(subject, rows=rows)

    def projector(self, subject, *, rows=None):
        """Same result as project(), reading links once for a whole listing."""
        links=self.links(subject) if rows is None else rows
        if not links: return lambda person, sources: person
        proven={}
        def project(person, sources):
            evidence=set(sources)
            if not evidence: return person
            targets=set()
            for row in links:
                if row['source']!=person: continue
                if row['id'] not in proven: proven[row['id']]=self.proven_sources(subject,row['inputs'])
                if evidence.issubset(proven[row['id']]): targets.add(row['target'])
            if len(targets)>1: raise ValueError('历史材料存在冲突的人物关联')
            return next(iter(targets),person)
        return project

    def jobs(self, link_id):
        with closing(self.connect()) as db:
            return [dict(module=m,version=v,status=s,error=e) for m,v,s,e in db.execute(
                'SELECT module,version,status,error FROM person_link_jobs WHERE link=?',(link_id,))]

    def resolve(self, subject, person, input_id):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT target,inputs FROM person_links WHERE subject=? AND source=? AND active=1 ORDER BY at DESC',
                (subject,person)).fetchall()
        matches = {target for target,ids in rows if input_id in json.loads(ids)}
        if len(matches)>1:
            raise ValueError('同一输入存在冲突的人物关联')
        return next(iter(matches),person)

    @serialized
    def revoke(self, link_id):
        with self.connect() as db:
            changed=db.execute('UPDATE person_links SET active=0 WHERE id=? AND active=1',(link_id,)).rowcount
            if not changed: return
            db.execute("UPDATE person_link_jobs SET version=version+1,status='pending',error='' WHERE link=?",(link_id,))

    @serialized
    def apply(self, link_id, handlers):
        with closing(self.connect()) as db:
            db.row_factory=sqlite3.Row
            row=dict(db.execute('SELECT * FROM person_links WHERE id=?',(link_id,)).fetchone())
            jobs=[dict(r) for r in db.execute("SELECT * FROM person_link_jobs WHERE link=? AND status!='done'",(link_id,))]
        row['inputs']=json.loads(row['inputs'])
        for job in jobs:
            try:
                handlers[job['module']](row)
                status,error='done',''
            except Exception as exc:
                status,error='failed',str(exc)
            with self.connect() as db:
                db.execute('UPDATE person_link_jobs SET status=?,error=? WHERE link=? AND module=? AND version=?',
                    (status,error,link_id,job['module'],job['version']))


def acquaintance_store(process):
    value=getattr(process,'acquaintance',None)
    if value is None:
        value=AcquaintanceStore(process.repository.path)
        process.acquaintance=value
    return value
