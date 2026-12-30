"""Ground a place archive operation in original observations at commit time."""

import json
import re

from . import field_places, field_protocol, place_evidence, place_gallery, place_segments


def projection(db, subject, row):
    """The visit fallback applies only to pre-segment inputs."""
    if row['source'] == '人物':
        return {}
    owner = place_segments.owner(db, subject, row['id'])
    if owner is not None:
        return owner
    return field_places.current_visit(db, subject, row['session'], row['captured']) or {}


def tentative(row, owner):
    """A pre-ledger recognition is still a guess. A later, explicit assignment supersedes it."""
    if owner.get('revision'):
        return owner.get('tentative', False)
    return bool(row['source'] in place_evidence.VISUAL and json.loads(row['meta']).get('recognized_unit'))


def project(meta, owner, source):
    if source == '人物' or owner.get('segment') or owner.get('room_anchor'):
        meta.update(place=owner.get('room_anchor') or '', place_name=owner.get('room_name') or '',
                    recognized_unit='', unit_name='')


def usable(db, subject, row, owner):
    if owner.get('held'):
        return False
    if row['source'] in place_evidence.VISUAL:
        return not place_evidence.withdrawn(db, subject, place_evidence.frame_of(row))
    return True


def entry_valid(db, subject, entry):
    """A mixed entry cannot be partially redacted without a new review."""
    for ident in json.loads(entry['basis']):
        if not place_segments.eligible(db, subject, ident, entry['profile']):
            return False
        row = db.execute("select source,meta from field_inputs where subject=? and id=?",
                         (subject, ident)).fetchone()
        if row and row['source'] in place_evidence.VISUAL:
            owner = place_segments.owner(db, subject, ident) or {}
            frame = place_evidence.frame_of(row)
            if owner.get('held') or tentative(row, owner) or place_evidence.withdrawn(db, subject, frame):
                return False
            if frame:
                status = place_segments.frame_status(db, subject, frame, entry['profile'])
                if status in ('conflict', 'tentative'):
                    return False
                if status == 'legacy' and db.execute("""select 1 from field_place_views v join field_profiles p
                        on p.id=v.profile and p.subject=v.subject and p.active=1
                        where v.subject=? and v.frame=? and v.profile<>? limit 1""",
                        (subject, frame, entry['profile'])).fetchone():
                    return False
    return True


def conflict(db, subject, rows, owners):
    """Only ask about actual disputes. Do not compare unrelated jobs in a page."""
    rooms = {}
    for row in rows:
        if row['source'] not in place_evidence.VISUAL:
            continue
        ident = row['id']
        owner = owners[ident]
        if not usable(db, subject, row, owner):
            continue
        meta = json.loads(row['meta'])
        room = owner.get('room_anchor')
        old = meta.get('recognized_unit') or meta.get('place')
        if room and old and old != room and old != owner.get('home_anchor'):
            place_evidence.queue(db, subject, [ident])
        if not owner.get('segment'):
            room = room or old
        if room and not room.startswith('home:'):
            rooms.setdefault(room, ident)
    if len(rooms) > 1:
        place_evidence.queue(db, subject, list(rooms.values())[:2])


def _frame_owners(db, subject, frame):
    """Only eligible originals can reserve a view. A guess cannot veto new evidence."""
    from .place_view_audit import references
    for row in references(db, subject, same_pixels_as=frame):
        if not row['reasons'] or row['reasons'] == ['conflicting_owners']:
            yield row['profile'], row['frame']


def _assigned_elsewhere(db, subject, frame, profile):
    """A redundant photo omitted from retrieval may still have a confirmed owner."""
    from .place_view_audit import profile_flags
    for copy, other in db.execute("""select distinct f.frame,a.profile from field_frames original
            join field_frames f on f.subject=original.subject and f.hash=original.hash and f.frame<>original.frame
            join field_place_observations o on o.subject=f.subject and o.frame=f.frame
            join field_place_assignments a on a.revision=(select max(revision) from field_place_assignments
                where subject=o.subject and input_id=o.input_id)
            join field_profiles p on p.subject=f.subject and p.id=a.profile and p.active=1 and p.kind='place'
            where original.subject=? and original.frame=? and a.profile is not ?
            and p.category!='住宅' and p.anchor not like 'home:%'
            and not exists(select 1 from field_place_views v where v.subject=f.subject
                           and v.profile=a.profile and v.frame=f.frame)""", (subject, frame, profile)):
        if (place_segments.frame_status(db, subject, copy, other) == 'confirmed'
                and not place_evidence.withdrawn(db, subject, copy)
                and not profile_flags(db, subject).get(other)):
            return True
    return False


