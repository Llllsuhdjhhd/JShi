"""Ground model-selected place referents in the field journal, outside the speech path."""

from dataclasses import dataclass
import json
import re

from . import field_journal as journal, field_places as places, place_dialogue, place_evidence, place_resolution, place_segments as segments
from . import place_confirmation, place_walkthrough
from .field_protocol import speech_clauses
from .place_read import independent_view


POINTING = (
    '【地点指认】按地点指认栏列出的每个E号，判断对方是否正在告诉你一处实际地点是什么。'
    '发言归属待核也照原话判断，只留作待确认材料，不猜是谁的家。'
    '这是听懂对方的说明，无须先靠画面猜中地点。即使后续环境操作选不写，这一步也要填。'
    '先辨别在指哪里还是在指什么。单指家具、设备、门板等物件或局部，哪怕说“这是”、带位置或未说完（如“这个是个柜子”“衣橱的…”），填{"指向":"指物"}。'
    '先通读本条所有分句，判断目的地是否已到。提议去看别处、征求同意、假设或仅安排接下来去哪，填{"指向":"计划或邀请"}。'
    '如“我带你去看看另一个展厅，行吗？”只是在邀请，不能截去后半句当成到达。'
    '只问认不认识、看没看到，或只形容明暗、整洁、像什么，填{"指向":"描述或提问"}。只提别处填{"指向":"仅提及"}，其他无指认填{"指向":"无指认"}。'
    '只交代住宅地址或所在城市、区县（含对地址的简答）选仅提及，保留交谈原意，不绑定取景也不追问是否在眼前。另有明确眼前指认时只摘该分句。'
    '明确说眼前是匠石现在所在、被放置或被带看的场所，即使已经说过、未命名或要求记住，仍选眼前。'
    '同一人连续说明要合起来理解，尤其标有“接续前句”时。逐条只引本条。例如“带你到了一个新的地方”接“这就是放你设备的那间屋子”，前句眼前另一处，后句眼前本处。'
    '要求记住具体场所却指代有歧义时，仅将该句指向填待核，保留要求原话与场所名词。不把转写不清的字猜成“家”或另一处。'
    '介绍正在展示的地方选眼前，回指图必须为无，参照词为空数组。只摘眼前这段，不把路过的地方写进来。直接回答所附已播地点问题选回答已播问题。'
    '先前看过的地方叫什么、移过镜头前那里是哪，均选回指，尤其是眼前取景为无时。同一观察段多图可选证据最全的一张；参照词只列原话和该图文字一字不差共有的具体特征，'
    '近义但用字不同的词不要列。较早单图不代表现在。确实指认了地方但无法判断所指时才选待核。'
    '原话逐字摘录完整断言，保留否定和指向；口语停顿、语气词和句末追问不取消前面明确的说明。'
    '无画面只确认家或离家选口述住宅。住宅明确是说话人的家填本人家，未说且在继续参观填沿用，明确否认或离开选离开或否认。'
    '仅住宅用于只介绍家。本处是介绍当前地点，明确承接旧地点用同一处。观察段只代表取景，镜头转向、出现新物件或称呼改变都不证明换了房间。'
    '有环看字段时，对方明确说明已经或正在环看同一场所（如“我带你转一圈看一下”）才逐字摘取本句的环看原话。'
    '同室补图从较早单图选本次环看中同一场所不同方向的互补景号，优先尽量覆盖不同固定参照和布局，最多四张。无合格图时仍保留环看原话，补图填空数组。'
    '只看明确覆盖的这一圈，不选路过处、隔门所见、换处前、未来计划或仅因时间接近的画面。无环看则填空串与空数组。'
    '另一处仅限明确已换处或直接指认不同场所。换处原话只填本条原描述中的分句代号，单句用句1。原话须含所选完整分句，不能只选地名。其他关系填空串。'
    '“这里是另一间展厅”“现在已经带你到另外一个房间了，刚刚只是路过洗手台”都已指认新处，填“指向”眼前、“关系”另一处、“换处原话”句1。洗手台是路过的地方。换处存疑选待核。'
    '用户明确纠正某区域不算独立房间（如“洗手台在过道边上，这不算一个房间”）时选非独立房间，场所名词填被否定的区域词（如洗手台/卫浴区），称呼留空、称呼作用无。'
    '场所名词摘录能独立指认的地方，人、墙和家具不算。地方、房间、屋子等泛称只填场所名词，称呼留空、称呼作用无。功能名、特定描述可以是名称，别名和更正须明确。'
    '例如回答已播问题“这算我家的一间屋子呢”填'
    '{"指向":"回答已播问题","原话":"这算我家的一间屋子呢","回指图":"无","参照词":[],"住宅":"本人家","关系":"本处","换处原话":"","场所名词":"屋子","称呼":"","称呼作用":"无"}。'
    '带看时“接下来这儿是厨房，边上有锅”填'
    '{"指向":"眼前","原话":"接下来这儿是厨房","回指图":"无","参照词":[],"住宅":"沿用","关系":"另一处","换处原话":"句1","场所名词":"厨房","称呼":"厨房","称呼作用":"名称"}。'
    '“刚才有鱼缸的那边是餐厅”若景2有鱼缸，填'
    '{"指向":"回指","原话":"刚才有鱼缸的那边是餐厅","回指图":"景2","参照词":["鱼缸"],"住宅":"沿用","关系":"本处","换处原话":"","场所名词":"餐厅","称呼":"餐厅","称呼作用":"名称"}。'
)


