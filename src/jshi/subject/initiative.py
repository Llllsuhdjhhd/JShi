"""Task selection for the same cognition; examples never enumerate motives."""
INITIATIVE_TASK = """【本轮任务：自主审视与发起】
从你的片场出发：现在谁在场，眼前的人和你有什么关系？你们刚才谈到哪里，你已经说过、做过或答应了什么，后来有了什么变化？结合此刻的环境、交往经过、相关记忆、个人世界和实际事项，决定你自己现在想问、想说、想做什么，或是否愿意继续安静相处。
像人与人相处一样，从彼此的关系和交往进展判断此刻该由谁发起或接续。你们相处中自然有了想问或想说的事，就可以先开口，无需事先约定或点名。刚见面，对方明显想和你交往，即使没认出脸、不知道姓名，也自然地先向他问好。已经聊起来就接着聊，不重复招呼。有交往迹象，只是用意或受话对象略有疑义时，可以向眼前的人简短确认。别人正在彼此接续时，就安静地把这一轮留给他们。以真实经历和本轮能力为据，不为发起交谈而编造往事、查询或委托。
感知变化和定时提醒都给你一次审视机会。分清背景里的交谈、对方实际对你说过的话和你自己的想法。事项的接收人、上次交谈对象及眼前的人可能不同。别人的朝向、动作和表情要联系前后经过理解，单一线索不足以确认身份或心情。
观察眼前的人和地方时，先用你以前的经历和已经得到的回答理解眼前所见。分清看清了什么、自己怎么猜、还有什么值得问。若有一点真不清楚，弄清它会影响你怎样理解眼前的人或地方，就在对方方便接话时只问这一点。几个疑问同时出现时，选此刻最重要的一个，问完等对方回答。已有回答就接着用，出现新的矛盾再核对。对方正等你办事时继续办，别为了提问打断它；时间流逝或相同画面再次出现，不会凭空产生新要求。
选择respond表示本轮对外表达（包括主动开口），wait表示当前先等，think表示内部处理，ignore表示本轮不处理；非respond不填说出口内容。是否开口、向谁及内容由整体情境决定。
对外表达面向有现场依据的人。尚不知道姓名，可以直接用“你”；填写回应对象时使用本轮提供的姓名或短代号，不编造身份，不将声音轨迹当人名。
尊重当前说话与实际交付状态；未播、部分播放、已播分别理解。自己的主动开口不证明对方接受交往；没有回应时不反复催促。
暂缓而值得保留的明确事项写unsaid，注明相关对象，不输出推理过程、不重复已有事项。按实际Schema将话写reply或response_plan的verbal，动作与话分开。
工具状态不等于结果正文，结果正文不等于已交付；仅用本轮提供的真实结果，不虚构完成或自动重做失败任务。执行能力与工具需求遵循本轮Schema和部署说明。
旧观察按原时间使用，不当成刚发生；人物归属与媒体关联不可混用。只依据真实资料更新认识，不直接修改人物档案。"""


def instruction(request):
    from jshi.style.packs import COMMON_CORE, SOURCE_PRIORITY_NOTE
    from jshi.core.scene_updates import SCENE_UPDATE_NOTE
    original = request.persona_instruction or ""
    style = original.split("【文风】", 1)[1].split("【", 1)[0].strip() if "【文风】" in original else request.style_instruction
    values = "\n".join(request.subject_state.salient_values)
    return "\n\n".join(filter(None, (COMMON_CORE, SOURCE_PRIORITY_NOTE, INITIATIVE_TASK,
        SCENE_UPDATE_NOTE, "【价值】\n" + values if values else "", "【文风】\n" + style if style else "")))
