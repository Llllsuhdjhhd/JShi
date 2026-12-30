"""Ground a place question in the scene that was actually being discussed."""
import json
import re

from . import place_confirmation, place_segments as segments


def initialize(db):
    # An offer merely throttles a retry. Only a playback receipt can become
    # evidence for a reply. The target and comparison referent are independent.
    db.execute("""create table if not exists field_place_offers(
        subject text, session text, segment integer, target integer, offered real, context text,
        primary key(subject,session,segment))""")
    db.execute("""create table if not exists field_place_answer_context(
        question integer primary key, context text not null)""")


def _previous(db, subject, session, segment, at, speaker, home):
    """Skip a home-only restatement, never an intervening room or capture restart."""
    if not speaker or not home:
        return None
    last = db.execute("""select v.room,v.home,v.conflict,v.last_input,s.target,p.name,p.aliases,p.parent
        from field_place_visits v left join field_place_statements s on s.input_id=v.last_input
        left join field_profiles p on p.id=v.room and p.subject=v.subject and p.active=1
        where v.subject=? and v.session=? and v.speaker=? and v.confirmed_at<?
        and (v.room is not null or v.home is not ?)
        and v.confirmed_at>=coalesce((select max(started) from field_place_segments
            where subject=? and session=? and started<=? and reason in ('采集重启','否认原地点')),0)
        order by v.confirmed_at desc,v.last_input desc limit 1""",
        (subject, session, speaker, segment['started'], home, subject, session, at)).fetchone()
    if not last or not last['room'] or last['home'] != home or last['parent'] != home or last['conflict']:
        return None
    anchor = segments.owner(db, subject, last['target']) or {}
    if anchor.get('room') != last['room'] or anchor.get('tentative') or anchor.get('segment') == segment['id']:
        return None
    return dict(room=last['room'], name=last['name'], aliases=json.loads(last['aliases']),
                input=last['last_input'], anchor=last['target'], revision=anchor['revision'])


def context(db, subject, session, segment, at):
    from .field_places import current_visit
    visit = current_visit(db, subject, session, at) or {}
    speaker, home = visit.get('speaker'), visit.get('home')
    prior = _previous(db, subject, session, segment, at, speaker, home) if not visit.get('room') else None
    # A smooth pan need not start a segment. The old, confirmed frame remains
    # a possible comparison referent, never proof of the new frame's owner.
    if visit.get('room_name') and not visit.get('conflict'):
        row = db.execute("""select s.target,p.aliases,o.frame,o.captured from field_place_statements s
            join field_place_observations o on o.subject=s.subject and o.input_id=s.target
            join field_profiles p on p.subject=s.subject and p.id=?
            where s.subject=? and s.input_id=? and o.segment=?""",
            (visit['room'], subject, visit['last_input'], segment['id'])).fetchone()
        if row:
            owner = segments.owner(db, subject, row['target']) or {}
            if owner.get('room') == visit['room'] and not owner['tentative']:
                prior = dict(room=visit['room'], name=visit['room_name'], aliases=json.loads(row['aliases']),
                             input=visit['last_input'], anchor=row['target'], revision=owner['revision'],
                             frame=row['frame'], captured=row['captured'])
    return dict(speaker=speaker, home=home, prior=prior, conflict=visit.get('conflict') or '',
                room=visit.get('room'), visit=visit.get('last_input'))


