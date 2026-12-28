"""Explicitly bound person photos, separate from transient camera samples."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
import sqlite3
import os
from . import portrait_budget
from time import time
from hashlib import sha256
import json


MANUAL_PHOTO_SUPPORT = '人工独立设置参考照'


class PersonPhotos:
    def __init__(self, root, *, budget_bytes=None):
        self.path = Path(root) / 'person_photos.sqlite3'
        self.default_budget = int(os.getenv('JSHI_PERSON_PORTRAIT_BYTES','10000000') if budget_bytes is None else budget_bytes)
        self.important_budget = (int(os.getenv('JSHI_IMPORTANT_PERSON_PORTRAIT_BYTES', str(5*self.default_budget)))
                                 if budget_bytes is None else self.default_budget)
        if min(self.default_budget, self.important_budget) <= 0:
            raise ValueError('人物肖像预算须为正数')

    def _limit(self, db, subject, person, *, timeout):
        if db is not None and db.execute("select 1 from sqlite_master where name='portrait_budget'").fetchone():
            row = db.execute('select capacity from portrait_budget where subject=? and person=?',
                             (subject, person)).fetchone()
            if row:
                return row[0], True
        path = self.path.parent / 'vision' / 'vision.sqlite3'
        if self.default_budget != self.important_budget and portrait_budget.important(
                path, subject, person, timeout=timeout):
            return self.important_budget, False
        return self.default_budget, False

    def usage(self, subject, person):
        """Count encoded photos once, including candidates outside the visible page."""
        used = 0
        if self.path.is_file():
            with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=3)) as db:
                db.execute('begin')
                limit, custom = self._limit(db, subject, person, timeout=3)
                for table in ('person_photo_history', 'person_photos'):
                    if db.execute("select 1 from sqlite_master where name=?", (table,)).fetchone():
                        used = db.execute(f"""select coalesce(sum(length(image)),0) from {table}
                            where subject_id=? and object_id=?""", (subject,person)).fetchone()[0]
                        break
        else:
            limit, custom = self._limit(None, subject, person, timeout=3)
        return dict(used_bytes=used, limit_bytes=limit, custom=custom)

    def set_budget(self, subject, person, capacity):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError('人物肖像预算须为正整数')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute('begin immediate')
            portrait_budget.initialize(db)
            db.execute('create table if not exists person_photos(subject_id text, object_id text, image blob not null, updated real not null, primary key(subject_id,object_id))')
            db.execute('insert or replace into portrait_budget values(?,?,?)',(subject,person,capacity))
            if db.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone():
                portrait_budget.enforce(db,subject,person,capacity)


    def get(self, subject_id, object_id):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)) as c:
            if c.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone():
                row = c.execute("select image from person_photo_history where subject_id=? and object_id=? and status='confirmed' order by last_seen desc limit 1", (subject_id, object_id)).fetchone()
                if row: return bytes(row[0])
            row = c.execute('select image from person_photos where subject_id=? and object_id=?',
                            (subject_id, object_id)).fetchone()
        return bytes(row[0]) if row else None

    def put(self, subject_id, object_id, data, *, captured=None, frame='', snapshot='',
            box=None, basis='manual', evidence=(), status='confirmed', event_ids=(), observations=(),
            index_view=None):
        from PIL import Image, ImageOps
        if basis == 'track_context' and (status != 'candidate' or not index_view or box is None):
            raise ValueError('连续观察素材需保留原人体区域和关联依据')
        if not data or len(data) > 8_000_000:
            raise ValueError('人物照片须小于 8 MB')
        with Image.open(BytesIO(data)) as original:
            if original.width * original.height > 24_000_000:
                raise ValueError('人物照片尺寸过大')
            image = ImageOps.exif_transpose(original).convert('RGB')
            if box is not None:
                if len(box) != 4 or not all(isinstance(v,(int,float)) and 0 <= v <= 1 for v in box) or not (box[0] < box[2] and box[1] < box[3]):
                    raise ValueError('人物照片区域无效')
                image = image.crop((int(box[0]*image.width),int(box[1]*image.height),int(box[2]*image.width),int(box[3]*image.height)))
                if min(image.size) < 8: raise ValueError('人物照片区域过小')
            appearance = bytes(v//48 for v in image.resize((3,3)).tobytes()).hex()
            if basis == 'track_context':
                # Preserve useful shape and clothing even without face detail.
                # A blank or tiny patch adds no context.
                low, high = image.convert('L').resize((24, 24)).getextrema()
                if min(image.size) < 40 or high - low < 16:
                    return None
                image.thumbnail((480, 480))
            else:
                image.thumbnail((1200, 1200))
            out = BytesIO()
            image.save(out, 'JPEG', quality=85)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if status not in {'confirmed','candidate'}: raise ValueError('人物照片状态无效')
        if basis == 'manual' and status == 'confirmed' and not any(
                str(item).startswith('视觉面孔关联 ') for item in evidence):
            evidence = list(dict.fromkeys([*evidence, MANUAL_PHOTO_SUPPORT]))
        received = time()
        captured = None if captured is None else float(captured)
        import math
        if captured is not None and (not math.isfinite(captured) or captured <= 0): raise ValueError('人物照片时间无效')
        encoded = out.getvalue()
        photo_id = sha256((subject_id+'\0'+object_id+'\0').encode()+encoded).hexdigest()
        with closing(sqlite3.connect(self.path, timeout=0 if index_view else 3)) as c, c:
            c.execute('begin immediate')
            if (c.execute("select 1 from sqlite_master where name='withdrawn_photos'").fetchone()
                    and c.execute('select 1 from withdrawn_photos where id=?', (photo_id,)).fetchone()):
                return None
            portrait_budget.initialize(c)
            c.execute('create table if not exists person_photos(subject_id text, object_id text, image blob not null, updated real not null, primary key(subject_id,object_id))')
            c.execute('''create table if not exists person_photo_history(id text primary key, subject_id text,
                object_id text, image blob, captured real, last_seen real, frame text, snapshot text,
                box text, basis text, evidence text, status text, event_ids text)''')
            # Before this migration uploaded portraits used the upload time as their capture time.
            if c.execute('pragma user_version').fetchone()[0] < 1:
                c.execute("update person_photo_history set captured=null where frame='' and basis='manual'")
                c.execute('pragma user_version=1')
            # Migrate previously selected photos without losing them on the first update.
            for subject, obj, old, at in c.execute('select * from person_photos p where not exists (select 1 from person_photo_history h where h.subject_id=p.subject_id and h.object_id=p.object_id)').fetchall():
                old_id = sha256((subject+'\0'+obj+'\0').encode()+old).hexdigest()
                c.execute('insert or ignore into person_photo_history values(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (old_id,subject,obj,old,None,at,'','', 'null','manual','[]','confirmed','[]'))
            existing = c.execute('select status,event_ids,evidence,basis from person_photo_history where id=?',(photo_id,)).fetchone()
            if basis == 'track_context' and c.execute("""select 1 from portrait_traits t
                    join person_photo_history h on h.id=t.id where h.subject_id=? and h.object_id=?
                    and h.basis='track_context' and t.appearance=? limit 1""",
                    (subject_id,object_id,appearance)).fetchone():
                return None
            if index_view and (existing or not index_view(c, photo_id)):
                return None
            if index_view:
                confirmed = """select count(*) from person_photo_history
                               where subject_id=? and object_id=? and status='confirmed'"""
                protected = c.execute(confirmed, (subject_id,object_id)).fetchone()[0]
            if existing:
                status = 'confirmed' if 'confirmed' in (status,existing[0]) else 'candidate'
                event_ids = sorted(set(event_ids)|set(json.loads(existing[1])))
                previous_evidence = json.loads(existing[2])
                if existing[0]=='confirmed' and existing[3]=='manual' and not any(
                        str(item).startswith('视觉面孔关联 ') for item in previous_evidence):
                    previous_evidence.append(MANUAL_PHOTO_SUPPORT)
                evidence = list(dict.fromkeys([*previous_evidence,*evidence]))
            c.execute('''insert into person_photo_history values(?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict(id)
                do update set last_seen=max(last_seen,excluded.last_seen),captured=coalesce(captured,excluded.captured),status=excluded.status,
                event_ids=excluded.event_ids,evidence=excluded.evidence''',
                (photo_id,subject_id,object_id,encoded,captured,captured if captured is not None else received,frame,snapshot,json.dumps(box),basis,json.dumps(evidence,ensure_ascii=False),status,json.dumps(list(event_ids))))
            previous=c.execute('select observations from portrait_traits where id=?',(photo_id,)).fetchone()
            traits=set(json.loads(previous[0])) if previous else set()
            traits.update(str(v) for v in observations if v)
            c.execute('insert or replace into portrait_traits values(?,?,?)',(photo_id,appearance,json.dumps(sorted(traits),ensure_ascii=False)))
            limit, _ = self._limit(c, subject_id, object_id, timeout=0 if index_view else 3)
            portrait_budget.enforce(c,subject_id,object_id,limit)
            if index_view and c.execute(confirmed, (subject_id,object_id)).fetchone()[0] < protected:
                c.rollback()  # An automatic view must never displace a confirmed photo.
                return None
            if not c.execute('select 1 from person_photo_history where id=?',(photo_id,)).fetchone():
                if index_view:
                    c.rollback()  # No hint should be displaced by a crop the budget declined.
                return None
        return photo_id

    def list(self, subject_id, object_id, *, confirmed_only=False):
        if not self.path.is_file(): return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)) as c:
            c.row_factory = sqlite3.Row
            if not c.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone():
                old = c.execute('select image,updated from person_photos where subject_id=? and object_id=?',
                                (subject_id,object_id)).fetchone()
                if not old:
                    return []
                photo_id = sha256((subject_id+'\0'+object_id+'\0').encode()+old[0]).hexdigest()
                return [dict(id=photo_id,captured=None,last_seen=old[1],frame='',snapshot='',box=None,
                             basis='manual',evidence=[],status='confirmed',event_ids=[])]
            known_clock = c.execute('pragma user_version').fetchone()[0] >= 1
            # Recent candidates must not push every confirmed portrait off the page.
            rows = [dict(r) for r in c.execute("""select * from (
                select id,captured,last_seen,frame,snapshot,box,basis,evidence,status,event_ids
                from person_photo_history where subject_id=? and object_id=? and (?=0 or status='confirmed')
                order by (status='confirmed') desc, (basis='withdrawn_face_match'), captured desc limit 200
                ) order by captured desc""", (subject_id,object_id,confirmed_only))]
            if c.execute("select 1 from sqlite_master where name='portrait_traits'").fetchone():
                for row in rows:
                    traits=c.execute('select observations from portrait_traits where id=?',(row['id'],)).fetchone()
                    row['observations']=json.loads(traits[0]) if traits else []
                    row['original_descriptions']=[item[0] for item in c.execute('select description from portrait_descriptions where subject=? and frame=? order by rowid',(subject_id,row['frame']))]
        for row in rows:
            if not known_clock and not row['frame'] and row['basis']=='manual':
                row['captured']=None
            for key in ('box','evidence','event_ids'): row[key]=json.loads(row[key])
        return rows

    def note_frame(self, subject, frame, description):
        if not self.path.is_file():
            return
        with closing(sqlite3.connect(self.path, timeout=3)) as c, c:
            if c.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone():
                portrait_budget.initialize(c)
                c.execute('insert or ignore into portrait_descriptions select ?,?,? where exists(select 1 from person_photo_history where subject_id=? and frame=?)',(subject,frame,description,subject,frame))
                c.execute('create table if not exists photo_scene(subject text,frame text,description text,primary key(subject,frame))')
                c.execute("""insert or replace into photo_scene select ?,?,? where exists
                    (select 1 from person_photo_history where subject_id=? and frame=?)""",(subject,frame,description[:1000],subject,frame))

    def image(self, subject_id, object_id, photo_id, *, include_track_context=True):
        if not self.path.is_file(): return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)) as c:
            if not c.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone():
                row=c.execute('select image from person_photos where subject_id=? and object_id=?',(subject_id,object_id)).fetchone()
                if row and sha256((subject_id+'\0'+object_id+'\0').encode()+row[0]).hexdigest()==photo_id:
                    return bytes(row[0])
                return None
            row=c.execute("""select image from person_photo_history where subject_id=? and object_id=? and id=?
                and (basis!='withdrawn_face_match' or status!='candidate')
                and (? or basis!='track_context' or status!='candidate')""",
                (subject_id,object_id,photo_id,include_track_context)).fetchone()
        return bytes(row[0]) if row else None

    def withdraw_face_association(self, subject_id, object_id, face):
        """Keep uncertain history while removing a corrected automatic portrait."""
        if not self.path.is_file(): return
        marker = f'视觉面孔关联 {face}'
        with closing(sqlite3.connect(self.path, timeout=3)) as c, c:
            if not c.execute("select 1 from sqlite_master where name='person_photo_history'").fetchone(): return
            for photo_id, evidence, basis in c.execute('select id,evidence,basis from person_photo_history where subject_id=? and object_id=?', (subject_id,object_id)).fetchall():
                supports = json.loads(evidence)
                if (marker in supports and c.execute(
                        "select 1 from sqlite_master where name='portrait_comparisons'").fetchone()):
                    c.execute('delete from portrait_comparisons where id=? and face=?',(photo_id,face))
                if MANUAL_PHOTO_SUPPORT in supports:
                    continue
                if basis=='track_context' and marker in supports:
                    c.execute("update person_photo_history set basis='withdrawn_face_match',status='candidate' where id=?", (photo_id,))
                if basis=='period_face_match' and marker in supports:
                    c.execute("update person_photo_history set basis='withdrawn_face_match',status='candidate' where id=?",(photo_id,))
                if basis in ('manual', 'main_visual_association', 'spoken_identity_confirmation', 'field_identity_confirmation', 'local_face_match') and marker in supports:
                    c.execute("update person_photo_history set status='candidate' where id=?", (photo_id,))
            latest = c.execute("select image from person_photo_history where subject_id=? and object_id=? and status='confirmed' order by last_seen desc limit 1", (subject_id,object_id)).fetchone()
            if latest:
                c.execute('insert or replace into person_photos values(?,?,?,?)',(subject_id,object_id,latest[0],time()))
            else:
                c.execute('delete from person_photos where subject_id=? and object_id=?',(subject_id,object_id))