@dataclass
class Context:
    speakers: dict
    views: dict

    def describe(self, evidence, latest):
        for key, state in self.speakers.items():
            if len(state['clauses']) > 1:
                evidence[key]['原描述'] = state['clauses']
            if q := state['question']:
                evidence[key]['已播地点问题'] = q['words']
                if q['prefix']:
                    evidence[key]['同人紧邻短答'] = q['prefix']
            if previous := state.get('continued'):
                evidence[key]['接续前句'] = previous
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
        # A recent speaker or a partial face can guide the conversation,
        # but cannot authorize a home binding, correction or archive write.
        if speaker.startswith(('scene:', 'input:')) or not meta.get('speaker_words'):
            continue
        at = row['captured']
        segment = segments.active(db, subject, session, at)
        current = segment and segments.last_view(db, subject, segment['id'], at)
        if current and at - current['captured'] > place_confirmation.CURRENT_VIEW_SECONDS:
            current = None
        if not speaker:
            # A pending observation may prompt a question, never claim a visit.
            if not current or not place_resolution._independent(db, subject, current):
                continue
            state = place_dialogue._target_state(db, subject, current['input_id'])
            if state and state[2]:
                speakers[key] = dict(speaker='', question=None, current=current, at=at, state=state)
            continue
        question = _pending(db, row, speaker, segment)
        prior = db.execute("""select v.home,v.room,v.last_input,v.confirmed_at,r.name,r.category from field_place_visits v
            left join field_profiles r on r.id=v.room and r.subject=v.subject and r.active=1
            where v.subject=? and v.session=? and v.speaker=? and v.confirmed_at<=?
            order by confirmed_at desc,last_input desc limit 1""", (subject,session,speaker,at)).fetchone()
        description = {}
        if prior and not places._restart(db,subject,session,prior['confirmed_at'],at):
            if places.declared_home(db, subject, session, speaker, prior):
                description['住宅'] = '本人家'
            if prior['category'] and places.available(db,subject,prior['room']):
                description['地点'] = prior['name'] or prior['category']
                description['距本句秒'] = round(at - prior['confirmed_at'], 1)
        speakers[key] = dict(speaker=speaker, question=question, current=current, at=at, prior=description,
                             confirmed_at=prior and prior['confirmed_at'],
                             state=current and place_dialogue._target_state(db, subject, current['input_id']))
    if not speakers:
        return None
    keys = {row['id']: k for k, row in batch.items()}
    for key, state in speakers.items():
        state['clauses'] = speech_clauses(journal.speaker_words(batch[key]))
        if not state['speaker']:
            continue
        row = batch[key]
        prev = db.execute("""select id,meta,text from field_inputs where subject=? and session=?
            and source='交谈陈述' and captured>=? and (captured,id)<(?,?)
            order by captured desc,id desc limit 1""", (subject,session,state['at']-2.5,state['at'],row['id'])).fetchone()
        if prev:
            meta = json.loads(prev['meta'])
            if (meta.get('more_speech') and journal.statement_speaker(meta) == state['speaker']
                    and not json.loads(row['meta']).get('speech_breaks')):
                state['continued'] = keys.get(prev['id']) or journal.speaker_words(prev)[-80:]
    # Only independent captions can identify a past frame. Exclude composite
    # descriptions even if their last-frame citation happens to be unique.
    if not any(s['speaker'] for s in speakers.values()):
        return Context(speakers, {})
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
    # A long look in one direction must not displace the other angles in
    # a guided tour. Preserve chronological ordering and the newest picture.
    first = {}
    for code, view in views.items():
        first.setdefault(view['segment'], code)
    chosen = set(list(dict.fromkeys([*first.values(), *views]))[:16])
    views = {f'景{n}': v for n, v in enumerate((v for k,v in views.items() if k in chosen), 1)}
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


