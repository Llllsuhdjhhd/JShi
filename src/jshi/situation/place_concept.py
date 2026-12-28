"""A second look at an unfamiliar noun before creating a place from speech."""
from jshi.models.mlx_scheduler import background_scope
from . import field_journal, place_admission, place_recall, place_evidence, place_segments
from .field_protocol import checked, choices, contract, string

TASK = (
    '听这句话，判断说话人是在指认镜头所在的一个场所，还是在介绍眼前的物件。'
    '允许用陌生的地名、活动区域或自然环境指认所在。家具、设备、人的名字、局部构件都不单独算场所。'
    '仅看到某物不表示身在其中。原句只是计划、提问、路过或指代不清，选无法确定。'
    '原图只辅助理解所指，不能覆盖说话人的意思。只输出JSON。'
)


CHANGE = (
    '按原句判断是否已经到了另一处。明确说这里是另一个地方、已到新地方，或带看中明确介绍下一处不同的场所，选已到另一处，'
    '选出本句中直接指认新地点的分句代号。即使都叫同一类场所，也可以是另一处。'
    '已经介绍过一个新地点，重复确认现在在新地点不等于又换了一次。要有相对于上一处的明确区别。'
    '只是说要带去、计划或询问要不要去，选尚未到。介绍物件选指物。'
    '只是在补充眼前布局、名称或正在环看，选本处说明。镜头方向变了不能证明换处。'
    '原图仅作辅助。不能确定选不明确。除已到另一处外，分句填无。只输出JSON。'
)


def change_schema(parts):
    return contract('place_transition_review', {
        '判断': choices(('已到另一处', '尚未到', '指物', '本处说明', '不明确')),
        '分句': choices(('无', *parts))})


def _same_concept(state, claim):
    prior = state['prior']['地点']
    noun = claim['场所名词']
    return noun.endswith(prior) or prior.endswith(noun)


def _transition(db, subject, batch, key, state, claim):
    if claim['关系'] not in ('本处','另一处') or claim.get('环看原话') or not state.get('prior', {}).get('地点'):
        return False
    row = batch[key]
    segment = place_segments.active(db, subject, row['session'], row['captured'])
    # A new noun during a smooth pan can also express a new place.
    # Never use rounded model-side elapsed seconds to decide which frame is newer.
    previous = state.get('confirmed_at')
    if previous is None:
        return False
    # A more specific description of the same noun need not replace
    # an existing first-hand match.
    same_concept = _same_concept(state, claim)
    if claim['关系'] == '另一处' and not same_concept:
        return False
    return bool(segment and state.get('state') and state['current']['captured'] > previous
                and (segment['started'] > previous or not same_concept)
                and not state['state'][1] and not claim.get('参照词') and claim.get('回指图') == '无')


def _preceding_plan(batch, ctx, plans, key):
    """An immediately preceding plan can inform a review but never establish arrival."""
    state = ctx.speakers[key]
    now = state['at']
    previous = max(((r['captured'], r['id'], k) for k, r in batch.items()
                    if r['source'] == '交谈陈述'
                    and (r['captured'], r['id']) < (now, batch[key]['id'])), default=None)
    if not previous:
        return
    when, _, before = previous
    if (before in plans
            and ctx.speakers.get(before, {}).get('speaker') == state['speaker']
            and state['confirmed_at'] < when < state['current']['captured'] <= now
            and now - when <= 10):
        words = field_journal.speaker_words(batch[before])
        if words and len(words) <= 120:
            return words


def _review_transition(claim, state, ask, *, plan=None):
    parts = state['clauses']
    material = {'上一处': state['prior']['地点']}
    if plan:
        material['同人前句计划（仅当本句明确已到所计划的另一处才算换处）'] = plan
    material['本句'] = parts
    result = checked(ask, CHANGE, material, change_schema(parts))
    if result['判断'] in ('尚未到', '指物'):
        claim['指向'] = '计划或邀请' if result['判断']=='尚未到' else '指物'
    elif result['判断'] == '已到另一处':
        code = result['分句']
        excerpt = parts.get(code, '').strip().rstrip('，,。！？!?；;')
        # Two areas with the same noun are legitimate. A second reader
        # must corroborate the actual distinction, not supply one which
        # the reader with the conversation history failed to locate.
        agreed = claim['关系'] == '另一处' and claim.get('换处原话') == code
        arrival = plan and claim['关系'] == '本处' and not claim.get('换处原话')
        if _same_concept(state, claim) and not (agreed or arrival):
            claim['指向'] = '待核'
        elif excerpt and excerpt in claim['原话'] and claim['场所名词'] in excerpt:
            claim.update(关系='另一处', 换处原话=code)
        else:
            claim['指向'] = '待核'
    elif claim['关系'] == '另一处':
        claim['指向'] = '待核'


