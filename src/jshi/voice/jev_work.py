"""Work and field-writing handoff shared by auditory and visual quick thinking."""
import re


SPEECH_CONTINUATION = '同一人后一句补全前一请求时，先把“问题和条件”与本句合读。先说时机再说动作或速度，原条件仍有效。续修用 revise，work_target 指向原项，交主认知合答，不另发快答。独立的新请求才另办。'
THINKING_TURN = ('判断本轮开口许可时，把只有慢思考在途、尚无待播或播放的时段视为表达空闲。'
                 '旧表达获准暂停或停止后也可让出话轮。此时可以直接快答或先接一句，仍须符合本轮short_chat或waiting许可。')
WORK_TASK = (
    '根据新材料逐项判断它是否改变了在途事项的对象、问题、依据或交付时机。'
    'work_updates按本轮W短号逐项给旧结果的用途：keep沿用，hold暂放，revise修订后回答，end结束。'
    '若卡片附有“待播候选答语”，须核对该待播原话是否已被更新回复取代或与对方最新纠正矛盾；矛盾或已过时选end或revise，不得沿用keep。'
    '暂放时在判断理由中写明重新考虑的条件，独立看图时写入encounter。已发出的慢思考可自然算完。'
    '分别决定旧结果的用途、当前表达怎样交付和新输入怎样接。'
    '要把新材料交给慢思考以修订已有事项，work_target填选revise的那一项短号；其余情况填空字符串。'
    '分别判断两个方向。先问：把旧结果原样交给这个人，能答到这句明确在等的事吗？'
    '能才用work_links把本轮输入短号挂到该W项；keep表示等原结果，也可等work_target指明的修订版。'
    '同场、同一个人或话题相近都可能问的是另一件事。同一句还有独立诉求时，连同未办诉求交给续修或新任务。'
    '等旧结果时这句话已经说完，单等结果选background（独立看图选quiet）；wait及pending_refs只用来等人继续说话。'
    '再问：我这次准备发出的这句原话一旦交付，会替每个旧事项办完多少？'
    '预演这句原话已经完整播给实际受话人，再逐项核对：从这个人的角度，旧目标还有哪件独立的事没办？'
    '当这句话已经向该人完成原目标时选full；写入remaining的每项目的都须在这句交付以后仍有必要。'
    '凡有当场快答或过渡接话，work_coverage必须为每个W写出判断。'
    '完整办完只填{"scope":"full"}；部分办完填partial并在remaining写仍欠的目标；没有办到该目标明确填{"scope":"none"}。'
    '单纯报告进度也选none。full或partial对应的旧项先选keep或hold，work_target只指另需续修的项。'
    '只准备交主任知或静候，没有实际快表达，work_coverage留空。交付回执到达后才结算。'
)
PLAYBACK_TASK = ('对这次列出的待播或正在交付的表达，work_playback单独选择continue继续或恢复、'
                 'pause暂停让话并保留接回机会、stop撤下尚未交付的部分。已说出的内容按播放回执保留。')
INTERRUPTION_TASK = (
    '把这次输入和被打断的表达放在一起判断。先看谁对谁说了什么、已经确认播完哪几句，再决定怎样回应。'
    '结合上下文辨明新输入的对象和用意，分别判断旧事项、播放和这次回应。同一句话可能有不同用意，不按字面套用处理方式。'
    '打断本身不产生补答义务。只开始播放的句子无法确定听到了哪几个字。'
)
VISUAL_INTERRUPT_TASK = (
    'quiet只表示本次看图不另开口。慢思考仍在处理时也可能已经开播，当前表达与播放回执优先。'
    '继续注视、停留、嘴唇微张、同场无变化、旧观察或仅想等对方说话，都不足以打断。'
    '结合受话人、当前表达和完整观察，判断这次变化是否必须立即打断。核对否定、推测、旁人动作与先后顺序，只有充分的新依据才可打断。'
    '干预现有交谈时填写work_interrupt，evidence填“可核对的当前观察”中本次请求的O号，reason说明这条观察与交谈对象的关系和现在必须采取行动的理由。'
    'effect选interrupt表示必须打断播放或暂放、撤改在办回答，respond表示保持原回答但有独立的新互动需要开口，resume表示先前暂放或暂停的条件已解除。'
    '用work_updates和work_playback给出相应处置。依据不足时省略work_interrupt，保持原事项和播放现状，不自行恢复先前暂停的表达。'
)
RECHECK_TASK = (
    '仍需重新判断的原话曾经等待旧答。按当时原意、实际交付的内容和眼下的交往，重新决定还需要如何接手。'
    '原话保留原来的发生时刻。已经答到的部分沿用回执，未办的问题继续处理，当时的开口机会也可能已经过去。'
)
FIELD_TASK = (
    '写场交接记录列出实际写场进度和已入场的认识。区分某项正在整理、已经入场以及本轮新证据。'
    '以现有记录核对已覆盖的依据，缺少回执时保留未知；只把新得到或有证据修正的认识交给写场。'
)