_HOUSEHOLD_TERMS = frozenset({'家', '我家', '我们家', '住宅'})


def _household_only(claim):
    """A repeated household concept is not a separate unit inside itself."""
    terms = {claim.get(key, '').strip() for key in ('场所名词', '称呼')} - {''}
    return (claim.get('住宅') == '本人家' and claim.get('关系') in ('本处', '仅住宅', '同一处')
            and bool(terms) and terms <= _HOUSEHOLD_TERMS
            and all(term in claim.get('原话', '') for term in terms))


_COLLOQUIAL_PLACE_MOD_RE = re.compile(
    r'(?:这个|那个|这间|那间|这一|那一|这处|那处)'
)
_PURE_RECALL_QUESTION_RE = re.compile(
    r'(?:你还|还)?记得.{0,30}[吗不][？?。！! ]*$'
)
_SAME_ROOM_PHRASE_RE = re.compile(r'同一(?:间(?:房间|房|屋子)?|个(?:房间|屋子|地方|空间))')
_ADDRESS_CLAUSE = re.compile(
    r'我们?的?(?:老?家里?(?:就|是)?(?:在|位于)|(?:家庭)?(?:地址|住址)(?:是|在)|住在)'
    r'([^，,。！？!?；;]{2,40})'
)


def _residence_mention(db, row, claim, words):
    """Address testimony alone cannot select a frame, even when a name was extracted."""
    quote = claim.get('原话', '').strip()
    if (not quote or quote not in words or claim.get('指向') not in ('眼前', '待核', '口述住宅', '回答已播问题')
            or claim.get('住宅') == '离开或否认' or claim.get('关系') not in ('本处', '仅住宅')):
        return False
    label = (claim['称呼'] or claim['场所名词']).strip()
    for match in _ADDRESS_CLAUSE.finditer(words):
        address = match[1].strip()
        # The extracted span may only be the city. Do not suppress a
        # different clause actually naming the room in this utterance.
        if (not re.search(r'这|那|眼前|镜头|现在|哪|房间|屋子', address)
                and not re.search(r'(?:这里|这儿|这边|眼前|现在)(?:就|还)?(?:是|在)', quote)
                and (quote in match[0] or match[0] in quote)
                and (not label or label in match[0])):
            return True

    # A district suffix by itself could just as well name a part of a
    # building. Require a preceding, actually played address question.
    if (len(label) < 2 or not label.endswith(('区', '县', '市', '省', '镇', '乡'))
            or label not in quote or not any(c.strip(' ，,。！？!?；;') == label for c in speech_clauses(words).values())):
        return False
    previous = db.execute("""select meta from field_inputs where subject=? and session=? and source='交谈陈述'
        and captured>=? and (captured,id)<(?,?) order by captured desc,id desc limit 1""",
        (row['subject'], row['session'], row['captured'] - 30, row['captured'], row['id'])).fetchone()
    question = json.loads(previous['meta']).get('played_words', '') if previous else ''
    return bool(re.search(r'哪(?:一?个|一)?(?:城市|省|市|区(?!域)|县|镇|乡)|(?:住址|地址|住处|家)在哪', question))


def _grounded_in_quote(term, quote):
    if not term:
        return True
    if term in quote:
        return True
    clean_term = _COLLOQUIAL_PLACE_MOD_RE.sub('', term).strip()
    clean_quote = _COLLOQUIAL_PLACE_MOD_RE.sub('', quote).strip()
    return bool(len(clean_term) >= 2 and clean_term in clean_quote)


