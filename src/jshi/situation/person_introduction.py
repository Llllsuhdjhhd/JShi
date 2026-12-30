"""Keep the introducer, the person being discussed and a measured face distinct."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from . import field_journal as journal


# The normal path is the organizer's structured 他人介绍. Rescue only a whole,
# explicit short introduction when it omitted the name or updated the speaker.
# Bare 叫 can express an action ("他叫外卖", "他叫小王开会"). Never infer a
# name from it alone or a repetition of it. The organizer can still explicitly
# identify an introduction, and a separate naming/confirmation can use it.
# “他就是…” alone can name a profession, an object, etc.; require corroboration.
_STATEMENT = re.compile(
    r'(?:对[，, ]*)?(?:(?P<side>[左右])(?:侧|边)(?:的)?(?:这位|那位|男孩|女孩|少年|小孩|孩子|男子|女子)'
    r'|他|她|这位|那位)(?:的)?(?P<verb>名字叫|名字是|就是|是)'
    r'(?P<name>[\u4e00-\u9fff]{2,8}|[a-zA-Z]{2,24})[。！!.]?')
_SIDE = re.compile(r'([左右])(?:边|侧)')
_NON_NAMES = ('我', '你', '他', '她', '什么', '谁', '怎么', '这个', '那个', '一下', '不是', '可能')


@dataclass(frozen=True)
class Proposal:
    name: str
    speaker: str
    label: str
    fact: int | None = None
    reason: str = ''


def _context(db, subject, session, row, speaker, name):
    """Prior human mention can corroborate a name. Playback can only fix a referent."""
    at = row['captured']
    repeated, side = False, ''
    for prior in db.execute("""select id,source,captured,text,meta from field_inputs
            where subject=? and session=? and source='交谈陈述' and captured between ? and ?
            and id<>? order by captured desc,id desc limit 12""",
            (subject, session, at-30, at, row['id'])):
        meta = json.loads(prior['meta'])
        if (journal.statement_speaker(meta) == speaker and not meta.get('speaker_candidate')
                and re.match(r'(?:他|她|这位)(?:的)?(?:名字)?叫' + re.escape(name)
                             + r'[啊呀么吗呢]?(?:[？?，,。！!]|$)', journal.speaker_words(prior))):
            repeated = True
        if not side and at-prior['captured'] <= 8 and (words := meta.get('played_words')):
            sides = set(_SIDE.findall(words))
            side = next(iter(sides)) if name in words and len(sides) == 1 else '-'
    return repeated, side if side != '-' else ''


def _speaker_card(row, speaker, label):
    binding = json.loads(row['track_binding'] or 'null') or {}
    identity = json.loads(row['details'] or '{}').get('身份')
    return (speaker and speaker == journal._binding_owner(binding)
            or label and label in (row['owner'], identity))


def _other_person(db, subject, session, at, speaker, label, side):
    """Use contemporaneous sightings, never later sightings or the last loose label."""
    others = []
    speaker_seen = False
    for row in db.execute("""select * from field_facts where subject=? and session=?
        and active=1 and kind='人物现况' and last_seen between ? and ? and captured<=?""",
        (subject, session, at-10, at, at)):
        detail = json.loads(row['details'] or '{}')
        if detail.get('在场') != '可见':
            continue
        binding = json.loads(row['track_binding'] or 'null') or {}
        segment = binding.get('segment') or {}
        if _speaker_card(row, speaker, label):
            if not segment.get('conflict') and not segment.get('identity_pending'):
                speaker_seen = True
            continue
        if side and set(_SIDE.findall(detail.get('位置', '') or row['owner'])) != {side}:
            continue
        # A directional description can identify the *card* despite a disputed
        # tracker. No biometric evidence is inferred or copied into this claim.
        if not side and (segment.get('conflict') or segment.get('identity_pending')):
            return None
        if binding.get('withdrawn_owner') == speaker or binding.get('local_hidden'):
            return None
        others.append(row['id'])
    if len(others) == 1 and (side or speaker_seen):
        return others[0]


def prepare(db, subject, session, row, labels):
    if row['source'] != '交谈陈述':
        return None
    words = journal.speaker_words(row)
    match = _STATEMENT.fullmatch(words)
    if not match:
        return None
    name = match['name']
    meta = json.loads(row['meta'])
    speaker = journal.statement_speaker(meta)
    label = journal.speaker_label((meta.get('owners') or {}).get(speaker) or labels.get(speaker), speaker)
    if not speaker or meta.get('speaker_candidate') or meta.get('speaker_status') not in ('confirmed', 'recognized'):
        return Proposal(name, speaker, label, reason='介绍人归属待核')
    if name == label or name.startswith(_NON_NAMES) or name.endswith(('吗', '呢', '吧', '了')):
        return None
    if len(name) > 4 and not name.isascii():
        return Proposal(name, speaker, label, reason='称呼中可能包含外号，等待确认')
    repeated, side = _context(db, subject, session, row, speaker, name)
    if match['verb'] in ('就是', '是') and not repeated:
        return Proposal(name, speaker, label, reason='缺少独立称呼依据')
    fact = _other_person(db, subject, session, row['captured'], speaker, label, match['side'] or side)
    return Proposal(name, speaker, label, fact, '' if fact else '未能唯一对应被介绍人')


def conflicts(item, target, cited, proposals, labels):
    """Block a bad write before the speaker's description and history are polluted."""
    if item['类别'] != '人物现况' or item['操作'] in ('撤回', '已解决'):
        return False
    for row in cited:
        if row['source'] != '交谈陈述':
            continue
        hint = proposals.get(row['id'])
        if not hint and item.get('称呼来源') != '他人介绍':
            continue
        meta = json.loads(row['meta'])
        speaker = journal.statement_speaker(meta)
        label = journal.speaker_label((meta.get('owners') or {}).get(speaker) or labels.get(speaker), speaker)
        if item.get('称呼来源') == '他人介绍' and item.get('称呼'):
            words = journal.speaker_words(row)
            if item['称呼'] in words and (not speaker and 'speaker_status' in meta
                    or re.search(r'[？?]', words) and not re.search(r'[。！!]', words)):
                return True
        if hint and ((not hint.speaker and 'speaker_status' in meta) or item.get('称呼来源') == '自述'):
            return True
        if target and _speaker_card(target, speaker, label):
            return True
        if label and label in (item.get('对象'), item.get('称呼'), (item.get('细项') or {}).get('身份')):
            return True
        if speaker and speaker == journal._binding_owner(item.get('轨迹对应')):
            return True
        if hint and hint.fact and (not target or target['id'] != hint.fact):
            return True
    return False


def submit(db, subject, session, row, proposal, receipt):
    """A rejected description must not hide a separately grounded introduction."""
    if db.execute("""select 1 from field_identity_claims where subject=? and session=?
              and kind='person' and json_extract(evidence,'$.input')=?""",
              (subject, session, row['id'])).fetchone():
        return
    outcome = {'操作': '不写', '依据': [row['id']], '目标': proposal.fact}
    if proposal.fact is None:
        outcome.update(原因=proposal.reason, 处置='人物介绍待核')
    else:
        item = {'类别': '人物现况', '称呼来源': '他人介绍', '介绍人': proposal.label, '称呼': proposal.name}
        journal._remember_late_introduction(db, subject, session, proposal.fact, item, [row])
        claim = db.execute("""select id from field_identity_claims where subject=? and session=?
                   and kind='person' and fact=? and name=? and json_extract(evidence,'$.input')=?""",
                   (subject, session, proposal.fact, proposal.name, row['id'])).fetchone()
        if claim:
            outcome.update(处置='提交人物介绍', 申请=claim['id'])
        else:
            outcome.update(处置='人物介绍待核', 原因='已有申请或后续修正')
    receipt.append(outcome)
