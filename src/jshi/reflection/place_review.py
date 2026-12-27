"""Idle, text-only review of verified place evidence. Never edits the live field."""
from datetime import datetime
import json

from jshi.models.schema_check import validate
from jshi.situation import place_evidence, place_segments
from .thoughts import MemoryThought


class PlaceReviewThought(MemoryThought):
    name = 'place_attribution_review'
    max_output_tokens = 320
    instruction = (
        '核对视觉复核所见、采集先后和相应原话，判断地点经验为何有出入。'
        '原话只能证明当时的说法，称呼、同段或未拍到均不能证明同处或物件消失。'
        '现实变化需要同一地点前后可比较的证据，过去误归需要指出相矛盾的原件。'
        '证据不足、不同解释并存或只有局部时选仍待核，写明还需什么证据。只提建议，不改归属。')
    schema = {'type': 'object', 'required': ['判断', '依据', '待补证'], 'additionalProperties': False,
              'properties': {'判断': {'type': 'string', 'enum': ['现实变化', '过去误归', '仍待核']},
                             '依据': {'type': 'string', 'maxLength': 120, 'minLength': 1},
                             '待补证': {'type': 'string', 'maxLength': 80}}}

    def parse(self, data):
        validate(data, self.schema)
        if not data['依据'].strip() or data['判断'] == '仍待核' and not data['待补证'].strip():
            raise ValueError('地点反思缺依据或待补证')
        return dict(data)


def _materials(db, subject, ident):
    if place_evidence.resolved(db, subject, ident):
        return None
    facts = place_evidence.review_facts(db, subject, ident)
    if not facts:
        return None
    ids = db.execute("select input_ids from field_place_evidence where subject=? and id=?",
                     (subject, ident)).fetchone()[0]
    observations, segments, versions = {}, {}, {}
    for i, key in enumerate(json.loads(ids), 1):
        owner = place_segments.owner(db, subject, key) or {}
        revision = owner.get('revision', 0)
        versions[str(key)] = revision
        stamp = db.execute('select captured from field_inputs where subject=? and id=?', (subject, key)).fetchone()[0]
        obs = {'采集': datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M:%S') if stamp else '未知'}
        if seg := owner.get('segment'):
            obs['观察段'] = segments.setdefault(seg, f'S{len(segments)+1}')
        # Only speech actually used as evidence for this frame, never nearby
        # conversation, generated descriptions, or the model's unplayed draft.
        statements = []
        # A short answer may span several inputs. Use its joined verbatim
        # statement once, before limiting the number of independent quotes.
        for row in db.execute("""select coalesce(s.words,json_extract(i.meta,'$.speaker_words')) words,
                q.words question
            from field_place_assignments a join field_inputs i on i.subject=a.subject
              and i.id in (select value from json_each(a.basis))
            left join field_place_answers q on q.subject=i.subject and q.session=i.session and q.reply=i.id
              and q.target=a.input_id and q.segment=?
            left join field_place_statements s on s.subject=q.subject and s.input_id=q.reply
              and s.target=q.target and s.segment=q.segment
            where a.subject=? and a.input_id=? and a.revision=? and i.source='交谈陈述'
              and json_extract(i.meta,'$.speaker_object')!='' and json_extract(i.meta,'$.speaker_words')!=''
            order by q.question is null, i.captured,i.id limit 2""",
            (owner.get('segment'), subject, key, revision)):
            if row['words']:
                statements.append({**({'已播问题': row['question'][:80]} if row['question'] else {}),
                                   '原话': row['words'][:120]})
                if row['question']:
                    break
        if statements:
            obs['对应交谈'] = statements
        observations[f'图{i}'] = obs
    return {'视觉复核': facts, '观察': observations}, versions


def pending(scene, subject, now):
    with scene._transaction() as db:
        for row in db.execute("""select e.id from field_place_evidence e
            left join field_place_proposals p on p.subject=e.subject and p.evidence=e.id
            left join field_place_followups f on f.subject=e.subject and f.evidence=e.id and f.status='已确认'
            where e.subject=? and e.status='已核验' and (
              (f.evidence is null and p.result is null and coalesce(p.attempts,0)<3 and coalesce(p.retry,0)<=?)
              or exists (select 1 from json_each(coalesce(f.versions,p.versions)) v where v.value != coalesce((
                select max(a.revision) from field_place_assignments a
                where a.subject=e.subject and a.input_id=cast(v.key as integer)),0)))
            order by e.id""", (subject, now)):
            if material := _materials(db, subject, row[0]):
                return row[0], *material


def read(db, subject, ident):
    row = db.execute("""select result,versions from field_place_proposals
        where subject=? and evidence=? and result is not null""", (subject, ident)).fetchone()
    if (row and place_evidence.read(db, subject, ident)
            and (material := _materials(db, subject, ident)) and json.loads(row['versions']) == material[1]):
        return json.loads(row['result'])


def review(executor, scene, subject, task, now):
    from .executor import YieldToConversation, ReviewDeferred
    ident, payload, versions = task
    try:
        result = executor.ask('place_review', subject, payload)
        validate(result, PlaceReviewThought.schema)
        executor.checkpoint()
    except (YieldToConversation, ReviewDeferred):
        raise
    except Exception:
        with scene._transaction(write=True) as db:
            if _materials(db, subject, ident) == (payload, versions):
                # Undoing a confirmation reopens the check. Its obsolete
                # version must not bypass the backoff for the new attempt.
                db.execute("""delete from field_place_followups where subject=? and evidence=?
                    and status='已确认'""", (subject, ident))
                db.execute("""insert into field_place_proposals(subject,evidence,versions,attempts,retry)
                    values(?,?,?,1,?) on conflict(subject,evidence) do update set
                    attempts=case when versions=excluded.versions then attempts+1 else 1 end,
                    retry=excluded.retry,versions=excluded.versions,result=null
                    where result is null or versions is not excluded.versions""",
                    (subject, ident, json.dumps(versions), now + 300))
        raise
    with scene._transaction(write=True) as db:
        if _materials(db, subject, ident) != (payload, versions):
            return False
        saved = db.execute("""insert into field_place_proposals(subject,evidence,versions,result) values(?,?,?,?)
            on conflict(subject,evidence) do update set versions=excluded.versions,result=excluded.result,
            attempts=0,retry=0 where result is null or versions is not excluded.versions""",
            (subject, ident, json.dumps(versions), json.dumps(result, ensure_ascii=False)))
        if saved.rowcount:
            place_evidence.record_action(db, subject, ident, payload['视觉复核'], result['判断'])
        return bool(saved.rowcount)
