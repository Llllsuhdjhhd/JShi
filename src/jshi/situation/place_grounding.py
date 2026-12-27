"""Ground model-selected place referents in the field journal, outside the speech path."""

from dataclasses import dataclass
import json

from . import field_journal as journal, field_places as places, place_dialogue, place_evidence, place_segments as segments
from .place_read import independent_view


POINTING = (
    '【地点指认】先按新材料中有发言归属的每个E号，判断对方是否正在告诉你一处实际地点是什么。'
    '这是听懂对方的说明，无须先靠画面猜中地点。即使后续环境操作选不写，这一步也要填。'
    '先排除没有介绍地方的句子。“这个屋子有点暗”“这房间见过没”“带你去看其他地方”都是无指认，不能把指示词后提到的房间当成一次命名或确认。'
    '普通问话、打算、假设、介绍物件或描述房间整洁程度填{"指向":"无指认"}，只提到别处而没指认画面填{"指向":"仅提及"}。'
    '介绍正在展示的地方选眼前，不必在较早单图找相似物。直接回答所附已播地点问题选回答已播问题。'
    '先前看过的地方叫什么、移过镜头前那里是哪，均选回指，尤其是眼前取景为无时。同一观察段多图可选证据最全的一张；参照词只列原话和该图文字一字不差共有的具体特征，'
    '近义但用字不同的词不要列。较早单图不代表现在。确实指认了地方但无法判断所指时才选待核。'
    '原话逐字摘录完整断言，保留否定和指向；口语停顿、语气词和句末追问不取消前面明确的说明。'
    '无画面只确认家或离家选口述住宅。住宅明确是说话人的家填本人家，未说且在继续参观填沿用，明确否认或离开选离开或否认。'
    '关系仅住宅只用于没介绍房间的家；本处是介绍当前地点，明确说另一个或接着展示不同地方一律选另一处（包括房间和相邻通道），同一处须明确承接旧地点；'
    '用户明确纠正某区域不算独立房间（如“洗手台在过道边上，这不算一个房间”）时选非独立房间，场所名词填被否定的区域词（如洗手台/卫浴区），称呼留空、称呼作用无。'
    '场所名词摘录能独立指认的地方，人、墙和家具不算。泛称或大小特征都不是名字，称呼留空、称呼作用无；功能名、特定描述可以是名称，别名和更正须明确。'
    '例如回答已播问题“这算我家的一间屋子呢”填'
    '{"指向":"回答已播问题","原话":"这算我家的一间屋子呢","回指图":"无","参照词":[],"住宅":"本人家","关系":"本处","场所名词":"屋子","称呼":"","称呼作用":"无"}。'
    '带看时“接下来这儿是厨房，边上有锅”填'
    '{"指向":"眼前","原话":"接下来这儿是厨房，边上有锅","回指图":"无","参照词":[],"住宅":"沿用","关系":"另一处","场所名词":"厨房","称呼":"厨房","称呼作用":"名称"}。'
    '“刚才有鱼缸的那边是餐厅”若景2有鱼缸，填'
    '{"指向":"回指","原话":"刚才有鱼缸的那边是餐厅","回指图":"景2","参照词":["鱼缸"],"住宅":"沿用","关系":"另一处","场所名词":"餐厅","称呼":"餐厅","称呼作用":"名称"}。'
)


@dataclass
class Context:
    speakers: dict
    views: dict

    def describe(self, evidence, latest):
        for key, state in self.speakers.items():
            if q := state['question']:
                evidence[key]['已播地点问题'] = q['words']
                if q['prefix']:
                    evidence[key]['同人紧邻短答'] = q['prefix']
            if prior := state.get('prior'):
                evidence[key]['同人上次指认（不证明仍在）'] = prior
            evidence[key]['眼前取景'] = '有' if state['current'] else '无'
        segments = {}
        return {code: {'观察段': segments.setdefault(view['segment'], f'段{len(segments) + 1}'),
                       '距批末秒': round(latest - view['captured'], 1),
                       '原图所见': view['text']} for code, view in self.views.items()}


def _pending(db, row, speaker, segment):
    meta = json.loads(row['meta'])
    q = place_dialogue.pending(db, row['subject'], row['session'], segment, row['captured'], speaker, row['id'])
    return q if q and q['question'] == meta.get('place_receipt') else None


