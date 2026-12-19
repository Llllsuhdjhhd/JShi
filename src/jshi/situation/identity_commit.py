"""Apply a model's identity decision. The model decides; these checks only reject contradictions."""
import json
from time import time

from jshi.recognition.profile import ObjectProfile, new_object_id

from .field_journal import pack, statement_speaker


def _loads(raw, default):
    try:
        value = json.loads(raw or '')
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _target_id(decision, codes):
    chosen = decision.get('档案') or ''
    if chosen in ('', '新', '无'):
        return ''
    return (codes.get('profiles') or {}).get(chosen, '')


def guard(claim, decision, codes):
    """Raise ValueError when the decision contradicts evidence the program already has."""
    evidence = _loads(claim.get('evidence'), {})
    speaker = statement_speaker(evidence)
    # An identified introducer is not necessarily a voiceprint match.
    recognized = (speaker if evidence.get('speaker_status') == 'recognized'
                  and claim.get('kind') == 'person' and claim.get('source') == '自述' else '')
    choice = decision.get('决定')
    target = _target_id(decision, codes)
    if choice in ('新建', '对应已有'):
        from .field_experience import OWNER_MARKERS, is_generic_or_person_place
        spelling = (decision.get('写法') or claim.get('name') or '').strip()
        if not spelling or spelling in OWNER_MARKERS:
            raise ValueError('缺少可用称呼。')
        if claim.get('kind') == 'place' and is_generic_or_person_place(spelling):
            raise ValueError('地点命名缺少具体场所依据。')
        if claim.get('kind') == 'person' and claim.get('source') == '他人介绍' and speaker:
            if target == speaker and choice == '对应已有':
                raise ValueError('介绍者与被介绍者不能指向同一人。')
        scope = codes.get('scope', {}).get(claim.get('code'))
        if scope is not None:
            refs = [*(decision.get('绑定面孔') or []), *(decision.get('并入') or []), decision.get('上级')]
            if choice == '对应已有':
                refs.append(decision.get('档案'))
            if any(ref not in (None, '', '无', '新') and ref not in scope for ref in refs):
                raise ValueError('引用了其他命名申请的候选。')
    if recognized and choice == '新建':
        raise ValueError(f'声纹已对上已有档案，不能新建。')
    if recognized and choice == '对应已有' and target and target != recognized:
        raise ValueError('声纹已对上的档案与决定对应的档案不是同一个。')
    if choice == '新建' and (evidence.get('name_candidates') or claim.get('candidates')) and not (decision.get('理由') or '').strip():
        raise ValueError('名字与已有档案读音相近，新建需要说明为什么不是同一人。')
    owner = target
    for face in decision.get('绑定面孔') or []:
        if face in ('', '无'):
            continue
        info = (codes.get('faces') or {}).get(face) or {}
        bound = info.get('object_id') or ''
        if bound and owner and bound != owner:
            raise ValueError(f'面孔{face}已归属他人，不能改绑。')
        if bound and not owner and choice == '新建':
            raise ValueError(f'面孔{face}已归属他人，不能绑到新建档案。')
    if claim.get('kind') == 'place' and decision.get('上级') not in (None, '', '无', '新'):
        parent = decision['上级']
        if parent == decision.get('档案'):
            raise ValueError('地点不能挂到自己下面。')
    return True


def _mark(db, claim_id, *, status, decision, result='', error='', attempts=None):
    db.execute(
        '''update field_identity_claims set status=?, decision=?, result=?, last_error=?,
           attempts=coalesce(?, attempts), updated=? where id=?''',
        (status, pack(decision), pack(result) if not isinstance(result, str) else result,
         error, attempts, time(), claim_id),
    )


def _promote(repo, profile, claim):
    if profile is None or profile.status == 'confirmed':
        return False
    has_proof = any(c.kind in ('voiceprint', 'face') for c in profile.carriers)
    if has_proof and claim.get('source') in ('自述', '他人介绍'):
        repo.update_status(profile.object_id, 'confirmed')
        return True
    return False


def apply(db, repo, decisions, claims, codes, *, bind_face=None, acquaintance=None, subject=''):
    """Execute accepted decisions. A guard failure is recorded on that claim and does not raise out."""
    by_code = {c['code']: c for c in claims}
    done = {}
    for code, decision in decisions.items():
        claim = by_code.get(code)
        if not claim or not isinstance(decision, dict):
            continue
        try:
            guard(claim, decision, codes)
        except ValueError as exc:
            _mark(db, claim['id'], status='pending', decision=decision, error=str(exc),
                  attempts=(claim.get('attempts') or 0) + 1)
            done[code] = {'status': 'rejected', 'error': str(exc)}
            continue
        choice = decision.get('决定')
        if choice == '暂缓':
            attempts = (claim.get('attempts') or 0) + 1
            note = decision.get('理由') or '暂缓'
            if attempts >= 3:
                note = note + '。已暂缓三次，需要向用户问清。'
            _mark(db, claim['id'], status='pending', decision=decision, error=note, attempts=attempts)
            done[code] = {'status': 'pending'}
            continue
        if choice == '不建档':
            _mark(db, claim['id'], status='declined', decision=decision, error=decision.get('理由') or '')
            done[code] = {'status': 'declined'}
            continue
        try:
            if claim.get('kind') == 'person':
                result = _apply_person(db, repo, claim, decision, codes, bind_face=bind_face,
                                        acquaintance=acquaintance, subject=subject)
            else:
                result = _apply_place(db, claim, decision, codes)
        except ValueError as exc:
            _mark(db, claim['id'], status='pending', decision=decision, error=str(exc),
                  attempts=(claim.get('attempts') or 0) + 1)
            done[code] = {'status': 'rejected', 'error': str(exc)}
            continue
        _mark(db, claim['id'], status='decided', decision=decision, result=result)
        done[code] = result
    return done


