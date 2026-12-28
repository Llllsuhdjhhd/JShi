"""Apply a model's identity decision. The model decides; these checks only reject contradictions."""
import json
from time import time

from jshi.recognition.profile import ObjectProfile, ObjectProfileRepository, new_object_id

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
    # An identified introducer is not necessarily a confirmed/voiceprint match.
    recognized = (speaker if evidence.get('speaker_status') in ('recognized', 'confirmed')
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


def apply(db, repo, decisions, claims, codes, *, bind_face=None, acquaintance=None, subject='', deferred_writes=None):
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
            note = decision.get('理由') or '暂缓'
            _mark(db, claim['id'], status='pending', decision=decision, error=note, attempts=1)
            done[code] = {'status': 'pending'}
            continue
        if choice == '不建档':
            _mark(db, claim['id'], status='declined', decision=decision, error=decision.get('理由') or '')
            done[code] = {'status': 'declined'}
            continue
        checkpoint = len(deferred_writes) if deferred_writes is not None else 0
        db.execute('savepoint apply_identity')
        try:
            if claim.get('kind') == 'person':
                result = _apply_person(db, repo, claim, decision, codes, bind_face=bind_face,
                                        acquaintance=acquaintance, subject=subject,
                                        deferred_writes=deferred_writes)
            else:
                result = _apply_place(db, claim, decision, codes)
        except BaseException as exc:
            db.execute('rollback to apply_identity')
            if deferred_writes is not None:
                del deferred_writes[checkpoint:]
            if not isinstance(exc, ValueError):
                raise
            _mark(db, claim['id'], status='pending', decision=decision, error=str(exc),
                  attempts=(claim.get('attempts') or 0) + 1)
            done[code] = {'status': 'rejected', 'error': str(exc)}
            continue
        finally:
            db.execute('release apply_identity')
        _mark(db, claim['id'], status='decided', decision=decision, result=result)
        done[code] = result
    return done


def _apply_person(db, repo, claim, decision, codes, *, bind_face, acquaintance, subject, deferred_writes=None):
    spelling = (decision.get('写法') or claim.get('name') or '').strip()
    similar_to_verified = ''
    if decision.get('决定') == '新建':
        pending = ObjectProfile(
            object_id=new_object_id(), label=spelling or claim['name'], source='field_identity', status='provisional',
        )
        profile = (repo.create(pending, transaction=db) if isinstance(repo, ObjectProfileRepository)
                   else repo.create(pending))
        object_id = profile.object_id
    else:
        object_id = _target_id(decision, codes)
        if not object_id:
            raise ValueError('对应已有缺少档案代号。')
        profile = repo.get(object_id)
        # Do not solidify an ASR homophone (e.g. "陆兴" vs verified "陆信") as
        # a confirmed alias on an existing person; route it to spelling review.
        if (profile and spelling and claim.get('source') == '自述'
                and acquaintance is not None and spelling != profile.label and spelling not in profile.aliases):
            ctx = acquaintance.context(subject or claim['subject'], object_id)
            verified = (ctx.get('confirmed_name_spelling') or '').strip()
            if verified and spelling != verified:
                from jshi.recognition.name_sound import similar_spoken_name
                if similar_spoken_name(verified, spelling):
                    similar_to_verified = verified
        if (profile and spelling and not similar_to_verified
                and spelling != profile.label and spelling not in profile.aliases):
            if deferred_writes is not None:
                deferred_writes.append(lambda oid=object_id, sp=spelling: repo.add_alias(oid, sp))
            else:
                repo.add_alias(object_id, spelling)
                profile = repo.get(object_id)
    raw_claim_name = (claim.get('name') or '').strip()
    if acquaintance is not None and spelling and raw_claim_name and claim.get('session'):
        recorded_name = spelling if similar_to_verified else (profile.label if profile else spelling)
        claim_args = (
            subject or claim['subject'], claim['session'], f"field-identity-{claim['id']}",
            recorded_name, raw_claim_name, 'field_identity',
        )
        claim_kwargs = {'person': object_id, 'certainty': 'possible'}
        if deferred_writes is not None:
            deferred_writes.append(lambda a=claim_args, kw=claim_kwargs: acquaintance.record_name_claim(*a, **kw))
        else:
            acquaintance.record_name_claim(*claim_args, **claim_kwargs)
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
            if deferred_writes is not None:
                deferred_writes.append(lambda oid=object_id: repo.update_status(oid, 'confirmed'))
            else:
                repo.update_status(object_id, 'confirmed')
            promoted = True
    return {'object_id': object_id, '绑定面孔': bound, '已确认': promoted}


def _apply_place(db, claim, decision, codes):
    from . import field_places as units
    places = codes.get('places') or {}
    subject = claim['subject']
    evidence = _loads(claim.get('evidence'), {}) or {'claim': claim['id']}
    name = (decision.get('写法') or claim.get('name') or '').strip()
    db.execute('savepoint naming')
    try:
        if decision.get('决定') == '新建':
            profile_id = units.new_unit(db, subject, category='场所')
        else:
            profile_id = (places.get(decision.get('档案')) or {}).get('id')
        parent = decision.get('上级')
        parent_id = None
        if parent not in ('', None, '无', '新'):
            parent_id = units.unit(db, subject, (places.get(parent) or {}).get('id'))['id']
        relation = {'别名': 'alias', '外号': 'alias', '纠正': 'correction'}.get(claim.get('name_kind'), 'name')
        units.bind(db, subject, profile_id, name, evidence, parent=parent_id,
                   relation=relation, source=claim['source'])
        for code in decision.get('并入') or []:
            child = (places.get(code) or {}).get('id')
            units.bind(db, subject, child, '', evidence, parent=profile_id, relation='inside')
    except Exception:
        db.execute('rollback to naming')
        raise
    finally:
        db.execute('release naming')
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