def prepare(db, subject, session, batch):
    speakers = {}
    for key, row in batch.items():
        if row['source'] != '交谈陈述' or not journal.speaker_words(row):
            continue
        meta = json.loads(row['meta'])
        speaker = journal.statement_speaker(meta)
        provisional_speaker = False
        if not speaker or speaker.startswith(('scene:', 'input:')) or not meta.get('speaker_words'):
            # During a single-person walkthrough (e.g. lights turned off), carry
            # forward the lone recently confirmed speaker within 45s and let the
            # model decide whether the utterance grounds a place.
            if meta.get('speaker_words') and meta.get('speaker_status') != 'rejected' and not meta.get('conflicts'):
                recent_owners = set()
                for (rmeta,) in db.execute(
                    """select meta from field_inputs
                       where subject=? and session=? and source='交谈陈述'
                         and captured between ? and ? and id<>?
                       order by captured desc limit 24""",
                    (subject, session, row['captured'] - 45.0, row['captured'], row['id']),
                ):
                    try:
                        parsed = json.loads(rmeta or '{}')
                    except (TypeError, ValueError):
                        continue
                    if parsed.get('conflicts'):
                        recent_owners.clear()
                        break
                    for oid in (parsed.get('owners') or {}):
                        if oid and not oid.startswith(('scene:', 'input:')):
                            recent_owners.add(oid)
                if len(recent_owners) == 1:
                    speaker = next(iter(recent_owners))
                    provisional_speaker = True
        if not speaker or speaker.startswith(('scene:', 'input:')) or not meta.get('speaker_words'):
            continue
        at = row['captured']
        segment = segments.active(db, subject, session, at)
        question = _pending(db, row, speaker, segment)
        current = segment and segments.last_view(db, subject, segment['id'], at)
        if current and at - current['captured'] > 12:
            current = None
        prior = db.execute("""select v.home, r.name, r.category from field_place_visits v
            left join field_profiles r on r.id=v.room and r.subject=v.subject and r.active=1
            where v.subject=? and v.session=? and v.speaker=? and v.confirmed_at<=?
            order by confirmed_at desc,last_input desc limit 1""", (subject,session,speaker,at)).fetchone()
        description = {}
        if prior and not (segment and segment['reason'] == '采集重启'):
            if prior['home']:
                description['住宅'] = '本人家'
            if prior['category']:
                description['地点'] = prior['name'] or prior['category']
        speakers[key] = dict(speaker=speaker, question=question, current=current, at=at, prior=description,
                             provisional_speaker=provisional_speaker,
                             state=current and place_dialogue._target_state(db, subject, current['input_id']))
    if not speakers:
        return None
    # Only independent captions can identify a past frame. Exclude composite
    # descriptions even if their last-frame citation happens to be unique.
    latest = max(batch[key]['captured'] for key in speakers)
    views = {}
    seen = set()
    for r in db.execute("""select o.*, i.meta from field_place_observations o
            join field_inputs i on i.id=o.input_id and i.subject=o.subject
            where o.subject=? and o.session=? and o.captured between ? and ?
              and json_extract(i.meta,'$.independent_view')=1 and o.original<>''
            order by o.captured desc, o.source='慢看' desc limit 100""",
            (subject, session, latest-120, latest)):
        if (not independent_view(r['source'], r['frame'], json.loads(r['meta']))
                or place_evidence.withdrawn(db, subject, r['frame'])):
            continue
        state = place_dialogue._target_state(db, subject, r['input_id'])
        if not state or not state[2] or state[2] in seen:
            continue
        seen.add(state[2])
        views[f'景{len(views)+1}'] = dict(ident=r['input_id'], state=state, captured=r['captured'],
                                       text=r['original'][:80], segment=r['segment'], frame=r['frame'])
        if len(views) >= 16:
            break
    return Context(speakers, views)


def _confirmed_terms(claim, caption):
    """Verify only the features and original selected by the model.

    A long visual label may include a modifier absent from speech. Require
    a literal common span of at least two characters in all three sources.
    Never search for a different frame on a failed match.
    """
    words = claim['原话']
    confirmed = []
    for term in claim['参照词']:
        term = term.strip()
        match = next((term[i:i+n] for n in range(len(term), 1, -1)
                      for i in range(len(term)-n+1)
                      if term[i:i+n] in words and term[i:i+n] in caption), None)
        if match and match not in confirmed and match not in (claim['场所名词'], claim['称呼']):
            confirmed.append(match)
    return confirmed


