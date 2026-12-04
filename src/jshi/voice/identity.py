from __future__ import annotations
from dataclasses import replace
import math
import re
from time import monotonic
from uuid import uuid4


from jshi.core.envelope import SpeakerEvidence
from jshi.recognition import CarrierEntry, ObjectProfile, new_object_id
from jshi.recognition.port import SpeakerCandidate
from jshi.subject.domain import HistoryKind, HistoryRecord


INTERNAL_PREFIX = '未命名访客'
# Default for cloud/unconfigured sources; local callers pass their active model's setting.
VOICEPRINT_CONFIRM_THRESHOLD = 0.65


def internal_name(profiles) -> str:
    """Numbers are never reused: a named visitor keeps the old internal name as an alias."""
    used = [int(m.group(1)) for p in profiles.list() for name in (p.label, *p.aliases)
            if (m := re.fullmatch(INTERNAL_PREFIX + r' (\d+)', name))]
    return f'{INTERNAL_PREFIX} {max(used, default=0) + 1}'


def normalize_reported_name(name: str) -> str:
    """Remove naming-answer particles, retaining the original utterance elsewhere."""
    name = name.strip().strip('。！!，, ')
    name = re.sub(r'(?:就好|就行|即可)$', '', name).strip()
    return re.sub(r'^([\u4e00-\u9fff]{2,5}|[A-Za-z][A-Za-z ]*)[啊呀啦]$', r'\1', name)


def save_reported_name(profiles, state, subject, object_id, name, *, event_id, basis, **details):
    """A name labels this person; duplicates never select or merge another person."""
    name = normalize_reported_name(name)
    from jshi.recognition.name_sound import similar_spoken_name
    from jshi.recognition.spoken_names import WRITTEN_OR_SPELLED
    profile = profiles.get(object_id)
    if profile and basis not in WRITTEN_OR_SPELLED:
        close = next((n for n in (profile.label,*profile.aliases) if n!=name and similar_spoken_name(n,name)), '')
        if close and name not in (profile.label,*profile.aliases):
            if state:
                state.record_name_claim(subject, details.get('session',''), details.get('input_id') or event_id,
                    name, details.get('original_text',name), basis, person=object_id, certainty='confirmed')
            return close
    duplicates = [p.object_id for p in profiles.find_by_names(name)
                  if p.object_id != object_id and p.status != 'rejected']
    if state is not None:
        state.record(subject, event_id, object_id, 'reported_name',
                     {'name': name, 'basis': basis, 'status': 'self_reported',
                      'same_name_people': duplicates, **details})
    if profile is None:
        profiles.create(ObjectProfile(object_id, name, status='provisional', source='voice_anonymous'))
    elif profile.label != name:
        profiles.rename(object_id, name, keep_alias=not similar_spoken_name(profile.label,name))
    if state and basis in WRITTEN_OR_SPELLED:
        state.record_name_claim(subject, details.get('session',''), details.get('input_id') or event_id,
            name, details.get('original_text',name), basis, person=object_id, certainty='confirmed')
    return name


def name_correction(text: str, current: str, *, anonymous: bool) -> str:
    """A typed claim of one's own name. Returns the new name, or '' if none is clear."""
    text = text.strip()
    patterns = [r'我(?:其实|实际上|真的)?(?:是|叫)\s*(?P<new>[^，,。！!？?\s]{1,20})\s*[，,]?\s*(?:不是|不叫)\s*(?P<old>[^，,。！!？?\s]{1,20})',
                r'我(?:其实)?(?:不是|不叫)\s*(?P<old>[^，,。！!？?\s]{1,20})\s*[，,]?\s*(?:我)?(?:是|叫)\s*(?P<new>[^，,。！!？?\s]{1,20})',
                r'(?:我的)?名字(?:应该|其实)?(?:是|叫)\s*(?P<new>[^，,。！!？?\s]{1,20})']
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        old = match.groupdict().get('old')
        if old is not None and old != current:
            return ''
        new = match.group('new')
        break
    else:
        if not anonymous:
            return ''
        from .jev import explicit_name
        new = explicit_name(text)
    new = new.strip().rstrip('。！!，,')
    valid = re.fullmatch(r'[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z ]{0,19}', new or '')
    return new if valid and new != current else ''


