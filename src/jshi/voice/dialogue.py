"""Shared recent dialogue with player-confirmed delivery, separate from memory."""
from __future__ import annotations

from dataclasses import replace
import json
import re
from pathlib import Path
from threading import RLock
from time import time

from jshi.core.envelope import DELIVERY_CONTEXT_CHARS, DELIVERY_CONTEXT_TURNS
from jshi.core.scene_text import scoped_voice_label

from .delivery import sentences


class VoiceDialogue:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = RLock()
        self._hidden = {}
        self.on_reply = None
        self.state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'include_unplayed': False, 'inputs': [], 'replies': []}

    @property
    def include_unplayed(self):
        with self.lock:
            return self.state['include_unplayed']

    def _save(self):
        self._hidden.clear()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.state, ensure_ascii=False), encoding='utf-8')
        temporary.replace(self.path)

    def configure(self, value):
        if type(value) is not bool:
            raise ValueError('未播出回复开关须为布尔值')
        with self.lock:
            self.state['include_unplayed'] = value
            self._save()

    def import_history(self, subject, records):
        with self.lock:
            records = tuple(records)
            displays = {r.content.get('reply_id'): r.created_at.timestamp()*1000 for r in records
                        if r.event_type == 'voice_reply_displayed' and r.content.get('reply_id')}
            for row in self.state['replies']:
                if row['subject'] == subject and row.get('reply_id') in displays and not row.get('displayed_at'):
                    row['displayed_at'] = displays[row['reply_id']]
                    self._save()
            loaded = self.state.setdefault('legacy_loaded', [])
            if subject in loaded:
                return
            latest, first_at, played_clocks = {}, {}, {}
            for record in records:
                if record.event_type == 'voice_delivery' and record.content.get('reply_id'):
                    rid=record.content['reply_id']
                    if rid not in latest or record.created_at > latest[rid].created_at:
                        latest[rid] = record
                    at=record.created_at.timestamp()*1000
                    first_at[rid]=min(first_at.get(rid,at),at)
                elif record.event_type == 'voice_playback_clock' and record.content.get('phase') == 'completed':
                    value=record.content
                    at=value.get('received_at_ms')
                    if type(at) in (int,float) and 0 < at < 1e15:
                        played_clocks.setdefault(value.get('reply_id'),{})[str(value.get('segment'))]=at
            existing = {r['reply_id'] for r in self.state['replies']}
            for reply_id, record in latest.items():
                if reply_id in existing:
                    continue
                value = record.content
                played = value.get('played_text') or ''
                texts = sentences(played + (value.get('partial_text') or '') + (value.get('pending_text') or ''))
                # A later stop/connection-close snapshot is not a new playback.
                # Prefer actual receipts; otherwise retain the earliest evidence.
                at = first_at[reply_id]
                length, completed = 0, []
                for i, text in enumerate(texts):
                    length += len(text)
                    if length <= len(played):
                        completed.append(i)
                self.state['replies'].append({'subject':subject,'key':'legacy:'+reply_id,
                    'session':value.get('session_id','legacy'),'reply_id':reply_id,
                    'texts':list(texts),'played':completed,'state':value.get('state','generated'),
                    'at':at,'displayed_at':displays.get(reply_id),
                    'played_at':{str(i):played_clocks.get(reply_id,{}).get(str(i),at) for i in completed}})
            self.state['replies'] = self.state['replies'][-128:]
            loaded.append(subject)
            self._save()

    def input(self, subject, event_id, text, label, at=None, *, actor_id="", session="", speaker_status=""):
        with self.lock:
            rows = self.state['inputs']
            row = next((r for r in rows if r['subject'] == subject and r['id'] == event_id), None)
            if row is None:
                row = {'subject': subject, 'id': event_id, 'text': text,
                       'at': at if at is not None else time()*1000, **({'session': session} if session else {})}
                rows.append(row)
                self.state['inputs'] = rows[-256:]
            elif not speaker_status or (row['who'], row.get('actor_id'), row.get('speaker_status')) == (
                    label, actor_id, speaker_status):
                return
            # A later judgment may resolve the same input. Keep its original words and timestamp.
            row.update(who=label, actor_id=actor_id, speaker_status=speaker_status)
            self._save()

    @staticmethod
    def _input_label(row):
        if links := row.get('person_links'):
            return next(reversed(links.values()))['who']
        return scoped_voice_label(row['who'], provisional=row.get('speaker_status') == 'provisional')

    def plan(self, subject, key, session, texts, *, shown=False, hide_until_played=True, owner='', text_basis='',
             input_ids=()):
        """Register a reply. Waiting-ack text is already committed by the host, so keep it
        visible to the model without waiting for player receipts."""
        with self.lock:
            if not any(r['subject'] == subject and r['key'] == key for r in self.state['replies']):
                self.state['replies'].append({'subject': subject, 'key': key, 'session': session,
                    'reply_id': '', 'texts': list(texts), 'played': [],
                    'state': 'shown' if shown else 'generated', 'at': time()*1000,
                    'displayed_at': time()*1000 if shown else None,
                    'hide_until_played': bool(hide_until_played), 'owner': owner,
                    **({'input_ids': list(input_ids)} if input_ids else {}),
                    **({'text_basis': text_basis} if text_basis else {})})
                self.state['replies'] = self.state['replies'][-128:]
                self._save()
            row = next(r for r in self.state['replies'] if r['subject'] == subject and r['key'] == key)
            if owner and not row.get('owner'):
                row['owner'] = owner
                self._save()
            self._record_reply(row)

    @staticmethod
    def recording_rows(row):
        """Only actual delivery evidence; generated/queued text is not conversation."""
        for i, text in enumerate(row['texts']):
            played = i in row['played']
            if not played and not row.get('displayed_at') and not row.get('text_basis'):
                continue
            yield {'subject': row['subject'], 'owner': row.get('owner', ''),
                'event_id': 'reply:' + row['key'] + ':' + str(i), 'text': text,
                'input_id': row['key'][5:] if row['key'].startswith('text:') else '',
                'stamp': row.get('played_at', {}).get(str(i), row['at']) if played else row.get('displayed_at') or row['at'],
                'basis': row.get('text_basis') or ('语音已播' if played else ('文字已发送，未确认阅读' if row['state'] == 'shown' else '页面已显示，未确认播出'))}

    def _record_reply(self, row):
        if callable(self.on_reply):
            for event in self.recording_rows(row):
                self.on_reply(event)

    def recording_snapshot(self):
        with self.lock:
            return tuple(e for r in self.state['replies'] for e in self.recording_rows(r))

    def link_inputs(self, subject, ids, target, label, *, link_id, active=True):
        """A reversible projection; preserve the original label and actor."""
        with self.lock:
            for row in self.state['inputs']:
                if row['subject'] != subject or row['id'] not in ids:
                    continue
                projection = row.setdefault('person_links', {})
                if active:
                    projection[link_id] = {'actor_id':target,'who':label}
                else:
                    projection.pop(link_id,None)
            self._save()

    def revise_input(self, subject, event_ids, text):
        with self.lock:
            rows = [r for r in self.state['inputs'] if r['subject'] == subject and r['id'] in event_ids]
            if rows:
                rows.sort(key=lambda r: r['at'])
                rows[0]['text'] = text
                rows[0]['source_ids'] = list(dict.fromkeys(
                    ref for r in rows for ref in (r['id'], *r.get('source_ids', ()))))
                removed = {r['id'] for r in rows[1:]}
                self.state['inputs'] = [r for r in self.state['inputs']
                    if not (r['subject'] == subject and r['id'] in removed)]
                self._save()

    def extend_reply(self, reply_id, segments):
        with self.lock:
            row = next((r for r in self.state['replies'] if r['reply_id'] == reply_id), None)
            if row:
                row['texts'].extend(segments)
                self._save()

    def bind(self, key, reply_id):
        with self.lock:
            row = next((r for r in self.state['replies'] if r['key'] == key), None)
            if row:
                row['reply_id'] = reply_id
                self._save()

    def confirm_early_owner(self, subject, session, reply_id, owner):
        """Publish any receipts that arrived before the entry resolved its speaker."""
        with self.lock:
            row = next((r for r in self.state['replies'] if r['subject'] == subject
                        and r['session'] == session and r.get('reply_id') == reply_id), None)
            if row and reply_id and owner and not row.get('owner'):
                row['owner'] = owner
                self._save()
                self._record_reply(row)

    def played(self, reply_id, segment):
        with self.lock:
            row = next((r for r in self.state['replies'] if r['reply_id'] == reply_id), None)
            if row and 0 <= segment < len(row['texts']) and segment not in row['played']:
                row['played'].append(segment)
                row.setdefault('played_at', {})[str(segment)] = time()*1000
                self._save()
                self._record_reply(row)

    def displayed(self, reply_id):
        """A page receipt is usable dialogue evidence, never proof of hearing."""
        with self.lock:
            row = next((r for r in self.state['replies'] if r['reply_id'] == reply_id and reply_id), None)
            if row and not row.get('displayed_at'):
                row['displayed_at'] = time()*1000
                self._save()
                self._record_reply(row)

    def stop(self, session, *, reply_id=None):
        with self.lock:
            for row in self.state['replies']:
                if (row['session'] == session and (reply_id is None or row.get('reply_id') == reply_id)
                        and len(row['played']) < len(row['texts'])):
                    row['state'] = 'stopped'
            self._save()

    def recent(self, subject, *, cutoff=None, exclude=(), session=None, include_ids=False, session_only=False,
               group_replies=False, with_sources=False, turn_limit=24, char_limit=4000):
        cutoff = time()*1000 if cutoff is None else cutoff
        with self.lock:
            rows = [{'who': self._input_label(r), 'text': r['text'], 'at': r['at'], 'basis': '收到的原话',
                     **({'input_id': r['id']} if include_ids else {}),
                     **({'source_ids': (r['id'], *r.get('source_ids', ()))} if with_sources else {})}
                    for r in self.state['inputs'] if r['subject'] == subject and r['id'] not in exclude
                    and (not session_only or (session and r.get('session') == session))
                    and 0 <= cutoff-r['at'] <= 300000]
            for r in self.state['replies']:
                if r['subject'] != subject or not 0 <= cutoff-r['at'] <= 300000:
                    continue
                if session_only and (not session or r.get('session') != session):
                    continue
                for i, text in enumerate(r['texts']):
                    at = r.get('played_at', {}).get(str(i), r['at'])
                    played = i in r['played'] and at <= cutoff
                    shown = r.get('displayed_at') is not None and r['displayed_at'] <= cutoff
                    if played or shown or r.get('text_basis') or self.state['include_unplayed']:
                        if with_sources:
                            # Match recording_rows, including unbound text replies and individual segments.
                            refs = ('reply:' + r['key'] + ':' + str(i), r.get('reply_id'),
                                    r['key'][5:] if r['key'].startswith('text:') else None, *r.get('input_ids', ()))
                        rows.append({'who': '匠石', 'text': text, 'at': at if played else r['at'],
                            **({'source_ids': tuple(filter(None, refs))} if with_sources else {}),
                            **({'reply_group':r['reply_id']} if group_replies and r.get('reply_id') else {}),
                            'basis': r.get('text_basis') or (('文字回复已发送，未确认阅读' if r['state'] == 'shown' else '已播') if played
                                     else ('页面已显示，未确认阅读或播出' if shown else '已生成但未确认播出' + ('，已中断' if r['state'] == 'stopped' else ''))),
                            **({'scope':'previous_session'} if session and r.get('session') != session else {})})
            rows.sort(key=lambda r: r['at'])
            selected, size = [], 0
            for row in reversed(rows[-turn_limit:]):
                # Host-only IDs must not reduce the established text window.
                cost = len(json.dumps({k:v for k,v in row.items() if k not in ('input_id','reply_group','source_ids')}, ensure_ascii=False))
                if size+cost > char_limit:
                    break
                selected.append(row); size += cost
            return list(reversed(selected))

    def note(self, subject, **kwargs):
        return self.format_note(self.recent(subject, **kwargs))

    def delivery_fields(self, subject, **kwargs):
        return self.delivery_snapshot(subject, **kwargs)[0]

    def delivery_snapshot(self, subject, **kwargs):
        """Freeze the note and its references from one bounded, ordered snapshot."""
        rows = self.recent(subject, with_sources=True, turn_limit=DELIVERY_CONTEXT_TURNS,
                           char_limit=DELIVERY_CONTEXT_CHARS, **kwargs)
        refs = tuple(dict.fromkeys(ref for row in rows for ref in row['source_ids'] if ref))
        return dict(delivery_context=self.format_note(rows), delivery_source_ids=refs), rows

    @staticmethod
    def covers_fast_exchange(rows, item):
        """A completed exchange can be omitted only if both sides survived the snapshot cutoff."""
        if not rows or item.playback_state != 'completed' or not item.reply_id or not item.effective_reply:
            return False
        if item.user_text and not any(
            row['basis'] == '收到的原话' and item.input_id in row['source_ids']
            and item.user_text == f"{row['who']}：{row['text']}" for row in rows
        ):
            return False
        # Dialogue plans are keyed by session and turn. The player UUID is a different ID.
        prefix = f'reply:{item.session_id}:{item.reply_id}:'
        played = [row for row in rows if row['basis'] == '已播' and row['source_ids'][0].startswith(prefix)]
        return (all(row['source_ids'][0] == prefix + str(i) for i, row in enumerate(played))
                and ''.join(row['text'] for row in played) == item.effective_reply)

    @staticmethod
    def format_note(rows):
        if not rows:
            return ''
        # Human labels and relative times only; internal record IDs stay in storage.
        now = time()*1000
        return '【共享近期对话·原话与实际交付】\n已播=确认整句播出；部分播放=曾开始，具体进度未知；未播=尚未播放。\n' + '\n'.join(
            f"{round(max(0, now-r['at'])/1000)}秒前 {r['who']}（{r['basis']}）：{r['text']}" for r in rows)

    def filter_text(self, text, *, subject=None):
        """Remove known unplayed text from derived context, never infer user intent."""
        if not text or self.include_unplayed:
            return text
        with self.lock:
            if subject not in self._hidden:
                self._hidden[subject] = tuple(sorted({segment for row in self.state['replies']
                    for i, segment in enumerate(row['texts']) if (subject is None or row['subject'] == subject)
                    and i not in row['played'] and not row.get('displayed_at') and not row.get('text_basis') and row.get('hide_until_played', True)
                    and len(segment.strip()) >= 4}, key=len, reverse=True))
            hidden = self._hidden[subject]
        # Older pending-scene records carry explicit speech-plan lines. They are
        # source formatting, not a keyword classifier for people's utterances.
        text = '\n'.join(line for line in text.split('\n')
            if not re.match(r'^\s*(?:B\d+(?:\[[^\]\n]*\])*\s+)?我准备说', line))
        for segment in hidden:
            for form in {segment, json.dumps(segment, ensure_ascii=False)[1:-1],
                         json.dumps(segment, ensure_ascii=True)[1:-1]}:
                text = text.replace(form, '〔未播出正文已隐藏〕')
        return text

    def clean(self, value, *, subject=None):
        if isinstance(value, str):
            return self.filter_text(value, subject=subject)
        if isinstance(value, dict):
            if not self.include_unplayed and value.get('kind') == 'speech_plan':
                return {'kind': 'speech_plan', 'text': '〔未播出正文已隐藏〕'}
            return {k: self.clean(v, subject=subject) for k, v in value.items()
                    if self.include_unplayed or k not in {'pending_text', 'partial_text', 'pending'}}
        if isinstance(value, (tuple, list)):
            return type(value)(self.clean(v, subject=subject) for v in value)
        return value

    def request(self, request):
        # Preserve the actual current input even when it quotes an unplayed answer.
        subject = request.subject_state.subject_id
        texts = {request.input_text, *[r.get('text','') for r in request.input_items]}
        protected = {}
        user = request.persona_user_text
        for i, text in enumerate(sorted(filter(None, texts), key=len, reverse=True)):
            marker = f'\x00CURRENT_INPUT_{i}\x00'
            user = user.replace(text, marker)
            protected[marker] = text
        user = self.filter_text(user, subject=subject)
        for marker, text in protected.items():
            user = user.replace(marker, text)
        return replace(request, context=self.clean(request.context, subject=subject),
                       transport_context=self.filter_text(request.transport_context, subject=subject),
                       persona_user_text=user)


def dialogue_state(process):
    state = getattr(process, 'voice_dialogue', None)
    if state is None:
        state = VoiceDialogue(process.repository.path.parent/'voice_dialogue.json')
        process.voice_dialogue = state
    service = getattr(process, 'tool_service', None)
    if service is not None and hasattr(service, 'observe_reply'):
        state.on_reply = service.observe_reply
        service.recording_source = state.recording_snapshot
    return state


def delivery_brief(snapshot, target=""):
    """Project playback facts without transport IDs or repeated target lists."""
    lines = [('对' + target + '的' if target else '') + '播放中断' + ('（连接断开）' if snapshot.get('reason') == 'connection closed' else '') + '。']
    for key, label in (('played_text', '已播'), ('partial_text', '部分播放（具体进度未知）'), ('pending_text', '未播')):
        if snapshot.get(key):
            lines.append(label + '｜匠石：' + snapshot[key])
    return '\n'.join(lines)
