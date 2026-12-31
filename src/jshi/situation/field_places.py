"""Names are evidence about places. They do not identify rooms or prove their contents."""
import json
import re
from time import time
from uuid import uuid4

from . import place_dialogue, place_resolution, place_segments as segments


def initialize(db):
    segments.initialize(db)
    place_dialogue.initialize(db)
    db.execute("""create table if not exists field_place_bindings(
        id integer primary key, subject text not null, place_unit integer not null,
        label text not null, parent_unit integer, relation_kind text not null,
        status text not null, source text not null, basis text not null, updated_at real not null,
        unique(subject,place_unit,label,relation_kind))""")
    db.execute("""create table if not exists field_place_relations(
        subject text not null, unit_a integer not null, unit_b integer not null,
        relation text not null, basis text not null, created_at real not null,
        primary key(subject,unit_a,unit_b),check(unit_a<unit_b))""")
    db.execute("""create table if not exists field_place_visits(
        subject text not null, session text not null, speaker text not null,
        home integer, room integer, last_input integer, confirmed_at real not null,
        boundary integer default 0, conflict text default '', primary key(subject,session,last_input))""")
    db.execute("""create table if not exists field_place_statements(
        input_id integer primary key, subject text not null, segment integer not null,
        target integer, words text not null, other integer not null)""")
    db.execute("""create index if not exists place_visits_at on
        field_place_visits(subject,session,speaker,confirmed_at,last_input)""")


def person_names(db, subject):
    names = set()
    rows = db.execute("select name,aliases from field_profiles where subject=? and kind='person' and active=1", (subject,))
    for name, aliases in rows:
        names.update([name, *json.loads(aliases or '[]')])
    if db.execute("select 1 from sqlite_master where type='table' and name='object_profiles'").fetchone():
        for name, aliases in db.execute("select label,aliases from object_profiles where status='confirmed'"):
            names.update([name, *json.loads(aliases or '[]')])
    return {n.strip().casefold() for n in names if n and n.strip()}


def suspect(name, category, names):
    from .field_experience import is_generic_or_person_place, PERSON_CATEGORIES, _base_label
    label = _base_label(name)
    return (_base_label(category) in PERSON_CATEGORIES
            or bool(label and (label.casefold() in names or is_generic_or_person_place(label, category)
                               or re.search(r'(短发|长发|穿衣|外套|戴帽|着装|胡须|眼镜|黑衣|头发).*者$', label))))


def unit(db, subject, ident):
    row = db.execute("select * from field_profiles where subject=? and kind='place' and active=1 and id=?",
                     (subject, ident)).fetchone()
    if not row:
        raise ValueError('地点单元不属于当前主体或已停用')
    return row


def different(db, subject, left, right):
    if not left or not right or left == right:
        return False
    return bool(db.execute("select 1 from field_place_relations where subject=? and unit_a=? and unit_b=? and relation='distinct'",
                           (subject, min(left, right), max(left, right))).fetchone())


def distinguish(db, subject, left, right, evidence):
    if not evidence or left == right:
        raise ValueError('区分空间需要两个不同单元及明确依据')
    unit(db, subject, left)
    unit(db, subject, right)
    db.execute("insert or ignore into field_place_relations values(?,?,?,'distinct',?,?)",
               (subject, min(left, right), max(left, right), json.dumps(evidence, ensure_ascii=False), time()))


def bind(db, subject, ident, label, evidence, *, parent=None, source='自述', relation='name'):
    """Validate scope and ancestry before changing either the ledger or its display projection."""
    row = unit(db, subject, ident)
    label = label.strip()
    if not evidence or relation not in ('name', 'alias', 'correction', 'inside'):
        raise ValueError('地点挂载缺少依据或关系无效')
    if relation != 'inside' and (not label or suspect(label, row['category'], person_names(db, subject))):
        raise ValueError('地点名与人物或占位名冲突')
    parent = parent if parent is not None else row['parent']
    if different(db, subject, parent, ident):
        raise ValueError('两个独立房间不能互为上级')
    seen = {ident}
    p = parent
    while p is not None:
        if p in seen:
            raise ValueError('地点的上级关系成环')
        seen.add(p)
        p = unit(db, subject, p)['parent']
    old = row['name']
    aliases = json.loads(row['aliases'] or '[]')
    proof = json.dumps(evidence, ensure_ascii=False)
    def record(name, kind, status):
        db.execute("""insert into field_place_bindings(subject,place_unit,label,parent_unit,
            relation_kind,status,source,basis,updated_at) values(?,?,?,?,?,?,?,?,?)
            on conflict(subject,place_unit,label,relation_kind) do update set
            parent_unit=excluded.parent_unit,status=excluded.status,source=excluded.source,
            basis=excluded.basis,updated_at=excluded.updated_at""",
            (subject, ident, name, parent, kind, status, source, proof, time()))
    if relation == 'inside':
        if not parent:
            raise ValueError('包含关系缺少上级')
        db.execute("update field_place_bindings set parent_unit=? where subject=? and place_unit=? and status='active'",
                   (parent, subject, ident))
        record('', 'inside', 'active')
        label = old
    elif relation == 'alias' and old:
        if label != old:
            aliases.append(label)
            record(label, 'alias', 'active')
        label = old
    else:
        if old and old != label:
            record(old, 'name', 'invalidated')
            if relation == 'correction':
                aliases = [a for a in aliases if a != old]
                record(old, 'alias', 'invalidated')
            else:
                aliases.append(old)
                record(old, 'alias', 'active')
        aliases = [a for a in aliases if a != label]
        record(label, 'name', 'active')
    db.execute("update field_profiles set name=?,parent=?,aliases=? where id=? and subject=?",
               (label, parent, json.dumps(list(dict.fromkeys(aliases)), ensure_ascii=False), ident, subject))


