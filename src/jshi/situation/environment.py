"""Independent visual recall, field settlement and review over one durable inbox."""

import json
import logging
import re
from contextlib import contextmanager, ExitStack
from math import isfinite
from functools import cached_property
from threading import Condition, Thread
from time import time

from jshi.core import params
from jshi.models.mlx_scheduler import LocalQueueBusy, background_scope
from . import budget, field_batch, field_experience, field_journal as journal, field_tracks, field_watches, place_learning, place_segments
from . import field_questions

EXPERIENCE_IDLE_SECONDS = 25.0
# During a long conversation, issue at most one ordinary background batch
# per interval. Activity changes must not move this deadline into the future.
ACTIVE_REVIEW_INTERVAL = 6.0
LOOK_LIFETIME = {'快看': 15.0, '慢看': 35.0}
_RECALL_FIELDS = ('recognized_unit', 'unit_name', 'unit_basis', 'place_recall',
                  'overlap_input', 'recall_proof', 'live_recalled', 'live_assignment')
from .field import EVENTS, PEOPLE, PLACE, feedback_schema, open_refs
from .field_protocol import (COLUMN, DIALOGUE_PROOF, FIELD, FIRST_VIEW, SLOW, checked, choices, contract,
                             field_schema, slow_schema, visual_clauses)
from jshi.models.schema_check import validate