def canonical_voice_profile(profiles, profile):
    # A legacy spelling artifact is not evidence that two voices are one person.
    return profile


class VoiceIdentities:
    """Diarization ids are session-local; device ids never identify a person."""
    @classmethod
    def for_process(cls, process, subject, session):
        from functools import partial
        from jshi.recognition.name_review import read_name_background, retain_name_conflict
        return cls(process.profiles, subject, session, process.repository,
                   read_background=partial(read_name_background, process),
                   retain_conflict=partial(retain_name_conflict, process, subject, session))

    def __init__(self, profiles, subject_id: str, session_id: str, repository=None, *, read_background=None, retain_conflict=None) -> None:
        self.profiles = profiles
        self.subject_id = subject_id
        self.session_id = session_id
        self.repository = repository
        self.retain_conflict = retain_conflict
        self.read_background = read_background
        self.tracks: dict[str, SpeakerEvidence] = {}
        self.clusters: dict[str, SpeakerEvidence] = {}
        self.associations: dict[str, SpeakerEvidence] = {}
        self.name_questions = {}
        from jshi.recognition.acquaintance import AcquaintanceStore
        self.acquaintance = AcquaintanceStore(repository.path) if repository is not None else None
        self.unassigned = SpeakerEvidence('unassigned', new_object_id(), '声音归属待定', 'unknown', 'unassigned_audio')

    def name_question_played(self, object_id, text):
        from jshi.vision.identity_question import asks_addressee_name
        if asks_addressee_name(text):
            profile = self.profiles.get(object_id)
            if profile and profile.status != 'rejected' and profile.source != 'voice_scene':
                self.name_questions[object_id] = monotonic()
                if self.acquaintance is not None:
                    self.acquaintance.record(self.subject_id, 'question:'+self.session_id+':'+object_id,
                        object_id, 'name_question_played', {'text':text,'session':self.session_id})

    def name_answer(self, evidence, text):
        """A bare name is meaningful only as this person's answer to a played question."""
        target = evidence
        if evidence.method == 'unassigned_audio':
            # A short name often cannot yield an embedding. Only an immediate
            # answer on the addressed track can use the pending dialogue link.
            previous = self.tracks.get(evidence.track_id)
            open_questions = [o for o, at in self.name_questions.items() if monotonic()-at <= 8]
            if not previous or open_questions != [previous.object_id]:
                return ''
            target = previous
        asked = self.name_questions.get(target.object_id)
        if asked is None or monotonic()-asked > 90:
            return ''
        answer = text.strip().strip('。！!，, ')
        answer = normalize_reported_name(re.sub(r'^(?:叫我|名字是|叫)\s*', '', answer))
        if re.match(r'^(?:我|你|他|她|我们|不|没|先|等|随便|好的|谢谢|今天|明天|现在)', answer):
            return ''
        if answer in {'不知道','不告诉你','不想说','随便','好的','你好','没有','不用','是的','不是','为什么','怎么了','听到了','听见了','不需要','谢谢'}:
            return ''
        return answer if re.fullmatch(r'[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z ]{0,19}', answer) else ''

    def associated(self, evidence):
        linked = self.associations.get(evidence.object_id)
        if linked and linked.object_id == evidence.object_id:
            evidence = replace(evidence, label=linked.label)
        elif linked:
            evidence = replace(linked, track_id=evidence.track_id,
                status='unknown', method='voice_continuity', confidence=None, voiceprint_id='') if evidence.method == 'voice_continuity' else replace(linked, track_id=evidence.track_id)
        if evidence.method == 'self_report' or (linked and linked.method == 'self_report'):
            return evidence
        profile = self.profiles.get(evidence.object_id)
        if self.acquaintance is not None:
            reported = self.acquaintance.context(self.subject_id,evidence.object_id)['reported_name']
            if reported and (profile is None or profile.label.startswith(INTERNAL_PREFIX)):
                return replace(evidence,label=reported)  # A usable address, not confirmed identity.
        return replace(evidence, label=profile.label) if profile else evidence

    def canonical(self, profile):
        return canonical_voice_profile(self.profiles, profile)

    def could_repeat_known_name(self, name):
        """A collision can postpone a new profile. It never identifies the current speaker."""
        from jshi.recognition.name_sound import similar_spoken_name, spoken_letters
        if self.acquaintance is None:
            return False
        spellings = self.acquaintance.verified_spellings(self.subject_id)
        if not spellings:
            return False
        for person, spelling in spellings:
            if similar_spoken_name(spoken_letters(spelling), spoken_letters(name)):
                profile = self.profiles.get(person)
                if profile and profile.status != 'rejected':
                    return True
        named_people = {person for person, _ in spellings}
        for label in dict.fromkeys((name, spoken_letters(name))):
            if any(p.object_id in named_people and p.status != 'rejected' for p in self.profiles.find_by_names(label)):
                return True
        return False

    def review_name(self, profile, name, input_id, *, explicit=False, nickname=False):
        """A receipt is scoped to one claim and candidate, never to a microphone or face track."""
        from jshi.recognition.name_sound import similar_spoken_name
        if not profile or profile.label.startswith(INTERNAL_PREFIX):
            return False
        others = [p.object_id for p in self.profiles.find_by_names(name)
                  if p.object_id != profile.object_id and p.status == 'confirmed']
        if not others and any(similar_spoken_name(n, name) for n in (profile.label, *profile.aliases)):
            return False
        store = self.acquaintance
        if not store:
            return not explicit and (bool(others) or (profile.status == 'confirmed' and not nickname))
        key = self.session_id, input_id, profile.object_id, profile.label, name
        previous = store.name_review(self.subject_id, *key)
        if (previous and previous.get('review_version') == 2 and not previous['unavailable']
                and previous['other_people'] == others):
            return previous['held'] and not explicit
        relation = store.context(self.subject_id, profile.object_id)
        history, errors = self.read_background(self.subject_id, profile, name, input_id) if self.read_background else ({}, [])
        established = (relation.get('confirmed_name_spelling') or relation['recorded_encounters'] >= 2
                       or profile.status == 'confirmed'
                       or any(history.values()))
        held = bool(not explicit and (others or errors or (established and not nickname)))
        encounters = [r for r in store.events(self.subject_id, profile.object_id) if r['kind'] == 'encounter']
        store.save_name_review(self.subject_id, self.session_id, input_id, profile.object_id, {
            'review_version': 2, 'previous': profile.label, 'name': name, 'input_id': input_id, 'session': self.session_id,
            'first_recorded_encounter': encounters[0]['at'] if encounters else None,
            'confirmed_spelling': relation.get('confirmed_name_spelling'), 'other_people': others,
            'history': history, 'unavailable': errors, 'held': held, 'explicit': explicit,
        })
        return held

    @staticmethod
    def _name_witness(speaker, *, independent_basis=''):
        if speaker.status != 'recognized':
            return None
        if speaker.method == 'voiceprint_match' and speaker.voiceprint_id:
            return speaker.method, speaker.voiceprint_id
        if speaker.method == 'score_confirmation' and independent_basis:
            return speaker.method, independent_basis
        if independent_basis and speaker.method in {'jev_attribution', 'context_score_override'}:
            return speaker.method, independent_basis
        return None

    def attribute_name_claim(self, input_id, speaker, *, independent_basis=''):
        """Follow a revision of this specific utterance without modifying biometric evidence."""
        if self.acquaintance is None or not input_id:
            return
        person, certainty = '', ''
        if speaker.method != 'unassigned_audio' and speaker.status in {'recognized', 'introduced', 'provisional'}:
            profile = self.profiles.get(speaker.object_id)
            if profile and profile.status != 'rejected' and profile.source != 'voice_scene':
                person = profile.object_id
                certainty = 'possible' if speaker.status == 'provisional' else 'confirmed'
        def certainty_for(claim_id, name, basis):
            if certainty != 'confirmed':
                return certainty
            held = self.review_name(profile, name, claim_id, explicit=basis in {'manual_annotation', 'typed_correction', 'operator_written_confirmation'},
                                    nickname=basis == 'spoken_nickname')
            if held and self.retain_conflict:
                self.retain_conflict(profile, name, claim_id)
            return 'possible' if held else certainty
        self.acquaintance.attribute_name_claim(self.subject_id, self.session_id, input_id, person, certainty,
                                              certainty_for=certainty_for,
                                              witness=self._name_witness(speaker, independent_basis=independent_basis))

    def resolve(self, track_id: str, *, voiceprint_id: str = "", confidence: float | None = None, cluster_id: str = "", uncertain: bool = False, tentative: bool = False, local_confirmation_threshold: float | None = None) -> SpeakerEvidence:
        # Weak evidence must not be upgraded to recognized, even if a voiceprint
        # carrier hits. confidence is None means upstream already trusted the match.
        threshold = VOICEPRINT_CONFIRM_THRESHOLD
        if voiceprint_id.startswith('local:') and local_confirmation_threshold is not None:
            if (type(local_confirmation_threshold) not in (int, float)
                    or not math.isfinite(local_confirmation_threshold) or not 0 <= local_confirmation_threshold <= 1):
                raise ValueError('本地声纹确认门槛无效')
            threshold = local_confirmation_threshold
        weak = uncertain or tentative or (confidence is not None and (
            type(confidence) not in (int, float) or not math.isfinite(confidence) or confidence < threshold))
        if voiceprint_id and not weak:
            reference = voiceprint_id if voiceprint_id.startswith("local:") else f"volc:{voiceprint_id}"
            profile = self.profiles.find_by_carrier("voiceprint", reference)
            if profile is None and not voiceprint_id.startswith("local:"):
                # Cloud matching may return the registered SpeakerName rather
                # than SpeakId. Our enrollment names are object ids, not labels.
                named = self.profiles.get(voiceprint_id)
                if named is not None and any(c.kind == "voiceprint" and c.value.startswith("volc:") for c in named.carriers):
                    profile = named
            if profile is not None and profile.status != "rejected":
                profile = self.canonical(profile)
                evidence = SpeakerEvidence(track_id, profile.object_id, profile.label,
                    "recognized", "voiceprint_match", confidence, voiceprint_id)
                evidence = self.associated(evidence)
                self.tracks[track_id] = evidence
                if cluster_id:
                    self.clusters[cluster_id] = evidence
                return evidence
        if uncertain or track_id.startswith(('unidentified-', 'overlap-')):
            return replace(self.unassigned, track_id=track_id)
        if cluster_id:
            if cluster_id.startswith('pending-') and tentative:
                if cluster_id not in self.clusters:
                    count = sum(e.label.startswith('待定声音 ') for e in self.clusters.values()) + 1
                    self.clusters[cluster_id] = SpeakerEvidence(track_id, new_object_id(), f'待定声音 {count}', 'unknown', 'voice_continuity')
                evidence = replace(self.associated(self.clusters[cluster_id]), track_id=track_id,
                                   status='unknown', method='voice_continuity', confidence=None, voiceprint_id='')
                self.tracks[track_id] = evidence
                return evidence
            pending = self.clusters.get(cluster_id)
            if pending and pending.label.startswith('待定声音 ') and self.profiles.get(pending.object_id) is None:
                profile = self.profiles.create(ObjectProfile(pending.object_id, internal_name(self.profiles), status='provisional', source='voice_anonymous'))
                self.clusters[cluster_id] = SpeakerEvidence(track_id, profile.object_id, profile.label, 'unknown', 'anonymous_voice_cluster')
            if cluster_id not in self.clusters:
                label = internal_name(self.profiles)
                profile = self.profiles.create(ObjectProfile(new_object_id(), label, status='provisional', source='voice_anonymous'))
                self.clusters[cluster_id] = SpeakerEvidence(track_id, profile.object_id, label, 'unknown', 'anonymous_voice_cluster')
            evidence = replace(self.associated(self.clusters[cluster_id]), track_id=track_id)
            # A successful voiceprint comparison returned above. Anything inherited
            # from the cluster is only a candidate for this new utterance.
            if weak or evidence.method == 'voiceprint_match':
                evidence = replace(evidence, status='unknown', method='voice_continuity', confidence=None, voiceprint_id='')
            self.tracks[track_id] = evidence
            return evidence
        if track_id not in self.tracks:
            # No stable speaker info: each utterance has a separate track, never
            # reuse the preceding speaker merely because it is the same microphone.
            self.tracks[track_id] = SpeakerEvidence(track_id, new_object_id())
        evidence = self.tracks[track_id]
        if evidence.method == 'voiceprint_match':
            evidence = replace(evidence, status='unknown', method='voice_continuity', confidence=None, voiceprint_id='')
            self.tracks[track_id] = evidence
        return evidence

    def introduce(self, track_id: str, name: str, *, basis: str = 'explicit_self_introduction', cluster_id: str = '', uncertain: bool = False, input_id: str = '', original_text: str = '', speaker: SpeakerEvidence | None = None) -> tuple[SpeakerEvidence, str]:
        name = normalize_reported_name(name)
        old = speaker or self.resolve(track_id, cluster_id=cluster_id, uncertain=uncertain)
        if basis == 'name_answer' and old.method == 'unassigned_audio':
            previous = self.tracks.get(track_id)
            if previous and monotonic()-self.name_questions.get(previous.object_id, -1e20) <= 8:
                old = previous
        if basis == 'name_answer':
            self.name_questions.pop(old.object_id, None)
        if basis != 'manual_selection':
            known = self.profiles.get(old.object_id)
            iid = input_id or uuid4().hex
            person = known.object_id if known and old.method != 'unassigned_audio' else ''
            unnamed = not known or known.label.startswith(INTERNAL_PREFIX)
            if (basis in {'explicit_self_introduction', 'name_answer'} and unnamed
                    and old.method != 'unassigned_audio' and not self._name_witness(old)
                    and self.could_repeat_known_name(name)):
                self.acquaintance.record_name_claim(self.subject_id, self.session_id, iid, name, original_text, basis)
                return old, '这次听到的称呼与熟人的称呼相近，已保存原话，等本句发言人核清。'
            conflict = person and self.review_name(known, name, iid)
            if conflict:
                if self.acquaintance is not None:
                    self.acquaintance.record_name_claim(self.subject_id, self.session_id, iid,
                        name, original_text, basis, person=person, certainty='possible')
                if self.retain_conflict:
                    self.retain_conflict(known, name, iid)
                return old, '本句自报与已有人物资料有冲突，保留原称呼，先核对是谁在说。'
            if old.method in {'unassigned_audio', 'voice_continuity'} or (known and known.source != 'voice_anonymous'):
                certain = bool(person and old.status in {'introduced', 'recognized'})
                if self.acquaintance is not None:
                    self.acquaintance.record_name_claim(self.subject_id, self.session_id, iid,
                        name, original_text, basis, person=person, certainty=('confirmed' if certain else 'possible') if person else '',
                        witness=self._name_witness(old) if speaker is not None and old is speaker and not uncertain else None)
                    if person and (spelling := self.acquaintance.established_spelling(self.subject_id,self.session_id,iid)):
                        return old, f'沿用已有称呼{spelling}。'
                elif certain:
                    from jshi.recognition.name_sound import similar_spoken_name
                    if basis in {'text_self_report','typed_correction'} or not any(
                            similar_spoken_name(n,name) for n in (known.label,*known.aliases)):
                        self.profiles.add_alias(person, name)
                if certain:
                    return old, f'已把自报称呼{name}记在{known.label}的人物档案。'
                if old.method != 'unassigned_audio':
                    return old, f'已记下本句自报称呼{name}，保留当前说话人线索。'
            # A reported name belongs to this temporary person, never to a same-name stranger.
            if old.method != 'unassigned_audio':
                name = save_reported_name(self.profiles, self.acquaintance, self.subject_id,
                    old.object_id, name, event_id='name:'+self.session_id+':'+old.object_id+':'+(input_id or uuid4().hex),
                    basis=basis, session=self.session_id, input_id=input_id, original_text=original_text)
            # Naming changes neither acoustic evidence nor the person's stable key.
            updated = replace(old, label=name)
            if old.method != 'unassigned_audio':
                self.tracks[track_id] = updated
                self.associations[old.object_id] = updated
            if cluster_id and old.method != 'unassigned_audio':
                self.clusters[cluster_id] = updated
            self.name_questions.pop(old.object_id, None)
            if self.repository is not None:
                self.repository.add_history(HistoryRecord(
                    subject_id=self.subject_id, kind=HistoryKind.FACT,
                    event_type='voice_identity_clue',
                    content={'session_id': self.session_id,
                             'object_id': ('input:'+input_id if old.method == 'unassigned_audio' and input_id else old.object_id),
                             'reported_name': name, 'basis': basis, 'scope': 'utterance_only' if old.method == 'unassigned_audio' else 'person_name',
                             'input_id': input_id}, source_ids=(input_id,) if input_id else ()))
            return updated, (f"本句自报称呼{name}；声音归属待定，不迁移历史。" if old.method == "unassigned_audio"
                             else f"对方称呼为{name}，后续使用这个称呼。")
        matches = tuple(p for p in self.profiles.find_by_names(name) if p.status != "rejected")
        # A known voice can have several names, including a name shared by others.
        # Self-introducing another name does not move its voiceprint to that person.
        known = self.profiles.get(old.object_id)
        unnamed = known is not None and known.source == 'voice_anonymous' and known.label.startswith(INTERNAL_PREFIX)
        if known is not None and not unnamed and old.status in {"introduced", "recognized"}:
            if matches and not any(p.object_id == old.object_id for p in matches):
                return old, "所报姓名属于另一个已有对象，与当前归属冲突，保留原证据等待核对，不自动合并或添加别名。"
            profile = self.profiles.add_alias(old.object_id, name)
            return replace(old, label=profile.label), f"{name}是{profile.label}的另一个称呼，保留同一人物；同名不自动合并。"
        if len(matches) > 1:
            return old, "这个称呼对应多个已有对象，需要进一步确认；不要自动关联。"
        anonymous = self.profiles.get(old.object_id)
        if matches:
            profile = matches[0]
        elif anonymous is not None and anonymous.source == 'voice_anonymous':
            profile = self.profiles.rename(anonymous.object_id, name, keep_alias=anonymous.label.startswith(INTERNAL_PREFIX))
        else:
            profile = self.profiles.create(ObjectProfile(
                object_id=new_object_id(), label=name, status="provisional", source="voice_manual_annotation" if basis == 'manual_selection' else "voice_self_introduction"))
        updated = SpeakerEvidence(track_id, profile.object_id, profile.label,
                                  "introduced", "manual_annotation" if basis == "manual_selection" else "self_introduction")
        self.name_questions.pop(old.object_id, None)
        if old.method != 'unassigned_audio':
            self.tracks[track_id] = updated
        if cluster_id:
            self.clusters[cluster_id] = updated
        if old.method != 'unassigned_audio':
            self.associations[old.object_id] = updated
        if self.repository is not None:
            self.repository.add_history(HistoryRecord(
                subject_id=self.subject_id, kind=HistoryKind.FACT,
                event_type="voice_identity_binding",
                content={"session_id": self.session_id, "track_id": track_id,
                         "previous_object_id": old.object_id, "object_id": updated.object_id,
                         "basis": basis, "scope": "utterance_only" if old.method == 'unassigned_audio' else "cluster"}, source_ids=()))
        if old.method == 'unassigned_audio':
            return updated, (f"本句自我介绍为 {updated.label}，日常称呼与记忆按此关联。"
                "本句音频未归属到稳定声纹，不把其他归属待定的发言关联给此人。声纹登记情况另行记录。")
        return updated, (f"本次会话的 {track_id} 自我介绍为 {updated.label}，"
                         f"先前临时对象 {old.object_id} 的本会话发言与此人关联。"
                         "日常称呼与记忆按此关联，不需要考问身份。声纹登记情况另行记录。")

    def rename(self, object_id: str, name: str, previous: str, *, basis: str) -> SpeakerEvidence:
        """Correct a name in place; person id, voiceprints and memories stay linked."""
        from jshi.recognition.name_sound import similar_spoken_name
        self.review_name(self.profiles.get(object_id), name, uuid4().hex, explicit=True)
        profile = self.profiles.rename(object_id, name, expected_label=previous, keep_alias=not similar_spoken_name(previous,name))
        save_reported_name(self.profiles, self.acquaintance, self.subject_id, object_id, name,
            event_id='rename:'+self.session_id+':'+object_id+':'+uuid4().hex, basis=basis)
        for table in (self.tracks, self.clusters, self.associations):
            for key, evidence in table.items():
                if evidence.object_id == object_id:
                    table[key] = replace(evidence, label=profile.label)
        self.name_questions.pop(object_id, None)
        if self.repository is not None:
            self.repository.add_history(HistoryRecord(
                subject_id=self.subject_id, kind=HistoryKind.FACT, event_type='voice_identity_rename',
                content={'session_id': self.session_id, 'object_id': object_id,
                         'previous_name': previous, 'name': profile.label, 'basis': basis}, source_ids=()))
        return SpeakerEvidence(f'text-{object_id}', object_id, profile.label, 'introduced', 'self_introduction')

    def candidate(self, evidence: SpeakerEvidence) -> SpeakerCandidate:
        profile = self.profiles.get(evidence.object_id)
        # This score permits an unknown but referenceable actor to converse;
        # it is not a fabricated voice similarity score.
        return SpeakerCandidate(
            self.subject_id, evidence.object_id, evidence.label,
            aliases=profile.aliases if profile else (), confidence=0.7,
            status="provisional" if evidence.status in {"unknown", "provisional"} else (profile.status if profile else "provisional"),
            reason="voice_pending" if evidence.method == "voice_continuity" and evidence.label.startswith('待定声音 ') else ("voice_scene" if evidence.method == "voice_scene" else ("voice_unknown" if evidence.status == "unknown" else evidence.method)),
        )


def attach_voiceprint(profiles, object_id: str, voiceprint_id: str) -> None:
    """Attach only after the cloud has successfully registered the sample."""
    profile = profiles.get(object_id)
    if profile is None:
        raise ValueError("unknown object for voiceprint")
    profiles.add_carrier(object_id, CarrierEntry("voiceprint", f"volc:{voiceprint_id}", "volc_registration"))


def typed_name_answer(process, subject, evidence, text):
    """Use an actually delivered, recent naming question; a bare word is not a name otherwise."""
    from time import time
    from jshi.recognition.acquaintance import acquaintance_store
    state=acquaintance_store(process)
    questions=[r for r in state.events(subject,evidence.object_id)
        if r['kind'] in {'name_question_played','name_question_sent'} and 0<=time()-r['at']<=90]
    if not questions: return ''
    last_question=max(q['at'] for q in questions)
    if any(r['kind'] in {'reported_name','name_declined'} and r['at']>=last_question
           for r in state.events(subject,evidence.object_id)): return ''
    identities=VoiceIdentities(process.profiles,subject,'typed-name',process.repository)
    identities.name_questions[evidence.object_id]=monotonic()
    return identities.name_answer(evidence,text)