_DEMO_PREFIX = re.compile(r'^(?:这个|那个|这间|那间|这一|那一|这处|那处|此处|当前)(?=\S)')
_ADJACENT_EXISTENTIAL = re.compile(
    r'(?:边上|旁边|隔壁|外面|对面|走廊边|过道边|门口边|门口旁|附近)[^，。！？；;!?\n]{0,10}'
    r'(?:有(?:一个|个|一间|间)?|连着|对着|挨着|通着)'
)


def is_adjacent_mention(quote, label):
    """Return True when quote only introduces label as a nearby/adjacent area."""
    if not quote or not label or label not in quote:
        return False
    for clause in re.split(r'[，,。！？；;!?\n]', quote):
        if label not in clause:
            continue
        m = _ADJACENT_EXISTENTIAL.search(clause)
        if m and m.start() < clause.find(label):
            return True
    return False


def normalize_category(category):
    text = (category or '').strip()
    if not text:
        return '空间'
    cleaned = _DEMO_PREFIX.sub('', text).strip()
    return cleaned or text


def new_unit(db, subject, *, anchor=None, category='空间', parent=None):
    from .field_experience import PLACE_LIMIT
    if db.execute("select count(*) from field_profiles where subject=? and kind='place' and active=1",
                  (subject,)).fetchone()[0] >= PLACE_LIMIT:
        raise ValueError('地点容量已满')
    if parent:
        unit(db, subject, parent)
    return db.execute("""insert into field_profiles(subject,kind,anchor,name,category,parent)
                         values(?,'place',?,'',?,?)""",
                      (subject, anchor or 'unit-' + uuid4().hex, normalize_category(category), parent)).lastrowid


# Compatibility reader for synchronous, model-less legacy inboxes only.
# Live dialogue goes through place_grounding and never invokes this parser.
_HOME = re.compile(r'(?:这里|这儿|这边|这间房(?:间)?|这个房间|这|此处|现在)(?:也|就|确实|仍然|还|依然|其实|都|正|，|、| ){0,6}是我(?:们)?家(?:里)?(?=$|[，。！、,.\s]|这|另|的(?:另|一间|小房间|房间|书房|卧室|客厅))')
_OTHER = re.compile(r'另(?:外)?一(?:个|间)(?:小|大)?房间|换了?(?:一)?(?:个|间)房间')
_DENIAL = re.compile(r'(?:这|现在|这里|这儿).{0,5}(?:不是|不在)我(?:们)?家|(?:已|刚|现在).{0,3}(?:离开家|出家门|到外面)')
_ROOM = re.compile(r'(?:这是|这里是|这间是|这间叫|叫作|叫做|也叫|又叫|家(?:里)?的)(?:我的)?'
                   r'(书房|卧室|厨房|客厅|杂物间|储藏室|工作室|小房间)(?=$|[，。！、,.\s]|也叫|又叫)')
_DESCRIPTIVE = re.compile(
    r'(?:(?:这里|这间|这间房|这个房间|这)(?:是|也叫|又叫|叫作?|叫做)|(?:也叫|又叫|叫作|叫做))'
    r'((?:有|带有?|挂着|装有|摆着|堆着)[\u4e00-\u9fff]{1,20}的房间)[。！!.\s]*$')


def home_statement(words):
    return bool(_HOME.search(words) and not re.search(r'吗|[?？]|照片|视频|假如|如果|他说|她说|不是|不是说', words))


def played_question(db, subject, session, ident, at, words, *, place_target=None):
    """An unplayed draft cannot supply the referent for a short reply."""
    place_dialogue.played(db, subject, session, ident, at, words, place_target=place_target)


