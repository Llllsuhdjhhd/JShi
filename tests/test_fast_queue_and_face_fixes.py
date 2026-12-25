"""Regression tests for face binding priority, fast-reply playback/ledger consistency, and SQLite closing."""
from __future__ import annotations

import asyncio
from contextlib import closing
import io
import py_compile
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from jshi.experienceledger.port import ActorKind
from jshi.experienceledger.sqlite import SqliteExperienceLedger
from jshi.vision.config import VisionConfig
from jshi.memorycontrol.fast_queue import (
    FastMemoryQueue,
    PLAYBACK_ABORTED_EMPTY,
    PLAYBACK_COMPLETED,
    PLAYBACK_LEGACY,
    PLAYBACK_PARTIAL,
    PLAYBACK_PENDING,
    PLAYBACK_PLAYING,
)
from jshi.recognition.photos import PersonPhotos
from jshi.vision.faces import FaceReferences


def _tiny_jpeg() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new('RGB', (32, 32), (120, 140, 160)).save(buf, 'JPEG')
    return buf.getvalue()


class FaceConfirmationFixesTest(unittest.TestCase):
    def test_field_identity_confirmation_priority_and_manual_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            refs = FaceReferences(Path(tmp), VisionConfig())
            enrolled = refs.match_or_enroll('subj-1', [1.0, 0.0, 0.0, 0.0], _tiny_jpeg())
            face_id = enrolled['face']
            self.assertTrue(face_id)

            def _row():
                with closing(sqlite3.connect(refs.path)) as conn:
                    return conn.execute(
                        'select object_id, basis from faces where subject=? and face=?',
                        ('subj-1', face_id),
                    ).fetchone()

            # 1. Visual association (priority 1) binds first.
            refs.bind('subj-1', face_id, 'person-a', basis='main_visual_association')
            self.assertEqual(_row(), ('person-a', 'main_visual_association'))

            # 2. field_identity_confirmation (priority 2) upgrades basis without KeyError.
            refs.bind('subj-1', face_id, 'person-a', basis='field_identity_confirmation')
            self.assertEqual(_row(), ('person-a', 'field_identity_confirmation'))

            # 3. Identity conflict check is preserved: cannot rebind to another person non-manually.
            with self.assertRaises(ValueError):
                refs.bind('subj-1', face_id, 'person-b', basis='field_identity_confirmation')
            self.assertEqual(_row(), ('person-a', 'field_identity_confirmation'))

            # 4. manual (priority 3) overrides field_identity_confirmation.
            refs.bind('subj-1', face_id, 'person-b', basis='manual')
            self.assertEqual(_row(), ('person-b', 'manual'))

            # 5. field_identity_confirmation MUST NOT downgrade or override manual binding.
            refs.bind('subj-1', face_id, 'person-b', basis='field_identity_confirmation')
            self.assertEqual(_row(), ('person-b', 'manual'))
            with self.assertRaises(ValueError):
                refs.bind('subj-1', face_id, 'person-c', basis='field_identity_confirmation')
            self.assertEqual(_row(), ('person-b', 'manual'))

    def test_withdraw_face_association_handles_field_identity_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            photos = PersonPhotos(Path(tmp))
            pid = photos.put(
                'subj-1',
                'person-b',
                _tiny_jpeg(),
                basis='field_identity_confirmation',
                evidence=('视觉面孔关联 face-1',),
                status='confirmed',
            )
            self.assertIsNotNone(pid)
            self.assertEqual(len(photos.list('subj-1', 'person-b', confirmed_only=True)), 1)

            photos.withdraw_face_association('subj-1', 'person-b', 'face-1')
            self.assertEqual(len(photos.list('subj-1', 'person-b', confirmed_only=True)), 0)
            all_rows = photos.list('subj-1', 'person-b', confirmed_only=False)
            self.assertEqual(len(all_rows), 1)
            self.assertEqual(all_rows[0]['status'], 'candidate')


