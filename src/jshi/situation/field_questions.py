"""Bridge only verified playback and adjacent, attributed replies to SayHello."""
import json
import re

from jshi.textutil import query_terms

from . import field_journal as journal, place_dialogue, place_segments


def current(db, subject, link, at):
    """A saved question follows its fact revision; an inferred one follows its view."""
    session, ref = link['session'], link['ref']
    if ref.startswith('Qplace-'):
        segment = place_segments.active(db, subject, session, at)
        if not segment or segment['id'] != link['segment']:
            return False
        owner = place_segments.owner(db, subject, link['version'])
        if not owner or owner['held'] or owner['room'] or owner['segment'] != segment['id']:
            return False
        visit = place_dialogue.context(db, subject, session, segment, at)
        return visit['visit'] == link['visit']
    row = db.execute("""select * from field_facts where id=? and subject=? and session=? and
                        version=? and active=1 and kind='疑问'""",
                     (ref.removeprefix('Q'), subject, session, link['version'])).fetchone()
    return bool(row and not journal.internal_question(dict(row)) and row['question_state'] != '已解决')


def retire_stale(store, sayhello, subject, session, now):
    """Drop out-of-scope offers without withdrawing a concurrent newer revision."""
    from jshi.sayhello.visual import question_link
    items = [(item, question_link(item)) for item in sayhello.registry.open_field_questions(subject, session)]
    if not items:
        return
    with store._transaction() as db:
        retired = [item for item, link in items if link and not current(db, subject, link, now)]
    for item in retired:
        sayhello.registry.withdraw(subject, item.source_kind, item.source_ref, reason='field_inactive',
                                   version=item.source_version, now=now)


def bind_played(db, subject, session, ident, at, words, place_target, link):
    """Only a complete played question can anchor an answer. Quiet or a greeting cannot."""
    if not link:
        place_dialogue.played(db, subject, session, ident, at, words, place_target=place_target)
        return
    if link['session'] != session or not current(db, subject, link, at):
        return
    if place_target:
        if link.get('segment') and tuple(place_target) != (link['segment'], link['version']):
            return
        place_dialogue.played(db, subject, session, ident, at, words,
                              place_target=place_target, recipient=link['target'])
        if not db.execute("select 1 from field_place_answers where question=?", (ident,)).fetchone():
            return
    else:
        # Without a grounded place offer, require a verbatim completed question.
        # A paraphrase has no verifiable mapping to another pending question.
        row = db.execute("select text from field_facts where id=? and subject=? and session=?",
                         (link['ref'].removeprefix('Q'), subject, session)).fetchone()
        goal = row and row['text'].strip().rstrip('。？！?!')
        questions = re.findall(r'[^。！？!?]+(?=[？?])', words)
        if not goal or not questions or not questions[-1].strip().endswith(goal):
            return
    receipt = dict(link, place=bool(place_target))
    db.execute("update field_inputs set meta=json_set(meta,'$.field_question',json(?)) where id=?",
               (journal.pack(receipt), ident))
    return receipt


def reply_to(db, subject, session, ident, at, speaker, place, speech_breaks):
    """The answer must follow this delivery in this session, with no intervening speaker."""
    if not speaker or speaker.startswith(('input:', 'scene:')):
        return
    prior = db.execute("""select id,event,captured,meta from field_inputs
        where subject=? and session=? and source='交谈陈述'
        and captured>=? and (captured,id)<(?,?)
        order by captured desc,id desc limit 1""", (subject, session, at-30, at, ident)).fetchone()
    if not prior or not prior['event'].startswith('played:') or any(
            prior['captured'] <= t <= at for t in speech_breaks):
        return
    link = json.loads(prior['meta']).get('field_question')
    if (not link or (link['target'] and link['target'] != speaker)
            or (link['place'] and place != prior['id']) or not current(db, subject, link, at)):
        return
    return link, prior['event'].removeprefix('played:'), prior['captured']


def matching_reply(store, subject, session, target, cited):
    """A text answer can arrive as cited feedback, without a microphone event."""
    words = [r for r in cited if not r.visual and r.text]
    if not words or len(words[0].people) != 1 or any(r.people != words[0].people for r in words):
        return
    first = min(words, key=lambda r: r.at)
    with store._transaction() as db:
        match = reply_to(db, subject, session, 0, first.at, first.people[0], None, ())
    if match:
        link, delivery, played = match
        if link['ref'] == f"Q{target['id']}" and link['version'] == target['version']:
            return first, link, delivery, played


def explicit_reply(sayhello, subject, session, match):
    first, link, delivery, played = match
    sayhello.note_field_question_played(subject, link, delivery, now=played)
    sayhello.note_field_question_reply(
        subject, link['ref'], session_id=session, reply_ref=first.material_id, now=first.at,
        link=link, delivery_id=delivery, speaker=first.people[0])


_SHORT = re.compile(r'(?:嗯+|对的?|是的?|没错|不对|不是的?|没有|在|不在|还在|有|没了)[啊呀哦啦呢吧]*')
_NEGATIVE = re.compile(r'没(?!错)|不(?:是|对|在|再|属)|并非|否认|未(?:曾|有|见|在)')
_QUESTION = re.compile(r'[？?]|[吗么呢]$|是否|([\u4e00-\u9fff])(?:不|没)\1|有没有')


def statements(words):
    """A follow-up question cannot supply the object missing from a statement."""
    parts = (s.strip(' ，,。.!！') for s in re.findall(r'[^。！？?!.]+[。！？?!.]?', words))
    return tuple(s for s in parts if s and not _SHORT.fullmatch(s) and not _QUESTION.search(s))


def _terms(text):
    # Match a named object, not single characters or bigrams spanning punctuation.
    return {w for part in re.findall(r'[\u4e00-\u9fff]+|[a-zA-Z0-9]+', text)
            for w in query_terms(part) if len(w) > 1}


def supports_answer(target, row, cited, match):
    """Only the answer and new evidence can support the target, never the residual gap."""
    question, answer = target['text'], row['内容'].strip(' ，,。.!！')
    # With a composite owner the speaker alone cannot identify the subject in question.
    owner = re.split('[与、和，,的]', target.get('owner') or '')[-1]
    topic = _terms(owner) & _terms(question)
    if not topic:
        topic = _terms(re.sub(r'是否|当前|仍然|已经|什么|哪里|哪个|这个|那个', ' ', question))
    spoken = [r.text for r in cited if not r.visual and r.text]
    # A pending observation about the question cannot turn unrelated speech into a reply.
    evidence = spoken or [r.text for r in cited if r.visual and r.text]
    answer_terms = _terms(answer)
    open_slot = re.search(r'谁|哪|什么|怎么|多少', question)
    negative = bool(_NEGATIVE.search(answer))
    if match and not open_slot and len(spoken) == 1:
        text = spoken[0].strip(' ，,。.!！')
        if _SHORT.fullmatch(text):
            return (bool(_NEGATIVE.search(text)) == negative
                    and bool(_SHORT.fullmatch(answer) or topic & answer_terms))
    for words in evidence:
        for text in statements(words):
            if spoken and bool(_NEGATIVE.search(text)) != negative:
                continue
            if topic & answer_terms & _terms(text):
                return True
            # A name or place can fill the requested slot without repeating the question.
            if open_slot and answer_terms and answer in text and (match or (
                    row['记入'] == '所处环境' and re.search(r'哪[一儿里个间]|什么(?:地方|地点|房间)', question))):
                return True
    return False