def schema():
    return contract('place_concept_review', {'所指': choices(('镜头所在场所', '物件或人物', '无法确定'))})


PAST = (
    '对方在回忆之前的画面。只核对所附旧图是否就是这句话明确指认的另一处，不能用它判断现在在哪里。'
    '先核对原话中的具体参照物是否能在图里看见。原句确实明说是另一处且实物相符，选是，并选出表示另一处的分句代号。'
    '场所名词请从全文末尾往前逐字摘出一个最具体的场所名词，不能自己组合或添加任何字。不要摘物件、人物或自造名称。'
    '提问、否定、多个地点不知指哪处、没有共同参照时选待核，分句填无，名词留空。只输出JSON。'
)


def past_schema(parts):
    return contract('place_past_review', {
        '明确另一处': choices(('是', '待核')), '分句': choices(('无', *parts)), '场所名词': string(24)})


def _review_past(claim, state, words, ask):
    parts = state['clauses']
    result = checked(ask, PAST, {'本句': parts}, past_schema(parts))
    code, noun = result['分句'], result['场所名词'].strip()
    if result['明确另一处'] != '是' or code not in parts:
        return
    # Confirmation of the referent and the literal noun are separate.
    # Reject invented wording. Keep a quoted, independently extracted noun
    # when only the missing clause number needed repairing.
    if not noun or noun not in words:
        noun = claim['场所名词']
        if noun not in claim['原话']:
            return
    if place_admission._NOUN.fullmatch(noun) and claim.get('称呼') in ('', noun):
        claim.update(换处原话=code, 原话=words, 场所名词=noun)


def check(store, subject, batch, ctx, claims, ask):
    """The familiar-category shortcut only saves calls. It cannot outlaw new place concepts."""
    from jshi.vision.scene import encoded_view

    spent = False
    plans = {key for key, claim in claims.items() if claim.get('指向') == '计划或邀请'}
    for key, claim in claims.items():
        state = ctx.speakers[key]
        noun = claim.get('场所名词', '').strip()
        past = (claim['指向']=='回指' and claim.get('关系')=='另一处' and not claim.get('换处原话')
                and claim.get('称呼') in ('',noun) and claim.get('参照词') and ctx.views.get(claim['回指图']))
        if (not state['speaker'] or (not past and claim['指向'] != '眼前')
                or claim.get('关系') not in ('本处', '另一处', '同一处')
                or not noun or noun in ('家', '我家', '地方', '屋子')):
            continue
        view = past or state['current']
        words = field_journal.speaker_words(batch[key])
        if not view or noun not in words:
            continue
        concept = not past and not place_admission._NOUN.fullmatch(noun)
        with store._transaction() as db:
            if not past and not concept and not _transition(db, subject, batch, key, state, claim):
                continue
            data = (None if place_evidence.withdrawn(db, subject, view['frame'])
                    else place_recall.image(db, subject, view['frame']))
        if spent or not data or len(words) > 600:
            if concept:
                claim['指向'] = '待核'
            continue
        spent = True
        try:
            images = [('回指原图' if past else '当前原图', encoded_view(data, side=352))]
            def inspect(p, **kw):
                return ask(p, images=images, **kw)
            with background_scope(None, queue_wait=0):
                if past:
                    _review_past(claim, state, words, inspect)
                    continue
                if not concept:
                    plan = None
                    if plans and _same_concept(state, claim) and claim['关系'] == '本处':
                        plan = _preceding_plan(batch, ctx, plans, key)
                    _review_transition(claim, state, inspect, plan=plan)
                    continue
                answer = checked(inspect, TASK,
                                 {'本句': words, '所指词': noun}, schema())
        except Exception:
            # Optional verification must not invalidate unrelated facts in this batch.
            if concept:
                claim['指向'] = '待核'
            continue
        if answer['所指'] == '物件或人物':
            claims[key] = {'指向': '指物'}
        elif answer['所指'] != '镜头所在场所':
            claim['指向'] = '待核'