def _reservation(db, subject, row, profile):
    frame = place_evidence.frame_of(row)
    if not frame:
        return None
    owners = {other for other, _ in _frame_owners(db, subject, frame)}
    if owners - {profile} or _assigned_elsewhere(db, subject, frame, profile):
        place_evidence.queue(db, subject, [row['id']])
        return 'other'
    return 'same' if profile in owners else None


def duplicate(db, subject, rows, profile):
    """Never transfer the same picture through a second active archive."""
    return any(_reservation(db, subject, row, profile) == 'other' for row in rows)


def arrivals(db, subject, frames, *, session=None):
    """Pixels may arrive after an answer. Never infer an owner from a neighbouring frame."""
    if not frames:
        return
    from . import place_learning
    for ident, captured_in in db.execute("""select input_id,session from field_place_observations where subject=?
            and frame in (select value from json_each(?))""", (subject, json.dumps(list(frames)))):
        owner = place_segments.owner(db, subject, ident)
        if owner['room'] and not owner['tentative']:
            supplement(db, subject, owner['room'], [ident])
            if session == captured_in:
                place_learning.queue_anchor(db, subject, ident)
        elif session == captured_in and not owner['held']:
            place_learning.queue_view(db, subject, ident)


def supplement(db, subject, profile, inputs):
    """A confirmed view can teach a new angle without inventing a text change.

    Resolve the original again under the journal transaction. The caller supplies
    observation ids, never a description, a guessed location or a nearby image.
    """
    from . import place_recall, place_view_audit
    unit = field_places.unit(db, subject, profile)
    if (unit['category'] == '住宅' or unit['anchor'].startswith('home:')
            or place_view_audit.profile_flags(db, subject).get(profile)):
        return
    for ident in inputs:
        row = db.execute("""select i.id,i.source,i.meta,o.frame from field_inputs i
            join field_place_observations o on o.input_id=i.id and o.subject=i.subject
            join field_frames f on f.subject=o.subject and f.frame=o.frame
            where i.subject=? and i.id=?""", (subject, ident)).fetchone()
        if not row or not row['frame'] or row['frame'] != place_evidence.frame_of(row):
            continue
        owner = place_segments.owner(db, subject, ident)
        if (owner['room'] != profile or owner['tentative'] or owner['held']
                or place_segments.frame_status(db, subject, row['frame'], profile) != 'confirmed'
                or _reservation(db, subject, row, profile)):
            continue
        current = [v for v in place_view_audit.references(db, subject, profile=profile)
                   if v['profile'] == profile and not v['reasons']]
        # The text of a previous answer or an inferred place is not a visual cue.
        meta = dict(sample_frame=row['frame'], tracks=json.loads(row['meta']).get('tracks'))
        boxes = place_view_audit.frame_boxes(db, subject, [row['frame']])[row['frame']]
        boxes.update(place_view_audit.track_boxes(meta))
        if not place_gallery.adds_background(db, subject, row['frame'], boxes, current):
            continue
        spare = set()
        if len(current) >= place_gallery.VIEW_LIMIT:
            values = place_recall.vector(place_recall.image(db, subject, row['frame']), side=8)
            if not values:
                continue
            spare = place_gallery.overflow([*current, dict(frame=row['frame'], features=values, boxes=boxes)])
            if row['frame'] in spare:
                continue
        place_recall.remember(db, profile, subject, [
            dict(source=row['source'], meta=json.dumps(meta), text='')])
        place_gallery.shelve(db, subject, profile, spare)


def _existing(db, subject, row, owner):
    if owner.get('room'):
        return True
    if owner.get('segment'):
        # An unassigned view might still belong to the already known room in this
        # segment. Deferral is safe; adjacency alone does not assign it there.
        for ref, in db.execute("""select o.input_id from field_place_observations o
                where o.subject=? and o.segment=? and exists(select 1 from field_place_assignments a
                    where a.subject=o.subject and a.input_id=o.input_id)""", (subject, owner['segment'])):
            if place_segments.owner(db, subject, ref)['room']:
                return True
    return any(place_segments.eligible(db, subject, row['id'], pid)
               for pid, in db.execute("""select e.profile from field_experiences e
                   join field_profiles p on p.id=e.profile and p.active=1
                   where p.subject=? and p.kind='place' and e.active=1 and p.category!='住宅'
                   and ? in (select value from json_each(e.basis))""", (subject, row['id'])))


# Enforce the coarse distinction between a place noun and an object, position,
# proper name or sentence. A concept is a type, never a primary display label.
_NOUN = re.compile(r'[一-鿿]{0,12}(?:房间|房|厅|间|室|馆|店|场|区|层|楼|院|所|站|园|廊|车厢|'
                   r'过道|走道|通道|阳台|露台|平台|庭院|门厅|餐厅|超市|商铺|车库|商厦|广场|校园|公寓|住宅|大厅|仓库)')