def record_legacy_visit(db, subject, session, speaker, name, words, input_id, at, *, more_speech=False, speech_breaks=()):
    if not speaker or speaker.startswith(('scene:', 'input:')) or not input_id or not session:
        return
    if re.search(r'吗|[?？]|照片|视频|如果|假如|他说|她说|打算|想换|要去|要换|可能|好像|也许', words):
        return
    visit, segment = visit_context(db, subject, session, speaker, input_id, at)
    if _DENIAL.search(words):
        return leave(db, subject, session, speaker, input_id, at, visit)
    original = words
    question = place_dialogue.pending(db, subject, session, segment, at, speaker, input_id, speech_breaks)
    if question and question['prefix']:
        original = words = question['prefix'] + words
    if question and more_speech and not (_ROOM.search(words) or home_statement(words)):
        return  # The last utterance can disambiguate, contradict or complete this one.
    context = question['context'] if question else {}
    choice = place_dialogue.choice(question, words)
    if not choice and re.search('刚才那|上一间|之前那', words):
        return
    if context.get('kind') == 'alias' and choice:
        if choice == 'other':
            # The two names differ. This doesn't say the camera moved or
            # which of these two places contains the current frame.
            return
        words = '这里也叫' + context['label']
    elif question and not choice:
        short = place_dialogue.short_answer(words).removeprefix('是')
        known = context.get('prior') if context['kind'] == 'compare' else None
        if known and short and short in (known['name'], *known['aliases']):
            choice = 'same'
        elif (short == '我家' or _OTHER.fullmatch(short) or _ROOM.fullmatch('这是' + short)
              or _DESCRIPTIVE.fullmatch('这是' + short)):
            words = '这是' + short
    prior = context.get('prior') if context.get('kind') == 'compare' else None
    other = choice == 'other' or bool(_OTHER.search(words) and re.search(r'这|它是|现在|换了|已经|来到|到了', words)
                 and not re.search(r'不是|不在|还没|有另', words))
    match = _ROOM.search(words)
    stated_home = home_statement(words)
    view = segment and segments.last_view(db, subject, segment['id'], at)
    if question:
        view = db.execute("select * from field_place_observations where subject=? and input_id=?",
                          (subject, question['target'])).fetchone()
    elif view and at - view['captured'] > 30:
        view = None
    # A description can name the room in the anchored picture. It is not
    # a feature observation, a visual search key, or a new category of place.
    if not match and view and not choice:
        label = _DESCRIPTIVE.fullmatch(words)
        if label and not re.search('有人|男人|女人|男生|女生|出现|经过|刚才|现在|可能|不是|不在', label[1]):
            match = label
    # A plain room statement can precede any knowledge of its parent.
    if not (stated_home or match or visit and other or prior and choice == 'same'):
        return
    if not stated_home and not visit and not (question or view):
        return
    if match and not stated_home and not other and re.search('不是|不在', words) and not re.search('不是.{1,8}是', words):
        return

    naming = ('别名' if re.search('也叫|又叫|别名', words) else
              '更正' if re.search('说错|改称|纠正|叫错|不是.{1,6}是', words) else '名称')
    return record_visit(db, subject, session, speaker, name, input_id, at, original,
                        visit=visit, segment=segment, question=question, view=view,
                        stated_home=stated_home, room_stated=bool(match), other=other,
                        choice=choice, label=match[1] if match else '', naming=naming,
                        repeated=not re.search('又换|再换|刚换', words))


def _restart(db, subject, session, since, at):
    return db.execute("""select 1 from field_place_segments where subject=? and session=?
        and started>? and started<=? and reason='采集重启' limit 1""", (subject,session,since,at)).fetchone()


def available(db, subject, room):
    return db.execute("""select 1 from field_profiles p where subject=? and id=? and active=1
        and not exists(select 1 from field_place_quarantine q where q.profile=p.id and q.subject=p.subject)""",
        (subject,room)).fetchone() is not None