def candidate(db, subject, session, at, dwell):
    """Return (offer blocked, context, optional unfiled question) for this view."""
    segment = segments.active(db, subject, session, at)
    if not segment:
        return False, None, None
    sid = segment['id']
    info = context(db, subject, session, segment, at)
    recent = db.execute("""select segment,played,reply from field_place_answers where subject=? and session=?
        and played<=? order by played desc limit 1""", (subject, session, at)).fetchone()
    offer = db.execute("""select offered from field_place_offers where subject=? and session=?
        order by offered desc limit 1""", (subject, session)).fetchone()
    if (offer and at-offer['offered'] < max(60, dwell) or recent and
            (at-recent['played'] < 60 or recent['segment'] == sid and not info['conflict']
             and not (recent['reply'] and info['room'] and info['prior']))):
        return True, None, None
    latest = segments.last_view(db, subject, sid, at)
    if not latest or at-latest['captured'] > 30:
        return True, None, None
    ref = dict(segment=sid, target=latest['input_id'], context=info)
    if not info['home'] and not info['conflict']:
        # A speaker candidate cannot supply the owner of a home. Ask for a
        # new statement about the same view, subject to the normal cooldown.
        clue = db.execute("""select o.input_id,o.captured from field_inputs i
            join field_place_observations o on o.subject=i.subject
             and o.input_id=json_extract(i.meta,'$.place_decision.unconfirmed_view')
            where i.subject=? and i.session=? and i.source='交谈陈述' and o.segment=?
              and i.captured between ? and ? and json_extract(i.meta,'$.place_decision.home_claim')=1
              and not exists(select 1 from field_place_visits v where v.subject=i.subject
                    and v.session=i.session and v.confirmed_at>=i.captured and v.confirmed_at<=?)
            order by i.captured desc limit 1""", (subject,session,sid,at-30,at,at)).fetchone()
        if clue and at-clue['captured'] <= 30 and (state := _target_state(db, subject, clue['input_id'])) and state[2]:
            ref['target'] = clue['input_id']
            return False, ref, dict(id=f'place-{sid}', owner='当前空间', text='这里是你家吗？',
                gap='刚才有人介绍住处，还需本人确认。', captured=clue['captured'], inferred=True)
    if info['conflict'] or info['room'] and not info['prior']:
        return not info['conflict'], ref, None
    from .place_evidence import review_target
    review = review_target(db, subject, session, sid, at, dwell)
    if review:
        return _question(ref, review)
    samples = db.execute("""select o.input_id,o.captured,o.frame,json_extract(i.meta,'$.place_recall') status
        from field_place_observations o join field_inputs i on i.id=o.input_id
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        where o.subject=? and o.segment=? and o.source='慢看' and o.original<>'' and i.done=1
        and o.captured between ? and ? order by o.captured desc,o.input_id desc limit 24""",
        (subject, sid, at-max(90, 3*dwell), at))
    first = None
    for sample in samples:
        if sample['status'] not in ('unknown', 'no_reference'):
            break
        own = segments.owner(db, subject, sample['input_id']) or {}
        if own.get('held') or own.get('room'):
            break
        if not first:
            if at-sample['captured'] > 30:
                break
            first = sample
        elif first['frame'] != sample['frame'] and first['captured'] - sample['captured'] >= dwell:
            if info['room']:
                prior = info['prior']
                if sample['captured'] <= prior['captured']:
                    break
                # Only a sustained new background is worth interrupting the
                # conversation. Blur and an uncertain change do not qualify.
                now = segments._samples(db, subject, first['frame'])
                if (segments._view_change(now, segments._samples(db, subject, sample['frame'])) is not False
                        or segments._view_change(now, segments._samples(db, subject, prior['frame'])) is not True):
                    break
            return _question(ref, first)
    return bool(info['room']), ref, None


def _question(ref, frame):
    info = ref['context']
    ref['target'] = frame['input_id']
    prior = info['prior']
    if prior and prior['name']:
        text = f'这里和刚才的{prior["name"]}是同一间还是另一间？'
    elif info['home']:
        text = '这是家里的哪一间呀？'
    else:
        text = '这里是什么地方？'
    return False, ref, dict(id=f'place-{ref["segment"]}', owner='当前空间', text=text,
        gap='多次观察仍未认回，需核对这处空间。', captured=frame['captured'], inferred=True)


def _target_state(db, subject, ident):
    owner = segments.owner(db, subject, ident)
    if not owner or owner['held']:
        return None
    pixel = db.execute("""select f.hash from field_place_observations o
        join field_frames f on f.subject=o.subject and f.frame=o.frame
        where o.subject=? and o.input_id=?""", (subject, ident)).fetchone()
    return [owner['segment'], owner['revision'], pixel[0] if pixel else None]


def offered(db, subject, session, ref, at):
    info = dict(ref['context'], target_state=_target_state(db, subject, ref['target']))
    db.execute("""insert or replace into field_place_offers values(?,?,?,?,?,?)""",
               (subject, session, ref['segment'], ref['target'], at, json.dumps(info)))