def _tour_quote(claim, state, ctx, words):
    """Repair source pointers only for a model-confirmed, directly quoted tour."""
    tour = claim.get('环看原话', '').strip()
    noun = claim.get('场所名词', '').strip()
    quote = claim.get('原话', '').strip()
    if (not state['speaker'] or not state['current'] or not state['state'] or not state['state'][2]
            or claim.get('指向') != '眼前' or claim.get('关系') != '本处'
            or claim.get('住宅') not in ('沿用', '无关') or claim.get('换处原话') or claim.get('参照词')
            or not noun or not quote or quote not in words or claim.get('称呼') not in ('', noun)
            or claim.get('称呼作用') not in ('无', '名称') or len(tour) < 4 or tour == noun or tour not in words
            or re.search('不|没|非|别|另|换|那边|那里|那个|隔壁|之前|上一|门外|如果|假如', words)):
        return
    ref = ctx.views.get(claim['回指图'])
    if claim['回指图'] != '无' and not (ref and ref['ident'] == state['current']['input_id']
            and ref['state'] == state['state']):
        return
    if noun not in quote:
        # Exactly one pause, then the noun (possibly with a repeated suffix
        # of the fragment), immediately followed by the cited tour. Do not
        # search later speech or infer a new name from the recovered words.
        parts = list(state['clauses'].values())
        if (len(parts) != 3 or not parts[0].rstrip().endswith(('，', ','))
                or parts[0].strip().rstrip('，,') != quote.rstrip('，,')
                or parts[2].strip().rstrip('。！？!?') != tour.rstrip('。！？!?')):
            return
        head = parts[0].strip().rstrip('，,')
        tail = parts[1].strip().rstrip('，,。！？!?').rstrip('嘛呀啊呢吧')
        repeated = tail.removesuffix(noun)
        if not head or not tail.endswith(noun) or len(repeated) > 3 or not head.endswith(repeated):
            return
        claim.update(原话=parts[0]+parts[1], 称呼='', 称呼作用='无')
    claim['回指图'] = '无'


def prepare_walks(db, subject, batch, ctx, claims):
    """Run pixel checks only after the organizer found an actual place statement."""
    for key, claim in claims.items():
        state = ctx.speakers[key]
        view = state['current']
        words = journal.speaker_words(batch[key])
        _tour_quote(claim, state, ctx, words)
        if (not state['speaker'] or not view or claim['指向']!='眼前' or _household_only(claim)
                or (claim.get('换处原话') and not (claim.get('关系') == '另一处' and claim.get('环看原话', '').strip()))
                or claim.get('关系') not in ('本处','同一处','另一处') or claim.get('住宅')=='离开或否认'
                or not claim.get('原话','').strip() or claim['原话'] not in words
                or not state['state'] or state['state'][1] or not state['state'][2]):
            continue
        tour = claim.get('环看原话','').strip()
        selected = None
        if tour and tour in words and tour not in (claim['场所名词'],claim['称呼']):
            selected = []
            for code in claim.get('同室补图', ()):
                ref = ctx.views[code]
                if ref['state'] == place_dialogue._target_state(db,subject,ref['ident']):
                    selected.append(ref['ident'])
        state['walk'] = place_walkthrough.prepare(db,subject,view,selected)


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
    # A home confirmed *after* this frame may belong to a different visit.
    confirmed_home = None
    if claim['住宅'] == '本人家':
        confirmed_home = places.household(db, subject, speaker, name, ident)
    elif claim['住宅'] == '沿用':
        past = places.current_visit(db, subject, session, ref['captured'])
        if past and past['speaker'] == speaker:
            confirmed_home = past['home']
    home = confirmed_home or (places.inferred_session_home(db, subject, session, speaker, ref['captured'])
                              if claim['住宅'] == '沿用' else None)
    room = owner['room'] if not owner['tentative'] else None
    if (owner['held'] or owner['home'] and owner['home'] != home or claim['关系'] == '仅住宅'
            or claim['住宅'] == '离开或否认'):
        raise ValueError('回指原图归属待核')
    from .place_gallery import inspectable
    if not inspectable(db, subject, ref['frame']):
        raise ValueError('这张原图缺少可分辨的背景')
    label = claim['称呼'].strip()
    pair = place_resolution.match(db, subject, place_resolution.observation(db, subject, ref['ident']), home, retrospective=True)
    if pair:
        if room and room != pair[0] or visit and visit['room'] == pair[0] and claim['关系'] == '另一处':
            raise ValueError(place_resolution.AMBIGUOUS)
        room = pair[0]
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
    if not places.available(db, subject, room):
        raise ValueError(place_resolution.AMBIGUOUS)
    profile = places.unit(db, subject, room)
    if confirmed_home and not profile['parent']:
        places.bind(db, subject, room, '', [ident], parent=confirmed_home, relation='inside')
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


