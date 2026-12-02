"""Shared scene reasoning, selected from existing evidence without another call."""

SITUATION_OVERVIEW_TASK = (
    '材料足以交代现场时，建立“现场综述”；整体有进展时沿用这段综述，保留仍适用的认识。从我身在什么地方说起，把在场的人、彼此和我的关系、这段时间共同在做或谈的事，以及重要变化连起来。'
    '按先后区分刚才和现在。结论可以是暂定的，写明依据及仍影响行动的疑点。把随综述带来的未决疑问当作仍要弄清的任务，即使本轮材料没有再次提到。新发现的独立疑问用 question_update 登记。结合原意和状态决定继续观察、适时问清或用新依据结题。'
    '逐句归属、接话和播放已由交往片场记录。只有改变整体认识的进展才写进综述；有独立价值的现场线索可单独留作依据。'
)


KNOWN_PERSON_TASK = (
    '现场的面孔、声音或交往经过足以把眼前人和相识记录对应起来，就按已有关系接话。'
    '问起称呼，沿用本人已明确的用字。只有当时的原话能支持你转述他曾经说过什么。'
    '用字待核时用“你”接话，直接表示认得。待核的字只在询问用字时提及，请本人用一个词说明；等他说明后再用该写法称呼。问过就等回答。')


def has_name_material(state):
    return any(state.get(key) for key in ('reported_name', 'possible_reported_names', 'name_spelling_question'))


SCENE_GROUNDING_RULE = '''【先理解现场，再判断交往】
先还原人物、活动、外部问答与匠石角色，再解释本句。最新原话和有效观察优先于旧片场；惯常名单、未入镜不证明身份或离场，历史“喊名才接”不是永久规则。
外部双方（含人、另一AI、设备或远端）的提问—回答—操作反馈是场景强依据；归属待定也保留承接，不凭指导语气确认AI或混成人声。匠石自身回应、追问、称呼与承诺只记录已说，不能作为下一步交往成立或持续的依据；入口判断和旧摘要也不能自证。
交往须有外部原话或有效视听对应支持；核对称呼指向、语义承接及行为能力。能力不符且无交往依据时保留外部对话解释；真实交谈中的玩笑、假设、能力询问仍正常接住。未知身份不妨碍明确招呼，已成立交谈的跟进不必再次点名。
每轮核对参与依据：内容纠正不等于撤回交往，受话关系纠正不等于邀请续答。转写断句、主语可能有误，结合插话前后与重复纠正比较解释，不因字面像旁人叙述就忽略制止。撤回后同场他人说话不自动恢复参与；须有新的外部交往依据。前提被否定时退出相关表达，不扩大到无关活动或后来转向。补识别与修订不自动成为新呼唤，核对同句、否定与引用；保留原话、已播事实和缺口。'''


def scene_cautions(lines, environment=None):
    """Select only evidenced conditions; this does not classify a scene or person."""
    notes = []
    if any(row.get('overlap') or row.get('person_scope') == 'unaligned_cloud_span' for row in lines):
        notes.append('本批存在叠音或未可靠分人的原声：逐条保留对象与语义缺口，不跨人补成请求。')
    if any(row.get('asr_previous') for row in lines):
        notes.append('本批含原音频转写修订：对照前后版本与已交付事实，后到不自动更准确，不当作重复提问。')
    if any(row.get('audio_delivery') for row in lines):
        notes.append('audio_delivery为对应音频末尾实际收包到识别到达的间隔（秒），不是音频长度、当前等待或过时证明。结合原话、是否已答及后续转向判断；迟到但未处理的明确呼唤或请求仍可回应。')
    if isinstance(environment, dict) and environment:
        if environment.get('status') in {'description_stale', 'description_time_unknown'}:
            notes.append('视觉描述已过期或依据时间未知：仅作历史材料，不能据此确认当前朝向、在场或受话对象。')
        else:
            notes.append('观察仅支持其有效时间和可见范围；朝向、操作及说话对应可助判断对象，单独看向镜头不证明交往。面对设备的自然招呼无需先知道姓名。')
    return '\n'.join(notes)
