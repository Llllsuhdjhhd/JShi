"""Corroborate an answer to a played room proposal without promoting a guess by itself."""
import json
import re

from . import place_segments as segments
from .place_read import independent_view

# Same capture-time budgets as place_grounding.prepare and the speaker's
# household inference. A recent picture is mandatory even after a long answer.
CURRENT_VIEW_SECONDS = 12
SESSION_EVIDENCE_SECONDS = 120


def proposal(question):
    # “这间” is meaningful in a room comparison, unlike an unconstrained “是吗”.
    return bool(re.search(r'(?:^|[，,]|说的|指的)(?:是不是(?:就是)?|就是|是)'
                          r'这(?:一?间(?:房间?|屋子?)?|个房间)(?:吗|吧|呀|呢)?[？?]$', question)
                and not re.search(r'还是另|或者|隔壁|门外|对面|照片里|谁的|哪一间|酒店|店铺', question))


def _observations(db, subject, segment, since, at):
    return db.execute("""select o.*,i.meta,i.urgent,a.revision,a.profile,a.reason,a.tentative,f.hash
        from field_place_observations o join field_inputs i on i.id=o.input_id and i.subject=o.subject
        left join field_place_assignments a on a.revision=(select max(revision) from field_place_assignments
             where subject=o.subject and input_id=o.input_id)
        left join field_frames f on f.frame=o.frame and f.subject=o.subject
        and exists(select 1 from field_pixels p where p.hash=f.hash)
        where o.subject=? and o.segment=? and o.captured between ? and ?
        order by o.captured desc,o.input_id desc limit 180""", (subject, segment, since, at))


def _evidence(row):
    return [row['input_id'], row['revision'], row['profile'], row['hash']]


def _match(row, meta):
    return (row['reason'] == '原图复认' and row['tentative'] and row['hash']
            and meta.get('place_recall') == 'matched' and meta.get('unit_basis')
            and independent_view(row['source'], row['frame'], meta))


def anchor(db, subject, segment, at):
    """Freeze the actual candidate at playback. This does not confirm its identity."""
    from .field_live import _requires_space_refresh
    for row in _observations(db, subject, segment, at - 30, at):
        meta = json.loads(row['meta'])
        if row['revision']:
            if _match(row, meta):
                return _evidence(row)
            return None
        if meta.get('place_recall') == 'unknown' or _requires_space_refresh(row, meta):
            return None


def _affirmed(words, quote, *, direct):
    # Never shorten “不是这间” to the affirmative substring. An independent
    # follow-up (“你记得吗？”) need not cancel the preceding assertion.
    if re.search(r'不是|不对|不确定|没说|不在|并非|可能|也许|好像|换房|另一|隔壁|门外|如果|假如|别的|还是那', words):
        return False
    if not direct and not re.search(r'你(?:刚才)?说的?(?:没错|对|正确)|你刚才说的', words):
        return False
    if not re.search(r'这(?:一?间|个房间)', quote):
        return bool(direct and re.fullmatch(r'(?:嗯|啊|哦|对的?|没错|是的|[。！!，,\s])+', words)
                    and re.search(r'对|没错|是的', quote))
    return bool(re.search(r'(?:^|[，,。！!；;])(?:呃|嗯|啊|哦|对的?|没错|是的|\s)*(?:就是|是)'
                          r'这(?:一?间(?:房间?|屋子?)?|个房间)[呀啊呢啦哦哈\s]*(?=[，,。！!；;]|$)', words))


def verify(db, subject, session, segment, speaker, at, direct, words, quote):
    """Require the same single room at playback and again at explicit confirmation.

    An explicit later reference can corroborate an earlier comparison. It
    cannot consume a stale question, or borrow another speaker's short reply.
    """
    from . import field_places, place_view_audit
    from .field_live import _requires_space_refresh
    if not segment or not _affirmed(words, quote, direct=bool(direct)):
        return None
    q = db.execute("""select a.*,c.context from field_place_answers a
        join field_place_answer_context c on c.question=a.question
        where a.subject=? and a.session=? and a.segment=? and a.played between ? and ?
        order by a.played desc,a.question desc limit 1""",
        (subject, session, segment['id'], at - SESSION_EVIDENCE_SECONDS, at)).fetchone()
    if (not q or q['reply'] or direct and q['question'] != direct['question']
            or not direct and at - q['played'] <= 30):
        return None
    info = json.loads(q['context'])
    prior = info.get('proposed_room')
    if (not prior or info.get('conflict') or info.get('room') or info.get('speaker') not in (None, '', speaker)
            or info.get('recipient') not in (None, '', speaker)):
        return None
    ident, _, room, _ = prior
    origin = segments.owner(db, subject, ident)
    if (not origin or origin['held'] or origin['home_anchor'] != 'home:' + speaker
            or not field_places.available(db, subject, origin['home'])
            or not field_places.available(db, subject, room)):
        return None
    if not direct:
        # A negative response or intervening room correction withdraws an
        # earlier proposal, even if it never produced a confirmed visit.
        for part in db.execute("""select meta from field_inputs where subject=? and session=?
              and source='交谈陈述' and captured>? and captured<?""", (subject, session, q['played'], at)):
            prior_words = json.loads(part['meta']).get('speaker_words', '')
            if re.search(r'不是这|不是那|不对|另一间|另外一间|换(?:了)?(?:房|屋)|说错', prior_words):
                return None
    if db.execute("""select 1 from field_place_visits where subject=? and session=?
        and confirmed_at between ? and ? and (boundary or conflict<>'' or room is not null
        or home is not ?) limit 1""", (subject, session, q['played'], at, origin['home'])).fetchone():
        return None
    latest = other = None
    found = False
    for row in _observations(db, subject, segment['id'], q['played'] - 30, at):
        meta = json.loads(row['meta'])
        if row['revision'] and (row['profile'] != room or not row['tentative']):
            return None
        if _match(row, meta):
            if meta.get('recognized_unit') != origin['room_anchor']:
                return None
            if not latest:
                if at - row['captured'] > CURRENT_VIEW_SECONDS:
                    return None
                latest = row
            elif (not other and at - row['captured'] <= SESSION_EVIDENCE_SECONDS and row['hash'] != latest['hash']
                  and latest['captured'] - row['captured'] >= 1.5):
                other = row
        elif not other and (meta.get('place_recall') == 'unknown' or _requires_space_refresh(row, meta)):
            return None
        if row['input_id'] == ident:
            if _evidence(row) != prior or not _match(row, meta):
                return None
            found = True
        if found and other:
            break
    else:
        return None
    if any(segments.owner(db, subject, item['input_id'])['held'] for item in (latest, other)):
        return None
    # No read-back of the recognition itself as its own historic reference.
    if not any(v['confirmed'] and not v['reasons'] and v['hash'] not in (latest['hash'], other['hash'])
               for v in place_view_audit.references(db, subject, profile=room)):
        return None
    return room, latest, list(dict.fromkeys([q['question'], ident, other['input_id']]))