def _compact_place_basis(meta: dict) -> str:
    """Keep place-recall basis concise and strip L1/L2/L3 reference comparison essays."""
    if not meta.get('recognized_unit'):
        return '与已有地点参考图未吻合，暂未认出具体地点'
    text = str(meta.get('unit_basis') or '').strip()
    text = re.sub(r'L\d+\s*参考图\d*', '已有参考图', text)
    text = re.sub(r'(?<![A-Za-z0-9])L\d+(?![A-Za-z0-9])', '候选地点', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text if len(text) <= 80 else text[:79] + '…'


def field_port(process, snapshot):
    running = getattr(getattr(process, 'vision', None), 'field_organizer', None)
    if running:
        return running
    if snapshot and 'field_state' in snapshot:
        inbox = FieldInbox(process.situation)
        inbox.sayhello = getattr(process, 'sayhello', None)
        return inbox
    return None


class FieldInbox:
    """A frozen reading can return evidence even when the background model is stopped."""

    def __init__(self, store, *, original=None, legacy_places=False):
        self.legacy_places = legacy_places
        self.store = store
        self.original = original
        self.condition = Condition()

    @cached_property
    def metrics(self):
        from .field_metrics import FieldMetrics
        return FieldMetrics()

    def submit(self, subject, session, source, event, at, material):
        parts = {
            k: v
            for k, v in material.items()
            if k in (PLACE, PEOPLE, EVENTS) and isinstance(v, str) and v.strip()
        }
        if not parts or not session or not event or not isfinite(at) or at <= 0:
            return
        meta = {k: v for k, v in material.items() if k not in (PLACE, PEOPLE, EVENTS)}
        place_target = meta.pop('_place_target', None)
        field_question = meta.pop('_field_question', None)
        unbound = meta.pop('_unbound_statement', False)
        played_link = reply_to = None
        cut = False
        published = None
        more_speech = meta.pop('_more_speech', False)
        speech_breaks = meta.pop('_speech_breaks', ())
        if source == '交谈陈述' and more_speech and not self.legacy_places:
            meta['more_speech'] = True
        meta.setdefault('evidence', [event])
        if source in ('快看','慢看','固定场景','人物'):
            meta.setdefault('sample_frame',event)
        by_part = meta.pop('evidence_by_part', {})
        process_window = meta.pop('_process_window', None)
        key = meta.get('material_id', event)
        lane = meta.pop('lane', 'field')
        images = {}
        if self.original and source in ('快看', '慢看', '固定场景', '人物'):
            for ref in dict.fromkeys([
                *meta['evidence'], *(ref for part in parts for ref in by_part.get(part, ())),
                *([meta['sample_frame']] if meta.get('sample_frame') else [])]):
                image = self.original(subject, ref)
                if image:
                    images[ref] = image
        place_segments.prepare_view(source, meta, images.get(meta.get('sample_frame')))
        urgent = bool(meta.get('feedback') or meta.get('urgent') or
                      meta.get('conflicts') and not (source == '人物' and field_tracks.anonymous(meta)))
        receipt_only = source == '交谈陈述' and meta.get('speaker_words') == '' and event.startswith('played:')
        with self.store._transaction(write=True) as db:
            if meta.get('trigger') and meta.get('sample_frame'):
                already_urgent = db.execute("""select 1 from field_inputs where subject=? and session=?
                    and urgent=1 and json_extract(meta,'$.trigger')=? and json_extract(meta,'$.sample_frame')=?
                    and json_extract(meta,'$.capture_id') is ? limit 1""", (subject,session,meta['trigger'],
                    meta['sample_frame'], meta.get('capture_id'))).fetchone()
                urgent = urgent and not already_urgent
            journal.save_pixels(db, subject, images)
            retired_question_ids = []
            for part, text in parts.items():
                part_meta = {**meta, 'evidence': by_part[part]} if part in by_part else meta
                if part == EVENTS and process_window:
                    part_meta = {**part_meta, **process_window}
                inserted = db.execute(
                    """insert or ignore into field_inputs(subject,session,source,event,part,captured,
                    received,text,meta,lane,urgent,done) values(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        subject,
                        session,
                        source,
                        key,
                        part,
                        at,
                        time(),
                        text,
                        journal.pack(part_meta),
                        lane,
                        int(urgent),
                        int(receipt_only),
                    ),
                )
                if (inserted.rowcount and source in ('快看', '慢看', '固定场景')
                        and part == (PLACE if PLACE in parts else next(iter(parts)))
                        and (part == PLACE or meta.get('原描述') or meta.get('look')
                             or meta.get('place_relation') == 'changed' or meta.get('trigger') in ('突然换场', '紧急切换')
                             or meta.get('scene_relation') in ('new', 'changed', 'uncertain'))):
                    original = text if part == PLACE else ''
                    if source == '快看' and meta['sample_frame'] not in part_meta['evidence']:
                        # Retain the account with its own citations in field_inputs.
                        # Only the boundary belongs to the uncited last sample.
                        original = ''
                        part_meta = {**part_meta, '原描述': ''}
                    before_q = {
                        r[0] for r in db.execute(
                            "select id from field_facts where subject=? and session=? and active=1 and kind='疑问'",
                            (subject, session),
                        )
                    }
                    published = 'observation'
                    cut = place_segments.observe(db, subject, session, inserted.lastrowid, at, source,
                                                 meta['sample_frame'], original, part_meta)
                    after_q = {
                        r[0] for r in db.execute(
                            "select id from field_facts where subject=? and session=? and active=1 and kind='疑问'",
                            (subject, session),
                        )
                    }
                    retired_question_ids.extend(sorted(before_q - after_q))
                if inserted.rowcount and receipt_only:
                    played_link = field_questions.bind_played(
                        db, subject, session, inserted.lastrowid, at, meta.get('played_words', ''),
                        place_target, field_question)
                if inserted.rowcount and source == '人物' and 'tracks' in part_meta:
                    from . import field_live
                    if field_live.note_tracks(db, subject, session, at, part_meta, input_id=inserted.lastrowid):
                        published = 'person'
                if (inserted.rowcount and source == '交谈陈述'
                        and meta.get('speaker_words') and journal.statement_speaker(meta)):
                    from . import field_live
                    sid_speaker = journal.statement_speaker(meta)
                    if field_live.note_speaker(
                        db, subject, session, at, sid_speaker,
                        (meta.get('owners') or {}).get(sid_speaker, ''),
                        input_id=inserted.lastrowid,
                    ):
                        published = 'speaker'
                    from . import place_dialogue
                    # Freeze the played question, not unrelated background speech or its times.
                    question = place_dialogue.pending(db, subject, session, place_segments.active(db, subject, session, at),
                                                      at, journal.statement_speaker(meta), inserted.lastrowid, speech_breaks)
                    if not unbound and getattr(self, 'sayhello', None):
                        reply_to = field_questions.reply_to(
                            db, subject, session, inserted.lastrowid, at, sid_speaker,
                            question and question['question'], speech_breaks)
                    if not self.legacy_places and (question or speech_breaks):
                        part_meta['place_receipt'] = question['question'] if question else None
                        db.execute("update field_inputs set meta=?,urgent=max(urgent,?) where id=?",
                                   (journal.pack(part_meta), int(bool(question) and not more_speech), inserted.lastrowid))
                if (self.legacy_places and inserted.rowcount and source == '交谈陈述' and meta.get('speaker_object')
                        and meta.get('speaker_words') and meta.get('speaker_status') in ('recognized', 'confirmed', 'introduced')):
                    from .field_places import record_legacy_visit
                    speaker = meta['speaker_object']
                    db.execute('savepoint visit')
                    try:
                        record_legacy_visit(db, subject, session, speaker, meta.get('owners', {}).get(speaker),
                                     meta['speaker_words'], inserted.lastrowid, at, more_speech=more_speech,
                                     speech_breaks=speech_breaks)
                    except ValueError:
                        db.execute('rollback to visit')
                    finally:
                        db.execute('release visit')
        if published:
            self.metrics.published(subject, published, at)
        # The registry may share the subject database. Never write it while holding
        # the field transaction, even if callbacks finish in the opposite order.
        sayhello = getattr(self, 'sayhello', None)
        if sayhello and (played_link or reply_to):
            try:
                if played_link:
                    sayhello.note_field_question_played(subject, played_link, event.removeprefix('played:'), now=at)
                if reply_to:
                    link, delivery_id, played_at = reply_to
                    sayhello.note_field_question_played(subject, link, delivery_id, now=played_at)
                    sayhello.note_field_question_reply(
                        subject, link['ref'], session_id=session, reply_ref=event, now=at, link=link,
                        delivery_id=delivery_id, speaker=sid_speaker)
            except Exception:
                logging.getLogger(__name__).warning('Failed to sync field question receipt', exc_info=True)
        if receipt_only:
            return
        if retired_question_ids or cut or (self.legacy_places and source == '交谈陈述'):
            self._sync_field_questions_to_sayhello(
                subject, session, closed_ids=retired_question_ids, reason='scene_boundary', updated_at=time()
            )
        with self.condition:
            self.condition.notify_all()

    def conversation(self, subject, session, event, at, text, evidence):
        self.submit(subject, session, '交谈', event, at, {PEOPLE: text, 'evidence': evidence})

    def record_dialogue_turn(
        self,
        subject,
        session,
        event_id,
        at,
        *,
        speaker_label='',
        speaker_id='',
        speaker_status='',
        user_text='',
        reply_text='',
        utterances=(),
        playback_confirmed=False,
        place_target=None,
        field_question=None,
        speech_breaks=(),
    ):
        """Keep the evidence for each utterance separate, including inside a single answer."""
        spoken = [u for u in (utterances or ()) if u.text.strip() and u.speaker.method != 'visual_scene']
        if spoken:
            for i, u in enumerate(spoken):
                speaker = u.speaker
                end = u.recorded_end_at_ms or u.received_at_ms
                status = speaker.status
                if (speaker.method in ('unassigned_audio', 'voice_scene')
                        or u.overlap and speaker.method not in ('manual_annotation', 'user_selected')):
                    status = 'unknown'
                self._record_statement(
                    subject, session, f'speech:{u.input_id}' if u.input_id else f'turn:{event_id}:{i}',
                    end / 1000 if end else at,
                    u.input_id or event_id, speaker.label, speaker.object_id, status,
                    u.text, reply_text if i == len(spoken) - 1 else '',
                    more_speech=i+1 < len(spoken), speech_breaks=speech_breaks,
                )
            return
        if utterances:
            user_text = ''
        event = f'played:{event_id}' if playback_confirmed and not user_text else f'turn:{event_id}'
        self._record_statement(subject, session, event, at, event_id,
                               speaker_label, speaker_id, speaker_status, user_text, reply_text, place_target=place_target,
                               field_question=field_question)

    def _record_statement(self, subject, session, event, at, event_id, speaker_label,
                          speaker_id, speaker_status, user_text, reply_text, *, place_target=None, more_speech=False,
                          speech_breaks=(), field_question=None):
        u_clean = ' '.join((user_text or '').split())
        r_clean = ' '.join((reply_text or '').split())
        if not subject or not session or not event_id or (not u_clean and not r_clean):
            return
        sid = str(speaker_id or '').strip()
        confirmed = bool(u_clean and sid and not sid.startswith('input:')
                         and speaker_status in ('recognized', 'confirmed', 'introduced'))
        candidate = bool(u_clean and sid and not sid.startswith(('input:', 'scene:'))
                         and speaker_status == 'provisional')
        who = journal.speaker_label(speaker_label, sid)
        if speaker_status and not confirmed:
            who = ''
        parts = []
        if u_clean:
            parts.append(f'{who or "对方"}说：{u_clean[:240]}')
        if r_clean:
            parts.append(f'匠石回复：{r_clean[:120]}')
        # Preserve the same 240 characters as speaker_words. Truncating the
        # prefixed line would make the verbatim evidence check reject long speech.
        text = '；'.join(parts)
        owners = {sid: who or '已确认发言人'} if confirmed else {}
        self.submit(
            subject,
            session,
            '交谈陈述',
            event,
            at,
            {EVENTS: text, 'evidence': [str(event_id)], 'owners': owners,
             '_place_target': place_target, '_more_speech': more_speech, '_speech_breaks': speech_breaks,
             '_field_question': field_question,
             'speaker_words': u_clean[:240],
             **({'played_words': r_clean} if event.startswith('played:') else {}),
             **({'speaker_candidate': sid} if candidate else {}),
             'speaker_status': speaker_status, 'speaker_object': sid if owners else ''},
        )

    def feedback(self, subject, session, source, event, snap, frozen, refs, feedback):
        state = snap.get('field_state', {})
        version = state.get('version', 0)
        schema = feedback_schema(
            open_refs(frozen['context']),
            version=version,
            evidence=refs,
            facts=snap.get('environment_fact_refs', ()),
            native=True,
            slow=source == '慢思考',
        )
        for index, row in enumerate(feedback):
            if not schema['maxItems']:
                return
            try:
                validate(row, schema['items'])
            except (TypeError, ValueError):
                continue
            if row['类型'] == '暂无线索':
                target = state.get('facts', {}).get(row['问题'])
                if target:
                    at = time()
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """insert or ignore into field_inputs(subject,session,source,event,part,captured,
                            received,text,meta,lane,urgent,done,receipt) values(?,?,?,?,?,?,?,?,?,'field',0,1,?)""",
                            (
                                subject,
                                session,
                                source,
                                f'{event}:{index}',
                                '疑问',
                                at,
                                at,
                                '核对后暂无线索',
                                journal.pack(
                                    {'evidence': [], 'target': target['id'], 'read_version': version}
                                ),
                                journal.pack([{'操作': '暂无线索', '目标': target['id']}]),
                            ),
                        )
                continue
            target = state.get('facts', {}).get(row.get('事实') or row.get('问题'))
            cited = [refs[c] for c in row['新证据']]
            unbound = False
            if row['类型'] == '回答':
                if not target or target['kind'] != '疑问':
                    continue
                match = field_questions.matching_reply(self.store, subject, session, target, cited)
                unbound = not field_questions.supports_answer(target, row, cited, match)
                if not unbound and match and getattr(self, 'sayhello', None):
                    try:
                        field_questions.explicit_reply(self.sayhello, subject, session, match)
                    except Exception:
                        logging.getLogger(__name__).warning('Failed to sync cited field reply', exc_info=True)
            if row['类型'] == '现场陈述' or unbound:
                for code in row['新证据']:
                    utterance = refs[code]
                    if getattr(utterance, 'visual', False) or not utterance.text:
                        continue
                    if unbound:
                        if not code.startswith(('I', 'N')) or not field_questions.statements(utterance.text):
                            continue
                    elif row['摘录'] not in utterance.text:
                        continue
                    # The voice reader has already removed provisional and mixed ownership.
                    sid = utterance.people[0] if len(utterance.people) == 1 else ''
                    if sid.startswith('input:'):
                        sid = ''
                    profiles = getattr(self, 'profile_repo', None) or getattr(self.store, 'profiles', None)
                    profile = profiles.get(sid) if sid and profiles else None
                    if profile and profile.status == 'rejected':
                        sid = ''
                    who = journal.speaker_label(profile.label, sid) if profile and sid else ''
                    owners = {sid: who or '已确认发言人'} if sid else {}
                    self.submit(
                        subject,
                        session,
                        '交谈陈述',
                        f'speech:{utterance.material_id}',
                        utterance.at,
                        {
                            EVENTS: (who or '对方') + '说：' + utterance.text[:240],
                            'speaker_words': utterance.text[:240],
                            '_unbound_statement': unbound,
                            'evidence': [utterance.material_id],
                            'owners': owners,
                            'speaker_object': sid,
                            'speaker_status': 'confirmed' if sid else 'unknown',
                        },
                    )
                continue
            if not target:
                continue
            raw = list(
                dict.fromkeys(
                    i for r in cited for i in (r.related if r.visual and r.related else (r.material_id,))
                )
            )
            conflict = row['类型'] == '矛盾'
            text = (
                row['对象'] + '。原说法：' + row['原说法'] + '。新线索：' + row['新线索']
                if conflict
                else row['进度']
                + '。'
                + row['内容']
                + ('。仍待解：' + row['仍待解'] if row.get('仍待解') else '')
            )
            self.submit(
                subject,
                session,
                source,
                f'{event}:{index}',
                max(r.at for r in cited),
                {
                    EVENTS: text,
                    'evidence': raw,
                    'feedback': {
                        'target': target['id'],
                        'text': target['text'],
                        'sources': json.loads(target['sources']),
                        '原项引文': json.loads(target.get('selected_quotes') or '[]'),
                        '新证据原话': [r.text for r in cited if not r.visual and getattr(r, 'text', '')],
                        '新观察': [r.text for r in cited if r.visual and getattr(r, 'text', '')],
                        'version': version,
                        'kind': row.get('进度', row['类型']),
                        'verdict': row.get('复核结论', ''),
                        'reason': row.get('复核理由', ''),
                        'section': row.get('记入', ''),
                    },
                    'lane': 'slow' if source == '快思考' and conflict else 'field',
                },
            )

    def live(self, *args, **kwargs):
        # Native readers freeze the inbox and the accepted state in the same SQLite transaction.
        return ()

    def _sync_watches_to_sayhello(self, subject, session, *, updated_at=None):
        sayhello = getattr(self, 'sayhello', None)
        if sayhello is None or not subject or not session:
            return
        try:
            with self.store._transaction() as db:
                rows = field_watches.rows_for_sync(db, subject, session, updated_at=updated_at)
            for row in rows:
                sayhello.sync_watch_row(subject, session, row)
        except Exception:
            logging.getLogger(__name__).warning('Failed to sync field_watches to SayHello', exc_info=True)

    def _sync_field_questions_to_sayhello(
        self, subject, session, *, closed_ids=(), active_rows=(), reason='field_resolved', updated_at=None
    ):
        sayhello = getattr(self, 'sayhello', None)
        if sayhello is None or not subject or not session:
            return
        try:
            if closed_ids and hasattr(sayhello, 'resolve_field_questions'):
                sayhello.resolve_field_questions(subject, closed_ids, reason=reason, now=updated_at)
            if active_rows and hasattr(sayhello, 'sync_field_question'):
                for row in active_rows:
                    if not journal.internal_question(row):
                        sayhello.sync_field_question(subject, session, row, now=updated_at)
            if getattr(sayhello, 'registry', None):
                field_questions.retire_stale(self.store, sayhello, subject, session, updated_at or time())
        except Exception:
            logging.getLogger(__name__).warning('Failed to sync field questions to SayHello', exc_info=True)

    def field_question_current(self, subject, link, at):
        with self.store._transaction() as db:
            return field_questions.current(db, subject, link, at)

    def apply_watches(self, subject, session, actions, *, origin=''):
        if not subject or not session or not actions:
            return False
        with self.store._transaction(write=True) as db:
            ts = time()
            changed, became_ready = field_watches.apply_actions(
                db, subject, session, actions, origin=origin, now=ts
            )
        if changed:
            self._sync_watches_to_sayhello(subject, session, updated_at=ts)
        on_commit = getattr(self, 'on_commit', None)
        if became_ready and on_commit:
            try:
                on_commit(subject, session)
            except Exception:
                pass
        return changed

    def watch_speech_rows(self, subject, session, refs, reply_id=''):
        with self.store._transaction() as db:
            return field_watches.speech_rows(db, subject, session, refs, reply_id)

    def reserve_watch_speech(self, subject, session, refs, reply_id):
        with self.store._transaction(write=True) as db:
            return field_watches.reserve_speech(db, subject, session, refs, reply_id)

    def release_unsent_watch_speech(self, subject, session, reply_id):
        if not reply_id:
            return
        with self.store._transaction(write=True) as db:
            db.execute("update field_watches set delivery_id='' where subject=? and session=? "
                       "and delivery_id=? and status in (?,?)",
                       (subject, session, reply_id, field_watches.OPEN, field_watches.READY))

    def complete_watch_speech(self, subject, session, reply_id, note):
        return self.settle_watch_speech(subject, session, reply_id, None, note)

    def settle_watch_speech(self, subject, session, reply_id, confirmed_ids, note='', *, prompted_ids=()):
        with self.store._transaction(write=True) as db:
            ts = time()
            changed = field_watches.complete_speech(
                db, subject, session, reply_id, note, confirmed_ids=confirmed_ids, prompted_ids=prompted_ids, now=ts)
        if changed:
            self._sync_watches_to_sayhello(subject, session, updated_at=ts)
        return changed

    def resolve_watch(self, subject, session, watch_id, *, status=field_watches.DONE, note=''):
        if not subject or not session or not watch_id:
            return False
        with self.store._transaction(write=True) as db:
            ts = time()
            ok = field_watches.resolve_watch(db, subject, session, watch_id, status=status, note=note, now=ts)
        if ok:
            self._sync_watches_to_sayhello(subject, session, updated_at=ts)
        return ok


class EnvironmentField(FieldInbox):
    def __init__(self, store, ask, slow_ask, *, original=None, session_for_time=None, on_error=None, trajectory_reader=None, on_commit=None, profile_repo=None, bind_face=None, legacy_places=False):
        super().__init__(store, original=original, legacy_places=legacy_places and ask is None)
        self.trajectory_reader = trajectory_reader
        self.on_commit = on_commit
        self.ask, self.slow_ask = ask, slow_ask
        self.profile_repo, self.bind_face = profile_repo, bind_face
        self.session_for_time, self.on_error = session_for_time, on_error
        self.closed = False
        self.threads = []
        self.field_retry = 0
        self.review_retry = 0
        self.experience_failures = 0
        self._anchor_check = {}
        with store._transaction(write=True) as db:
            journal.initialize(db)
        from .field_upgrade import import_existing

        with store._transaction(write=True) as db:
            import_existing(db)
        store.environment_field = self
        # Keys are claimed under condition, released in finally. A reservation
        # never outlives the worker or persists across a process restart.
        self._claims = {}
        self._space_worker = None
        for lane in ('space', 'field', 'review'):
            thread = Thread(target=self._worker, args=(lane,), name='environment-' + lane, daemon=True)
            self.threads.append(thread)
            if lane == 'space':
                self._space_worker = thread
            thread.start()

    def summary(self, subject, at, capture='', place_start=0, *, for_vision=False):
        from jshi.vision.look_result import LookSummary

        session = self.session_for_time(at) if self.session_for_time else ''
        with self.store._transaction() as db:
            segment = place_segments.active(db, subject, session, at) if for_vision else None
            rows = db.execute(
                """with past as (
                select h.*,row_number() over(partition by fact order by captured desc,version desc) as n
                from field_fact_history h where subject=? and session=? and captured<=?)
                select snapshot from past where n=1 and json_extract(snapshot,'$.active')=1
                and exists(select 1 from field_inputs i where i.id in
                   (select value from json_each(json_extract(snapshot,'$.sources')))
                   and json_extract(i.meta,'$.capture_id')=? and i.captured<=?
                   and (coalesce(json_extract(i.meta,'$.look.place_start'),0)=? or json_extract(snapshot,'$.kind')='人物现况'))
                order by captured desc,fact desc limit 8""",
                (subject, session, at, capture, at, place_start),
            ).fetchall()
        facts = []
        for row in rows:
            item = json.loads(row['snapshot'])
            if for_vision and item['kind'] != '人物现况':
                continue
            facts.append({'event': str(item['id']), 'section': item['kind'], 'text': item['text'],
                          'captured': item['captured'], 'basis': item.get('basis_type')})
        return LookSummary({}, facts, place_start, segment_since=segment['started'] if segment else None)

    def vision_summary(self, subject, at, capture='', place_start=0):
        return self.summary(subject, at, capture, place_start, for_vision=True)

    def stale_for_refresh(self, subject, at, *, max_idle_s=60.0, min_dialogue_chars=120):
        """Allow a calm periodic refresh when idle too long or enough dialogue accumulated."""
        session = self.session_for_time(at) if self.session_for_time else ''
        with self.store._transaction() as db:
            ver = db.execute(
                'select max(created) from field_versions where subject=? and session=?',
                (subject, session),
            ).fetchone()
            last_ver = ver[0] if ver and ver[0] is not None else None
            if last_ver is None:
                return True
            if at - last_ver >= max_idle_s:
                return True
            last_vis = db.execute(
                "select coalesce(max(captured), 0) from field_inputs where subject=? and session=? "
                "and source in ('快看','慢看','人物','固定场景')",
                (subject, session),
            ).fetchone()[0]
            dialogue_chars = db.execute(
                "select coalesce(sum(length(text)), 0) from field_inputs where subject=? and session=? "
                "and source not in ('快看','慢看','人物','固定场景') and captured > ?",
                (subject, session, last_vis),
            ).fetchone()[0]
            return dialogue_chars >= min_dialogue_chars

    def _worker(self, lane):
        while True:
            with self.condition:
                if self.closed:
                    return
                try:
                    job, delay = self._next(lane)
                except Exception as exc:
                    if self.on_error:
                        self.on_error('', exc)
                    self.condition.wait(timeout=1)
                    continue
                if job is None:
                    self.condition.wait(timeout=delay)
                    continue
                if lane in ('field', 'space') and hasattr(self, '_claims'):
                    from .field_live import frame_key
                    self._claims[lane] = {frame_key(r) for r in job[2] if r['source'] in ('慢看','固定场景')}
            kind, subject, rows = job
            dispatch = None
            error = None
            try:
                if kind == 'space_recall':
                    self._run_space_recall(subject, rows[0])
                elif kind == 'place_learning':
                    with background_scope(None, queue_wait=0):
                        place_learning.process(self.store, subject, rows[0], ask=self.ask)
                elif kind == 'experience':
                    # A live request may have arrived since review selection.
                    # Archive only in a free MLX slot; never queue ahead of it.
                    with background_scope(None, queue_wait=0):
                        turns = field_experience.REVIEW_TURNS
                        turn = getattr(self, 'review_turn', 0)
                        self.review_turn = (turn + 1) % len(turns)
                        field_experience.review(
                            self.store,
                            subject,
                            self.ask,
                            preferred_lane=turns[turn],
                            max_items=4 if getattr(self.ask, '_local_mlx', False) else None,
                            profile_repo=self.profile_repo,
                            bind_face=self.bind_face,
                            original=self.original,
                        )
                    self.experience_failures = 0
                elif kind == 'portrait':
                    field_experience.deliver_portrait(self.store, rows[0])
                elif kind == 'slow':
                    self._review_dispute(rows[0])
                else:
                    head = rows[0]
                    ids = [i for r in rows for i in r.get('members',[r['id']])]
                    with self.store._transaction(write=True) as db:
                        dispatch = db.execute('''insert into field_dispatches(subject,session,started,
                            reason,trigger_input,inputs) values(?,?,?,?,?,?)''', (subject,head['session'],
                            time(),head['batch_reason'],head['trigger_id'],journal.pack(ids))).lastrowid
                    sources = {ref for row in rows for ref in json.loads(row['meta']).get('evidence', ())}
                    wait = None
                    looks = [r for r in rows if r['source'] in LOOK_LIFETIME]
                    if looks and head['batch_reason'] != '首轮建立现场' and all(
                        not r['urgent'] and r['captured'] >= 1_000_000_000
                        and (r['source'] in LOOK_LIFETIME or
                             r['source'] == '人物' and field_tracks.anonymous(json.loads(r['meta'])))
                        for r in rows
                    ):
                        # Avoid spending a full queue timeout on a batch whose
                        # newest observation would already be expired by then.
                        wait = max(r['captured'] + LOOK_LIFETIME[r['source']] for r in looks) - time()
                    from jshi.models.call_log import field_trace
                    with field_trace(dispatch=dispatch), self.store.writers.writing(subject, '环境场整理', sources, rows[0]['text']), \
                            background_scope(None, queue_wait=wait):
                        self._settle(subject, rows)
            except Exception as exc:
                error = str(exc)[:240]
                if kind == 'space_recall':
                    row = rows[0]
                    meta = json.loads(row['meta'] or '{}')
                    if isinstance(exc, LocalQueueBusy):
                        meta['place_recall'] = 'busy'
                    else:
                        meta['live_recalled'] = True
                        meta['place_recall'] = 'error'
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            'update field_inputs set meta=?, retry=max(retry,?) where id=? and done=0',
                            (journal.pack(meta), time() + (2.0 if isinstance(exc, LocalQueueBusy) else 0.0), row['id']),
                        )
                elif kind == 'place_learning':
                    with self.store._transaction(write=True) as db:
                        place_learning.failed(db, rows[0], time(), busy=isinstance(exc, LocalQueueBusy))
                elif kind == 'experience':
                    if isinstance(exc, LocalQueueBusy):
                        self.review_retry = time() + 10
                    else:
                        self.experience_failures += 1
                        self.review_retry = time() + min(300, 30 * self.experience_failures)
                        # A failed batch says nothing about the oldest revision. Only a
                        # completed review (including explicit rejections) owns its cursor.
                elif kind == 'portrait':
                    self.review_retry = time() + 30
                elif getattr(exc, 'status', None) == 402:
                    # Billing is independent of content. Keep the original group
                    # pending without consuming the three bad-input attempts.
                    now = time()
                    pause = now + max(1, getattr(exc, 'retry_after', 60))
                    if lane == 'field':
                        self.field_retry = pause
                    ids = [i for r in rows for i in r.get('members', [r['id']])]
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """update field_inputs set retry=?,last_error=? where done=0 and id in
                            (select value from json_each(?))""",
                            (pause, error, journal.pack(ids)),
                        )
                elif isinstance(exc, LocalQueueBusy):
                    # No inference failed. Back off only this batch, leaving
                    # new urgent evidence and corrections immediately eligible.
                    ids = [i for r in rows for i in r.get('members', [r['id']])]
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """update field_inputs set retry=?,last_error=? where done=0 and id in
                            (select value from json_each(?))""",
                            (time() + 1, error, journal.pack(ids)),
                        )
                else:
                    ids = [i for r in rows for i in r.get('members', [r['id']])]
                    from jshi.skill.base import SkillError
                    from jshi.models.routing import ProviderFailure
                    isolate = isinstance(exc, (ValueError, SkillError))
                    transient = isinstance(exc, OSError) or (isinstance(exc, ProviderFailure) and exc.retryable)
                    with self.store._transaction(write=True) as db:
                        db.execute(
                            """update field_inputs set attempts=attempts+?,last_error=?,isolated_retry=max(isolated_retry,?),
                            retry=?+case when ? then 5 else min(30,3*(attempts+1)) end where done=0 and id in
                            (select value from json_each(?))""",
                            (int(not transient), str(exc)[:240], int(isolate), time(), transient, journal.pack(ids)),
                        )
                if self.on_error:
                    self.on_error(subject, exc)
            finally:
                with self.condition:
                    if hasattr(self, '_claims'):
                        self._claims.pop(lane, None)
                    self.condition.notify_all()
                if dispatch is not None:
                    with self.store._transaction(write=True) as db:
                        db.execute('update field_dispatches set finished=?,error=? where id=?',
                                   (time(), error, dispatch))

    @staticmethod
    def prune_stale(db, now):
        """Drop stale real-time visual backlog so quick/slow look and field organizer never stall."""
        # Only apply wall-clock pruning to real epoch timestamps (keeps synthetic unit tests intact).
        if now < 1_000_000_000:
            return 0
        rows = db.execute(
            "select id,subject,session,source,captured,received,urgent,attempts from field_inputs "
            "where lane='field' and done=0 and captured>=1000000000 and received>=1000000000 "
            "order by received desc, id desc"
        ).fetchall()
        if not rows:
            return 0
        latest_session = {}
        latest_visual = {}
        latest_track = {}
        latest_room = {}
        for r in rows:
            subj, sess, src = r['subject'], r['session'], r['source']
            if subj not in latest_session:
                latest_session[subj] = sess
            if src in ('快看', '慢看') and (subj, sess) not in latest_visual:
                latest_visual[(subj, sess)] = r['captured']
            if src == '人物' and (subj, sess) not in latest_track:
                latest_track[(subj, sess)] = r['id']
            if src == '固定场景' and (subj, sess) not in latest_room:
                latest_room[(subj, sess)] = r['id']
        # Also consider already-processed inputs when identifying the latest active session per subject.
        for subj in list(latest_session):
            newer = db.execute(
                "select session from field_inputs where subject=? and received>=1000000000 "
                "order by received desc, id desc limit 1",
                (subj,),
            ).fetchone()
            if newer and newer[0]:
                latest_session[subj] = newer[0]
        has_version = {}
        to_drop = []
        for r in rows:
            rid, subj, sess, src = r['id'], r['subject'], r['session'], r['source']
            cap, rec, urg, att = r['captured'], r['received'], r['urgent'], r['attempts']
            if att >= 3:
                to_drop.append((journal.pack([{'操作': '失败放弃'}]), rid))
                continue
            if sess != latest_session.get(subj) and (now - rec) > 60.0 and src != '交谈陈述':
                to_drop.append((journal.pack([{'操作': '过期跳过', '原因': '旧会话已结束'}]), rid))
                continue
            if urg:
                continue
            if (subj, sess) not in has_version:
                has_version[(subj, sess)] = bool(db.execute(
                    'select 1 from field_versions where subject=? and session=? limit 1',
                    (subj, sess),
                ).fetchone())
            initialized = has_version[(subj, sess)]
            newest_vis = latest_visual.get((subj, sess), 0.0)
            if src in LOOK_LIFETIME and (now - cap) > LOOK_LIFETIME[src] and (initialized or newest_vis > cap):
                reason = f'{src}超过{int(LOOK_LIFETIME[src])}秒'
                to_drop.append((journal.pack([{'操作': '过期跳过', '原因': reason}]), rid))
            elif src == '人物' and (rid != latest_track.get((subj, sess)) or (now - cap) > 20.0 and initialized):
                to_drop.append((journal.pack([{'操作': '过期跳过', '原因': '轨迹已过期或被新采样替代'}]), rid))
            elif src == '固定场景' and (rid != latest_room.get((subj, sess)) or (now - cap) > 30.0 and initialized):
                to_drop.append((journal.pack([{'操作': '过期跳过', '原因': '固定场景已过期或被新采样替代'}]), rid))
        if to_drop:
            db.executemany("update field_inputs set done=1,receipt=?,last_error='',retry=0 where id=?", to_drop)
        return len(to_drop)

    def _next(self, lane):
        now = time()
        if lane == 'space':
            from . import field_live
            with self.store._transaction() as db:
                job = field_live.next_space_recall(db, now, excluded=getattr(self, '_claims', {}).get('field', ()))
            return (job, None) if job else (None, 5.)
        if lane == 'field':
            if (retry := getattr(self, 'field_retry', 0)) > now:
                with self.store._transaction() as db:
                    if job := field_tracks.local_during_outage(db, now):
                        return job, None
                return None, retry - now
            with self.store._transaction(write=True) as db:
                self.prune_stale(db, now)
        needs_watch_maintenance = False
        with self.store._transaction() as db:
            kind = 'field' if lane == 'field' else 'slow'
            delay = None
            if lane == 'field':
                from . import field_live
                # Do not block unrelated speech, watches or scene observations
                # while a picture is undergoing recognition. When both workers
                # wake at once the space lane gets first pick of a new view.
                claims = getattr(self, '_claims', {})
                reserved = claims.get('space', ())
                candidate = None if reserved else field_live.next_space_recall(db, now)
                worker = getattr(self, '_space_worker', None)
                independent = worker and worker.is_alive()
                if independent and candidate:
                    reserved = (field_live.frame_key(candidate[2][0]),)
                exclude = [r['id'] for key in reserved for r in field_live.frame_inputs(db, key)]
                job, delay = field_batch.choose(db, now, exclude_ids=exclude)
                if job:
                    return job, None
                if candidate and not independent:
                    return candidate, None
            else:
                row = db.execute("""select * from field_inputs where lane='slow' and done=0 and retry<=?
                    order by urgent desc,received,id limit 1""", (now,)).fetchone()
                if row:
                    return ('slow', row['subject'], [dict(row)]), None
            if lane == 'review':
                # Independent of cloud review. An optional pan review never
                # waits for a busy camera slot and can resume after a restart.
                if sample := place_learning.pending(db):
                    return ('place_learning', sample[0], [sample[1]]), None
                retry_at = db.execute("""select min(retry) from (
                    select min(retry) as retry from field_place_sweeps union all
                    select min(retry) from field_place_learning)""").fetchone()[0]
                if retry_at:
                    delay = max(.05, retry_at-now)
                watch_row = db.execute(
                    "select min(case when status=? and due_at is not null then due_at end) as next_due,"
                    "min(expires_at) as min_exp from field_watches where status in (?,?)",
                    (field_watches.OPEN, field_watches.OPEN, field_watches.READY),
                ).fetchone()
                if watch_row:
                    next_due = watch_row['next_due']
                    min_exp = watch_row['min_exp']
                    if (next_due is not None and next_due <= now) or (min_exp is not None and min_exp <= now):
                        needs_watch_maintenance = True
                    elif next_due is not None and next_due > now:
                        wait_due = max(0.2, float(next_due) - now)
                        delay = min(delay, wait_due) if delay is not None else wait_due
            review_ready = lane == 'review' and now >= self.review_retry
            if review_ready:
                portrait = db.execute(
                    'select * from field_portrait_jobs where done=0 order by captured limit 1'
                ).fetchone()
                if portrait:
                    return ('portrait', portrait['subject'], [dict(portrait)]), None
            # Keep local archive calls behind outstanding live observations.
            local = getattr(getattr(self, 'ask', None), '_local_mlx', False)
            local = getattr(getattr(self, 'ask', None), '_local_archive_text', local)
            if callable(local):
                local = local()
            if review_ready and local:
                busy = db.execute(
                    """select 1 from field_inputs where done=0 and lane='field'
                       and (urgent=1 or source in ('快看','慢看','固定场景')) limit 1"""
                ).fetchone()
                if busy:
                    review_ready = False
                    delay = min(1.0, delay) if delay is not None else 1.0
            if review_ready:
                claim = db.execute(
                    """select subject from field_identity_claims where status='pending' and attempts=0
                    and not exists(select 1 from field_review_backoff b where b.subject=field_identity_claims.subject
                                    and b.lane='identity' and b.retry>?) order by id limit 1""", (now,)
                ).fetchone()
                if claim:
                    return ('experience', claim['subject'], []), None
            if review_ready and (row := field_experience.due(db, now, online=not local)):
                latest_active = db.execute(
                    """select max(received) from field_inputs where subject=?
                       and (source='交谈陈述' or (urgent=1 and source not in ('快看','慢看','人物'))
                           or (? and source in ('快看','慢看')))""",
                    # A continuous stream of completed observations must not starve
                    # a backlog. Pending local work still has priority above.
                    (row['subject'], bool(local and row['n'] < 10 and row['first'])),
                ).fetchone()[0]
                if latest_active is not None and 0 <= now - latest_active < EXPERIENCE_IDLE_SECONDS:
                    wait_s = max(0.05, EXPERIENCE_IDLE_SECONDS - (now - latest_active))
                    if not local:
                        if getattr(self, '_active_review_after', None) is None:
                            self._active_review_after = now + ACTIVE_REVIEW_INTERVAL
                        if now >= self._active_review_after:
                            self._active_review_after = now + ACTIVE_REVIEW_INTERVAL
                            return ('experience', row['subject'], []), None
                        wait_s = min(wait_s, self._active_review_after - now)
                    delay = min(delay, wait_s) if delay is not None else wait_s
                else:
                    self._active_review_after = None
                    return ('experience', row['subject'], []), None
            retry = db.execute(
                'select min(retry) from field_inputs where lane=? and done=0 and retry>?', (kind, now)
            ).fetchone()[0]
        if needs_watch_maintenance:
            with self.store._transaction(write=True) as db:
                expired = field_watches.expire_stale(db, now=now)
                expired_sessions = db.execute(
                    "select distinct subject,session from field_watches where status=? and updated_at=?",
                    (field_watches.EXPIRED, now),
                ).fetchall() if expired else []
                promoted = field_watches.promote_due_time_watches(db, now=now)
            for sub, sess in set(promoted).union(map(tuple, expired_sessions)):
                self._sync_watches_to_sayhello(sub, sess, updated_at=now)
            for sub, sess in promoted:
                if self.on_commit:
                    try:
                        self.on_commit(sub, sess)
                    except Exception:
                        pass
        delays = [max(0.05, retry - now)] if retry else []
        if delay is not None:
            delays.append(delay)
        return None, min([5, *delays])

    def _review_dispute(self, row):
        meta = json.loads(row['meta'])
        f = meta['feedback']
        with self.store._transaction() as db:
            old = db.execute(
                'select text,source,captured,meta from field_inputs where subject=? and id in (select value from json_each(?))',
                (row['subject'], journal.pack(f['sources'])),
            ).fetchall()
        material = {
            '原认识': f['text'],
            '当时依据': [{'来源': q['来源'], '原句': q['原句'],
                          '相对新证据秒': round(q['采集'] - row['captured'], 1)}
                         for q in f.get('原项引文', [])] or [
                {
                    '来源': r['source'],
                    '原描述': journal.source_description(r)[:400],
                    '相对新证据秒': round(r['captured'] - row['captured'], 1),
                }
                for r in old
            ],
            '新证据原话': f.get('新证据原话', []),
            '新观察': f.get('新观察', []),
            '快思考提请': row['text'],
            '所读场版本': f['version'],
        }
        result = checked(
            lambda *a, **k: self.slow_ask(row['subject'], *a, **k), SLOW, material, slow_schema()
        )
        meta['feedback'] = {**f, 'kind': '矛盾复核', 'verdict': result['结论'],
                            'reason': result['理由'], 'scope': result['涉及对象与时段']}
        with self.store._transaction(write=True) as db:
            db.execute(
                """insert or ignore into field_inputs(subject,session,source,event,part,captured,received,
                text,meta,lane,urgent) values(?,?,?,?,?,?,?,?,?,'field',1)""",
                (
                    row['subject'],
                    row['session'],
                    '慢思考复核',
                    str(row['id']),
                    EVENTS,
                    row['captured'],
                    time(),
                    journal.pack(result),
                    journal.pack(meta),
                ),
            )
            db.execute(
                'update field_inputs set done=1,receipt=? where id=?', (journal.pack(result), row['id'])
            )

    def _evaluate_watches(self, subject, session, batch, metas, now):
        try:
            with self.store._transaction() as db:
                facts = journal.facts(db, subject, session)
            changed, ready = field_watches.evaluate_watches(
                self.store,
                subject,
                session,
                self.ask,
                batch=batch,
                metas=metas,
                field_summary=field_watches.field_summary_for_watches(facts),
                now=now,
            )
            if changed:
                self._sync_watches_to_sayhello(subject, session, updated_at=now)
            return changed, ready
        except Exception:
            logging.getLogger(__name__).warning('field_watches evaluation failed', exc_info=True)
            return (False, False)

    def _restore_originals(self, subject, session, batch, metas, latest):
        # Restore evidence before the first recognition, even when the field
        # organizer subsequently times out. Do not wait for a second sighting.
        if not self.original:
            return
        from . import place_resolution, place_admission
        with self.store._transaction() as db:
            missing_obs = [
                r[0]
                for r in db.execute(
                    """select distinct o.frame from field_place_observations o
                       where o.subject=? and o.session=? and o.captured>=?
                         and o.frame<>'' and not exists(
                             select 1 from field_frames f join field_pixels p on p.hash=f.hash
                             where f.subject=o.subject and f.frame=o.frame
                         )
                       order by o.captured desc limit 32""",
                    (subject, session, latest - 120),
                )
            ]
            batch_frames = [
                ref
                for row, m in zip(batch.values(), metas.values())
                for ref in (m.get('sample_frame'), *(m.get('evidence') or ()))
                if row['source'] in ('快看', '慢看', '固定场景', '人物') and isinstance(ref, str) and ref
            ]
            # Avoid scanning old sessions every turn or reading the camera
            # store while holding the writer lock. The save rechecks withdrawal.
            if (self._anchor_check.get(subject) != session
                    and any(r['source']=='慢看' for r in batch.values())):
                missing_obs.extend(place_resolution.missing_anchors(db, subject))
                self._anchor_check[subject] = session
            recovered = journal.fetch_missing(db, subject, [*batch_frames, *missing_obs], self.original)
        if recovered:
            with self.store._transaction(write=True) as wdb:
                journal.save_pixels(wdb, subject, recovered)
                place_admission.arrivals(wdb, subject, recovered, session=session)

    @staticmethod
    def _replace_recall(meta, result):
        for key in _RECALL_FIELDS:
            meta.pop(key, None)
        meta.update(result)

    @contextmanager
    def _comparison_pass(self):
        """Share one queue deadline from the first model request, after image alignment."""
        with ExitStack() as stack:
            started = False

            def submit(*args, **kwargs):
                nonlocal started
                if not started:
                    # The enclosing batch's observation expiry still applies.
                    stack.enter_context(background_scope(None, queue_wait=1.0))
                    started = True
                return self.ask(*args, **kwargs)

            yield submit

    def _compare_frame(self, subject, row, meta, submit):
        from . import field_live, place_recall
        # A fixed-scene result can arrive after the original slow view has
        # been settled. Reuse only the exact sample with revalidated evidence.
        identity = field_live.frame_key(row, meta)
        with self.store._transaction() as db:
            prior = db.execute(
                """select i.meta from field_place_observations o join field_inputs i on i.id=o.input_id
                   where o.subject=? and o.session=? and o.capture=? and o.frame=? and o.captured=?
                     and o.input_id<>? and json_extract(i.meta,'$.recall_proof') is not null
                   order by o.input_id desc limit 1""", (*identity, row['captured'], row['id'])).fetchone()
            if prior:
                previous = json.loads(prior[0])
                check = dict(meta)
                self._replace_recall(check, {k: previous[k] for k in _RECALL_FIELDS if k in previous})
                if result := place_recall.reuse(db, subject, row, check):
                    result.pop('live_recalled', None)
                    return result
        requests = 0

        def ask(*args, **kwargs):
            nonlocal requests
            requests += 1
            return submit(*args, **kwargs)

        try:
            return place_recall.recognize(self.store, subject, row, meta, ask) or {}
        finally:
            self.metrics.compared(identity, requests)

    def _run_space_recall(self, subject, row):
        """Publish to the observation and share the receipt with every pending column."""
        from . import field_live

        session = row['session']
        meta = json.loads(row['meta'])
        self._restore_originals(subject, session, {'E1': row}, {'E1': meta}, row['captured'])
        with self._comparison_pass() as submit:
            try:
                result = self._compare_frame(subject, row, meta, submit)
            except LocalQueueBusy:
                # The ordinary batch may try again once the GPU is available.
                result = {'place_recall': 'busy'}
        result.setdefault('place_recall', 'matched' if result.get('recognized_unit') else 'no_evidence')
        if result.get('place_recall') in ('matched', 'unknown'):
            result['live_recalled'] = True
        matched = bool(result.get('recognized_unit'))
        with self.store._transaction(write=True) as db:
            pending = field_live.frame_inputs(db, field_live.frame_key(row, meta))
            if not any(r['id'] == row['id'] for r in pending):
                return False
            if matched:
                published = place_segments.recognize(db, subject, row['id'], result['recognized_unit'], receipt=result)
            for sibling in pending:
                local = json.loads(sibling['meta'])
                self._replace_recall(local, result)
                db.execute('update field_inputs set meta=? where id=?',
                           (journal.pack(local), sibling['id']))
        if matched:
            if published:
                self.metrics.published(subject, 'room', row['captured'])
            self._sync_field_questions_to_sayhello(subject, session)
            if self.on_commit:
                try:
                    self.on_commit(subject, session)
                except Exception:
                    logging.getLogger(__name__).warning('Space recall callback failed', exc_info=True)
        return matched

    def _settle(self, subject, rows):
        if len(rows) == 1 and rows[0].get('local_presence'):
            if field_tracks.settle_local_presence(self.store, rows[0], time()) and self.on_commit:
                try:
                    self.on_commit(subject, rows[0]['session'])
                except Exception:
                    logging.getLogger(__name__).warning('Local presence callback failed', exc_info=True)
            return
        if all(r['source'] == '人物' and field_tracks.anonymous(json.loads(r['meta'])) for r in rows):
            result = field_tracks.settle(self.store, subject, rows, self.ask)
            session = rows[0]['session']
            batch = {'E' + str(i): row for i, row in enumerate(rows, 1)}
            metas = {k: json.loads(r['meta']) for k, r in batch.items()}
            _, watch_ready = self._evaluate_watches(subject, session, batch, metas, max(r['captured'] for r in rows))
            if watch_ready and self.on_commit:
                try:
                    self.on_commit(subject, session)
                except Exception:
                    pass
            return result
        session = rows[0]['session']
        batch = {'E' + str(i): row for i, row in enumerate(rows, 1)}
        metas = {k: json.loads(r['meta']) for k, r in batch.items()}
        from . import field_continuity as continuity, field_live, place_recall

        latest = max(r['captured'] for r in rows)
        self._restore_originals(subject, session, batch, metas, latest)
        verified = {}
        busy = False

        def resolve(key):
            nonlocal busy
            row, meta = batch[key], metas[key]
            identity = field_live.frame_key(row, meta)
            if identity not in verified:
                result = None
                receipt, prior = meta.get('live_assignment'), meta.get('recognized_unit')
                if meta.get('live_recalled'):
                    with self.store._transaction() as db:
                        result = place_recall.reuse(db, subject, row, meta)
                if result is None and not busy:
                    self._replace_recall(meta, {})
                    try:
                        result = self._compare_frame(subject, row, meta, submit)
                    except LocalQueueBusy:
                        busy = True
                if receipt and prior != (result or {}).get('recognized_unit'):
                    with self.store._transaction(write=True) as db:
                        place_segments.retract_recall(db, subject, session, receipt)
                verified[identity] = result if result is not None else {'place_recall': 'busy'}
            self._replace_recall(meta, verified[identity])
            batch[key] = {**row, 'meta': journal.pack(meta)}
            return bool(meta.get('recognized_unit'))

        # All columns use the same decision, including older clear frames.
        with self._comparison_pass() as submit:
            carry = {}
            for key, row in batch.items():
                if row['source'] not in ('慢看', '固定场景'):
                    continue
                meta = metas[key]
                identity = field_live.frame_key(row, meta)
                if not row.get('carry'):
                    resolve(key)
                elif meta.get('evidence'):
                    carry.setdefault(identity, []).append(key)
            if carry and not busy and not any(v.get('recognized_unit') for v in verified.values()):
                from . import place_alignment, place_view_audit as views
                scored = []
                with self.store._transaction() as db:
                    for identity, keys in carry.items():
                        meta = metas[keys[0]]
                        frame = identity[-1]
                        pixels = place_recall.image(db, subject, frame)
                        boxes = (tuple(sorted(views.frame_boxes(db, subject, [frame])[frame]
                                              | views.track_boxes(meta))) if pixels else ())
                        score = place_alignment.sharpness(pixels, boxes) if pixels else 0.0
                        scored.append((score, batch[keys[0]]['captured'], keys))
                for _, _, keys in sorted(scored, reverse=True)[:2]:
                    matched = resolve(keys[0])
                    for key in keys[1:]:
                        resolve(key)
                    if busy or matched:
                        break
        from . import place_grounding
        with self.store._transaction() as db:
            base = journal.version(db, subject)
            facts = journal.facts(db, subject, session)
            tracker = next((r for r in facts if r['kind'] == field_tracks.TRACK_KIND), None)
            facts = [r for r in facts if r['kind'] != field_tracks.TRACK_KIND]
            important = {m['feedback']['target'] for m in metas.values() if m.get('feedback')}
            targets = journal.aliases(
                [r for r in facts if r['id'] in important]
                + [r for r in facts if r['id'] not in important][:80]
            )
            journal.attach_events(db, subject, session, targets)
            period, predecessors = continuity.recent(db, subject, session, latest, targets)
            fulfilled = field_watches.recent_speech(db, subject, session, latest)
            people = [k for k in field_experience.anchors(metas.values()) if k[0] == 'person']
            history = field_experience.recall(db, subject, people, layer='field')
            # Do not hand the observer a description it could reproduce as fresh evidence.
            from .field_places import current_visit
            visit = current_visit(db, subject, session, latest)
            if visit:
                history.append({'档案类型': '地点', '本场自述': visit['home_name'],
                                '房间': visit['room_name'] or '未命名'})
            corrections = {}
            for key, meta in metas.items():
                unit = meta.get('recognized_unit')
                if unit and unit not in corrections:
                    corrections[unit] = field_experience.place_corrections(db, subject, unit, batch[key]['captured'])
            past = {}
            if not facts:
                prior = db.execute(
                    'select session from field_versions where subject=? and session<>? and created<=? '
                    'order by version desc limit 1',
                    (subject, session, latest),
                ).fetchone()
                if prior:
                    past['上次会话末次记录'] = [
                        journal.describe_fact(r) for r in journal.facts(db, subject, prior['session'])
                        if r['captured'] <= latest and r['kind'] not in journal._ROOM_KINDS
                    ][:6]
                    closures = field_watches.prior_closures(db, subject, prior['session'], latest)
                    if closures:
                        past['上次会话已结束的约定'] = closures
                head = self.store._head(db, subject)
                fields = self.store._fields(db, subject, head['process_id'])
                past.update(
                    {
                        k: r['value']
                        for k, r in fields.items()
                        if r['session_id'] == session and r.get('value')
                    }
                )
            pointing = place_grounding.prepare(db, subject, session, batch)
        # The organizer pulls trajectories as of the observation, even between scheduled updates.
        paths = {}
        for key, row in batch.items():
            m = metas[key]
            if self.trajectory_reader and row['source'] in ('快看', '慢看'):
                query = (m.get('sample_frame') or row['event'], m.get('observed_since'))
                if query not in paths:
                    paths[query] = self.trajectory_reader(subject, *query)
                if path := paths[query]:
                    m['aligned_path'] = path
        path_images = {}
        for path in paths.values():
            if path and self.original:
                for ref in path['evidence']:
                    if ref not in path_images and (image := self.original(subject, ref)):
                        path_images[ref] = image
        aligned = {k:m['aligned_path'] for k,m in metas.items() if m.get('aligned_path')}
        # The person lane keeps a copy of delivered intervals even if the camera
        # history expires before this visual batch can run.
        missing = {k for k,r in batch.items() if r['source'] in ('快看','慢看')
                   and not aligned.get(k, {}).get('segments') and metas[k].get('capture_id')}
        if missing:
            earliest = min(metas[k].get('observed_since',batch[k]['captured']) for k in missing)
            with self.store._transaction() as db:
                saved = [json.loads(r[0]) for r in db.execute(
                    "select meta from field_inputs where subject=? and session=? and source='人物' and captured between ? and ?",
                    (subject,session,earliest,latest+2))]
            for k in missing:
                end = batch[k]['captured']
                lower = metas[k].get('observed_since',end)
                aligned[k] = {'segments':[part for m in saved if m.get('capture_id') == metas[k]['capture_id']
                                          for part in m.get('segments', ()) if lower <= part['from'] <= part['to'] <= end]}
        segments, by_input = continuity.candidates(aligned)
        pictures = {}
        utterances = {}
        for key, meta in metas.items():
            if batch[key]['source'] == '交谈陈述':
                for ref in meta['evidence']:
                    utterances.setdefault(ref, f'话{len(utterances) + 1}')
        for meta in metas.values():
            for ref in (*meta['evidence'], *meta.get('aligned_path', {}).get('evidence', [])):
                if ref not in utterances:
                    pictures.setdefault(ref, f'图{len(pictures) + 1}')
        pictures.update(utterances)
        evidence = {}
        path_refs = {}
        speakers = {}
        for key, row in batch.items():
            meta = metas[key]
            item = {
                '来源': row['source'],
                '栏目': row['part'],
                '原描述': journal.source_description(row)[:600],
                '相对本批末条秒': round(row['captured'] - latest, 1),
                '共同出处': [pictures[r] for r in meta['evidence']],
            }
            if row['source'] == '交谈陈述' and journal.speaker_words(row):
                sid = journal.statement_speaker(meta)
                if sid:
                    code = speakers.setdefault(sid, f'A{len(speakers) + 1}')
                    name = journal.speaker_label(meta.get('owners', {}).get(sid), sid)
                    if not name and self.profile_repo:
                        profile = self.profile_repo.get(sid)
                        if profile and profile.status != 'rejected':
                            name = journal.speaker_label(profile.label, sid)
                            if name:
                                meta.setdefault('owners', {})[sid] = name
                                meta.update(speaker_object=sid, speaker_status=meta.get('speaker_status') or 'confirmed')
                    item['发言归属'] = {'代号': code, **({'称呼': name} if name else {})}
                else:
                    item['发言归属'] = '待核'
                    # Only expose a name for context. A-codes and ownership
                    # lookups are reserved for confirmed speakers.
                    candidate = meta.get('speaker_candidate')
                    if candidate and meta.get('speaker_status') == 'provisional' and self.profile_repo:
                        profile = self.profile_repo.get(candidate)
                        if profile and profile.status != 'rejected':
                            name = journal.speaker_label(profile.label, candidate)
                            if name:
                                item['发言候选'] = {'称呼': name, '限制': '仅供衔接，不证明发言或画面归属'}
            if key in by_input:
                item['同期可选轨迹段'] = by_input[key]
            if row.get('carry'):
                item['旧轮待核'] = True
            if path := meta.get('aligned_path'):
                signature = (tuple(path['evidence']),path['text'])
                first = path_refs.setdefault(signature,key)
                item['同期人物轨迹'] = ({'轨迹':path['text'], '取样':[pictures[r] for r in path['evidence']]}
                                    if first == key else '同'+first)
            if row['source'] == '慢看' and row['part'] == PLACE and meta.get('原描述'):
                item['末图原描述'] = meta['原描述']
            if row.get('last_error'):
                item['上次未采纳的原因'] = row['last_error']
            if look := meta.get('look'):
                item['观察建议'] = {
                    k: v for k, v in look.items() if k in ('delta', 'visibility', 'position', 'judgment', 'section')
                }
                if reason := look.get('urgent_reason'):
                    item['观察建议']['立即整理原因'] = reason
                target = look.get('target')
                if target:
                    item['参照'] = next(
                        (k for k, r in targets.items() if str(r['id']) == str(target[0])), '此前观察'
                    )
            if meta.get('room_anchor') is not None:
                item['已有房间关联'] = meta['room_anchor']
            if 'unit_basis' in meta:
                item['地点复核'] = {'所在单位': '原图相符' if meta.get('recognized_unit') else '待辨',
                                  '依据': '参考图支持地点关联，陈设以本次观察为准' if meta.get('recognized_unit')
                                  else _compact_place_basis(meta)}
                if earlier := corrections.pop(meta.get('recognized_unit'), None):
                    item['地点复核']['同处旧观察被修正时的原话'] = earlier
            if meta.get('tracks') and not (meta.get('trajectory') and field_tracks.anonymous(meta)):
                item['人体轨迹'] = [
                    {
                        '本次轨迹': p['track'],
                        '画面位置百分比': [round(v * 100) for v in p['box']],
                        '可见': p['presence'] == 'present',
                        '距末见秒': round(row['captured'] - p['last_seen'], 1),
                        '身份状态': p['identity_status'],
                        **(
                            {
                                '交叉前依据': '已回查原帧与人体对应',
                                '前后身份归属': '相同'
                                if p['before_crossing']['object_id'] == p['object_id'] and p['object_id']
                                else '分别记录',
                            }
                            if p.get('before_crossing')
                            else {}
                        ),
                        '称呼': meta.get('owners', {}).get(p.get('object_id'), ''),
                    }
                    for p in meta['tracks']
                ]
            if meta.get('conflicts'):
                item['争议对象'] = meta['conflicts']
            if f := meta.get('feedback'):
                item['反馈'] = {
                    '类型': f['kind'],
                    '所读版本': f['version'],
                    '原认识': f['text'],
                    '新证据原话': f.get('新证据原话', []),
                    '新观察': f.get('新观察', []),
                    '复核结论': f.get('verdict', ''),
                    '复核理由': f.get('reason', ''),
                    '争议范围': f.get('scope', ''),
                    '记入': f['section'],
                    '对应项': next((k for k, r in targets.items() if r['id'] == f['target']), '原项已撤回'),
                }
            if len(row.get('members', [])) > 1 and 'start' in row:
                item['连续采样数'] = len(row['members'])
                item['连续采样起点距批末秒'] = round(row['start'] - latest, 1)
            evidence[key] = item
        old_field = {k: journal.describe_fact(r, speakers=speakers) for k, r in targets.items()}
        field_limit = params.environment_field_budget_chars()
        material = {'旧场': old_field, '新材料': evidence}
        claims = {}
        if pointing and (prior_views := pointing.describe(evidence, latest)):
            material['较早单图（供回指或核对环看）'] = prior_views
        material['环境场字数'] = budget.field_budget_summary(old_field, field_limit)
        material['近半小时变化'] = period
        if fulfilled:
            material['本场已播完的约定回应'] = fulfilled
        if segments:
            material['轨迹段'] = continuity.show_segments(segments, latest)
        if tracker and tracker['captured'] <= latest:
            material['最近人体取样'] = {'内容': tracker['text'], '距本批末秒':round(latest-tracker['captured'],1)}
        if history:
            material['历史经验'] = history
        if past:
            material['旧场参考（按原时段理解）'] = past
        presence = field_tracks.confirmed_presence(batch, metas, targets)
        if presence:
            answer = presence
        else:
            is_visual = all((row['source'] in ('快看','慢看') and 'observed_since' in metas[key])
                            or (row['source'] == '人物' and field_tracks.anonymous(metas[key]))
                            for key, row in batch.items())
            if is_visual:
                from . import field_visual

                def _ask_once(mat):
                    vis_mat = {**mat, '新材料': {k: dict(v) for k, v in mat['新材料'].items()}}
                    return field_visual.settle(
                        self.ask, vis_mat, batch, targets, segments=segments, predecessors=predecessors
                    ), {}
            else:
                from .field_protocol import PLACE_ANSWER, place_answer_schema, place_answer_actions

                schema = field_schema(batch, targets, predecessors, pointing=pointing)
                place_answers = {}
                for key, item in evidence.items():
                    feedback = item.get('反馈', {})
                    target = targets.get(feedback.get('对应项'))
                    if (feedback.get('类型') == '已解决' and feedback.get('记入') == PLACE
                            and len(feedback.get('新证据原话', ())) == 1 and not feedback.get('新观察')
                            and len(feedback['新证据原话'][0]) <= 260
                            and target and target['kind'] == '疑问' and target['text'] == feedback['原认识']
                            and target['version'] <= feedback['所读版本']):
                        place_answers[key] = feedback
                        schema['schema']['properties'][key] = place_answer_schema(feedback, targets)
                dialogue = any(row['source'] == '交谈陈述' for row in batch.values())
                instruction = FIELD + (DIALOGUE_PROOF if dialogue else '') + (PLACE_ANSWER if place_answers else '')

                if pointing:
                    instruction += place_grounding.POINTING

                def _ask_once(mat):
                    result = checked(self.ask, instruction, dict(mat), schema)
                    extracted = result.pop('地点指认', {})
                    for key, feedback in place_answers.items():
                        result[key] = place_answer_actions(key, batch[key], feedback, result[key], targets)
                    for items in result.values():
                        for item in items:
                            prior = predecessors.get(item.pop('接续前段', None))
                            if prior and prior['at'] <= max(batch[k]['captured'] for k in item['依据']):
                                item['前段'] = prior['id']
                    return result, extracted

            answer, claims = _ask_once(material)
            proj_total, _ = budget.projected_field_chars(old_field, answer)
            # An old over-budget view must not cause a second round for
            # every no-op, timestamp refresh or already shrinking batch.
            if proj_total > max(field_limit, material['环境场字数']['当前总字数']):
                retry_mat = {
                    **material,
                    '字数复核': {
                        '预计总字数': proj_total,
                        '总字数上限': field_limit,
                        '超出字数': proj_total - field_limit,
                        '要求': (
                            f'按你刚提交的方案，当前环境场渲染后约{proj_total}字，超出上限{proj_total - field_limit}字。'
                            f'请合并重复或过细条目、压缩冗长表述或撤回不再影响当下判断的旧项，把当前环境场总字数压回{field_limit}字以内；'
                            '保留核心现状、身份、地点与有效疑问。'
                        ),
                    },
                }
                try:
                    retry_answer, retry_claims = _ask_once(retry_mat)
                    retry_total, _ = budget.projected_field_chars(old_field, retry_answer)
                    if retry_total < proj_total:
                        answer = retry_answer
                        claims = retry_claims
                except Exception:
                    pass
        if not any(COLUMN[r['kind']] == PLACE for r in facts) and not any(
            item['操作'] in ('新增', '待核') and COLUMN.get(item.get('类别')) == PLACE
            for items in answer.values() for item in items
        ):
            self._first_view(batch, answer)

        if pointing and any(c.get('指向') in ('眼前','回指') for c in claims.values()):
            from . import place_concept
            place_concept.check(self.store, subject, batch, pointing, claims, self.ask)
            with self.store._transaction() as db:
                place_grounding.prepare_walks(db, subject, batch, pointing, claims)
        committed = False
        labels = {
            owner: name.strip()
            for meta in metas.values()
            for owner, name in (meta.get('owners') or {}).items()
            if owner and isinstance(name, str) and name.strip()
            and name.strip() not in ('本句已确认发言人', '已确认人物')
        }
        closed_q_ids = []
        active_q_rows = []
        published_rooms = []
        with self.store._transaction(write=True) as db:
            if db.execute(
                'select count(*) from field_inputs where done=0 and id in (select value from json_each(?))',
                (journal.pack([r['id'] for r in rows]),),
            ).fetchone()[0] == len(rows):
                before_q_ids = {
                    r[0] for r in db.execute(
                        "select id from field_facts where subject=? and session=? and active=1 and kind='疑问'",
                        (subject, session),
                    )
                }
                journal.save_pixels(db, subject, path_images)
                if path_images:
                    from . import place_admission
                    place_admission.arrivals(db, subject, path_images, session=session)
                for key, meta in metas.items():
                    db.execute(
                        'update field_inputs set meta=? where id=?', (journal.pack(meta), batch[key]['id'])
                    )
                if pointing and claims and journal.version(db, subject) == base:
                    place_grounding.commit(db, subject, session, batch, pointing, claims)
                committed = bool(journal.commit_field(
                    db, subject, session, batch, targets, answer, base, labels=labels
                ))
                if committed:
                    for key, meta in metas.items():
                        if (meta.get('recognized_unit') and not meta.get('live_recalled')
                                and not batch[key].get('carry')):
                            if place_segments.recognize(db, subject, batch[key]['id'], meta['recognized_unit']):
                                published_rooms.append(batch[key]['captured'])
                    after_rows = [
                        dict(r) for r in db.execute(
                            "select * from field_facts where subject=? and session=? and active=1 and kind='疑问'",
                            (subject, session),
                        )
                    ]
                    after_q_ids = {r['id'] for r in after_rows}
                    closed_q_ids = sorted(before_q_ids - after_q_ids)
                    active_q_rows = after_rows
        if committed:
            for captured in published_rooms:
                self.metrics.published(subject, 'room', captured)
            self._sync_field_questions_to_sayhello(
                subject, session, closed_ids=closed_q_ids, active_rows=active_q_rows, updated_at=time()
            )
        _, watch_ready = self._evaluate_watches(subject, session, batch, metas, latest)
        if (committed or watch_ready) and self.on_commit:
            try:
                self.on_commit(subject, session)
            except Exception:
                pass

    def _first_view(self, batch, answer):
        excerpts = {}
        for ref, row in batch.items():
            if row['source'] in ('快看', '慢看') and row['part'] == PLACE:
                for clause in visual_clauses(row['text']):
                    excerpts[f'句{len(excerpts) + 1}'] = (ref, clause)
        if not excerpts:
            return
        selected = checked(
            self.ask, FIRST_VIEW, {code: clause for code, (_, clause) in excerpts.items()},
            contract('environment_first_view', {'所见依据': choices((*excerpts, '未知'))}),
        )['所见依据']
        if selected == '未知':
            return
        ref, clause = excerpts[selected]
        # Preserve the observer's actual words. The model chose this basis for the first view.
        changes = [item for item in answer[ref] if item['操作'] != '不写']
        changes.append({'操作': '新增', '目标': '新', '类别': '所在与所见', '对象': '镜头所见',
                        '内容': clause, '缺口': '', '依据性质': '目击', '实见人体': False,
                        '依据': [ref], '选中原句': [{'input': batch[ref]['id'], '来源': batch[ref]['source'],
                                                  '采集': batch[ref]['captured'], '原句': clause}],
                        '细项': {}, '关联经过': []})
        answer[ref] = changes

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        for thread in self.threads:
            thread.join()