_LOCAL = re.compile(r'^(?:空间|某间|地点|场所|区域)$|这里|旁边|附近|角落|局部|一角|近景|特写|待定|未知|不明|疑似|可能|'
                    r'水池旁|门框边|(?:旁|边|侧|前|后)(?:区|区域|房间)$|(?:的|有|带|像|称为|叫做)')
_BOUNDARY = re.compile(r'入口|出口|出入口|门|墙|窗|隔断|围合|围墙|隔墙|围栏|通道|楼梯')
_FIXTURE = re.compile(r'门|墙|窗|入口|出口|隔断|围栏|通道|楼梯|扶梯|柱|梁|台面|操作台|'
                      r'灶台|水池|水槽|洗手台|柜|架|壁炉|天花板|吊顶|地板|书桌|长桌|卡座|吧台|展台|货台')
_RELATION = re.compile(r'左|右|上方|下方|之间|两侧|对面|正对|斜对|靠|旁|连通|通往|尽头|沿|拐角|并排|围合|相邻|隔开|分隔')
_ACTIVITY = re.compile(r'阅读|读书|看书|游戏|玩耍|做饭|烹饪|洗菜|切菜|备餐|用餐|吃饭|工作|办公|'
                       r'操作|运动|健身|练习|绘画|画画|活动|学习|上课|排队|结账|休息|购物|洗漱|清洗')
_DOUBT = re.compile(r'吗|[?？]|可能|好像|像是|如果|假如|不是|打算|等会|要去|他说|她说|照片|录像|视频|刚才|以前|之前')


def specific_room_concept(db, subject, concept):
    """A type hint must pass the same noun and person checks as an archive entry."""
    return bool(concept and concept not in field_places._GENERIC_ROOM_CATEGORIES
                and concept not in ('住宅', '室内', '室外', '未命名房间')
                and _NOUN.fullmatch(concept) and not _LOCAL.search(concept)
                and not field_places.suspect(concept, '', field_places.person_names(db, subject)))


def _direct(words, concept):
    return (not _DOUBT.search(words) and
            re.search(r'(?:这[里儿边]?|这间|这片|这个|这块|此处|现在).{0,5}(?:是|叫|称为|作为|到了|在).{0,12}'
                      + re.escape(concept), words))


def supports(profile, visuals, owners):
    """An L code from another segment cannot fill in a missing room.

    Older inputs can already carry the explicit external location key. Only
    retain that compatibility path for a place named in the original source.
    """
    if not profile['id']:
        name = profile['name']
        return bool(_NOUN.fullmatch(name) and not _LOCAL.search(name)
                    and any(not owners[r['id']].get('segment') and name in original_text(r)
                            and json.loads(r['meta']).get('place') == profile['anchor'] for r in visuals))
    # Grouping two citations in a request does not place the second one
    # in the first one's room, even if the camera never disconnected.
    for row in visuals:
        owner = owners[row['id']]
        if tentative(row, owner) or owner.get('segment') and owner.get('room') != profile['id']:
            return False
    return True


def original_text(row):
    meta = json.loads(row['meta'])
    if row['source'] == '固定场景':
        return place_segments.fixed_seen(row['text'], meta)
    if row['source'] == '慢看' and not meta.get('visual_correction'):
        # The journal already split room and person text. The camera-wide
        # description can still contain a corrected detail about a person.
        return row['text']
    return meta.get('原描述') or ('' if meta.get('visual_correction') else row['text'])


def _same_visit(left, right, owners):
    a, b = owners[left['id']].get('segment'), owners[right['id']].get('segment')
    if a and b:
        return a == b
    return left['session'] == right['session'] and abs(left['captured'] - right['captured']) <= 45


def _repeated_area(db, subject, rows, owners):
    visits = []
    for row in rows:
        text = original_text(row)
        activity = set(_ACTIVITY.findall(text))
        landmarks = set(_FIXTURE.findall(text))
        if not activity or not landmarks or not _RELATION.search(text):
            continue
        frame = place_evidence.frame_of(row)
        digest = db.execute('select hash from field_frames where subject=? and frame=?',
                            (subject, frame)).fetchone()
        source = digest[0] if digest else frame
        for old, old_activity, old_landmarks, old_source in visits:
            distinct = (old['session'] != row['session'] or
                        (owners[old['id']].get('segment') and owners[row['id']].get('segment')
                         and not _same_visit(old, row, owners)))
            if (distinct and activity & old_activity and landmarks & old_landmarks
                    and (not source or source != old_source)):
                return True
        visits.append((row, activity, landmarks, source))
    return False