def _comparison(words):
    return bool(re.search('同一间|同一个房间|另(?:外)?一(?:间|个房间)|换.{0,3}(?:方向|角度|房间|屋)'
                          '|还是刚才.{0,8}(?:间|屋|房)', words))


def is_question(question):
    from jshi.vision.scene import asks_current_place
    return bool(place_confirmation.proposal(question) or asks_current_place(question) or segments.is_place_question('', question)
                or re.search('(?:这里|这边|这儿|这)(?:就是|是)你(?:们)?家(?:吗|对吗|呀|[？?])', question)
                or re.search('(?:这间房间?|这个房间|这里|这边|家里)(?:平时|一般|的|是|算|你家|家里|在){0,4}'
                             '(?:哪一?间|什么房间|怎么称呼|叫什么|同一间|另一间)', question)
                or _comparison(question) and re.search('这里|这边|这间|刚才', question))


def played(db, subject, session, ident, at, words, *, place_target=None, recipient=''):
    questions = re.findall(r'[^。！？!?]*[？?]', words)
    if not questions:
        return
    question = questions[-1].strip()
    compare = _comparison(question)
    if not is_question(question):
        return
    segment = segments.active(db, subject, session, at)
    if not segment:
        return
    info = context(db, subject, session, segment, at)
    # For older inbox callers there is no explicit delivery key. Never discard
    # an old offer just to substitute a newer frame. A spontaneous question
    # (explicit empty key) is independent of any queued place opportunity.
    offer = None
    if place_target is None or place_target:
        offer = db.execute("""select * from field_place_offers where subject=? and session=? and offered<=?
            order by offered desc limit 1""", (subject, session, at)).fetchone()
    if place_target and (not offer or tuple(place_target) != (offer['segment'], offer['target'])):
        return
    limit = 90 if place_target else 30
    if offer:
        saved = json.loads(offer['context'])
        state = saved.pop('target_state', None)
        if (offer['segment'] != segment['id'] or at-offer['offered'] > limit or saved != info
                or not state or state != _target_state(db, subject, offer['target'])):
            return
        view = db.execute("""select * from field_place_observations where subject=? and segment=? and input_id=?""",
                          (subject, segment['id'], offer['target'])).fetchone()
    else:
        view = segments.last_view(db, subject, segment['id'], at)
    if not view or not 0 <= at-view['captured'] <= limit:
        return
    anchor = segments.owner(db, subject, view['input_id'])
    if not anchor or anchor['held']:
        return
    info['revision'] = anchor['revision']
    info['target_state'] = _target_state(db, subject, view['input_id'])
    if recipient:
        info['recipient'] = recipient
    info['kind'] = 'open'
    if not compare and not info['room'] and place_confirmation.proposal(question):
        info['proposed_room'] = place_confirmation.anchor(db, subject, segment['id'], at)
    if compare:
        names = re.fullmatch('这里之前叫(.+?)，现在说的(.+?)是同一间还是另一间？', info['conflict'])
        prior = info['prior']
        if names and all(n in question for n in names.groups()):
            info.update(kind='alias', label=names[2])
        elif prior and (any(n and re.search(re.escape(n) + r'(?=是|还|同|吗|呢|[，,？?]|$)', question)
                            for n in (prior['name'], *prior['aliases']))
                        or re.search('(?:刚才(?:的)?(?:那一?间|那一?个房间|那屋)|上一间)'
                                     '(?=是|还|同|吗|呢|[，,？?]|$)', question)):
            info['kind'] = 'compare'
        else:
            return
    db.execute('insert into field_place_answers values(?,?,?,null,?,?,?,?)',
               (ident, segment['id'], view['input_id'], subject, session, at, question))
    db.execute('insert into field_place_answer_context values(?,?)', (ident, json.dumps(info)))


