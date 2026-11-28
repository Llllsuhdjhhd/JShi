"""Dynamic bounded JEV questions. No generation, controls or persistence here."""
from .policies import choice

VERSION = 'jev-native-v3'
REPLY_INSTRUCTION = '按已接受的入口和短答许可生成自然短答。只输出Schema规定的reply，不选择档位、不重新辨人、不作工具或记忆承诺。'


def entry_questions(lines, schema):
    questions = {}
    for row in lines:
        i = row['i']
        candidates = {'unknown': '无法合理选择人物'}
        candidates.update({c['p']: '人物候选' for c in row.get('candidates', [])
                           if c.get('source') != 'temporary_voice'})
        if row.get('identity') != 'unresolved' and row.get('p'):
            candidates[row['p']] = '本句人物'
        allowed = schema['properties']['items']['items']['properties']['person']['enum']
        candidates = {p: v for p, v in candidates.items() if p in allowed}
        questions[f'p{i}'] = choice(f'I{i}是谁说的。结合本句声音、现场、连续性和有效视觉；同轨、惯常角色不能独立确认；暂归重复不升级', candidates)
        questions[f'c{i}'] = choice(f'I{i}人物确定度；joint.confirmation为同一人物三档分数达标，分数上confirmed；有具体现场反证仍可复核，confirmation_conflict须消歧，身份确认不决定交往；unknown人物必须unknown',
                                   {'confirmed': '确认', 'tentative': '暂归', 'unknown': '未知'})
        questions[f'a{i}'] = choice(f'I{i}是否涉及匠石。依据点名、有效面向设备、语义问答或未转向的持续交谈；时间接近不单独授予许可。旧招呼、同话题、匠石自己的插话不能证明。先看外部双方（含另一AI或设备）的问答承接，不要求先确认姓名；自身输出不是交往证据，补识别碎片不是新呼唤。uncertain须有具体关联而非仅对象未知；旁聊、媒体、无依据选other',
                                   {'direct': '明确交往', 'linked': '已有具体关联但有缺口', 'other': '背景或无关联依据'})
        questions[f'e{i}'] = choice(f'I{i}意思是否足够处理。问完等别人回答不是未完，ASR定稿不等于说完；不补写半句',
                                   {'complete': '完整可处理', 'incomplete': '必须等后文', 'uncertain': '完整度不明'})
    questions['effect'] = choice('结合外部上下文判断当前表达。播放中受话人向匠石纠正、补充或追问而接过话轮，选redirect让出旧回答，未说完也先听。附和、旁聊或背景声且原表达仍合适选keep。明确制止或撤回参与选stop。给出当前外部依据',
                                 {'keep': '保持', 'stop': '停止表达', 'redirect': '转向', 'uncertain': '不明'})
    questions['work'] = choice('停止表达后是否还有独立操作，如取消下载；没有停止要求选none',
                               {'none': '无', 'required': '有操作', 'uncertain': '不明'})
    if 'V0' in schema['properties']['decision_refs']['items']['enum']:
        questions['visual_contact'] = choice('本批话语是否已一并处理V0的视觉线索？仅时间相近或依据不足时保留独立线索',
                                             {'covered': '同一事件且本批已处理', 'separate': '独立或不确定'})
    if len(questions) > 16:
        raise ValueError('question_limit')
    return questions


def pick(result, key, threshold):
    answer = result.answers.get(key, {})
    if result.status != 'success' or answer.get('confidence') is None or answer['confidence'] < threshold:
        raise ValueError('low_confidence:' + key)
    return answer['choice']