def require_content(action, visuals):
    """Check every proposed entry, including second entries for an accepted new unit."""
    seen = ''.join(original_text(r) for r in visuals if r['source'] in ('慢看', '固定场景'))
    for clause in re.split(r'[。；，、,]', action['内容']):
        if len(clause) >= 3 and not any(clause[i:i+2] in seen for i in range(len(clause)-1)):
            raise ValueError('拟归档内容缺少原始观察支持')


def admit(db, subject, action, rows, owners, names):
    """Check what the cited sources can establish, independently of model wording."""
    concept, reason = action['场所概念词'].strip(), action['单列理由']
    if (reason not in field_protocol.PLACE_REASONS or not _NOUN.fullmatch(concept)
            or _LOCAL.search(concept) or field_places.suspect(concept, '', names)):
        raise ValueError('需要有效的场所概念词和单列理由')
    visuals = [r for r in rows if r['source'] in place_evidence.VISUAL]
    observations = [r for r in visuals if r['source'] in ('慢看', '固定场景') and original_text(r).strip()]
    if not observations:
        raise ValueError('新空间缺少独立视觉观察')
    if any(_existing(db, subject, row, owners[row['id']]) for row in visuals):
        raise ValueError('观察或同段已有具体归属，需先排除重复')
    homes = {owners[r['id']].get('home') for r in visuals}
    if len(homes) != 1:
        raise ValueError('不同上级或归属待核的观察不能共同建档')
    if reason != '多次独立活动功能区' and not all(_same_visit(visuals[0], r, owners) for r in visuals):
        raise ValueError('不能混引不同观察段建档')
    seen = ''.join(original_text(r) for r in observations)
    if not _FIXTURE.search(seen):
        raise ValueError('缺少可复认的固定结构')
    has_direct_user = any(r['source'] == '交谈陈述' and _direct(r['text'], concept)
                          and _same_visit(visuals[0], r, owners) for r in rows)
    if reason == '独立围合空间':
        if not (_BOUNDARY.search(seen) and len(set(_FIXTURE.findall(seen)) - {'墙'}) >= 2 and _RELATION.search(seen)):
            raise ValueError('独立围合空间缺少边界与布局依据')
        if not has_direct_user:
            from . import place_view_audit
            obs_frames = [f for obs in observations if (f := place_evidence.frame_of(obs))]
            if obs_frames:
                fboxes = place_view_audit.frame_boxes(db, subject, obs_frames)
                dominant = True
                for obs in observations:
                    f = place_evidence.frame_of(obs)
                    boxes = (fboxes.get(f, set()) if f else set()) | place_view_audit.track_boxes(json.loads(obs['meta']))
                    max_area = max(((r - l) * (b - t) for l, t, r, b in boxes), default=0.0)
                    if max_area < 0.35:
                        dominant = False
                        break
                if dominant:
                    raise ValueError('人物近景遮挡过多，不足以在无指认时单独建地点档')
            if concept in ('门厅', '玄关', '走廊', '过道', '通道'):
                distinct_fixtures = set(_FIXTURE.findall(seen)) - {'门', '墙', '入口', '出口', '通道', '天花板', '吊顶', '地板'}
                if not distinct_fixtures:
                    raise ValueError('仅凭门框或通道局部不足以在无指认时单列门厅或走廊')
            # A room seen through an open doorway or reflected in a mirror is an
            # adjacent sightline, not evidence that the camera occupies it.
            stripped = re.sub(
                r'(?:门后|门外|门内|门框(?:内|后|外)|透过[^，。；\n]{0,6}门|远处|镜中|镜面(?:反射|映出))[^，。；\n]*',
                '',
                seen,
            )
            concept_terms = [
                group for group in (
                    ('卫浴', '浴室', '卫生间', '洗手间', '洗手台', '盥洗'),
                    ('走廊', '过道', '通道'),
                    ('厨房',),
                    ('阳台', '露台'),
                )
                if any(term in concept for term in group)
            ]
            for group in concept_terms:
                if any(term in seen for term in group) and not any(term in stripped for term in group):
                    raise ValueError('透过门框或镜面望见的相邻区域不能单列为当前所在地')
    elif reason == '多次独立活动功能区':
        if not _repeated_area(db, subject, observations, owners):
            raise ValueError('缺少不同次活动的独立依据')
    elif not has_direct_user:
        raise ValueError('缺少指向本处的用户原话')
    # Refuse to create a text-only shell profile without an original in field_pixels.
    has_original = False
    for obs in observations:
        frame = place_evidence.frame_of(obs)
        if frame and not place_evidence.withdrawn(db, subject, frame):
            if db.execute(
                'select 1 from field_frames f join field_pixels p on p.hash=f.hash where f.subject=? and f.frame=?',
                (subject, frame),
            ).fetchone():
                has_original = True
                break
    if not has_original:
        raise ValueError('新空间缺少可核验的原图')
    return concept, homes.pop()