class FastQueueConsistencyTest(unittest.TestCase):
    def _setup(self, tmp: str):
        db_path = Path(tmp) / 'subject.sqlite3'
        queue = FastMemoryQueue(db_path)
        ledger = SqliteExperienceLedger(db_path)
        return db_path, queue, ledger

    def test_zero_playback_and_unconfirmed_pending_never_fallback_to_full_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, queue, ledger = self._setup(tmp)

            # 1. Pending (unconfirmed) item: effective_reply must be empty, NOT full reply_text.
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-pending',
                reply_id='act-pending', speaker_object_id='u1', speaker_label='张三',
                user_text='帮我看看天气', reply_text='今天晴天二十五度。',
            )
            pending_items = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual(len(pending_items), 1)
            self.assertEqual(pending_items[0].playback_state, PLAYBACK_PENDING)
            self.assertEqual(pending_items[0].effective_reply, '')
            rendered = queue.render_for_slow_thinking(pending_items)
            self.assertIn('播放结果尚未确认', rendered)
            self.assertIn('今天晴天二十五度。', rendered)

            # settled_only=True must NOT ingest unconfirmed pending items.
            res = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(res['ingested'], [])

            # 2. Zero playback (aborted_empty): confirm_played with empty string, final=True.
            updated = queue.confirm_played('s1', 'act-pending', '', final=True)
            self.assertEqual(updated, 1)
            items = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual(items[0].playback_state, PLAYBACK_ABORTED_EMPTY)
            self.assertEqual(items[0].effective_reply, '')
            rendered_aborted = queue.render_for_slow_thinking(items)
            self.assertIn('未确认播出任何内容', rendered_aborted)

            # Ingesting aborted_empty writes ONLY the user utterance, never the unplayed reply.
            res2 = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(res2['ingested'], ['in-pending'])
            segs = ledger.list_experiences('s1')
            self.assertEqual(len(segs), 1)
            self.assertEqual(segs[0].actor_kind, ActorKind.EXTERNAL)
            self.assertEqual(segs[0].text_raw, '帮我看看天气')

    def test_partial_playback_then_interrupt_and_delta_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, queue, ledger = self._setup(tmp)

            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-partial',
                reply_id='act-partial', speaker_object_id='u1', speaker_label='张三',
                user_text='介绍一下今天安排', reply_text='第一段先开会。第二段去吃饭。',
            )
            # First segment completes while still playing.
            queue.confirm_played('s1', 'act-partial', '第一段先开会。', final=False)
            items = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual(items[0].playback_state, PLAYBACK_PLAYING)
            self.assertEqual(items[0].effective_reply, '第一段先开会。')

            # Force an early ingest (e.g. settled_only=False) while partial.
            r1 = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=False)
            self.assertEqual(r1['ingested'], ['in-partial'])
            segs = ledger.list_experiences('s1')
            self.assertEqual([s.text_raw for s in segs], ['介绍一下今天安排', '第一段先开会。'])

            # Now second segment finishes (completed)! Delta append must add ONLY segment 2,
            # without duplicating the user utterance or segment 1.
            queue.confirm_played('s1', 'act-partial', '第一段先开会。第二段去吃饭。', final=True, state=PLAYBACK_COMPLETED)
            r2 = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(r2['ingested'], ['in-partial'])
            segs2 = ledger.list_experiences('s1')
            self.assertEqual(
                [(s.actor_kind, s.text_raw) for s in segs2],
                [
                    (ActorKind.EXTERNAL, '介绍一下今天安排'),
                    (ActorKind.SUBJECT, '第一段先开会。'),
                    (ActorKind.SUBJECT, '第二段去吃饭。'),
                ],
            )

            # Re-running ingest is a complete no-op.
            r3 = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=False)
            self.assertEqual(r3['ingested'], [])
            self.assertEqual(len(ledger.list_experiences('s1')), 3)

    def test_out_of_order_receipt_before_record_fast_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, queue, ledger = self._setup(tmp)

            # Receipt arrives BEFORE record_fast_reply -> staged in receipts table.
            updated_now = queue.confirm_played('s1', 'act-early', '好的，收到。', final=True, state=PLAYBACK_COMPLETED)
            self.assertEqual(updated_now, 0)
            with closing(sqlite3.connect(queue.path)) as conn:
                staged = conn.execute('SELECT COUNT(*) FROM fast_memory_playback_receipts').fetchone()[0]
            self.assertEqual(staged, 1)

            # Now record_fast_reply arrives and automatically merges the staged receipt.
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-early',
                reply_id='act-early', speaker_object_id='u1', speaker_label='李四',
                user_text='帮我记一下', reply_text='好的，收到。还有别的吗？',
            )
            items = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].playback_state, PLAYBACK_COMPLETED)
            self.assertEqual(items[0].played_text, '好的，收到。')
            self.assertEqual(items[0].effective_reply, '好的，收到。')

            # Staged receipt table is cleaned up.
            with closing(sqlite3.connect(queue.path)) as conn:
                leftover = conn.execute('SELECT COUNT(*) FROM fast_memory_playback_receipts').fetchone()[0]
            self.assertEqual(leftover, 0)

            res = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(res['ingested'], ['in-early'])
            segs = ledger.list_experiences('s1')
            self.assertEqual([s.text_raw for s in segs], ['帮我记一下', '好的，收到。'])

    def test_half_write_failure_and_queue_mark_failure_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, queue, ledger = self._setup(tmp)
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-idem',
                reply_id='act-idem', speaker_object_id='u1', speaker_label='王五',
                user_text='记住我的生日是五月一日', reply_text='好的，我记下了。',
            )
            queue.confirm_played('s1', 'act-idem', '好的，我记下了。', final=True, state=PLAYBACK_COMPLETED)

            # Case A: Ledger _write fails mid-transaction -> nothing persisted, retry succeeds cleanly.
            orig_write = ledger._write
            fail_once = {'flag': True}

            def flaky_write(*args, **kwargs):
                if fail_once['flag']:
                    fail_once['flag'] = False
                    raise sqlite3.OperationalError('simulated write failure')
                return orig_write(*args, **kwargs)

            with patch.object(ledger, '_write', side_effect=flaky_write):
                with self.assertRaises(sqlite3.OperationalError):
                    queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(len(ledger.list_experiences('s1')), 0)

            # Retry now succeeds.
            r_ok = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(r_ok['ingested'], ['in-idem'])
            self.assertEqual(len(ledger.list_experiences('s1')), 2)

            # Case B: Simulate ledger write succeeded, but queue row status reverted to pending
            # (as if process crashed before updating fast_memory_queue).
            with closing(sqlite3.connect(queue.path)) as conn, conn:
                conn.execute(
                    "UPDATE fast_memory_queue SET memory_status='pending', user_ingested=0, ingested_played_text='' WHERE input_id='in-idem'"
                )
            # Re-ingest must hit idempotency keys in ledger and create ZERO duplicates!
            r_retry = queue.ingest_pending_to_ledger('s1', ledger, session_id='sess1', settled_only=True)
            self.assertEqual(r_retry['ingested'], ['in-idem'])
            segs = ledger.list_experiences('s1')
            self.assertEqual(len(segs), 2)
            self.assertEqual([s.text_raw for s in segs], ['记住我的生日是五月一日', '好的，我记下了。'])

    def test_slow_thinking_handoff_version_guard_and_new_arrival(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, queue, _ = self._setup(tmp)
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-1',
                reply_id='act-1', speaker_object_id='u1', speaker_label='张三',
                user_text='第一句', reply_text='第一答。',
            )
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-2',
                reply_id='act-2', speaker_object_id='u1', speaker_label='张三',
                user_text='第二句', reply_text='第二答。',
            )
            batch = queue.pending_handoff('s1', session_id='sess1')
            versions = [(item.input_id, item.playback_version) for item in batch]

            # If slow thinking is cancelled (mark_handed_off not called), both remain pending.
            self.assertEqual(len(queue.pending_handoff('s1', session_id='sess1')), 2)

            # During slow thinking: in-2 playback updates (version bumps), and in-3 arrives.
            queue.confirm_played('s1', 'act-2', '第二答。', final=True, state=PLAYBACK_COMPLETED)
            queue.record_fast_reply(
                subject_id='s1', session_id='sess1', input_id='in-3',
                reply_id='act-3', speaker_object_id='u1', speaker_label='张三',
                user_text='第三句', reply_text='第三答。',
            )

            # Slow thinking succeeds and marks only the exact (input_id, playback_version) pairs it carried.
            marked = queue.mark_handed_off(versions)
            self.assertEqual(marked, 1)  # Only in-1 matched its carried version!

            remaining = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual([r.input_id for r in remaining], ['in-2', 'in-3'])

    def test_legacy_schema_migration_does_not_treat_empty_played_as_aborted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'legacy.sqlite3'
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute(
                    """
                    CREATE TABLE fast_memory_queue (
                        input_id TEXT PRIMARY KEY,
                        subject_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        reply_id TEXT NOT NULL DEFAULT '',
                        speaker_object_id TEXT NOT NULL DEFAULT '',
                        speaker_label TEXT NOT NULL DEFAULT '',
                        user_text TEXT NOT NULL DEFAULT '',
                        reply_text TEXT NOT NULL DEFAULT '',
                        played_text TEXT NOT NULL DEFAULT '',
                        occurred_at REAL NOT NULL,
                        memory_status TEXT NOT NULL DEFAULT 'pending',
                        updated_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO fast_memory_queue
                    (input_id, subject_id, session_id, reply_id, speaker_object_id, speaker_label,
                     user_text, reply_text, played_text, occurred_at, memory_status, updated_at)
                    VALUES ('old-1', 's1', 'sess1', 'act-old', 'u1', '老用户',
                            '旧问题', '旧完整回复', '', 1700000000.0, 'pending', 1700000000.0)
                    """
                )

            queue = FastMemoryQueue(db_path)
            items = queue.pending_handoff('s1', session_id='sess1')
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].playback_state, PLAYBACK_LEGACY)
            # Legacy row with empty played_text falls back to reply_text rather than being treated as aborted_empty.
            self.assertEqual(items[0].effective_reply, '旧完整回复')

    def test_voice_notify_fast_playback_maps_delivery_uuid_to_activity_id_and_updates_field_organizer(self):
        from jshi.app.voice import VoiceConversation

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / 'voice.sqlite3'
                queue = FastMemoryQueue(db_path)
                queue.record_fast_reply(
                    subject_id='s1', session_id='sess1', input_id='in-v1',
                    reply_id='jev-in-v1', speaker_object_id='u1', speaker_label='张三',
                    user_text='你好', reply_text='你好呀，今天怎么样？',
                )
                organizer = MagicMock()
                conv = object.__new__(VoiceConversation)
                conv.subject_id = 's1'
                conv.session_id = 'sess1'
                conv.fast_memory_queue = queue
                conv.direct_reply_ids = {'delivery-uuid-999'}
                conv.reply_epochs = {'delivery-uuid-999': 'jev-in-v1'}
                conv.voice_timings = {'jev-in-v1': (0.0, {'route': 'self_reply'})}
                conv.background_tasks = set()
                conv._fast_dialogue_meta = {'jev-in-v1': ('sess1', '张三', 'u1', 'recognized')}
                conv._fast_settled_played = {}
                conv._fast_field_recorded = set()
                conv.process = SimpleNamespace(vision=SimpleNamespace(field_organizer=organizer))

                delivery = SimpleNamespace(
                    reply_id='delivery-uuid-999',
                    state='stopped',
                    snapshot=lambda: {'played_text': '你好呀，'},
                )
                conv._notify_fast_playback(delivery, final=True)
                await asyncio.gather(*conv.background_tasks)

                items = queue.pending_handoff('s1', session_id='sess1')
                self.assertEqual(items[0].playback_state, PLAYBACK_PARTIAL)
                self.assertEqual(items[0].played_text, '你好呀，')
                organizer.record_dialogue_turn.assert_called_once()
                _, kwargs = organizer.record_dialogue_turn.call_args
                self.assertEqual(kwargs['reply_text'], '你好呀，')
                self.assertEqual(kwargs['user_text'], '')

        asyncio.run(_run())