def declared_home(db, subject, session, speaker, visit):
    """An older version could store a visual guess in visits.home.

    Require a home declaration from this speaker in this visit before using
    that value as authority. Older declarations have an original name binding.
    Do not change the nine-column visit ledger shared with the legacy reader.
    """
    if not visit or not visit['home'] or not available(db, subject, visit['home']):
        return None
    stated = db.execute("""
        select v.confirmed_at from field_place_visits v
        join field_inputs i on i.id=v.last_input and i.subject=v.subject and i.session=v.session
        where v.subject=? and v.session=? and v.speaker=? and v.home=?
          and (v.confirmed_at,v.last_input)<=(?,?)
          and (json_extract(i.meta,'$.home_confirmed')=1 or exists(
              select 1 from field_place_bindings b
              where b.subject=v.subject and b.place_unit=v.home and b.source='自述'
                and b.relation_kind='name' and b.status='active'
                and v.last_input in (select value from json_each(b.basis))))
          and not exists(select 1 from field_place_visits n
              where n.subject=v.subject and n.session=v.session and n.speaker=v.speaker
                and (n.confirmed_at,n.last_input)>(v.confirmed_at,v.last_input)
                and (n.confirmed_at,n.last_input)<=(?,?) and n.home is not v.home)
        order by v.confirmed_at desc,v.last_input desc limit 1""",
        (subject,session,speaker,visit['home'],visit['confirmed_at'],visit['last_input'],
         visit['confirmed_at'],visit['last_input'])).fetchone()
    if stated and not _restart(db, subject, session, stated[0], visit['confirmed_at']):
        return visit['home']
    return None


def visit_context(db, subject, session, speaker, input_id, at):
    visit = db.execute("select * from field_place_visits where subject=? and session=? and speaker=? order by confirmed_at desc,last_input desc limit 1",
                       (subject, session, speaker)).fetchone()
    if visit and (at,input_id) <= (visit['confirmed_at'],visit['last_input']):
        raise ValueError('地点陈述已由更新的输入处理')
    if visit and visit['home'] is None and visit['room'] is None:
        visit = None
    segment = segments.active(db, subject, session, at)
    if visit and _restart(db, subject, session, visit['confirmed_at'], at):
        visit = None
    if visit and visit['home'] and not declared_home(db, subject, session, speaker, visit):
        visit = dict(visit, home=None) if visit['room'] else None
    if visit and visit['room'] and not available(db, subject, visit['room']):
        visit = dict(visit, room=None, conflict='')
    return visit, segment


def deny_room(db, subject, session, input_id, noun, label, at, *, words=''):
    """Honor an explicit user correction that a visible feature/area is not a standalone room.

    Unnamed profiles created in the same session are deactivated; named or older
    profiles are quarantined so historical records stay intact while recall stops.
    """
    terms = {s.strip() for s in (noun, label) if s.strip()}
    if not terms:
        return None
    db.execute("""create table if not exists field_place_quarantine(
        subject text, profile integer, reason text, primary key(subject,profile,reason))""")
    # A word in a description may be a sightline into a neighbouring space.
    # Only an entity itself, backed by this visit, can be the correction target.
    matched = []
    for row in db.execute("""
        select p.id,p.name,p.category,p.aliases from field_profiles p
        where p.subject=? and p.kind='place' and p.active=1
          and p.category!='住宅' and p.anchor not like 'home:%'
          and not exists(select 1 from field_profiles c where c.parent=p.id and c.active=1)
          and not exists(select 1 from field_place_quarantine q where q.subject=p.subject and q.profile=p.id)
        """, (subject,)):
        labels = {row['name'], row['category'], *json.loads(row['aliases'] or '[]')}
        # For an unnamed functional zone, require an original observation of
        # the denied feature. Never expand "sink" to "bathroom" by synonym.
        if not labels.intersection(terms) and not (
                not row['name'] and row['category'].endswith('区') and noun and db.execute("""
                select 1 from field_experiences e join json_each(e.basis) b
                join field_inputs i on i.id=b.value where e.profile=? and e.active=1
                and i.subject=? and i.session=? and i.captured<=? and instr(i.text,?)>0 limit 1""",
                (row['id'],subject,session,at,noun)).fetchone()):
            continue
        pid = row['id']
        refs = {r['input_id']:r['revision'] for r in db.execute("""
            select a.input_id,a.revision from field_place_assignments a
            join field_place_observations o on o.subject=a.subject and o.input_id=a.input_id
            where a.subject=? and o.session=? and o.captured<=? and a.profile=? and a.tentative=0
              and a.revision=(select max(revision) from field_place_assignments
                    where subject=a.subject and input_id=a.input_id)""", (subject, session, at, pid))
            if segments.owner(db, subject, r['input_id'])['room'] == pid}
        sessions = {r[0] for r in db.execute("""select distinct i.session from field_experiences e
            join json_each(e.basis) b join field_inputs i on i.id=b.value
            where e.profile=? and i.subject=? and e.active=1 and i.captured<=?""", (pid,subject,at))}
        if refs or session in sessions:
            matched.append((row, refs, sessions))
    if len(matched) != 1:
        raise ValueError('被否定的区域没有唯一的本场依据')
    row, refs, sessions = matched[0]
    affected = row['id']
    if refs:
        segments.revise(db, subject, refs, None, [input_id], '用户否认非独立房间')
    db.execute("insert or ignore into field_place_quarantine values(?,?,'user_denied_room')",
               (subject, affected))
    older = db.execute("""select 1 from field_place_assignments a
        join field_place_observations o on o.input_id=a.input_id and o.subject=a.subject
        where a.subject=? and a.profile=? and o.session<>? limit 1""", (subject, affected, session)).fetchone()
    if not row['name'] and not sessions - {session} and not older:
        db.execute("update field_profiles set active=0 where subject=? and id=?", (subject, affected))
        db.execute("update field_experiences set active=0 where profile=? and active=1", (affected,))
    segment = segments.active(db, subject, session, at)
    db.execute(
        'insert or ignore into field_place_statements values(?,?,?,?,?,0)',
        (input_id, subject, segment['id'] if segment else 0, None, words),
    )
    return affected