def handoff_material(source):
    handoff = {}
    for key in ('可核对的当前观察', '近期表达中断'):
        if key in source:
            handoff[key] = source[key]
    offered = source.get('slow_work')
    if isinstance(offered, dict):
        cards = {ref: card for ref, card in offered.items() if isinstance(card, dict)
                 and isinstance(ref, str) and re.fullmatch(r'W[1-9]\d*', ref)}
        if cards:
            handoff['在途慢思考'] = cards
    state = source.get('playback_state', source.get('state'))
    if '在途慢思考' in handoff and state in ('playing', 'paused', 'queued'):
        handoff['待判断的播放状态'] = {'playing':'播放中','paused':'已暂停','queued':'尚待播放'}[state]
    field = source.get('field_handoff')
    if isinstance(field, dict):
        writing = {key: value for key, value in field.items() if key != '仍需重新判断的原话'}
        if isinstance(writing.get('writers'), list):
            writing['writers'] = [
                {**w, '材料摘要': (w['材料摘要'][:60] if isinstance(w.get('材料摘要'), str) else w.get('材料摘要'))}
                if isinstance(w, dict) and '材料摘要' in w else w
                for w in writing['writers']
            ]
        if writing:
            handoff['写场交接记录'] = writing
        if field.get('仍需重新判断的原话'):
            handoff['仍需重新判断的原话'] = field['仍需重新判断的原话']
    return handoff


def handoff_instruction(material, schema, *, input_refs, speech=False):
    notes = []
    if cards := material.get('在途慢思考'):
        notes.append(WORK_TASK + (SPEECH_CONTINUATION + THINKING_TURN if speech else ''))
        schema['properties'].update(
            work_updates={'type': 'object', 'properties': {
                ref: {'type': 'string', 'enum': ['keep', 'hold', 'revise', 'end']} for ref in cards},
                'required': list(cards), 'additionalProperties': False},
            work_target={'type': 'string', 'enum': ['', *cards]})
        schema['required'] = [*schema['required'], 'work_updates', 'work_target']
        schema['properties']['work_links'] = {'type': 'object', 'properties': {
            ref: {'type': 'string', 'enum': list(cards)} for ref in input_refs}, 'additionalProperties': False}
        scope = {'type': 'object', 'properties': {
            'scope': {'type': 'string', 'enum': ['none', 'full', 'partial']},
            'remaining': {'type': 'string', 'maxLength': 160}}, 'required': ['scope'], 'additionalProperties': False}
        schema['properties']['work_coverage'] = {'type': 'object', 'properties': {
            ref: scope for ref in cards}, 'additionalProperties': False}
    if '待判断的播放状态' in material:
        notes.append(PLAYBACK_TASK)
        schema['properties']['work_playback'] = {'type':'string', 'enum':['continue','pause','stop']}
        schema['required'] = [*schema['required'], 'work_playback']
    if '可核对的当前观察' in material:
        notes.append(VISUAL_INTERRUPT_TASK)
        schema['properties']['work_interrupt'] = {
            'type': 'object', 'properties': {
                'effect': {'type': 'string', 'enum': ['interrupt', 'respond', 'resume']},
                'evidence': {'type': 'string', 'pattern': '^O[1-9][0-9]*$'},
                'reason': {'type': 'string', 'minLength': 1, 'maxLength': 120}},
            'required': ['effect', 'evidence', 'reason'], 'additionalProperties': False}
    if '待判断的播放状态' in material or '近期表达中断' in material:
        notes.append(INTERRUPTION_TASK)
    if '写场交接记录' in material:
        notes.append(FIELD_TASK)
    if '仍需重新判断的原话' in material:
        notes.append(RECHECK_TASK)
    return ''.join('\n\n' + note for note in notes)


