"""Return an unanswered follow-up to the ordinary fast judge after real delivery."""
import asyncio
import logging
from time import monotonic, time

STALE_WAITER_SECONDS = 15.0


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

    async def _review_delivered_waiters(self, epoch):
        pending = self.slow_work.waiter_reviews
        while epoch == self.epoch and not self.closed:
            first = next((r for r in pending.values() if r.status == 'ready'), None)
            if first is None:
                return
            rows = [r for r in pending.values() if r.status == 'ready' and r.work is first.work
                    and r.receipts == first.receipts][:6]
            now_ms = time() * 1000.0
            fresh_rows = []
            for row in rows:
                received_ms = getattr(getattr(row, 'utterance', None), 'received_at_ms', None)
                if received_ms and received_ms >= 1_000_000_000_000 and (now_ms - received_ms) > STALE_WAITER_SECONDS * 1000.0:
                    pending.pop(row.iid, None)
                    continue
                fresh_rows.append(row)
            rows = fresh_rows
            if not rows:
                continue
            for row in rows:
                row.status = 'reviewing'
            delivered = [{'text':text, 'recipients':list(names)} for text, names in first.receipts]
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
            recheck = []
            for n, row in enumerate(rows, 1):
                if pending.get(row.iid) is not row:
                    continue
                outcome = (decision or {}).get(f'K{n}', {})
                if outcome.get('action') == 'covered':
                    archive = row.work.history
                    archive.answered_waiters = tuple(dict.fromkeys((*archive.answered_waiters, row.label)))
                    del pending[row.iid]
                elif outcome.get('action') == 'recheck' and row.utterance is not None:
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