def leave(db, subject, session, speaker, input_id, at, visit):
    if visit or segments.active(db, subject, session, at):
        sid = segments.start(db, subject, session, at, input_id, '否认原地点')
        db.execute("insert into field_place_visits values(?,?,?,null,null,?,?,1,'')",
                   (subject, session, speaker, input_id, at))
        db.execute("""update field_facts set active=0 where subject=? and session=? and active=1
                   and kind in ('地点识别','所在与所见','物品与状况','布局与地标') and captured<?""",
                   (subject, session, at))
        from . import field_live
        field_live.note_space_recognition(
            db, subject, session, segment_id=sid, at=at,
            source='现场否认', confidence='待核', input_id=input_id, leave=True,
        )


def household(db, subject, speaker, name, input_id):
    anchor = 'home:' + speaker
    existing = db.execute("select id from field_profiles where subject=? and kind='place' and anchor=? and active=1",
                          (subject, anchor)).fetchone()
    home = existing[0] if existing else new_unit(db, subject, anchor=anchor, category='住宅')
    label = name if name and not name.startswith(('已确认','本句已确认')) else '说话人'
    bind(db, subject, home, label + '家', [input_id])
    return home


ROOM_NAME_UNCLEAR = '同一住宅内已有同名房间，缺少区分依据'
_GENERIC_ROOM_CATEGORIES = frozenset({'房间', '空间', '地方', '屋子', '小房间', '大房间'})
_PRIOR_VISIT_REF_RE = re.compile(
    r'(?:昨天|昨晚|上次|之前|以前|刚才|原来)(?:带你)?(?:看过?|去过|到过)?的?那(?:个|间)'
    r'|还是(?:那(?:个|间)|原来的)'
)
_RETURN_TO = re.compile(
    r'(?:^|我|我们|咱们|现在|又|刚|刚刚|已经|终于|重新|带你)回(?:来|到|来到)?了?'
    r'(?:原来的|那间|那个|我的|我们家(?:的)?)?$'
)


def inferred_session_home(db, subject, session, speaker, at):
    """Infer the speaker's active household when visual recall in this session matched its rooms."""
    if not speaker or speaker.startswith(('scene:', 'input:')) or not session:
        return None
    home_row = db.execute(
        "select id from field_profiles where subject=? and kind='place' and anchor=? and active=1",
        (subject, 'home:' + speaker),
    ).fetchone()
    if not home_row:
        return None
    home_id = home_row[0]
    if not available(db, subject, home_id):
        return None
    from .place_confirmation import SESSION_EVIDENCE_SECONDS
    since = max(0., at - SESSION_EVIDENCE_SECONDS)
    boundary = db.execute(
        '''select max(confirmed_at) from field_place_visits where subject=? and session=? and speaker=?
           and boundary=1 and home is null and confirmed_at<=?''',
        (subject, session, speaker, at),
    ).fetchone()[0]
    if boundary is not None:
        since = max(since, boundary)
    seg_boundary = db.execute(
        """select max(started) from field_place_segments where subject=? and session=?
           and reason in ('采集重启','换场','否认原地点','明确换房') and started<=?""",
        (subject, session, at),
    ).fetchone()[0]
    if seg_boundary is not None:
        since = max(since, seg_boundary)
    # Only use live assignments. A cached recognized_unit may outlive a correction,
    # a retracted original or the end of a visit.
    rows = db.execute(
        """select o.input_id, o.captured, f.hash from field_place_observations o
           join field_frames f on f.subject=o.subject and f.frame=o.frame
           join field_pixels px on px.hash=f.hash
           join field_place_assignments a on a.revision=(
               select max(revision) from field_place_assignments
               where subject=o.subject and input_id=o.input_id)
           where o.subject=? and o.session=? and o.captured>? and o.captured<=?
             and o.source in ('慢看','固定场景') and a.reason='原图复认'
             and not exists(select 1 from field_place_quarantine q where q.subject=o.subject and q.profile=a.profile)
           order by o.captured desc""",
        (subject, session, since, at),
    )
    originals = set()
    match_times = []
    for row in rows:
        owner = segments.owner(db, subject, row['input_id'])
        if owner['held'] or not owner['home']:
            continue
        if owner['home'] != home_id:
            return None
        originals.add(row['hash'])
        match_times.append(row['captured'])
    if len(originals) < 2 or not match_times:
        return None
    if max(match_times) - min(match_times) < 1.5:
        return None
    if _restart(db, subject, session, max(match_times), at):
        return None
    return home_id