class HygieneAndSyntaxTest(unittest.TestCase):
    def test_all_modified_files_compile_cleanly(self):
        root = Path(__file__).resolve().parents[1]
        files = [
            root / 'src/jshi/vision/faces.py',
            root / 'src/jshi/recognition/photos.py',
            root / 'src/jshi/memorycontrol/fast_queue.py',
            root / 'src/jshi/experienceledger/inprocess.py',
            root / 'src/jshi/experienceledger/sqlite.py',
            root / 'src/jshi/app/voice.py',
            root / 'src/jshi/app/voice_turn.py',
            root / 'src/jshi/app/simplified_migration.py',
        ]
        for path in files:
            py_compile.compile(str(path), doraise=True)

    def test_sqlite_closing_and_no_bare_enqueue_tasks(self):
        root = Path(__file__).resolve().parents[1]
        for rel in (
            'src/jshi/vision/faces.py',
            'src/jshi/recognition/photos.py',
            'src/jshi/app/simplified_migration.py',
        ):
            text = (root / rel).read_text(encoding='utf-8')
            for lineno, line in enumerate(text.splitlines(), 1):
                if 'with ' in line and 'sqlite3.connect(' in line:
                    self.assertIn('closing(', line, f'{rel}:{lineno} missing closing()')

        voice_text = (root / 'src/jshi/app/voice.py').read_text(encoding='utf-8')
        self.assertNotIn("asyncio.create_task(self.emit('flow_phase', lane='input'", voice_text)
        self.assertNotIn('asyncio.create_task(self.publish_pipeline(', voice_text)


if __name__ == '__main__':
    unittest.main()