def _past(db, subject, session, row, ctx, claim, visit, speaker, name):
    """A retrospective label belongs to its original. Never set the current visit."""
    ref = ctx.views.get(claim['回指图'])
    terms = ref and _confirmed_terms(claim, ref['text'])
    at, ident = row['captured'], row['id']
    if (not ref or not terms or not 0 < at - ref['captured'] <= 120
            or place_evidence.withdrawn(db, subject, ref['frame'])
            or place_dialogue._target_state(db, subject, ref['ident']) != ref['state']):
        raise ValueError('回指缺少有效原图或共同参照')
    hits = [v for v in ctx.views.values() if v['captured'] < at and all(t in v['text'] for t in terms)]
    if (len({v['segment'] for v in hits}) > 1 or
            any(place_dialogue._target_state(db, subject, v['ident']) != v['state'] for v in hits)):
        raise ValueError('多个观察段有相同参照或归属已变')
    owner = segments.owner(db, subject, ref['ident'])
    home = (places.household(db, subject, speaker, name, ident) if claim['住宅'] == '本人家'
            else visit['home'] if visit and claim['住宅'] == '沿用' else None)
    room = owner['room'] if not owner['tentative'] else None
    if (owner['held'] or owner['home'] and owner['home'] != home or claim['关系'] == '仅住宅'
            or claim['住宅'] == '离开或否认'):
        raise ValueError('回指原图归属待核')
    from .place_gallery import inspectable
    if not inspectable(db, subject, ref['frame']):
        raise ValueError('这张原图缺少可分辨的背景')
    label = claim['称呼'].strip()
    if not room:
        if claim['关系'] == '同一处' or not claim['场所名词'] or claim['称呼作用'] not in ('名称', '无'):
            raise ValueError('回指对象不明确')
        if label and db.execute("""select 1 from field_profiles where subject=? and kind='place' and active=1
                and (name=? or ? in (select value from json_each(aliases)))""",
                (subject, label, label)).fetchone():
            raise ValueError('同名地点需先核对原图')
        room = places.new_unit(db, subject, category=claim['场所名词'])
        if visit and visit['room'] and claim['关系'] == '另一处':
            places.distinguish(db, subject, visit['room'], room, [ident])
    profile = places.unit(db, subject, room)
    if home and not profile['parent']:
        places.bind(db, subject, room, '', [ident], parent=home, relation='inside')
    if label and label != profile['name'] and label not in json.loads(profile['aliases']):
        if profile['name'] and claim['称呼作用'] == '名称':
            raise ValueError('旧称呼与回指不一致')
        relation = {'别名':'alias', '更正':'correction'}.get(claim['称呼作用'], 'name')
        places.bind(db, subject, room, label, [ident], relation=relation)
    target = ref['ident']
    segments.attach(db, subject, [target], room, basis=[target, ident], reason='现场自述')
    db.execute('insert into field_place_statements values(?,?,?,?,?,?)',
               (ident, subject, ref['segment'], target, journal.speaker_words(row), int(claim['关系']=='另一处')))
    place_evidence.confirmed(db, subject, target, ident)
    return target