def _reusable_prior_room(db, subject, home, specific, previous, other, words):
    """Link an explicit reference to a previously visited named room back to its existing profile."""
    if (not home or not specific or specific in _GENERIC_ROOM_CATEGORIES
            or re.search(r'不是|不同|另外|另一间|新的一间', words)):
        return None
    candidates = []
    for row in db.execute(
        """select id, name, category, aliases from field_profiles
           where subject=? and parent=? and kind='place' and active=1
             and category!='住宅' and anchor not like 'home:%'
             and not exists(select 1 from field_place_quarantine q
                            where q.subject=field_profiles.subject and q.profile=field_profiles.id)""",
        (subject, home),
    ):
        if other and previous and row['id'] == previous:
            continue
        aliases = json.loads(row['aliases'] or '[]')
        if specific in (row['name'], row['category'], *aliases):
            candidates.append(row)
    if not candidates:
        return None
    # Evaluate back-reference and question markers on the clause(s) referring to this room,
    # so a trailing conversational check ("你看到了吗？") does not invalidate an explicit link.
    clauses = [c.strip() for c in re.split(r'(?<=[，,。；;！？!?])', words) if c.strip()]
    referring = [c for c in clauses if specific in c]
    # The return verb has to govern this room, not a count such as “头一回”
    # or an unrelated action elsewhere in the clause.
    points_back = any(_PRIOR_VISIT_REF_RE.search(c) or _RETURN_TO.search(c.partition(specific)[0])
                      for c in referring)
    questioned = any(re.search(r'[吗？?]|是不是|是否', c) for c in referring)
    if len(candidates) > 1 or not points_back or questioned:
        raise ValueError(ROOM_NAME_UNCLEAR)
    candidate = candidates[0]['id']
    if not other and previous and different(db, subject, previous, candidate):
        raise ValueError(place_resolution.AMBIGUOUS)
    return candidate


def refine_category(db, subject, room, category):
    """Only specialize generic concepts. Keep names and existing specific concepts intact."""
    if category and category not in ('地方', '空间'):
        db.execute("""update field_profiles set category=? where id=? and subject=?
            and (category in ('地方','空间') or category='房间' and ?<>'房间')""",
            (category,room,subject,category))