def pending(db, subject, session, segment, at, speaker, input_id, speech_breaks=()):
    if not segment:
        return None
    row = db.execute("""select a.*, c.context from field_place_answers a
        join field_place_answer_context c on c.question=a.question
        where a.subject=? and a.session=? and a.segment=? and a.reply is null and a.played between ? and ?
        order by a.played desc,a.question desc limit 1""",
        (subject, session, segment['id'], at-30, at)).fetchone()
    if not row or any(row['played'] <= t <= at for t in speech_breaks):
        return None
    info = json.loads(row['context'])
    current = context(db, subject, session, segment, row['played'])
    owner = segments.owner(db, subject, row['target']) or {}
    if (info['speaker'] and speaker != info['speaker'] or owner.get('held')
            or info.get('recipient') and info['recipient'] != speaker
            or owner.get('segment') != segment['id'] or owner.get('revision') != info['revision']
            or info.get('target_state') != _target_state(db, subject, row['target'])
            or any(info.get(k) != value for k, value in current.items())):
        return None
    # Keep each utterance intact. Only a short, contiguous prefix from the
    # same identified speaker may belong to this answer. Order ties by input.
    parts = []
    for part in db.execute("""select id,captured,meta from field_inputs where subject=? and session=?
            and source='交谈陈述' and (captured,id)>(?,?) and (captured,id)<(?,?)
            order by captured,id limit 4""", (subject, session, row['played'], row['question'], at, input_id)):
        meta = json.loads(part['meta'])
        if (meta.get('speaker_object') != speaker or at-part['captured'] > 2.5 or len(parts) >= 3
                or not meta.get('speaker_words') or meta.get('played_words')):
            return None
        parts.append((part['id'], meta['speaker_words']))
    prefix = ''.join(s for _, s in parts)
    # Never skip a side remark, a negative, a question or a correction.
    if prefix and not re.fullmatch(r'(?:(?:嗯+|啊|哦|对的?|没错|是的)[，,。！!\s]*)*'
                                   r'(?:还是|就是|(?:还是)?同(?:一间?)?|另一?|另外一?|没换|不是)?[，,\s]*', prefix):
        return None
    return {**dict(row), 'context':info, 'prefix':prefix, 'parts':[i for i, _ in parts]}


def short_answer(words):
    compact = re.sub(r'[，,。！!\s]', '', words)
    compact = re.sub(r'^(?:(?:嗯+|啊|哦|对的?|没错|是的))+', '', compact)
    return re.sub(r'[呀啊呢啦哦哈]+$', '', compact)


def choice(question, words):
    """Resolve a short choice only when playback identified both alternatives."""
    if not question or question['context']['kind'] not in ('compare','alias'):
        return ''
    compact = short_answer(words)
    if re.fullmatch(r'(?:是|这是|还是)?(?:另(?:外)?一(?:间|个房间)(?:房间)?|不同的?房间)|不是同一间(?:房间)?', compact):
        return 'other'
    same = r'(?:还是|就是|是|这还是|仍是)?(?:同一间|那一?间|同一个|原来那间|刚才那间)(?:房间)?'
    if re.fullmatch(same, compact):
        return 'same'
    if question['context']['kind'] == 'alias':
        return ''
    if re.fullmatch(r'(?:不是)?(?:我|我们)?(?:刚|已经|刚才)?换了(?:一?个|一间)?(?:屋子?|房间)', compact):
        return 'other'
    # A direction or moving object by itself says nothing about the room.
    # The subject of "没换" is inherited only from an explicit room choice.
    stayed = r'(?:没(?:有)?换(?:屋子?|房间|房|地方)|还在(?:原来|刚才)那间(?:房间)?)'
    if re.fullmatch(stayed, compact):
        return 'same'
    turn = r'(?:我|我们)?(?:只(?:是|不过)?|就是|就)?(?:把[^，。？!]{1,12})?(?:换|转|调)了?(?:一?个)?(?:方向|角度|视角|朝向|身)'
    if re.fullmatch(f'(?:{same}|{stayed}|没(?:有)?换){turn}', compact):
        return 'same'
    # An explicit room choice followed by a local change (e.g. switching
    # the light) is still a choice. Do not drop arbitrary continuations.
    change = r'(?:我)?(?:刚才|刚|就是|只是|只不过|就)?(?:把)?(?:灯|门|窗户?|窗帘)(?:开|关|拉开|拉上)了'
    if re.fullmatch(f'(?:{same}|{stayed}){change}', compact):
        return 'same'
    return ''