def _tour_evidence(db, subject, visit, view, walk, words, quote):
    """Resolve a spoken reference during an uninterrupted guided pan.

    A soft visual cut remains a cut. Only bind the specifically pointed-out
    angle, with an independent matching shot on its side of the cut.
    """
    if (not visit or not visit['room'] or visit['boundary'] or visit['conflict']
            or not view or not walk or walk.existing or not view['stream'] or not view['capture']
            or not 0 < view['captured'] - visit['confirmed_at'] <= place_resolution.HORIZON
            or not re.search(r'(?:就|还)是这(?:个房间|间房间?|间屋子?)[啊呀呢啦哦，,。\s]*$', quote)
            or not re.search(r'你看|给你看|再看|带你(?:看|转)|转过来', words)
            or re.search(r'不是|不对|不确定|没说|可能|好像|如果|假如|也许|另|别的|隔壁|换房|换了|门外|走到|进了|还是那', words)
            or re.match(r'[，,\s]*(?:吗|么|[？?]|对不对|是吧|对吧)', words.partition(quote)[2])):
        return ()
    prior = db.execute("""select o.* from field_place_statements s join field_place_observations o
        on o.subject=s.subject and o.input_id=s.target where s.subject=? and s.input_id=?""",
        (subject, visit['last_input'])).fetchone()
    if (not prior or prior['segment'] == view['segment'] or prior['session'] != view['session']
            or not place_resolution._uninterrupted(db, subject, view, prior)
            or segments.frame_status(db, subject, prior['frame'], visit['room']) != 'confirmed'):
        return ()
    # A series of locally similar images is not evidence of the same room.
    # Require the speaker's assertion above and veto gaps, restarts, identity
    # conflicts and suspended observations anywhere along the camera path.
    last = prior['captured']
    witness = None
    for row in db.execute("""select o.*, a.revision, a.profile from field_place_observations o
            left join field_place_assignments a on a.revision=(select max(revision) from field_place_assignments
                where subject=o.subject and input_id=o.input_id)
            where o.subject=? and o.session=? and o.captured between ? and ?
            order by o.captured, o.input_id""", (subject, view['session'], last, view['captured'])):
        if (row['captured'] - last > segments.PAN_GAP
                or any(row[k] != view[k] for k in ('stream', 'capture', 'marker'))
                or row['revision'] and row['profile'] != visit['room']):
            return ()
        if row['segment'] == view['segment'] and walk.additions.get(row['input_id']) == ():
            witness = row['input_id']
        last = row['captured']
    return (visit['last_input'], prior['input_id'], witness) if witness else ()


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
    if not speaker or journal.statement_speaker(meta) != speaker:
        raise ValueError('缺少对应发言原话')
    change = state['clauses'].get(claim.get('换处原话'), '').strip().rstrip('，,。！？!?；;').strip()
    if scope == '待核':
        raise ValueError('所指待核')
    if claim['关系'] == '另一处':
        if not change or change not in quote or change in (label, noun):
            raise ValueError(place_resolution.UNCERTAIN)
    elif claim.get('换处原话'):
        raise ValueError('换处依据与所指关系不一致')
    pnames = places.person_names(db, subject)
    if any(places.suspect(s, '', pnames) for s in (label, noun) if s):
        raise ValueError('场所概念或称呼缺少依据')
    same_phrase = _SAME_ROOM_PHRASE_RE.search(quote)
    if same_phrase and claim['关系'] in ('同一处', '本处'):
        # Do not turn a denial, comparison or question into a positive link.
        offset = words.index(quote)
        before = words[:offset + same_phrase.start()]
        after = words[offset + same_phrase.end():]
        if (re.search(r'(?:不(?:是|算|属于)?|非|是否)\s*$', before)
                or re.search(r'吗|[？?]|还是另一|不对', after.split('。')[0])):
            raise ValueError(place_resolution.UNCERTAIN)
        if not noun or not _grounded_in_quote(noun, quote):
            noun = '房间'
            claim = {**claim, '场所名词': noun}
        if claim['关系'] == '本处' and (state.get('prior') or {}).get('地点'):
            claim = {**claim, '关系': '同一处'}
    elif noun and not _grounded_in_quote(noun, quote):
        raise ValueError('场所概念或称呼缺少依据')
    # A relationship may stand on its own. Never turn a stray field into a name.
    if label and not _grounded_in_quote(label, quote):
        if claim['关系'] != '同一处' or not same_phrase:
            raise ValueError('场所概念或称呼缺少依据')
        label = ''
    if not label or claim['称呼作用'] == '无':
        label = ''
        claim = {**claim, '称呼': '', '称呼作用': '无'}
    if (scope == '眼前' and claim.get('关系') == '本处' and label
            and claim.get('称呼作用') == '名称'
            and places.is_adjacent_mention(quote, label)):
        raise ValueError('相邻或附近设施不能直接命名当前房间')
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
    if (scope == '眼前' and state.get('current') is not None
            and re.search(r'这里|这儿|这边|眼前|这间|现在所在', quote)
            and not re.search(r'刚才|以前|之前|昨[天晚]|上次|那间|隔壁|门外|门那边', words)
            and not any(t and t in words for t in claim['参照词'])):
        # Current-view pointing anchors directly on state['current']; ignore stray
        # retrospective fields emitted by the organizer on a multi-clause turn.
        claim = {**claim, '回指图': '无', '参照词': []}
    if claim['回指图'] != '无' or claim['参照词']:
        # A single utterance may name both the new room and a landmark
        # passed earlier. Use only the independently grounded current clause.
        if not (scope == '眼前' and claim['关系'] == '另一处' and noun and noun in change
                and not label and claim['住宅'] == '沿用'
                and all(t and t not in change for t in claim['参照词'])):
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
            if proof != state['state']:
                original = state['state']
                if original[2] != proof[2] or original[0] != proof[0] and segment['first_input'] not in committed:
                    raise ValueError('现场原件已变化')
                if original[1] != proof[1]:
                    # A concurrent first visual guess cannot veto an explicit
                    # statement about this exact picture in the same visit.
                    first = not original[1] and db.execute('''
                        select reason,tentative from field_place_assignments
                        where subject=? and input_id=? and revision=? and previous=0''',
                        (subject, view['input_id'], proof[1])).fetchone()
                    archived = first and not first['tentative'] and first['reason'] == '原件确认'
                    guessed = (first and first['tentative'] and first['reason'] == '原图复认'
                               and scope == '眼前' and original[0] == proof[0] and proof[2])
                    if not (archived or guessed):
                        raise ValueError('现场原件已变化')
    if claim['住宅'] == '离开或否认':
        places.leave(db, subject, session, speaker, ident, at, visit)
        return None
    if view and (place_evidence.withdrawn(db, subject, view['frame'])
                 or not (proof := place_dialogue._target_state(db, subject, view['input_id'])) or not proof[2]):
        raise ValueError('地点指认缺少可核验的原件')
    home = claim['住宅'] == '本人家'
    relation = claim['关系']
    naming = claim['称呼作用']
    if relation == '仅住宅':
        if not home or label or noun:
            raise ValueError('仅住宅不应包含房间')
    elif not view:
        raise ValueError('尚无可确认的当前画面')
    context = q['context'] if q else {}
    if context.get('kind') == 'alias':
        if relation != '同一处':
            raise ValueError('尚未确认别名')
        label, naming = context['label'], '别名'
    if (relation == '另一处' and visit and visit['room'] and not q and view
            and view['captured'] <= visit['confirmed_at']):
        raise ValueError('另一处还没有新的对应画面')
    corroboration = None
    direct = state['question']
    if (scope in ('眼前', '回答已播问题') and not (visit and visit['room'] or context.get('prior'))
            and not label and noun in ('', '房间', '屋子', '小房间') and claim['住宅'] == '沿用'
            and (relation == '同一处' or relation == '本处' and (
                direct and 'proposed_room' in direct['context']
                or not direct and place_confirmation._affirmed(words, quote, direct=False)))):
        if direct and _pending(db, row, speaker, segment) != direct:
            raise ValueError('已播问题的原件或上下文已变更')
        if not meta.get('more_speech') and not state.get('walk'):
            corroboration = place_confirmation.verify(
                db, subject, session, segment, speaker, at, direct, words, quote)
        if not corroboration:
            raise ValueError('缺少此前确认的房间')
        # Promote only the matching original, never an intervening quick-look
        # frame or a different angle chosen by the background organizer.
        view, q, relation = corroboration[1], direct, '同一处'
    if view and relation != '仅住宅':
        from .place_gallery import inspectable
        if not inspectable(db, subject, view['frame']):
            raise ValueError('这张原图缺少可分辨的背景')
    if relation == '本处' and not (noun or label):
        raise ValueError('未说明场所概念')
    if relation == '同一处' and not (visit and visit['room'] or context.get('prior') or corroboration):
        raise ValueError('缺少此前确认的房间')
    if not q and meta.get('more_speech') and not noun and not home and relation != '另一处':
        raise ValueError('等待完整发言')
    walk = state.get('walk')
    place_walkthrough.verify(db, subject, view, walk)
    if (relation == '本处' and scope == '眼前' and not label and noun in ('房间', '屋子')
            and claim['住宅'] == '沿用' and not meta.get('more_speech')
            and (evidence := _tour_evidence(db, subject, visit, view, walk, words, quote))):
        relation = '同一处'
        walk.bridge += evidence
    places.record_visit(db, subject, session, speaker, name, ident, at, words,
                        visit=visit, segment=segment, question=q, view=view, stated_home=home,
                        room_stated=relation != '仅住宅', other=relation == '另一处',
                        choice='same' if relation == '同一处' else '', label=label, naming=naming,
                        repeated=True, explicit=True, category=noun or '房间', walk=walk, infer_home=claim['住宅'] == '沿用',
                        corroboration=corroboration)
    result = db.execute('select target from field_place_statements where input_id=?', (ident,)).fetchone()
    if not result:
        raise ValueError('地点归属有冲突')
    return result[0]