def _apply(db, subject, session, row, ctx, claim, committed):
    key = claim['发言']
    state = ctx.speakers[key]
    speaker, at, ident = state['speaker'], row['captured'], row['id']
    words = journal.speaker_words(row)
    meta = json.loads(row['meta'])
    scope, quote = claim['指向'], claim['原话'].strip()
    label, noun = claim['称呼'].strip(), claim['场所名词'].strip()
    if not quote or quote not in words:
        raise ValueError('缺少对应发言原话')
    if not state.get('provisional_speaker') and journal.statement_speaker(meta) != speaker:
        raise ValueError('缺少对应发言原话')
    if scope == '待核':
        raise ValueError('所指待核')
    if ((label and label not in quote) or (noun and noun not in quote)
            or bool(label) != (claim['称呼作用'] != '无')
            or any(places.suspect(s, '', places.person_names(db, subject)) for s in (label, noun) if s)):
        raise ValueError('场所概念或称呼缺少依据')
    if claim['关系'] == '非独立房间':
        # Allow a retrospective correction ("洗手台在过道边上，不算房间") even
        # after the camera moved back into another room.
        if not (noun or label):
            raise ValueError('未说明被否定的区域')
        return places.deny_room(db, subject, session, ident, noun, label, at, words=words)
    name = meta.get('owners', {}).get(speaker)
    visit, segment = places.visit_context(db, subject, session, speaker, ident, at)
    if scope == '回指':
        return _past(db, subject, session, row, ctx, claim, visit, speaker, name)
    if claim['回指图'] != '无' or claim['参照词']:
        raise ValueError('当前指向不能借用旧图')
    q = state['question']
    if q and scope == '回答已播问题':
        if _pending(db, row, speaker, segment) != q:
            raise ValueError('已播问题的原件或上下文已变更')
        view = db.execute("""select * from field_place_observations where subject=? and session=?
                             and input_id=?""", (subject, session, q['target'])).fetchone()
    else:
        q = None
        if scope == '回答已播问题':
            raise ValueError('没有可确认的已播问题')
        view = state['current']
        if view:
            proof = place_dialogue._target_state(db, subject, view['input_id'])
            if not segment or not proof or not state['state'] or proof[0] != segment['id']:
                raise ValueError('现场原件已变化')
            # An earlier utterance in this same commit may have split a
            # continuous pan. Only that segment index may change, never the
            # selected pixels or assignment revision.
            if proof != state['state'] and not (
                    segment['first_input'] in committed and proof[1:] == state['state'][1:]):
                raise ValueError('现场原件已变化')
    if claim['住宅'] == '离开或否认':
        places.leave(db, subject, session, speaker, ident, at, visit)
        return None
    if view and (place_evidence.withdrawn(db, subject, view['frame'])
                 or not (proof := place_dialogue._target_state(db, subject, view['input_id'])) or not proof[2]):
        raise ValueError('地点指认缺少可核验的原件')
    if claim['住宅'] == '无关':
        visit = None
    home = claim['住宅'] == '本人家'
    relation = claim['关系']
    naming = claim['称呼作用']
    if relation == '仅住宅':
        if not home or label or noun:
            raise ValueError('仅住宅不应包含房间')
    elif not view:
        raise ValueError('尚无可确认的当前画面')
    if view and relation != '仅住宅':
        from .place_gallery import inspectable
        if not inspectable(db, subject, view['frame']):
            raise ValueError('这张原图缺少可分辨的背景')
        if (not q and visit and visit['room'] and not label and relation == '本处'
                and segment['started'] > visit['confirmed_at']
                and noun == places.unit(db, subject, visit['room'])['category']):
            raise ValueError('新视角只重复了此前的场所名词')
    context = q['context'] if q else {}
    if context.get('kind') == 'alias':
        if relation != '同一处':
            raise ValueError('尚未确认别名')
        label, naming = context['label'], '别名'
    if (relation == '另一处' and visit and visit['room'] and not q and view
            and view['captured'] <= visit['confirmed_at']):
        raise ValueError('另一处还没有新的对应画面')
    if relation == '本处' and not (noun or label):
        raise ValueError('未说明场所概念')
    if relation == '同一处' and not (visit and visit['room'] or context.get('prior')):
        raise ValueError('缺少此前确认的房间')
    if not q and meta.get('more_speech') and not noun and not home:
        raise ValueError('等待完整发言')
    places.record_visit(db, subject, session, speaker, name, ident, at, words,
                        visit=visit, segment=segment, question=q, view=view, stated_home=home,
                        room_stated=relation != '仅住宅', other=relation == '另一处',
                        choice='same' if relation == '同一处' else '', label=label, naming=naming,
                        repeated=True, explicit=True, category=noun or '房间')
    result = db.execute('select target from field_place_statements where input_id=?', (ident,)).fetchone()
    if not result:
        raise ValueError('地点归属有冲突')
    return result[0]


def commit(db, subject, session, batch, ctx, claims):
    """Consume verified findings in capture order in the same transaction as the field."""
    committed = set()
    for key in sorted(claims, key=lambda k: (batch[k]['captured'], batch[k]['id'])):
        claim = dict(claims[key], 发言=key)
        row = batch[key]
        meta = json.loads(row['meta'])
        if 'place_decision' in meta:
            continue
        decision = dict(scope=claim['指向'], quote=claim.get('原话',''), naming=claim.get('称呼作用','无'))
        db.execute('savepoint pointing')
        try:
            if claim['指向'] not in ('仅提及', '无指认'):
                decision['target'] = _apply(db, subject, session, row, ctx, claim, committed)
                committed.add(row['id'])
        except ValueError as exc:
            db.execute('rollback to pointing')
            decision['pending'] = str(exc)
            if claim['原话'].strip() and claim['原话'] in journal.speaker_words(row):
                reference = ctx.views.get(claim['回指图'], {})
                terms = _confirmed_terms(claim, reference.get('text', ''))
                label = (claim['称呼'] or claim['场所名词']).strip()
                if terms and label and label in claim['原话']:
                    decision['question'] = f"刚才看到{'和'.join(terms)}的地方是{label}吗？"
                elif decision['pending'] == '新视角只重复了此前的场所名词':
                    decision['question'] = '这里还是刚才那一间，还是换到另一间了？'
                elif decision['pending'] == '所指待核' and label and label in claim['原话']:
                    decision['question'] = f'刚才说的{label}是镜头前的地方，还是之前看到的另一处？'
        finally:
            db.execute('release pointing')
        meta['place_decision'] = decision
        row['meta'] = journal.pack(meta)
        db.execute('update field_inputs set meta=? where id=?', (row['meta'], row['id']))