def record_visit(db, subject, session, speaker, name, input_id, at, original, *,
                 visit, segment, question, view, stated_home, room_stated, other,
                 choice, label, naming, repeated=False, explicit=False, category='房间', walk=None, infer_home=True,
                 corroboration=None):
    # Only consume grounded decisions. Names never establish visual identity.
    prior = question['context'].get('prior') if question and question['context']['kind'] == 'compare' else None
    observed = (view and segments.owner(db, subject, view['input_id'])) or {}
    # An unrelated household leaves the speaker's previous room available for comparison.
    confirmed_home = (household(db, subject, speaker, name, input_id) if stated_home
                      else visit['home'] if infer_home and visit
                      else None)
    inferred_home = (inferred_session_home(db, subject, session, speaker, at)
                     if (confirmed_home is None and infer_home) else None)
    home = confirmed_home or inferred_home
    previous = visit['room'] if visit else None
    same = bool(visit and (not segment or segment['started'] <= visit['confirmed_at']))
    room = previous if same or explicit and choice == 'same' else None
    if stated_home and not (room_stated or other or view):
        room = None
    if explicit and observed and not observed.get('tentative'):
        if observed.get('held') or home and observed.get('home') not in (None, home):
            return
        if choice == 'same' and room and observed.get('room') not in (None, room):
            return
    if observed.get('room') and observed.get('home') in (None, home):
        if not observed.get('tentative'):
            room = observed['room']
        elif not explicit and label and not other and not room:
            tentative = unit(db, subject, observed['room'])
            if label in (tentative['name'], *json.loads(tentative['aliases'])):
                room = tentative['id']
    matched = None
    if explicit and view and room_stated:
        matched = place_resolution.match(db, subject, view, home)
        if walk and walk.existing:
            old = unit(db, subject, walk.existing[0])
            if ((matched and matched[0]!=old['id']) or (room and room!=old['id'])
                    or home and old['parent'] not in (None,home)):
                raise ValueError(place_resolution.AMBIGUOUS)
            matched = walk.existing
        if matched:
            found = matched[0]
            if (other and found == previous or choice == 'same' and previous and found != previous
                    or observed.get('room') and not observed['tentative'] and observed['room'] != found):
                raise ValueError(place_resolution.AMBIGUOUS)
            room = found
        if other and observed.get('room') == previous and previous and not observed['tentative']:
            raise ValueError(place_resolution.AMBIGUOUS)
        if (not room and not other and previous and not question and not same
                and (segment['reason'] == '视角中断'
                     or not label and category == unit(db, subject, previous)['category'])):
            raise ValueError(place_resolution.UNCERTAIN)
    if corroboration:
        candidate, original_view, _ = corroboration
        if (not explicit or choice != 'same' or room not in (None, candidate)
                or view['input_id'] != original_view['input_id'] or observed.get('room') != candidate
                or not observed['tentative'] or observed['held'] or home != observed['home']):
            raise ValueError(place_resolution.AMBIGUOUS)
        room = candidate
    if prior and (choice == 'same' or label and not other and label in (prior['name'], *prior['aliases'])):
        if room and room != prior['room']:
            return
        room = prior['room']
    if prior and other and observed.get('room') == prior['room'] and not observed.get('tentative'):
        return
    if room and not available(db, subject, room):
        raise ValueError(place_resolution.AMBIGUOUS)
    if (other and same and previous and not prior and not label and repeated and not explicit
            and db.execute("""select 1 from field_place_visits v join field_place_statements s
                on v.last_input=s.input_id and v.subject=s.subject
                where v.subject=? and v.session=? and v.speaker=? and v.room=? and s.other=1 and s.segment=?""",
                (subject, session, speaker, previous, segment['id'])).fetchone()):
        # A second rendition of the same "another room" isn't evidence of a second move.
        other = False
    split_after = (prior['captured'] if prior and prior.get('frame') else
                   visit['confirmed_at'] if explicit and visit and previous else None)
    if (other and same and view and split_after is not None and view['captured'] > split_after
            and (not observed.get('room') or observed.get('tentative') or observed['room'] != previous)):
        # A previously smooth pan has now been explicitly identified as a
        # move. Split at the asked picture, not at the answer several frames later.
        segment_id = segments.start(db, subject, session, view['captured'], input_id, '明确换房')
    elif not segment or other and same and (previous or not view):
        if explicit and other:
            return  # Never invent a second room by reusing the previous view.
        segment_id = segments.start(db, subject, session, at, input_id, '明确换房' if other else '现场自述')
        view = None
    else:
        segment_id = segment['id']
    if other and room == previous:
        room = None
    if not room and explicit and room_stated:
        specific = label or (category if category not in _GENERIC_ROOM_CATEGORIES else '')
        room = _reusable_prior_room(db, subject, home, specific, previous, other, original)
    if not room and (other or room_stated):
        room = new_unit(db, subject, category=category)
    if explicit and room and room_stated and not corroboration:
        refine_category(db, subject, room, category)
    if room and confirmed_home and not unit(db, subject, room)['parent']:
        bind(db, subject, room, '', [input_id], parent=confirmed_home, relation='inside')
    compared = prior['room'] if prior else previous
    if other and compared and room and room != compared:
        distinguish(db, subject, compared, room, [input_id])
    conflict = ''
    if label:
        old = unit(db, subject, room)
        if not old['name']:
            bind(db, subject, room, label, [input_id])
        elif label != old['name'] and label not in json.loads(old['aliases']):
            if naming == '别名':
                bind(db, subject, room, label, [input_id], relation='alias')
            elif naming == '更正':
                bind(db, subject, room, label, [input_id], relation='correction')
            else:
                conflict = f'这里之前叫{old["name"]}，现在说的{label}是同一间还是另一间？'
    if other and not view:
        db.execute("""update field_facts set active=0 where subject=? and session=? and active=1
            and kind in ('所在与所见','物品与状况','布局与地标') and captured<?""", (subject, session, at))
    # Confirming the household alone is not evidence for a new room view.
    target = room if room and (room_stated or other or choice == 'same') else confirmed_home
    if view and not conflict and not observed.get('held') and target:
        # Scope the statement to its frame. Do not sweep adjacent old frames into the room.
        if (observed.get('room') or observed.get('home')) in (None, target, home) or (
                observed.get('tentative') and target == room):
            parts = list(question['parts']) if question else []
            if corroboration:
                parts.extend(corroboration[2])
            if matched:
                parts.append(matched[1])
            if walk:
                parts.extend(walk.bridge)
            segments.attach(db, subject, [view['input_id']], target, basis=[view['input_id'], *parts, input_id],
                            reason='现场回答' if question else '现场自述')
            if walk:
                from .place_walkthrough import learn
                learn(db,subject,walk,target,input_id)
    if question:
        db.execute("update field_place_answers set reply=? where question=?", (input_id, question['question']))
    db.execute('insert into field_place_statements values(?,?,?,?,?,?)',
               (input_id, subject, segment_id, view and view['input_id'], original, int(other)))
    db.execute("insert into field_place_visits values(?,?,?,?,?,?,?,?,?)",
               (subject, session, speaker, confirmed_home, room, input_id, at, int(other and not view), conflict))
    if stated_home and not explicit:
        # The legacy reader has no place_grounding.commit step.
        db.execute("update field_inputs set meta=json_set(meta,'$.home_confirmed',1) where id=? and subject=?",
                   (input_id, subject))
    if not conflict and (room or confirmed_home):
        room_row = unit(db, subject, room) if room else None
        home_row = unit(db, subject, confirmed_home) if confirmed_home else None
        from . import field_live
        field_live.note_space_recognition(
            db, subject, session,
            segment_id=segment_id, at=at,
            room_id=room_row['id'] if room_row else None,
            room_anchor=room_row['anchor'] if room_row else '',
            room_name=room_row['name'] if room_row else '',
            room_category=room_row['category'] if room_row else '',
            home_id=home_row['id'] if home_row else None,
            home_name=home_row['name'] if home_row else '',
            source='现场回答' if question else '现场自述',
            confidence='已确认',
            frame=view['frame'] if view and not corroboration else '',
            input_id=input_id,
        )
    if view and not conflict and target == room and room:
        from .place_evidence import confirmed
        confirmed(db, subject, view['input_id'], input_id)