def _continued_view(db, subject, batch, ctx, claims, key, target):
    """A split sentence can identify both explicitly selected views, never the frames between."""
    prev = ctx.speakers[key].get('continued')
    if not target or prev not in claims or prev not in ctx.speakers or claims[key].get('关系') != '本处':
        return
    before, after = claims[prev], claims[key]
    if (before['指向'] != '眼前' or after['指向'] != '眼前' or before.get('关系') != '本处'
            or not after.get('场所名词') or before.get('场所名词') or before.get('称呼')):
        return
    row = batch[prev]
    decision = json.loads(row['meta']).get('place_decision', {})
    if decision.get('pending') != '未说明场所概念':
        return
    state = ctx.speakers[prev]
    view = state['current']
    owner = segments.owner(db, subject, target)
    if not view or not owner or not owner['room'] or owner['tentative'] or owner['held']:
        return
    ident = view['input_id']
    if (ident == target or not state['state'] or state['state'][1] or not state['state'][2]
            or view['segment'] != owner['segment']
            or place_dialogue._target_state(db, subject, ident) != state['state']
            or segments.frame_status(db, subject, view['frame'], owner['room']) != 'legacy'):
        return
    from .place_gallery import inspectable
    if not inspectable(db, subject, view['frame']):
        return
    try:
        other = place_resolution.match(db, subject, view)
    except ValueError:
        return
    if other and other[0] != owner['room']:
        return
    segments.attach(db, subject, [ident], owner['room'], reason='现场自述',
                    basis=[ident, row['id'], target, batch[key]['id']])
    updated = json.loads(row['meta'])
    decision.pop('pending')
    decision.update(target=ident, completed_by=batch[key]['id'])
    updated['place_decision'] = decision
    row['meta'] = journal.pack(updated)
    db.execute('update field_inputs set meta=? where subject=? and id=?', (row['meta'], subject, row['id']))
    return ident