def reconcile_wait(data, material, input_refs, *, before=(), playing_work=None):
    """Resolve contradictory waits only when the whole current speech scope is known."""
    pending = data.get('pending_refs')
    links = data.get('work_links', {})
    updates = data.get('work_updates')
    target = data.get('work_target')
    cards = material.get('在途慢思考')
    refs = data.get('decision_refs')
    if (data.get('route') != 'wait' or data.get('interaction') != 'direct'
            or data.get('process_refs') != [] or data.get('work_coverage') or not cards
            or not isinstance(pending, list) or not pending or not isinstance(refs, list)
            or not all(isinstance(ref, str) and ref in input_refs for ref in pending)
            or len(set(pending)) != len(pending) or not isinstance(links, dict)
            or not isinstance(updates, dict) or updates.keys() != cards.keys()
            or not all(isinstance(ref, str) and ref in cards for ref in links.values())
            or set(pending) | links.keys() != set(input_refs)
            or not all(ref in refs for ref in input_refs)):
        return data, ''
    complete = data.get('utterance_complete')
    state = material.get('待判断的播放状态')
    # A direct, complete interruption with an explicit pause and only
    # held owners cannot be waiting for either more speech or a kept answer.
    taking_floor = (state == '播放中' and data.get('control') == 'redirect'
                    and pending == list(input_refs) and links.keys() == set(input_refs)
                    and all(updates[ref] == 'hold' for ref in links.values()))
    if ((state == '已暂停' or taking_floor) and data.get('work_playback') == 'pause'
            and data.get('control') in ('redirect', 'keep') and complete == 'complete'
            and target == '' and not set(before).intersection(input_refs)
            and all(action in ('keep', 'hold') for action in updates.values())):
        # A held answer cannot own a follow-up. Keep the pause and explicit
        # holds, but let the complete question proceed to the normal handoff.
        valid = {iid: ref for iid, ref in links.items() if updates[ref] == 'keep'}
        return {**data, 'route': 'prepare', 'pending_refs': [], 'process_refs': list(input_refs),
                'work_links': valid}, 'complete_speech_during_pause'
    if (isinstance(target, str) and updates.get(target) == 'revise'
            and all(action in ('keep', 'hold') for ref, action in updates.items() if ref != target)
            and pending == list(input_refs) and all(ref == target for ref in links.values())):
        keeping = not state and not data.get('work_playback') and data.get('control') == 'keep'
        if keeping and complete == 'incomplete':
            # No revision can start while the speaker still owns the floor.
            return {**data, 'work_updates': {**updates, target: 'hold'}, 'work_target': '',
                    'work_links': {}}, 'unfinished_revision_waits_for_speech'
        # A correction can precede playback of the very answer it revises.
        # Only honor an explicit pause of that same versioned work, never
        # infer an interruption of a different player from the correction.
        participation = data.get('participation')
        revising = (data.get('control') == 'redirect' and isinstance(participation, dict)
                    and participation.get('verdict') == 'continue'
                    and ((not state and not data.get('work_playback'))
                         or (state in ('播放中', '已暂停') and data.get('work_playback') == 'pause'
                             and playing_work == target)))
        if (keeping or revising) and complete == 'complete' and links.keys() == set(input_refs):
            return {**data, 'route': 'prepare', 'pending_refs': [],
                    'process_refs': pending}, 'complete_inputs_revise_work'
    return data, ''