def decode_entry(result, lines, questions, threshold):
    selected, pending, items, relations, expressions = [], [], [], [], []
    for row in lines:
        i = row['i']; ref = row['evidence_ref']
        p,c,a,e = (pick(result, f'{k}{i}', threshold) for k in 'pcae')
        if p not in questions[f'p{i}']['criteria'] or (p == 'unknown') != (c == 'unknown'):
            raise ValueError('person_conflict')
        items.append({'i': i, 'person': p, 'certainty': c, 'why': '程序记录：原生人物选择，非模型解释'})
        relations.append(a); expressions.append(e)
        if a != 'other':
            if e == 'incomplete': pending.append(ref)
            else:
                selected.append(ref)
                if e == 'uncertain': pending.append(ref)
    effect = pick(result, 'effect', threshold); work = pick(result, 'work', threshold)
    if effect == 'uncertain' or work == 'uncertain': raise ValueError('control_uncertain')
    # Participation may have been withdrawn: no continuing interaction is
    # compatible with stopping its old expression. It cannot start a new one.
    if effect == 'redirect' and all(a == 'other' for a in relations):
        raise ValueError('background_control')
    route = 'prepare' if selected else 'wait' if pending else 'background'
    if effect == 'stop':
        route = 'prepare' if work == 'required' and selected else 'background'
        if work == 'required' and not selected: raise ValueError('operation_scope')
        if route == 'background': selected, pending = [], []
    elif work != 'none': raise ValueError('operation_without_stop')
    if effect == 'redirect' and route == 'background': raise ValueError('redirect_scope')
    interaction = 'direct' if 'direct' in relations else 'uncertain' if 'linked' in relations else 'none'
    complete = 'uncertain' if selected and pending else 'incomplete' if pending else 'complete'
    refs = [r['evidence_ref'] for r in lines][:6]
    visual = result.answers.get('visual_contact', {})
    if ('visual_contact' in questions and visual.get('choice') == 'covered'
            and (visual.get('confidence') or 0) >= threshold):
        refs = [*refs[:5], 'V0']
    return dict(participation={'basis':'原生入口控制选择；实际证据见阶段记录',
                              'verdict':'withdraw' if effect == 'stop' else 'continue'},
                items=items, interaction=interaction, utterance_complete=complete, control=effect, route=route,
                process_refs=selected, pending_refs=pending, decision_refs=refs,
                decision_reason='程序组合原生选择；原始答案与分数见阶段记录')


PREPARE = {
    'level': choice('按选中任务选择能力，不按人物重要性；查询、执行、修改、取消或交付工具结果需L1；不明选uncertain',
                    {'L1': '完整能力含工具', 'L2': '展开理解无工具', 'L3': '简短交往无工具', 'uncertain': '不明'}),
    'memory': choice('理解需要历史且当前材料不足才召回；不按暂归人物指定私人记忆', {'yes': '需要', 'no': '不需要', 'uncertain': '不明'}),
    'image': choice('主认知必须检查原图细节且图片可用才带图，旧观察不代表新画面', {'yes': '需要', 'no': '不需要', 'uncertain': '不明'}),
    'route': choice('只有许可齐备、身份确认或暂归、direct、redirect或空闲keep、无需工具历史原图或保存新事实的简单交往可短答；暂归时不用人物材料、不称呼姓名；通用知识不要求人物经历，否则main',
                    {'main': '主认知', 'self_reply': '直接短答', 'uncertain': '不明'}),
    'ack': choice('有明确许可且接话有帮助才需要等待接话；不作答、不承诺、不为旁聊接话', {'yes': '可选接话', 'no': '不需要', 'uncertain': '不明'})}


def decode_prepare(result, threshold):
    level,memory,image,route,ack = (pick(result,k,threshold) for k in PREPARE)
    if 'uncertain' in (level,memory,image,route,ack): raise ValueError('preparation_uncertain')
    if route == 'self_reply' and (level != 'L3' or memory != 'no' or image != 'no'):
        raise ValueError('short_reply_conflict')
    return dict(route=route, level=int(level[1]), recall_memory=memory=='yes', recall_query='',
                main_image='include' if image=='yes' else 'omit',
                reply='', waiting_reply='', reason='程序组合原生处理需求；可选等待接话不阻塞主流程')
