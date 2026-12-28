"""Ask about the written form of an already attributed name, once per ambiguity."""
import re
from time import time


def _asked(store, subject, person, options, *, recent=False):
    spellings = set(options)
    return any(row['kind'] == 'name_spelling_asked' and spellings.intersection(row['payload'].get('options', ()))
               and (not recent or 0 <= time() - row['at'] <= 90)
               for row in store.events(subject, person))


def acquaintance_material(store, subject, person):
    state = store.context(subject, person)
    if state.get('name_spelling_question'):
        state.pop('reported_name', None)
        state.pop('confirmed_name_spelling', None)
        options = store.spelling_options(subject, person)
        if _asked(store, subject, person, options):
            state['name_spelling_question'] = '已向本人问过称呼的具体用字，等对方说明，继续当前话题。'
        else:
            state['name_spelling_question'] = ('我记得此人自报称呼的读音，记录中的用字有出入。核清前不用有争议的写法称呼对方。'
                                               '在与本人直接交谈且方便时，顺口请对方用熟悉的词说明用字。')
    return state


def note_spelling_question(store, subject, person, receipt, text, medium):
    query = re.search(r'哪个字|哪一个字|什么字|怎么写|如何写|写法|用字|字形|组个?词|'
                      r'[\u4e00-\u9fff]{2,6}的([\u4e00-\u9fff])(?:字)?[吗呢？?]|还是.{1,12}[？?]', text)
    if not query:
        return
    options = store.spelling_options(subject, person)
    if options and (any(name in text for name in options)
                    or re.search(r'名字|姓名|称呼|最后那个字|最后一个字', text)
                    or query[1] and any(query[1] in n for n in options)):
        store.record(subject, 'spelling:'+receipt, person, 'name_spelling_asked',
                     {'options': list(options), 'medium': medium, 'text': text})


def spelling_recipient(envelope):
    """Only a single independently attributed recipient can have a personal spelling question."""
    if not envelope or envelope.overlap:
        return ''
    lines = envelope.current_utterances
    if any(u.overlap for u in lines):
        return ''
    speakers = [u.speaker for u in lines] or [envelope.speaker]
    if not all(s.status == 'recognized' and s.object_id for s in speakers):
        return ''
    owners = {s.object_id for s in speakers}
    return owners.pop() if len(owners) == 1 else ''


def finish_spelling_question(parts, options):
    """Keep a chosen question answerable aloud and do not greet using its unverified spelling."""
    if len(options) < 2 or not parts:
        return parts
    positions = {i: set(chars) for i,chars in enumerate(zip(*options)) if len(set(chars)) > 1}
    changed = {char for choices in positions.values() for char in choices}
    if not changed:
        return parts
    variants = '|'.join(re.escape(value) for value in (*options, *sorted(changed)))
    quoted = rf'[“「‘"]?(?:{variants})[”」’"]?'
    choice = rf'{quoted}\s*[，,]?\s*还是(?:那个|这个|写成|写作)?\s*{quoted}'
    ambiguous = re.compile(rf'(?:哪个|哪一个|什么)(?:{quoted}|字)|{choice}')
    focus = re.compile(r'名字|姓名|称呼|姓氏')
    related = re.compile(rf'用字|写法|字形|(?:是|用|写)(?:哪个|哪一个|什么字)|(?:哪个|哪一个){quoted}|'
                         rf'怎么写|如何写|还是|组.{{0,3}}词|什么词|哪个词|一个词')
    usable = re.compile(r'组.{0,3}词|举.{0,6}(?:词|例)|(?:说|用|给).{0,8}(?:个词|词语|成语)|'
                        r'偏旁|部首|笔画|左右结构|上下结构|[\u4e00-\u9fff]{1,3}(?:旁|字头|字底|字框)')
    word = re.compile(r'([\u4e00-\u9fff]{2,6})的(?:那?个)?[“「‘"]?([\u4e00-\u9fff])')
    segments = [re.split(r'(?<=[。！？!?])', part) for part in parts]
    questions = []
    has_clue = False
    for i, group in enumerate(segments):
        for j, sentence in enumerate(group):
            if not sentence.strip():
                continue
            if (usable.search(sentence) or any(char in changed and char in phrase
                                               for phrase, char in word.findall(sentence))):
                has_clue = True
            if not sentence.rstrip().endswith(('？','?')) or re.search(r'[他她]的|(?:店|公司|朋友)的?名', sentence):
                continue
            if ((focus.search(sentence) and related.search(sentence)) or
                    re.fullmatch(rf'\s*(?:是)?(?:哪个{quoted}|{choice})(?:字|呢|啊|呀)?[？?]', sentence)):
                questions.append((i, j))
    if not questions:
        return parts
    i, j = questions[0]
    question = segments[i][j]
    if not has_clue and ambiguous.search(question):
        # Keep a conversational preface; replace just the question whose options sound alike.
        lead = re.match(r'^(.*?[，,])\s*', question)
        prefix = lead[1] if lead and not (focus.search(lead[1]) or re.search(quoted, lead[1])) else ''
        referenced = [k for k, chars in positions.items() if any(char in question for char in chars)]
        specific = referenced or list(positions)
        which = '里没听清的字'
        if len(specific) == 1:
            n = specific[0]
            order = '一二三四五六'[n] if n < 6 else str(n+1)
            which = '的最后一个字' if n == len(options[0])-1 else f'的第{order}个字'
        segments[i][j] = prefix + f'你名字{which}，能用它组个词吗？'
    names = '|'.join(re.escape(name) for name in options)
    segments[0][0] = re.sub(rf'^\s*(?:{names})\s*[，,、]\s*', '', segments[0][0], count=1)
    return [''.join(group) for group in segments]


