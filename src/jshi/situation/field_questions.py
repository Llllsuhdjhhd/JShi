"""Bridge only verified playback and adjacent, attributed replies to SayHello."""
import json
import re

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


def explicit_reply(store, sayhello, subject, session, target, cited):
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
            sayhello.note_field_question_played(subject, link, delivery, now=played)
            sayhello.note_field_question_reply(
                subject, link['ref'], session_id=session, reply_ref=first.material_id, now=first.at,
                link=link, delivery_id=delivery, speaker=first.people[0])