def _apply_person(db, repo, claim, decision, codes, *, bind_face, acquaintance, subject):
    spelling = (decision.get('写法') or claim.get('name') or '').strip()
    if decision.get('决定') == '新建':
        profile = repo.create(ObjectProfile(
            object_id=new_object_id(), label=spelling or claim['name'], source='field_identity', status='provisional',
        ))
        object_id = profile.object_id
    else:
        object_id = _target_id(decision, codes)
        if not object_id:
            raise ValueError('对应已有缺少档案代号。')
        profile = repo.get(object_id)
        if profile and spelling and spelling != profile.label and spelling not in profile.aliases:
            repo.add_alias(object_id, spelling)
            profile = repo.get(object_id)
    if acquaintance is not None and spelling and claim.get('session'):
        acquaintance.record_name_claim(
            subject or claim['subject'], claim['session'], f"field-identity-{claim['id']}",
            profile.label if profile else spelling, spelling, 'field_identity',
            person=object_id, certainty='possible',
        )
    bound = []
    for face in decision.get('绑定面孔') or []:
        info = (codes.get('faces') or {}).get(face) or {}
        if not info.get('face') or not info.get('frame') or bind_face is None:
            continue
        bind_face(claim['subject'], info['frame'], info['face'], object_id)
        bound.append(face)
    promoted = False
    if bound or (profile and any(c.kind == 'voiceprint' for c in profile.carriers)):
        if claim.get('source') in ('自述', '他人介绍'):
            repo.update_status(object_id, 'confirmed')
            promoted = True
    return {'object_id': object_id, '绑定面孔': bound, '已确认': promoted}


def _apply_place(db, claim, decision, codes):
    places = codes.get('places') or {}
    if decision.get('决定') == '新建':
        anchor = 'unit-' + new_object_id()
        name = (decision.get('写法') or claim.get('name') or '').strip()
        row = db.execute(
            '''insert into field_profiles(subject,kind,anchor,name,category,relation,aliases,active)
               values(?,?,?,?,?,?,?,1)''',
            (claim['subject'], 'place', anchor, name, '场所', '', '[]'),
        )
        profile_id = row.lastrowid
    else:
        chosen = places.get(decision.get('档案')) or {}
        profile_id = chosen.get('id')
        if not profile_id:
            raise ValueError('对应已有的地点单元不存在。')
        current = db.execute('select name, aliases from field_profiles where id=?', (profile_id,)).fetchone()
        aliases = _loads(current['aliases'], [])
        old = current['name']
        name = (decision.get('写法') or claim.get('name') or old).strip()
        if old and old != name and old not in aliases:
            aliases.append(old)
        db.execute('update field_profiles set name=?, aliases=? where id=?', (name, pack(aliases), profile_id))
    for code in decision.get('并入') or []:
        child = places.get(code) or {}
        if child.get('id') and child['id'] != profile_id:
            db.execute('update field_profiles set parent=? where id=?', (profile_id, child['id']))
    parent_code = decision.get('上级') or ''
    if parent_code not in ('', '无', '新'):
        parent = places.get(parent_code) or {}
        if parent.get('id'):
            db.execute('update field_profiles set parent=? where id=?', (parent['id'], profile_id))
    return {'profile_id': profile_id}


def cleanup_suggestions(db, repo):
    """Read-only list. Nothing here is applied until the user confirms."""
    suggestions = []
    profiles = list(repo.list()) if repo is not None else []
    lux = next((p for p in profiles if p.label == 'lux' and p.status == 'confirmed'), None)
    luxing = next((p for p in profiles if p.label == '陆兴'), None)
    if lux and luxing and lux.object_id != luxing.object_id:
        suggestions.append({'动作': '合并', '保留': lux.object_id, '停用': luxing.object_id, '别名': '陆兴'})
    luguang = next((p for p in profiles if p.label == 'luguang'), None)
    if luguang and '陆广' not in luguang.aliases:
        suggestions.append({'动作': '加别名', '档案': luguang.object_id, '别名': '陆广'})
    for row in db.execute("select id, name, category from field_profiles where kind='place' and active=1"):
        if row['name'] in ('lux',) or (row['category'] or '') in ('人物', '人物档案'):
            suggestions.append({'动作': '停用地点', '档案': row['id'], '名称': row['name']})
    return suggestions