_PERSONAL = re.compile(r'(?:^|[，,。；;])\s*(?:我(?:的)?(?:名字|姓名|称呼)|我姓)')
_MNEMONIC = re.compile(
    r'(?:对[的啊]?|没错)?\s*(?:我(?:的)?(?:名字|姓名|称呼)(?:里|中|的)?|我的)?'
    r'(?P<position>姓|最后一?个?字|第一?个?字|第二个?字|前一个字|后一个字)?'
    r'(?:是|叫|应该写作|写作|写的是|用的是|用)?'
    r'(?P<word>[\u4e00-\u9fff]{2,4})的(?P<character>[\u4e00-\u9fff])(?:字|啊|呀)?')


def _with_character(name, character, position):
    from jshi.recognition.name_sound import similar_spoken_name
    if not re.fullmatch(r'[\u4e00-\u9fff]{1,6}', name):
        return set()
    if position:
        index = (0 if position.startswith(('姓','第一个','第一字','前')) else
                 1 if position.startswith('第二') else len(name)-1)
        indexes = [index] if index < len(name) else []
    elif character in name:
        return {name}
    else:
        indexes = range(len(name))
    candidates = {name[:i] + character + name[i+1:] for i in indexes}
    return {candidate for candidate in candidates if similar_spoken_name(name, candidate)}


def clarified_name(text, options, *, written=False, asked=False):
    """Locate the named character without guessing which of two possible positions changed."""
    from .jev import explicit_name
    options = tuple(dict.fromkeys(options))
    if not options:
        return ''
    line = text.strip().strip(' 。！!，,')
    if any(ch in line for ch in '？?') or re.search(r'[他她](?:的|是|叫)|朋友(?:是|叫|的)|别人(?:是|叫)|不知道', line):
        return ''
    declared = explicit_name(line)
    if written:
        if declared in options:
            return declared
        for name in options:
            if (asked and line == name or re.fullmatch(
                    r'(?:(?:我(?:的)?(?:名字|姓名)|我的称呼)\s*(?:是|写作|写成|写的是)|(?:是|就写|应该写作))'
                    + re.escape(name) + r'(?:这[两几]个字)?', line)):
                return name
    candidates = set(options)
    found = False
    unrelated_lead = False
    for clause in re.split(r'[，,。；;]', line):
        clause = clause.strip()
        if re.search(r'不(?:是|叫)|别用', clause):
            continue
        match = _MNEMONIC.fullmatch(clause)
        if not match or match['character'] not in match['word']:
            if (not found and clause and not explicit_name(clause) and not _PERSONAL.match(clause)
                    and not re.fullmatch(r'对[的啊]?|嗯+|是的|没错', clause)):
                unrelated_lead = True
            continue
        if unrelated_lead and not _PERSONAL.match(clause):
            return ''
        found = True
        candidates = {spelling for name in candidates
                      for spelling in _with_character(name, match['character'], match['position'])}
    return candidates.pop() if found and len(candidates) == 1 else ''


def confirm_spelling(store, subject, session, input_id, person, text, *, written=False, direct=True, label='',
                     review_name=None):
    from .jev import explicit_name
    pending = store.spelling_options(subject, person)
    declared = explicit_name(text)
    personal = bool(declared or _PERSONAL.search(text))
    if not (pending or personal):
        return ''
    recent_question = bool(pending and (written or not direct)
                           and _asked(store, subject, person, pending, recent=True))
    if not (direct or personal or recent_question):
        return ''
    # The spoken form is the base for an independent character explanation. It can occur
    # in a first introduction as well as a correction to an already verified spelling.
    current = declared or store.context(subject, person).get('reported_name') or label
    options = pending or ((current,) if current else ())
    if written and not pending:
        # Ordinary text declarations already have their own source and persistence path.
        if '的' not in text:
            return ''
    name = clarified_name(text, options, written=written and bool(pending), asked=recent_question)
    if name:
        if review_name and review_name(name):
            return ''
        store.record_name_claim(subject, session, input_id, name, text, 'spelling_confirmation',
                                person=person, certainty='confirmed')
    return name