def read_work(data, material, *, can_target, input_refs, speaking=False):
    """Only a complete decision over this request's work references can update them."""
    cards = material.get('在途慢思考')
    if not cards:
        return {}, '', '', {}, {}
    updates, target = data.get('work_updates'), data.get('work_target')
    if (not isinstance(updates, dict) or updates.keys() != cards.keys()
            or any(value not in ('keep', 'hold', 'revise', 'end') for value in updates.values())
            or not isinstance(target, str) or target and (not can_target or updates.get(target) != 'revise')):
        raise ValueError('在途事项处置不完整，或续修目标与本轮判断不符')
    playback = data.get('work_playback', '')
    if '待判断的播放状态' in material:
        if playback not in ('continue', 'pause', 'stop'):
            raise ValueError('本轮表达的播放判断缺失或无效')
    elif playback:
        raise ValueError('本轮未提供可处置的播放状态')
    links = data.get('work_links', {})
    if (not isinstance(links, dict) or not links.keys() <= set(input_refs)
            or any(not isinstance(ref, str) or ref not in cards or (updates[ref] != 'keep' and ref != target)
                   for ref in links.values())):
        raise ValueError('等待关系必须使用本轮输入并指向沿用或正在续修的事项')
    pending = data.get('pending_refs')
    if isinstance(pending, list) and any(isinstance(ref, str) and ref in links for ref in pending):
        raise ValueError('同一输入不能同时等待旧结果和等待续听')
    coverage = data.get('work_coverage', {})
    if not isinstance(coverage, dict) or not coverage.keys() <= cards.keys():
        raise ValueError('答复覆盖范围必须指向本轮列出的事项')
    if speaking and coverage.keys() != cards.keys():
        raise ValueError('本轮准备了快表达，必须逐项说明对每个在途目标是none、partial还是full')
    normalized = {}
    for ref, detail in coverage.items():
        if not isinstance(detail, dict) or detail.keys() - {'scope', 'remaining'}:
            raise ValueError('答复覆盖说明的字段无效')
        scope, remaining = detail.get('scope'), detail.get('remaining', '')
        if not isinstance(remaining, str) or len(remaining) > 160:
            raise ValueError('剩余目标必须为160字以内的文字')
        if scope == 'none':
            # Providers sometimes explain why the goal is still outstanding in
            # remaining. No part is being claimed, so this cannot change its goal.
            continue
        if updates[ref] not in ('keep', 'hold'):
            raise ValueError('交付回执到达前须保留拟替答的旧事项')
        if (scope not in ('full', 'partial') or bool(remaining.strip()) != (scope == 'partial')):
            raise ValueError('完整替答不留待办，部分替答必须说明仍欠的目标')
        normalized[ref] = {'scope': scope, 'remaining': remaining.strip()}
    return dict(updates), target, playback, dict(links), normalized



REMAINING_TASK = (
    '你是匠石的快思考。先前的快答已部分交付，慢思考现在把同一件事交回来，请在开口前核对这笔待办。'
    '从原目标、当前受话人和仍欠的事项还原谁需要得到什么。委托人可能请你向另一人行动。'
    '有后续交代时按先后合读补充、更正和关联发言，区分说明和实际请求。关联本身不代表对方要求逐项回答。'
    '原问题已经答过，后来的追问仍可能需要新回答。'
    '已播回执只证明实际说出的部分，未确认播完的旧句不妨碍交付有依据的新内容。'
    '逐条比较实际已播原话、收到这句话的人和候选慢答。只引用这次提供的D号回执；同名或身份未明时保留不确定。'
    '仅开始播放的原话保留为未知。没有确认已播的回执时仍可交付有依据的新内容；候选只是整段复述且缺少新依据时选hold。'
    '若回执足以证明目标已向相应的人全部完成，选covered，引用直接证明它的回执，保持安静。'
    '若仍欠目标而候选中有能办到的新内容，选keep，按原顺序列出需要交付的完整段号。'
    '填after_delivery_remaining时假设保留段已经全部播完，先扣除其中已回应的请求，只写匠石仍承担的具体未办目标。'
    '说明不知道或请对方补充，若未承诺继续办理，也算已经回应。未确认播完的旧句、核对提示、对方介绍的细节或礼貌收尾不产生待办。'
    '没有仍承担的目标就填空串。明确承诺还会给结果时要保留待办。'
    '若仍欠目标而候选为空、都已说过或未能解决，就选hold并写清仍待核的事。'
    '只作交付判断，reason简述依据。'
)


WAITER_TASK = (
    '你是匠石的快思考。同一旧事项已经交付，逐句核对挂在它名下的原话。'
    '从每句原话及说话人还原这人等的具体答案或行动，再查看实际播给此人的各段原话。'
    '逐项判断D回执的内容是否已经答到K原话所求。同一受话人、同一个话题或曾被挂在旧任务上，都不能单独证明它得到回应。'
    '已经答到选covered，引用足以证明交付的D号。内容答非所问、仍有未办请求、该人没收到或无法核实时选recheck，'
    '让新的快思考带着原话和现有回执重新决定如何接。每个K只判断一次，reason简述依据。'
)


def receipt_material(delivered):
    receipts = {}
    for index, row in enumerate(delivered or (), 1):
        if not isinstance(row, dict) or not isinstance(row.get('text'), str) or not row['text'].strip():
            return None
        recipients = row.get('recipients', ())
        if not isinstance(recipients, (tuple, list)) or any(not isinstance(name, str) for name in recipients):
            return None
        receipts[f'D{index}'] = {'已播原话': row['text'], '交付对象': [name for name in recipients if name.strip()]}
    return receipts


def refs_schema(values, kind='string'):
    items = {'type': kind}
    result = {'type': 'array', 'uniqueItems': True, 'items': items}
    if values:
        items['enum'] = list(values)
    else:
        result['maxItems'] = 0
    return result