def commit(db, subject, session, batch, ctx, claims):
    """Consume verified findings in capture order in the same transaction as the field."""
    committed = set()
    for key in sorted(claims, key=lambda k: (batch[k]['captured'], batch[k]['id'])):
        claim = dict(claims[key], 发言=key)
        row = batch[key]
        meta = json.loads(row['meta'])
        if 'place_decision' in meta:
            continue
        if claim.get('称呼作用') == '名称' and claim.get('称呼') in ('房间', '屋子', '地方', '空间'):
            claim.update(称呼='', 称呼作用='无')
        if _household_only(claim):
            claim.update(关系='仅住宅', 场所名词='', 称呼='', 称呼作用='无')
        elif (claim.get('住宅') == '本人家' and claim.get('称呼') in _HOUSEHOLD_TERMS
              and claim['称呼'] in claim.get('原话', '')):
            claim.update(称呼='', 称呼作用='无')
        decision = dict(scope=claim['指向'], quote=claim.get('原话',''), naming=claim.get('称呼作用','无'))
        words_text = journal.speaker_words(row).strip()
        if _residence_mention(db, row, claim, words_text):
            decision.update(scope='仅提及', reason='住宅地址', naming='无')
            claim['指向'] = '仅提及'
        if (claim['指向'] in ('回指', '眼前', '待核')
                and _PURE_RECALL_QUESTION_RE.search(words_text)
                and not re.search(r'这[里儿边]是|现在在|已经到', words_text)
                and not (claim.get('关系') == '同一处' and place_confirmation._affirmed(
                    words_text, decision['quote'], direct=bool(ctx.speakers[key]['question'])))):
            decision.update(scope='无指认', reason='描述或提问')
            claim['指向'] = '无指认'
        if claim['指向'] in ('指物', '描述或提问', '计划或邀请'):
            decision.update(scope='无指认', reason=claim['指向'])
            claim['指向'] = '无指认'
        state = ctx.speakers[key]
        db.execute('savepoint pointing')
        try:
            if not state['speaker'] and claim['指向'] not in ('仅提及', '无指认'):
                decision['pending'] = '发言归属待确认'
                view = state['current']
                if (claim['指向'] == '眼前' and claim['关系'] in ('本处','仅住宅','同一处')
                        and decision['quote'].strip() and decision['quote'] in journal.speaker_words(row)
                        and state['state'] == place_dialogue._target_state(db, subject, view['input_id'])):
                    decision.update(unconfirmed_view=view['input_id'], home_claim=claim['住宅']=='本人家')
            elif claim['指向'] not in ('仅提及', '无指认'):
                decision['target'] = _apply(db, subject, session, row, ctx, claim, committed)
                if claim.get('住宅') == '本人家' and claim['指向'] != '回指':
                    meta['home_confirmed'] = True
                if ctx.speakers[key].get('continued'):
                    db.execute('savepoint continuation')
                    try:
                        if extra := _continued_view(db, subject, batch, ctx, claims, key, decision['target']):
                            decision['continued_target'] = extra
                    except ValueError:
                        db.execute('rollback to continuation')
                    finally:
                        db.execute('release continuation')
                committed.add(row['id'])
        except ValueError as exc:
            db.execute('rollback to pointing')
            decision['pending'] = str(exc)
            if claim['原话'].strip() and claim['原话'] in journal.speaker_words(row):
                reference = ctx.views.get(claim['回指图'], {})
                terms = _confirmed_terms(claim, reference.get('text', ''))
                label = (claim['称呼'] or claim['场所名词']).strip()
                if claim['指向'] == '回指' and terms and label and label in claim['原话']:
                    decision['question'] = f"刚才看到{'和'.join(terms)}的地方是{label}吗？"
                elif decision['pending'] == places.ROOM_NAME_UNCLEAR and label:
                    decision['question'] = f'这里是之前看过的{label}，还是家里另一间？'
                elif decision['pending'] in (place_resolution.UNCERTAIN, place_resolution.AMBIGUOUS):
                    decision['question'] = '这里还是刚才那一间，还是换到另一间了？'
                elif decision['pending'] == '所指待核' and label and label in claim['原话']:
                    decision['question'] = f'刚才说的{label}是镜头前的地方，还是之前看到的另一处？'
        finally:
            db.execute('release pointing')
        meta['place_decision'] = decision
        row['meta'] = journal.pack(meta)
        db.execute('update field_inputs set meta=? where id=?', (row['meta'], row['id']))
