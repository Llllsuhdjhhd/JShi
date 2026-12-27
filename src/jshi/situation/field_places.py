"""Names are evidence about places. They do not identify rooms or prove their contents."""
import json
import re
from time import time
from uuid import uuid4


def initialize(db):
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


def new_unit(db, subject, *, anchor=None, category='空间', parent=None):
    from .field_experience import PLACE_LIMIT
    if db.execute("select count(*) from field_profiles where subject=? and kind='place' and active=1",
                  (subject,)).fetchone()[0] >= PLACE_LIMIT:
        raise ValueError('地点容量已满')
    if parent:
        unit(db, subject, parent)
    return db.execute("""insert into field_profiles(subject,kind,anchor,name,category,parent)
                         values(?,'place',?,'',?,?)""",
                      (subject, anchor or 'unit-' + uuid4().hex, category, parent)).lastrowid


# Keep a self-report local to the visit. A camera pan or a failed image match
# cannot revoke it. A new session does not inherit a current-location claim.
_HOME = re.compile(r'(?:这里|这儿|这边|这间房(?:间)?|这个房间|这|此处|现在)(?:也|就|确实|仍然|还|依然|其实|都|正|，|、| ){0,6}是我(?:们)?家(?:里)?(?=$|[，。！、,.\s]|这|另|的(?:另|一间|小房间|房间|书房|卧室|客厅))')
_OTHER = re.compile(r'另(?:外)?一(?:个|间)(?:小|大)?房间|换了?(?:一)?(?:个|间)房间')
_DENIAL = re.compile(r'(?:这|现在|这里|这儿).{0,5}(?:不是|不在)我(?:们)?家|(?:已|刚|现在).{0,3}(?:离开家|出家门|到外面)')
_ROOM = re.compile(r'(?:这是|这里是|这间是|这间叫|叫作|叫做|也叫|又叫|家(?:里)?的)(?:我的)?(书房|卧室|厨房|客厅|杂物间|储藏室|工作室|小房间)')


def home_statement(words):
    return bool(_HOME.search(words) and not re.search(r'吗|[?？]|照片|视频|假如|如果|他说|她说|不是|不是说', words))


def record_visit(db, subject, session, speaker, name, words, input_id, at):
    if not speaker or speaker.startswith(('scene:', 'input:')) or not input_id or not session:
        return
    visit = db.execute("select * from field_place_visits where subject=? and session=? and speaker=? order by confirmed_at desc,last_input desc limit 1",
                       (subject, session, speaker)).fetchone()
    if visit and (at,input_id) <= (visit['confirmed_at'],visit['last_input']):
        return
    if re.search(r'吗|[?？]|照片|视频|如果|假如|他说|她说|打算|想换|要去|要换', words):
        return
    if visit and visit['home'] is None:
        visit = None
    if _DENIAL.search(words):
        if visit:
            db.execute("insert into field_place_visits values(?,?,?,null,null,?,?,1,'')",
                       (subject, session, speaker, input_id, at))
            db.execute("""update field_facts set active=0 where subject=? and session=? and active=1
                       and kind in ('地点识别','所在与所见','物品与状况','布局与地标') and captured<?""",
                       (subject, session, at))
        return
    other = bool(_OTHER.search(words) and re.search(r'这|它是|现在|换了|已经|来到|到了', words)
                 and not re.search(r'不是|不在|还没|有另', words))
    match = _ROOM.search(words)
    if not home_statement(words) and not (visit and (other or match)):
        return
    anchor = 'home:' + speaker
    existing = db.execute("select id from field_profiles where subject=? and kind='place' and anchor=? and active=1",
                          (subject, anchor)).fetchone()
    home = existing[0] if existing else new_unit(db, subject, anchor=anchor, category='住宅')
    if not existing or home_statement(words):
        label = name if name and not name.startswith(('已确认','本句已确认')) else '说话人'
        bind(db, subject, home, label + '家', [input_id])
    room = visit['room'] if visit else None
    if other or (not room and match):
        previous = room
        room = new_unit(db, subject, category='房间', parent=home)
        bind(db, subject, room, '', [input_id], relation='inside')
        if previous:
            distinguish(db, subject, previous, room, [input_id])
    conflict = ''
    if match:
        old = unit(db, subject, room)
        if not old['name']:
            bind(db, subject, room, match[1], [input_id])
        elif match[1] != old['name'] and match[1] not in json.loads(old['aliases']):
            if re.search('也叫|又叫|别名', words):
                bind(db, subject, room, match[1], [input_id], relation='alias')
            elif re.search('说错|改称|纠正|叫错|不是.{1,6}是', words):
                bind(db, subject, room, match[1], [input_id], relation='correction')
            else:
                conflict = f'这里之前叫{old["name"]}，现在说的{match[1]}是同一间还是另一间？'
    if other:
        # Invalidate only the earlier observation, not its source images or the house.
        db.execute("""update field_facts set active=0 where subject=? and session=? and active=1
            and kind in ('所在与所见','物品与状况','布局与地标') and captured<?""", (subject, session, at))
    db.execute("insert into field_place_visits values(?,?,?,?,?,?,?,?,?)",
               (subject, session, speaker, home, room, input_id, at, int(other), conflict))


def last_boundary(db, subject, session, at):
    return db.execute('''select max(confirmed_at) from field_place_visits
        where subject=? and session=? and boundary=1 and confirmed_at<=?''', (subject, session, at)).fetchone()[0]


def current_visit(db, subject, session, at):
    rows = db.execute("""select v.*,p.name as home_name,r.anchor as room_anchor,r.name as room_name
        from field_place_visits v join field_profiles p on p.id=v.home and p.active=1
        left join field_profiles r on r.id=v.room and r.active=1
        where v.subject=? and v.session=? and v.confirmed_at<=?
        and not exists(select 1 from field_place_visits n where n.subject=v.subject and n.session=v.session
            and n.speaker=v.speaker and n.confirmed_at<=? and
            (n.confirmed_at,n.last_input)>(v.confirmed_at,v.last_input)) limit 2""", (subject, session, at, at)).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None

