"""Return an unanswered follow-up to the ordinary fast judge after real delivery."""
import asyncio
import logging
from time import monotonic, time

STALE_WAITER_SECONDS = 15.0


def _expired(row, now_ms):
    received = getattr(row.utterance, 'received_at_ms', None)
    return received and received >= 1_000_000_000_000 and now_ms - received > STALE_WAITER_SECONDS * 1000


class WaiterReviewMixin:
    def _schedule_waiter_reviews(self, *, retry=False):
        pending = self.slow_work.waiter_reviews
        if self.closed or not pending:
            return
        if retry:
            for row in pending.values():
                if row.status == 'failed':
                    row.status = 'ready'
        running = getattr(self, '_waiter_review_task', None)
        if (running and not running.done()) or not any(row.status == 'ready' for row in pending.values()):
            return
        task = asyncio.create_task(self._review_delivered_waiters(self.epoch))
        self._waiter_review_task = task
        self.background_tasks.add(task)
        def finished(done):
            self.background_tasks.discard(done)
            if not done.cancelled() and done.exception() is None:
                self._schedule_waiter_reviews()
        task.add_done_callback(finished)

    def _waiter_receipts(self, work):
        """A quick answer can resolve a follow-up before the main answer arrives."""
        linked = [r for r in self.slow_work.waiter_reviews.values() if r.work is work]
        quick = []
        for row in linked:
            received = getattr(row.utterance, 'received_at_ms', None)
            if not received or not row.owner or row.owner in self._non_person_ids:
                continue
            speaker = self.annotations.get(row.iid, row.utterance.speaker)
            if speaker.object_id != row.owner:
                continue
            version = self.input_records.get(row.iid, {}).get('revision_version', 0)
            for key in self._completed_answers(row.iid, version):
                d = self.reply_records.get(key)
                if (d and d.reply_id in self.direct_reply_ids and d.reply_id != work.last_receipt_key
                        and not d.recipient_pending and d.object_id == row.owner
                        and d.started_at_ms and d.started_at_ms >= received
                        and all(not targets or targets == (row.owner,) for targets in d.targets)):
                    quick.append((d.started_at_ms, row.owner, self._playback_audience(d)))
        # Each question can only cite replies played after it, to its own listener.
        quick.sort(key=lambda entry: entry[0])
        result = {}
        for row in linked:
            after = getattr(row.utterance, 'received_at_ms', None)
            heard = [part for at, owner, parts in quick
                     if owner == row.owner and after and at >= after for part in parts]
            result[row.iid] = (*heard, *row.receipts)
        return result

    async def _review_delivered_waiters(self, epoch):
        pending = self.slow_work.waiter_reviews
        while epoch == self.epoch and not self.closed:
            now_ms = time() * 1000
            for row in tuple(pending.values()):
                if row.status == 'ready' and _expired(row, now_ms):
                    del pending[row.iid]
            first = next((r for r in pending.values() if r.status == 'ready'), None)
            if first is None:
                return
            evidence = self._waiter_receipts(first.work)
            receipts = evidence[first.iid]
            rows = [r for r in pending.values() if r.status == 'ready' and r.work is first.work
                    and evidence[r.iid] == receipts][:6]
            for row in rows:
                row.status = 'reviewing'
            delivered = [{'text':text, 'recipients':list(names)} for text, names in receipts]
            waiters = [{'text':r.text, 'recipient':self._recipient_reference(r.owner)} for r in rows]
            def record_request(request):
                self.process._record_step_input(request, self.jev.model, subject_id=self.subject_id,
                    activity_id=f'jev-waiters-{first.work.ref}-{first.iid}-{first.revision}')
            try:
                decision = await asyncio.to_thread(self.jev.review_waiters, self.subject_id,
                    goal=first.work.question, delivered=delivered, waiters=waiters, on_request=record_request)
            except Exception:
                logging.getLogger(__name__).exception('Delivered waiter review failed')
                decision = None
            if self.closed or epoch != self.epoch:
                for row in rows:
                    if pending.get(row.iid) is row:
                        row.status = 'ready'
                return
            # Revalidate the evidence after the model yields. Corrections may
            # have removed another source whose quick answer was in this batch.
            current = self._waiter_receipts(first.work)
            if any(current[r.iid] != receipts for r in rows if pending.get(r.iid) is r):
                for row in rows:
                    row.status = 'ready'
                continue
            recheck = []
            now_ms = time() * 1000
            for n, row in enumerate(rows, 1):
                if pending.get(row.iid) is not row:
                    continue
                outcome = (decision or {}).get(f'K{n}', {})
                if outcome.get('action') == 'covered':
                    archive = row.work.history
                    archive.answered_waiters = tuple(dict.fromkeys((*archive.answered_waiters, row.label)))
                    del pending[row.iid]
                elif outcome.get('action') == 'recheck' and row.utterance is not None:
                    if _expired(row, now_ms):
                        del pending[row.iid]
                        continue
                    row.receipts = receipts
                    recheck.append(row.utterance)
                    self.waiter_rechecks[row.iid] = (row, outcome['reason'])
                else:
                    row.status = 'failed'
            if recheck:
                # The ordinary queue owns the original words and timestamps from here.
                self.slow_work.begin_review([u.input_id for u in recheck], force=True)
                self.judge_pending.append({'current':recheck, 'track_id':recheck[0].speaker.track_id,
                    'expression_complete':True, 'collection_trigger':'waiter_recheck', 'queued':0,
                    'queued_at':monotonic()})
                self.input_idle.clear()
                self.judge_ready.set()
            self.record('slow_work_waiter_review', {'work':first.work.ref, 'version':first.work.version,
                'sources':{r.iid:r.revision for r in rows}, 'decision':decision,
                'requeued':[u.input_id for u in recheck]})

    def waiter_recheck_material(self, ids):
        return [{'原话':row.text, '旧目标':row.work.question, '实际答复':[text for text, _ in row.receipts],
                 '重新判断原因':reason} for iid in ids if iid in self.waiter_rechecks
                for row, reason in (self.waiter_rechecks[iid],)]

    def _finish_waiter_rechecks(self, current, *, valid):
        for u in current:
            if u.input_id not in self.waiter_rechecks:
                continue
            if valid:
                self.waiter_rechecks.pop(u.input_id)
            else:
                self.unsettled_work_inputs[u.input_id] = u