def last_boundary(db, subject, session, at):
    voice = db.execute("""select max(confirmed_at) from field_place_visits
        where subject=? and session=? and boundary=1 and confirmed_at<=?""", (subject, session, at)).fetchone()[0]
    segment = segments.active(db, subject, session, at)
    if segment and segment['reason'] not in ('首次观察', '现场自述'):
        return max(voice or 0, segment['started'])
    return voice


def current_visit(db, subject, session, at, *, for_recall=False):
    rows = db.execute("""select v.*,p.name as home_name,p.anchor as home_anchor,r.anchor as room_anchor,r.name as room_name
        from field_place_visits v left join field_profiles p on p.id=v.home and p.active=1 and p.subject=v.subject
        left join field_profiles r on r.id=v.room and r.active=1 and r.subject=v.subject
        where v.subject=? and v.session=? and v.confirmed_at<=? and (p.id is not null or r.id is not null)
        and not exists(select 1 from field_place_visits n where n.subject=v.subject and n.session=v.session
            and n.speaker=v.speaker and n.confirmed_at<=? and
            (n.confirmed_at,n.last_input)>(v.confirmed_at,v.last_input)) limit 2""", (subject, session, at, at)).fetchall()
    if len(rows) != 1:
        return None
    result = dict(rows[0])
    segment = segments.active(db, subject, session, at)
    if _restart(db, subject, session, result['confirmed_at'], at):
        return None
    # A retrieval hint may change the ordering of candidates. It must never
    # be projected as a spoken confirmation or inherited by a later room.
    if result['home'] and result['room'] and not declared_home(db, subject, session, result['speaker'], result):
        result.update(home=None, home_name=None, home_anchor=None)
    if for_recall and not result['home'] and not result['boundary']:
        result['home'] = inferred_session_home(db, subject, session, result['speaker'], at)
    if result['room'] and not available(db, subject, result['room']):
        result.update(room=None, room_anchor=None, room_name=None, conflict='')
    if segment and segment['started'] > result['confirmed_at']:
        view = segments.last_view(db, subject, segment['id'], at)
        owner = view and segments.owner(db, subject, view['input_id'])
        if (owner and owner['room'] and owner['room'] == result['room']
                and not owner['tentative'] and not owner['held']):
            return result
        if not result['home']:
            return None
        result.update(room=None, room_anchor=None, room_name=None, conflict='')
    elif segment:
        statement = db.execute("select target from field_place_statements where input_id=? and subject=?",
                               (result['last_input'], subject)).fetchone()
        if statement and statement['target']:
            owner = segments.owner(db, subject, statement['target'])
            if owner and (owner['held'] or owner.get('tentative') or owner['room'] != result['room']):
                result.update(room=None, room_anchor=None, room_name=None, conflict='')
    return result
