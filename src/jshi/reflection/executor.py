"""通用自省执行器：独立线程、共同排程与记录，可注册不同思考方式。"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import replace

from jshi.core.params import introspection_enabled, reflection_param as param
from jshi.models import ModelRequest
from jshi.models.review_budget import ReviewDeferred, reviewing
from jshi.skill.base import SkillError
from .memory_store import _DELIVERED, dump, similarity
from .inquiry_prompt import fit_dialogue
from .thoughts import (
    ExperienceBudgetThought,
    RecallEvaluationThought,
    RecallReprocessingThought,
    SituationReviewThought,
)
from . import place_review, experience_budget, situation as situation_review, inquiry, retention, outcome_prompt
from .result_evaluation import ReflectionResultEvaluator
from .inner_runtime import InnerActivityRuntime

logger = logging.getLogger(__name__)


class YieldToConversation(Exception):
    pass


class ReflectionExecutor:
    def __init__(self, process, legacy, store, model, *, discovery_assistant=None):
        self.process, self.legacy, self.store = process, legacy, store
        self.inner = InnerActivityRuntime(process, legacy, store, discovery_assistant)
        self._next_phase = {}
        self.model = model
        self.result_evaluator = getattr(process, 'reflection_result_evaluator', None)
        if self.result_evaluator is None:
            self.result_evaluator = ReflectionResultEvaluator()
        self.skills = {
            'inquiry': inquiry.InquiryThought(model),
            'evaluate': RecallEvaluationThought(model),
            'reprocess': RecallReprocessingThought(model),
            'situation': SituationReviewThought(model),
            'place_review': place_review.PlaceReviewThought(model),
            'experience_budget': ExperienceBudgetThought(model),
            'compare': self.result_evaluator.comparison_skill(model),
        }
        self.handlers = {
            'evaluate': self.evaluate,
            'reprocess': self.reprocess,
            'compare': self.compare,
            'behavior': self.behavior,
            'situation': lambda subject, task: situation_review.review(self, subject, task),
            'experience_budget': lambda subject, task: experience_budget.run(self, subject, task),
        }
        self._lock = threading.Lock()
        self._hosts = {}
        self._host_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._workers = set()
        self._closed = False
        self._last_input = time.time()
        self._busy = lambda: False
        self._active_stop = None
        self._retry_after = {}
        self._resume_after = {}
        self._next_check = {}
        self._next_index = {}
        self._next_discovery = {}
        self._inquiry_resume = {}
        self._handoffs = set()
        self._ratings_due = set()
        self._situation_failures = {}
        self._experience_budget_failures = {}
        self._experience_budget_stalls = {}
        if hasattr(self.legacy, 'should_yield'):
            self.legacy.should_yield = lambda: (self._active_stop or self._stop).is_set() or self._busy()

    def register(self, name, handler):
        """handler(subject_id, task)，重用同一执行、让路和留痕机制。"""
        self.handlers[name] = handler

    def enqueue(self, subject_id, mode, payload, *, theme=''):
        """后续自省类型共用持久队列，不另起一套执行线程。"""
        if mode not in self.handlers:
            raise ValueError('unknown reflection mode: ' + mode)
        if len(dump(payload)) > int(param('REFLECTION_CONTEXT_CHARS')):
            raise ValueError('thought payload exceeds material budget')
        return self.store.enqueue_thought(subject_id, mode, payload, theme or dump(payload))

    def note_input(self):
        self._last_input = time.time()

    def start(self, subject_id, busy):
        token = object()
        with self._host_lock:
            if self._closed:
                raise RuntimeError('自省执行器所属运行已结束')
            self._hosts[token] = (subject_id, busy)
            if self._stop.is_set() or self._thread is None or not self._thread.is_alive():
                self._stop = threading.Event()
                self._thread = threading.Thread(target=self._work, args=(self._stop,), name='jshi-introspection', daemon=True)
                self._thread.start()
                self._workers = {thread for thread in self._workers if thread.is_alive()}
                self._workers.add(self._thread)
        return token

    def schedule_ratings(self, subject_id):
        """Let a resident host check the durable ratings once the turn is over."""
        with self._host_lock:
            if not any(subject_id == s for s, _ in self._hosts.values()):
                return False
            self._ratings_due.add(subject_id)
            return True

    def detach(self, token, *, wait=False):
        workers = ()
        with self._host_lock:
            self._hosts.pop(token, None)
            if not self._hosts:
                self._stop.set()
                if wait:
                    workers = tuple(self._workers)
        for thread in workers:
            if thread is not threading.current_thread():
                thread.join()

    def close(self):
        """End the runtime, including workers still returning from an earlier attachment."""
        with self._host_lock:
            self._closed = True
            self._hosts.clear()
            self._stop.set()
            workers = tuple(self._workers)
        for thread in workers:
            if thread is not threading.current_thread():
                thread.join()

    def checkpoint(self):
        if (self._active_stop or self._stop).is_set() or self._busy():
            raise YieldToConversation()

    def _host_busy(self, subject, stop):
        with self._host_lock:
            callbacks = [fn for s, fn in self._hosts.values() if s == subject]
        return stop.is_set() or not callbacks or any(fn() for fn in callbacks)

    def _work(self, stop):
        while not stop.wait(float(param('REFLECTION_POLL_SECONDS'))):
            with self._host_lock:
                hosts = list(self._hosts.values())
            for subject in dict.fromkeys(s for s, _ in hosts):
                if stop.is_set():
                    return
                try:
                    self.poll(subject, busy=lambda: self._host_busy(subject, stop))
                except Exception:
                    logger.exception('background reflection failed')

    def poll(self, subject_id, *, busy=lambda: False, now=None):
        """400 checks deadlines even with 300 disabled or no new conversation."""
        now = time.time() if now is None else now
        periodic = now >= self._next_check.get(subject_id, 0)
        with self._host_lock:
            requested = subject_id in self._ratings_due
            self._ratings_due.discard(subject_id)
        if (periodic or requested) and not self._stop.is_set():
            from jshi.effectiveness.review import check_due
            if periodic:
                self._next_check[subject_id] = now + 60
            try:
                if requested and not periodic and busy():
                    self.schedule_ratings(subject_id)
                elif not check_due(self.process, subject_id, busy=busy, include_opportunities=periodic) and requested:
                    self.schedule_ratings(subject_id)
            except Exception:
                logger.exception('periodic effectiveness check failed')
        return False if self._stop.is_set() else self.tick(subject_id, busy=busy, now=now)

    def tick(self, subject_id, *, busy=lambda: False, now=None, force=False):
        now = time.time() if now is None else now
        input_at = self._last_input

        def interrupted():
            return busy() or self._last_input != input_at

        with reviewing(lambda: self._stop.is_set() or interrupted()) as budget:
            try:
                return self._tick(subject_id, busy=interrupted, now=now, force=force)
            except (YieldToConversation, ReviewDeferred) as exc:
                budget.deferred = str(exc) or 'conversation_priority'
                self.audit(subject_id, 'yield', {'reason': budget.deferred})
                return False
            finally:
                if budget.deferred and budget.deferred != 'inquiry_hourly_limit':
                    # A pre-dispatch interruption isn't a failed model call. Retry
                    # after one quiet period, without burning a full work interval.
                    self._resume_after[subject_id] = now + float(param('REFLECTION_IDLE_SECONDS'))
                if budget.attempts:
                    from jshi.effectiveness.review import record_cycle
                    record_cycle(self.process, subject_id, {'module': 300,
                        'status': 'deferred' if budget.deferred else budget.attempts[-1]['status'],
                        'reason': budget.deferred, 'attempts': budget.attempts})

    def _tick(self, subject_id, *, busy, now, force):
        if not introspection_enabled() or busy():
            return False
        scene = getattr(self.process, 'situation', None)
        has_field_organizer = bool(getattr(getattr(self.process, 'vision', None), 'field_organizer', None))
        confirmation = (None if has_field_organizer else scene.pending_place_confirmation(subject_id, now=now)) if scene else None
        if not force and not confirmation and now < max(self._retry_after.get(subject_id, 0),
                                                        self._resume_after.get(subject_id, 0)):
            return False
        if not force and not confirmation and now - self._last_input < float(param('REFLECTION_IDLE_SECONDS')):
            return False
        early = (not force and not confirmation and subject_id not in self._resume_after
                 and now - self.store.last_run(subject_id) < float(param('REFLECTION_INTERVAL_SECONDS')))
        if not self._lock.acquire(blocking=False):
            return False
        self._resume_after.pop(subject_id, None)
        self._busy = busy
        self._active_stop = self._stop
        active_situation = None
        active_budget = None
        active_generic = None
        try:
            if confirmation:
                # The testimony is already durable. Use the normal incremental
                # reviewer at the first free poll and keep its checkpoint on retry.
                place, revision = confirmation
                self.checkpoint()
                through = situation_review.review(self, subject_id, {'scope':'place','key':place})
                if through >= revision:
                    scene.finish_place_confirmation(subject_id, place, through)
                return True
            paused = self._inquiry_resume.get(subject_id, 0) > now
            generic = self.store.pending_thought(subject_id, skip_inquiry=paused or not param('REFLECTION_INQUIRY_ENABLED'),
                                                 now=now, force=False if early else force)
            task = self.store.pending(subject_id) if force and not paused else self.store.next_recall(
                subject_id, now=now, force=force, continuing=early, skip_inquiry=paused)
            if early:
                # A checkpoint admits only its own continuation, never a fresh topic
                # or another source from the round-robin scheduler.
                if generic and ((generic['mode'] == 'inquiry' and json.loads(generic['payload']).get('inquiry'))
                                or (generic['mode'] == 'review_behavior_result' and generic['theme'].startswith('recall-'))):
                    active_generic = generic['id']
                    self.checkpoint()
                    self.store.ran(subject_id, now)
                    self._generic(subject_id, generic, now=now)
                    return True
                if task:
                    self.checkpoint()
                    self.store.ran(subject_id, now)
                    return self._recall_stage(subject_id, task, now)
                if subject_id in self._handoffs:
                    from . import person_review
                    review = person_review.pending(self, subject_id, reflection_only=True)
                    if review:
                        self.checkpoint()
                        self.store.ran(subject_id, now)
                        situation_review.review(self, subject_id, review)
                        return True
                    self._handoffs.discard(subject_id)
                if self.inner.supported and self.inner.questions.has_pending(subject_id):
                    self.checkpoint()
                    self.store.ran(subject_id, now)
                    self.inner.drain(subject_id, checkpoint=self.checkpoint)
                    return True
                return False
            if (has_field_organizer and getattr(scene, 'environment_field', None) and not task and not generic
                    and not self.store.pending_projection(subject_id)
                    and (place_task := place_review.pending(scene, subject_id, now))):
                self.checkpoint()
                self.store.ran(subject_id, now)
                return place_review.review(self, scene, subject_id, place_task, now)
            if now >= self._next_index.get(subject_id, 0):
                self._next_index[subject_id] = now + 60
                retention.maintain(self.store, subject_id, now)
                self._publish(subject_id)
            last = self.store.legacy_work_turn(subject_id)
            if (not paused and not generic and (not task or not force and task['stage'] == 'evaluate' and task['inquiry'] == '{}' and last != 'inquiry')
                    and param('REFLECTION_INQUIRY_ENABLED') and now >= self._next_discovery.get(subject_id, 0)):
                self._next_discovery[subject_id] = now + 3 * float(param('REFLECTION_INTERVAL_SECONDS'))
                try:
                    extra = inquiry.discover(self, subject_id)
                    if extra:
                        self.store.enqueue_thought(subject_id, 'inquiry', extra, extra['theme'])
                        generic = self.store.pending_thought(subject_id)
                except (YieldToConversation, ReviewDeferred):
                    raise
                except Exception:
                    logger.exception('independent recall sampling unavailable')
            projection = self.store.pending_projection(subject_id)
            route = self.inner.mode()
            # Accepted new-format work retains its owner during rollback.
            if route or projection or (self.inner.supported and (self.inner.questions.has_pending(subject_id)
                                                   or self.inner.questions.has_signals(subject_id))):
                return self._routed_tick(subject_id, now, route, generic, task, projection)
            maintenance = not generic and not task and self.store.standard_due(subject_id)
            # Finish the current recall pipeline; a backlog of new evaluations
            # must also leave idle turns for reviewing witnessed places and people.
            review_turn = last != 'situation' or not (generic or task or maintenance)
            resuming_recall = task and task['stage'] != 'evaluate'
            explicit_review = generic and generic['mode'] == 'situation'
            review_task = (situation_review.pending_process(self, subject_id, failures=self._situation_failures, now=now)
                           if review_turn and not resuming_recall and not explicit_review else None)
            if review_task:
                active_situation = (subject_id, review_task['scope'], review_task['key'])
                self.checkpoint()
                self.store.legacy_work_turn(subject_id, record='situation')
                self.store.ran(subject_id, now)
                situation_review.review(self, subject_id, review_task)
                self._situation_failures.pop(active_situation, None)
                return True
            if not generic and not task and not maintenance:
                budget_task = experience_budget.pending(
                    self.store,
                    subject_id,
                    failures=self._experience_budget_failures,
                    now=now,
                    stalls=self._experience_budget_stalls,
                )
                if budget_task:
                    active_budget = (subject_id, budget_task['kind'], budget_task['scope'], budget_task['key'])
                    self.checkpoint()
                    self.store.ran(subject_id, now)
                    self._execute_experience_budget(subject_id, budget_task, now)
                    return True
            fresh_independent_inquiry = (
                bool(generic) and generic['mode'] == 'inquiry'
                and not json.loads(generic['payload']).get('inquiry')
            )
            prefer_recall = bool(task) and (resuming_recall or (fresh_independent_inquiry and last in {'inquiry', 'situation'}))
            if generic and not prefer_recall:
                active_generic = generic['id']
                self.store.legacy_work_turn(
                    subject_id,
                    record='situation' if explicit_review else 'inquiry' if generic['mode'] == 'inquiry' else 'other',
                )
                self.checkpoint()
                self.store.ran(subject_id, now)
                self._generic(subject_id, generic, now=now)
                return True
            self.store.legacy_work_turn(subject_id, record='recall' if task else 'other')
            if task:
                mode = task['stage']
            elif maintenance:
                mode, task = 'compare', {'candidate_ids': '[]'}
            else:
                mode, task = 'behavior', {}
            self.checkpoint()
            self.store.ran(subject_id, now)  # 失败也受定时间隔约束，避免不断重试。
            if task.get('id') is not None:
                return self._recall_stage(subject_id, task, now)
            self.handlers[mode](subject_id, task)
            return True
        except (YieldToConversation, ReviewDeferred):
            raise
        except Exception as exc:
            retry_after = now + float(param('REFLECTION_INTERVAL_SECONDS'))
            if confirmation:
                scene.defer_place_confirmation(subject_id, *confirmation, until=retry_after)
            elif active_situation:
                count, _ = self._situation_failures.get(active_situation, (0, 0.0))
                backoff = float(param('REFLECTION_INTERVAL_SECONDS')) * (2 ** min(count, 3))
                self._situation_failures[active_situation] = (count + 1, now + backoff)
            elif active_budget:
                experience_budget.record_failure(
                    self._experience_budget_failures,
                    self.store,
                    subject_id,
                    {'kind': active_budget[1], 'scope': active_budget[2], 'key': active_budget[3]},
                    now,
                    base_interval=float(param('REFLECTION_INTERVAL_SECONDS')),
                )
            elif active_generic is not None:
                pass  # Failing thought_job backs off individually in _generic().
            else:
                self._retry_after[subject_id] = retry_after
            self.audit(subject_id, 'failed', {'error': type(exc).__name__})
            logger.exception('reflection task failed; pending task retained')
            return False
        finally:
            self._busy = lambda: False
            self._active_stop = None
            self._lock.release()

    def _recall_stage(self, subject, task, now):
        try:
            with self.store.recall_attempt(task, now=now, ignore=(YieldToConversation, ReviewDeferred)):
                self.handlers[task['stage']](subject, task)
        except (YieldToConversation, ReviewDeferred):
            raise
        except Exception as exc:
            self.audit(subject, 'failed', {'observation': task['id'], 'error': type(exc).__name__})
            logger.exception('recall review failed; other work remains eligible')
            return False
        return True

    def _record_generic_failure(self, subject, job, payload, now):
        from .backlog import MAX_ATTEMPTS
        stamp = time.time() if now is None else now
        retries = int(payload.get('retries', 0) or 0) + 1
        backoff = float(param('REFLECTION_INTERVAL_SECONDS')) * (2 ** min(retries, 3))
        updated = dict(payload, retries=retries, retry_after=stamp + backoff)
        with self.store.connect() as db:
            db.execute('UPDATE thought_jobs SET payload=?,done=? WHERE id=? AND subject=? AND payload=?',
                       (dump(updated), int(retries >= MAX_ATTEMPTS), job['id'], subject, job['payload']))

    def _generic(self, subject, job, *, now=None):
        payload = json.loads(job['payload'])
        if job['mode'] == 'inquiry':
            if not param('REFLECTION_INQUIRY_ENABLED'):
                return
            try:
                self._investigate(subject, payload, job)
            except (YieldToConversation, ReviewDeferred):
                raise
            except Exception:
                self._record_generic_failure(subject, job, payload, now)
                raise
            return
        try:
            if job['mode'] == 'review_behavior_result':
                self.compare(subject, dict(payload, job_id=job['id'], activity_id=job['theme']))
                return
            self.handlers[job['mode']](subject, payload)
            self.checkpoint()
            self.store.finish_thought(job['id'])
            self.audit(subject, job['mode'], {'job_id': job['id']})
        except (YieldToConversation, ReviewDeferred):
            raise
        except Exception:
            self._record_generic_failure(subject, job, payload, now)
            raise

    def _routed_tick(self, subject, now, mode, generic, observation, projection):
        """Give each source one turn even when another source is continually busy."""
        inner = self.inner
        phases = ['outlets', 'projection', 'recall', 'six', 'signals', 'maintenance', 'old', 'browse', 'situation', 'experience_budget']
        start = self._next_phase.get(subject, 0)
        self.checkpoint()
        for offset in range(len(phases)):
            index = (start + offset) % len(phases)
            phase = phases[index]
            if phase == 'outlets' and generic:
                action = lambda: self._generic(subject, generic, now=now)
            elif phase == 'projection' and projection:
                action = lambda: self.retry_projection(subject, projection)
            elif phase == 'recall' and observation:
                action = lambda: self._recall_stage(subject, observation, now)
            elif phase == 'six' and inner.questions.has_pending(subject):
                action = lambda: inner.drain(subject, checkpoint=self.checkpoint)
            elif phase == 'signals' and inner.questions.has_signals(subject):
                action = lambda: inner.scan_signals(subject, checkpoint=self.checkpoint)
            elif phase == 'signals' and mode == 1 and inner.questions.has_signals(subject, shadow=True):
                action = lambda: inner.scan_signals(subject, shadow=True, checkpoint=self.checkpoint)
            elif phase == 'maintenance' and self.store.standard_due(subject):
                action = lambda: self.compare(subject, {'candidate_ids': '[]'})
            elif phase == 'old' and (mode != 2 or inner.questions.legacy_pending(subject)
                    or self._legacy_queued(subject)):
                action = (lambda: self._drain_legacy(subject)) if mode == 2 else (
                    lambda: self.behavior(subject, {}))
            elif phase == 'browse' and mode:
                action = lambda: inner.scan(subject, shadow=mode == 1, checkpoint=self.checkpoint)
            elif phase == 'situation' and (review_task := situation_review.pending_process(
                    self, subject, failures=self._situation_failures, now=now)):
                def action(rt=review_task):
                    key = (subject, rt['scope'], rt['key'])
                    try:
                        situation_review.review(self, subject, rt)
                        self._situation_failures.pop(key, None)
                    except (YieldToConversation, ReviewDeferred):
                        raise
                    except Exception:
                        count, _ = self._situation_failures.get(key, (0, 0.0))
                        backoff = float(param('REFLECTION_INTERVAL_SECONDS')) * (2 ** min(count, 3))
                        self._situation_failures[key] = (count + 1, now + backoff)
                        raise
            elif phase == 'experience_budget' and (budget_task := experience_budget.pending(
                    self.store,
                    subject,
                    failures=self._experience_budget_failures,
                    now=now,
                    stalls=self._experience_budget_stalls,
            )):
                def action(bt=budget_task):
                    key = (subject, bt['kind'], bt['scope'], bt['key'])
                    try:
                        self._execute_experience_budget(subject, bt, now)
                    except (YieldToConversation, ReviewDeferred):
                        raise
                    except Exception:
                        experience_budget.record_failure(
                            self._experience_budget_failures,
                            self.store,
                            subject,
                            bt,
                            now,
                            base_interval=float(param('REFLECTION_INTERVAL_SECONDS')),
                        )
                        raise
            else:
                continue
            self._next_phase[subject] = (index + 1) % len(phases)
            self.store.ran(subject, now)
            result = action()
            return result if phase == 'recall' else True
        return False

    def _execute_experience_budget(self, subject, bt, now):
        key = (subject, bt['kind'], bt['scope'], bt['key'])
        res = experience_budget.run(self, subject, bt)
        self._experience_budget_failures.pop(key, None)
        if bt['kind'] == 'budget' and isinstance(res, dict):
            # 并发失效（stale）代表材料在思考期间变了，应等待下次空闲重新判断，不能当成无进展暂停。
            if res.get('status') in ('stale', 'pending_compression'):
                self._experience_budget_stalls.pop((subject, bt['scope']), None)
            elif not res.get('made_progress') and res.get('over_budget_after'):
                self._experience_budget_stalls[(subject, bt['scope'])] = {
                    'state_fp': res.get('state_fingerprint', ''),
                    'reason': res.get('status', 'no_progress'),
                    'at': now,
                }
                self.audit(subject, 'experience_budget_paused', {
                    'scope': bt['scope'],
                    'reason': res.get('status', 'no_progress'),
                    'after_bytes': res.get('after_bytes'),
                })
            else:
                self._experience_budget_stalls.pop((subject, bt['scope']), None)
        elif bt['kind'] == 'tier':
            self._experience_budget_stalls.pop((subject, bt['scope']), None)
        return res

    def _legacy_queued(self, subject):
        queue = getattr(self.legacy, 'queue', None)
        return queue is not None and any(r.subject_id == subject for r in queue.pending())

    def ask(self, mode, subject, payload):
        self.checkpoint()
        text = dump(payload)
        user = outcome_prompt.render(payload) if mode in ('evaluate', 'reprocess') else ''
        if max(len(text), len(user)) > int(param('REFLECTION_CONTEXT_CHARS')):
            raise SkillError('reflection context exceeds budget')
        state_fn = getattr(self.legacy, '_subject_state', None)
        if mode == 'inquiry':
            next_slot = self.store.reserve_inquiry(subject, time.time())
            if next_slot is not None:
                self._inquiry_resume[subject] = next_slot
                raise ReviewDeferred('inquiry_hourly_limit')
        if mode not in ('inquiry', 'evaluate', 'reprocess', 'place_review') and callable(state_fn):
            state = state_fn(subject)
        else:
            from jshi.core.contracts import SubjectState, Provenance
            state = SubjectState(subject_id=subject, identity_summary='', current_stance='',
                                 provenance=Provenance(source='introspection'))
        from jshi.capabilities import bind, historical
        past = '' if mode in ('inquiry', 'place_review') else historical(
            self.process, subject, (getattr(self, '_record_activity_id', ''),), activity_only=True)
        request = bind(ModelRequest(purpose='introspection', input_text=text, subject_state=state,
                                    cognition_mode={'situation':'situation_review', 'inquiry':'recall_inquiry'}.get(mode, 'conversation'),
                                    persona_user_text=user,
                                    capability_refs=(getattr(self, '_inquiry_refs', ()) if mode == 'inquiry'
                                                     else getattr(self, '_outcome_refs', ()) if user else ()),
                                    historical_capabilities=past), self.process)
        record = getattr(self.process, '_record_step_input', None)
        if callable(record):
            record(replace(request, system_extra=self.skills[mode].system_extra(request)), self.model,
                   subject_id=subject, activity_id=getattr(self, '_record_activity_id', '') or 'reflection-' + str(time.time_ns()))
        result = self.skills[mode].run(request)
        # 已开始的模型请求无法强行取消；新输入到来则不继续后续处理。
        self.checkpoint()
        return result

    def materials(self, subject, task, *, reprocess=False):
        from .inquiry_sources import scene_context
        self._last_materials_skip_reason = ''
        details = inquiry.unpack(task.get('details'), {})
        items = json.loads(task['payload'])
        receipt = json.loads(task.get('outcome', '{}'))
        policy = self.store.withdrawal_policy
        refs, scene = scene_context(self.store.path.parent, subject, task, details, policy)
        refs = list(refs)
        if task.get('activity_id'):
            refs.append(task['activity_id'])
        if isinstance(details.get('input_revision'), str):
            refs.append(details['input_revision'])
        if (task.get('subject', subject) != subject or scene['status'] in ('withdrawn', 'mismatch')
                or policy.intersects(subject, [refs, details, items, receipt])):
            reason = ('subject_mismatch' if task.get('subject', subject) != subject
                      else scene['status'] if scene['status'] in ('withdrawn', 'mismatch') else 'withdrawn')
            self._last_materials_skip_reason = reason
            self.audit(subject, 'recall_materials_skipped', {'observation': task.get('id'), 'reason': reason})
            return None
        question = scene.get('input_text') or details.get('input_text') or ''
        if details.get('input_truncated') and not scene.get('input_text'):
            question += '（原话截断）'
        queries = [q['query'] for q in details.get('query_runs', ()) if q.get('query')]
        if not queries and task.get('query'):
            queries.append(task['query'])
        # 内部认识不能作为回忆再加工的种子，阻止递归复制。
        if reprocess:
            items = [item for item in items if item.get('kind') not in ('reflection_insight', 'recall_excerpt')
                     and not item.get('event_id', '').startswith('insight:') and item.get('validity', 'active') == 'active']
        seen_ids = set()
        unique_items = []
        for item in items:
            eid = item.get('event_id')
            if isinstance(eid, str) and eid:
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
            unique_items.append(item)
        visible_set = set(receipt.get('model_visible_ids') or ())
        ordered_items = ([i for i in unique_items if i.get('event_id') in visible_set]
                         + [i for i in unique_items if i.get('event_id') not in visible_set])
        selected = []
        size = 0
        budget = int(param('REFLECTION_CONTEXT_CHARS')) // 2
        for item in ordered_items:
            length = len(dump(item))
            if size + length > budget:
                continue
            selected.append(item)
            size += length
        partial = len(selected) < len(unique_items) or bool(details.get('truncated'))
        timed_after = []
        seen_raw = set()
        host = (details.get('origin') or {}).get('run_id')
        # Keep later words separate from what was known at the time. A mentioned
        # person or a matching topic alone cannot establish the speaker.
        speaker = task.get('object_id') if task.get('run_id') and not scene.get('mixed_speakers') else None
        segments = self.process.activity_ledger.list_experiences(subject) if speaker else ()
        followup = receipt.get('recall_followup') or {}
        followup_cutoff = float(followup['created']) + 1.5 if followup.get('created') else 0.0
        for segment in segments:
            seg_ts = segment.occurred_at.timestamp()
            elapsed = seg_ts - task['created']
            seg_host = segment.provenance.get('run_id')
            if (not 0 < elapsed <= float(param('RECALL_EVALUATION_WINDOW_SECONDS'))
                    or segment.subject_id != subject or segment.output_kind != 'external_input'
                    or segment.actor_kind != 'external' or not segment.text_raw
                    or segment.actor_object_id != speaker
                    or (segment.state_delta or {}).get('withdrawn')
                    or policy.intersects(subject, [segment.segment_id, *segment.source_ids])
                    or details.get('input_revision') in segment.source_ids
                    or followup.get('input_id') in segment.source_ids
                    or (host and seg_host and seg_host != host)):
                continue
            in_followup_window = bool(followup_cutoff and seg_ts <= followup_cutoff)
            if (not in_followup_window
                    and task.get('activity_id') not in segment.source_ids
                    and similarity(question, segment.text_raw) < 0.2):
                continue
            timed_after.append((seg_ts, '同人后续发言（关联待核实） ' + segment.text_raw, segment.text_raw.strip()))
            seen_raw.add(segment.text_raw.strip())
            refs.extend((segment.segment_id, *segment.source_ids))
        for scene_ts, scene_text, hist_id, inp_id in self._followup_scene_inputs(
            subject, task, details, speaker, followup_cutoff, host, policy
        ):
            refs.extend((hist_id, inp_id))
            if scene_text in seen_raw or any(s.endswith('：' + scene_text) for s in seen_raw):
                continue
            seen_raw.add(scene_text)
            timed_after.append((scene_ts, '同人后续发言（关联待核实） ' + scene_text, scene_text))
        timed_after.sort(key=lambda item: item[0])
        after = [line for _, line, _ in timed_after]
        if followup.get('kind') == 'previous_correction':
            if reprocess:
                event = self.store.followup_event(task)
                if event and selected and not any(e['event_id'] == event['event_id'] for e in selected):
                    selected.append(event)
            elif quote := self.store.followup_quote(task):
                after = [line for line in after if quote not in line]
                after.insert(0, '同一说话人的后续原话（待核对） ' + quote)
                refs.append(followup.get('input_id'))
        for event in selected:
            refs.extend([event['event_id'], *event.get('source_ids', []), *event.get('source_utterance_ids', [])])
            if event.get('kind') == 'later_user_statement':
                after = [line for line in after if event['content'] not in line]
        outcome = '\n'.join(dict.fromkeys(after))
        if len(outcome) > budget // 2:
            outcome = outcome[:budget // 2] + '（后文截断）'
        return dict(question=question, searches=queries, events=selected, partial=partial, scene=scene,
                    speaker=speaker,
                    subsequent_exchange=outcome, main_cognition=receipt,
                    source_ids=tuple(dict.fromkeys(filter(None, refs))))

    def _followup_scene_inputs(self, subject, task, details, speaker, followup_cutoff, host, policy):
        """Read voiceprint-confirmed same-session interim utterances inside a previous_correction window."""
        if not (speaker and followup_cutoff > task['created'] and details.get('session_id')):
            return []
        from jshi.core.withdrawal_records import checked_path, database, has
        root = self.store.path.parent
        if not checked_path(root, 'subject.sqlite3').is_file():
            return []
        found = []
        with database(root, False, 'subject.sqlite3') as db:
            if not has(db, 'histories'):
                return []
            rows = db.execute(
                """SELECT id, created_at, run_id, content FROM histories
                   WHERE subject_id=? AND event_type='voice_scene_input'
                   ORDER BY sequence DESC LIMIT 256""",
                (subject,),
            ).fetchall()
        for row in rows:
            at = inquiry.timestamp(row['created_at'])
            if not at or not (task['created'] < at <= followup_cutoff):
                continue
            if host and (row['run_id'] or '') != host:
                continue
            entry = inquiry.unpack(row['content'], {})
            if entry.get('session_id') != details['session_id']:
                continue
            spk = entry.get('speaker')
            if (not isinstance(spk, dict) or spk.get('object_id') != speaker
                    or spk.get('status') not in ('recognized', 'confirmed')):
                continue
            txt = entry.get('text')
            if not isinstance(txt, str) or not txt.strip():
                continue
            txt = txt.strip()
            inp_id = entry.get('input_id') or ''
            tokens = [row['id'], *([inp_id, 'fast:' + inp_id] if inp_id else [])]
            if policy.intersects(subject, tokens):
                continue
            found.append((at, txt, row['id'], inp_id))
        found.sort(key=lambda item: item[0])
        return found

    def _ask_outcome(self, mode, subject, materials):
        packet, references = self.compact_materials(materials)
        if not fit_dialogue(packet, 'dialogue', outcome_prompt.render, int(param('REFLECTION_CONTEXT_CHARS'))):
            raise SkillError('reflection context exceeds budget')
        self._outcome_refs = materials['source_ids']
        try:
            result = self.ask(mode, subject, packet)
        finally:
            self._outcome_refs = ()
        return result, references

    def _publish(self, subject):
        publish = getattr(getattr(self.process, 'memory', None), 'sync_derived', None)
        if callable(publish):
            self.checkpoint()
            try:
                return publish(subject)
            except Exception:
                logger.exception('derived memory index pending, will resume from durable receipts')
                return {'status': 'pending'}
        return {'status': 'unavailable'}

    def _feedback_skip(self, state, outcome, task):
        """A blind selection is not an outcome rating. Only close routine, resolved cases."""
        if (self.store._directed(outcome) or task['recheck']
                or outcome.get('delivery_status') and outcome['delivery_status'] not in _DELIVERED):
            return ''
        if state.get('stop') == 'budget_exceeded':
            return 'budget_exceeded'
        if not json.loads(task['payload']) and not state.get('proposals') and state.get('stop') in (
                'irrelevant', 'forbidden', 'no_new_evidence', 'missing_input'):
            return 'no_material'
        selection = state.get('comparison')
        if (selection and selection['budget'] is not None and selection['actual'] is not None
                and state.get('stop') in ('enough', 'irrelevant') and not state.get('searches')):
            actual = set(selection['actual'])
            if actual == set(selection['selected_ids']) or (
                    selection['alternative_ids'] and actual == set(selection['alternative_ids'])):
                return 'selection_agrees'
        return ''

    def _save_blind_step(self, db, subject, task, state, items):
        # Caller holds BEGIN IMMEDIATE. Receipts may advance during a model call.
        # The original input, ownership, candidates, budget and checkpoint may not.
        row = db.execute("SELECT * FROM observations WHERE subject=? AND id=? AND stage='evaluate'",
                         (subject, task['id'])).fetchone()
        if not row or any(row[key] != task[key] for key in (
                'run_id', 'activity_id', 'created', 'object_id', 'scope', 'query', 'details', 'payload',
                'status', 'deep_owner', 'inquiry', 'recheck')):
            return False
        outcome = json.loads(row['outcome'])
        if 'comparison' in state:
            state['comparison']['actual'] = (outcome.get('model_visible_ids')
                                             if outcome.get('response_status') == 'planned' else None)
        stage = 'evaluate'
        if state['done']:
            if reason := self._feedback_skip(state, outcome, task):
                state['feedback_skipped'] = reason
                stage = 'done'
            if items and outcome.get('recall_followup'):
                # Keep the blind finding, but let the review with newer evidence
                # own synthesis. A pre-correction answer may already be obsolete.
                state['proposal_held'] = 'later_evidence'
                items.clear()
            if items:
                state['submitted_ids'] = [i['id'] for i in items]
            if items or state.get('searches') or self.store._directed(outcome):
                db.execute('DELETE FROM inquiry_sampling WHERE subject=?', (subject,))
            elif state.get('decision') in ('irrelevant', 'enough'):
                db.execute("""INSERT INTO inquiry_sampling VALUES(?,1)
                    ON CONFLICT(subject) DO UPDATE SET quiet=min(24,quiet+1)""", (subject,))
            if stage == 'done':
                db.execute("""INSERT INTO schedules(subject,last_run,prefer_recent) VALUES(?,0,1)
                    ON CONFLICT(subject) DO UPDATE SET prefer_recent=1-prefer_recent""", (subject,))
        db.execute("UPDATE observations SET inquiry=?,stage=?,retry_count=0,retry_after=0 WHERE subject=? AND id=?",
                   (dump(state), stage, subject, task['id']))
        return True

    def _investigate(self, subject, task, job=None):
        self._record_activity_id = task.get('activity_id') or 'reflection-inquiry-' + str(task.get('id', ''))
        state = inquiry.step(self, subject, task)
        self.checkpoint()
        items = []
        if state.get('done') and state.get('proposals'):
            evidence = state.get('evidence') or {}
            proposals = self.result_evaluator.recall_proposals(state['proposals'],
                                                               [{'text': t} for t in evidence.values()])
            items = self.store.prepare_candidates(proposals, set(evidence), task.get('object_id'),
                                                  subject, evidence=evidence)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self.store.withdrawal_policy.intersects(subject, [state, task.get('activity_id')]):
                return
            if job:
                theme = job['theme']
                saved = db.execute("""UPDATE thought_jobs SET payload=?,done=? WHERE subject=? AND id=?
                    AND done=0 AND payload=?""",
                    (dump(dict(task, inquiry=state, retries=0)), int(state['done']), subject, job['id'], job['payload']))
                if not saved.rowcount:
                    return
            else:
                theme = 'selection-' + task['run_id']
                if not self._save_blind_step(db, subject, task, state, items):
                    return
            if items and self.store.enqueue_thought(subject, 'review_behavior_result', {'proposals': items},
                                                     'recall-' + theme, connection=db) is None:
                raise SkillError('queue full for verified recall proposal')
        if state['done']:
            self.audit(subject, 'recall_inquiry', {
                'observation': None if job else task['id'], 'theme': theme, 'method': state.get('method'),
                'stop': state.get('stop'), 'finding': state.get('finding'), 'calls': state.get('calls'),
                'feedback_skipped': state.get('feedback_skipped'),
                'visible_ids': state.get('source_ids', []),
                'evidence_ids': list(dict.fromkeys([*state.get('evidence', {}), *state.get('trace_ids', []),
                                                    *task.get('source_ids', [])])),
                'candidate_ids': [i['id'] for i in items]})

    @staticmethod
    def _summarize_feedback(feedback, reviewed_ids, main_cognition, *, coverage='unknown', gap_query=''):
        judgments = ('helpful', 'neutral', 'irrelevant', 'misleading')
        planned = main_cognition.get('response_status') == 'planned'
        delivered_all = set(main_cognition.get('model_visible_ids') or ()) if planned else set()
        fb_by_id = {item['event_id']: item['judgment'] for item in feedback if isinstance(item, dict) and 'event_id' in item}

        def bucket_stats(ids):
            counts = {j: 0 for j in judgments}
            rated = 0
            for eid in ids:
                if eid in fb_by_id and fb_by_id[eid] in counts:
                    counts[fb_by_id[eid]] += 1
                    rated += 1
            return {'total': len(ids), 'rated': rated, 'unrated': len(ids) - rated, 'counts': counts}

        delivered_reviewed = (reviewed_ids & delivered_all) if planned else set()
        not_delivered_reviewed = (reviewed_ids - delivered_all) if planned else set()
        unverified_reviewed = set() if planned else set(reviewed_ids)
        delivered_stats = bucket_stats(delivered_reviewed)
        delivered_stats['omitted_from_review'] = len(delivered_all - reviewed_ids) if planned else 0
        return {
            'response_planned': planned,
            'delivered_to_main': delivered_stats,
            'recalled_not_delivered': bucket_stats(not_delivered_reviewed),
            'unverified_visibility': bucket_stats(unverified_reviewed),
            'missing_gap': {'coverage': coverage, 'gap_query': gap_query},
        }

    def evaluate(self, subject, task):
        if task.get('deep_owner') == 'discovery' and not self.inner.supported:
            return
        self._record_activity_id = task.get('activity_id') or 'reflection-' + str(task['id'])
        if (task.get('run_id') and not task.get('recheck') and param('REFLECTION_INQUIRY_ENABLED')
                and json.loads(task.get('details', '{}')).get('assembly')
                and not json.loads(task.get('inquiry', '{}')).get('done')):
            self._investigate(subject, task)
            return
        materials = self.materials(subject, task)
        if materials is None:
            self.store.finish_stage(task['id'], 'done',
                                    skip_reason=getattr(self, '_last_materials_skip_reason', '') or 'materials_unavailable')
            return
        answer, references = self._ask_outcome('evaluate', subject, materials)
        if task.get('run_id') or references:
            mapped = [dict(item, event_id=references[item['event_id']])
                      for item in answer['feedback'] if isinstance(item, dict)
                      and item.get('event_id') in references]
        else:
            mapped = [item for item in answer['feedback'] if isinstance(item, dict)]
        deduped = []
        seen = {}
        for item in mapped:
            eid, judgment = item.get('event_id'), item.get('judgment')
            if eid in seen:
                if seen[eid] != judgment:
                    raise SkillError('conflicting duplicate recall feedback: ' + str(eid))
                continue
            seen[eid] = judgment
            deduped.append(item)
        answer['feedback'] = deduped
        visible = {item['event_id'] for item in materials['events']}
        planned = materials['main_cognition'].get('response_status') == 'planned'
        delivered_all = set(materials['main_cognition'].get('model_visible_ids') or ()) if planned else set()
        summary = self._summarize_feedback(
            answer['feedback'], visible, materials['main_cognition'],
            coverage=answer.get('coverage', 'unknown'), gap_query=answer.get('gap_query', ''),
        )
        answer['feedback_summary'] = summary
        reprocess = (answer.get('needs_reprocess') is True and bool(str(answer.get('reprocess_reason', '')).strip())
                     and bool(materials['events'])) if task.get('run_id') else True
        progress = json.loads(task.get('inquiry', '{}'))
        if reprocess and progress.get('submitted_ids') and not materials['main_cognition'].get('recall_followup'):
            # The same opportunity has already produced a validated proposal. Keep
            # the independent outcome feedback, without a second synthesis pass.
            reprocess = False
        if task.get('deep_owner') == 'discovery':
            question = (self.inner.recall_question(subject, task, materials, answer['reprocess_reason'])
                        if reprocess else None)
            self.checkpoint()
            if not self.store.finish_discovery_evaluation(task, answer, visible, question):
                return
        elif not self.store.finish_legacy_evaluation(task, answer, visible, reprocess):
            return
        if task.get('run_id') or task.get('deep_owner') == 'discovery':
            self.retry_projection(subject, task)
        self.audit(subject, 'recall_evaluation', {
            'observation': task['id'],
            'visible_ids': sorted(visible),
            'reviewed_ids': sorted(visible),
            'model_visible_ids': sorted(delivered_all),
            'feedback_summary': summary,
            **answer,
            'evidence_ids': materials['source_ids'],
        })

    def retry_projection(self, subject, pending):
        task = self.store.claim_projection(subject, pending['id'])
        if task is None:
            return
        try:
            answer = json.loads(task['evaluation'])
            self.export_ratings(subject, task, answer, set(answer['reviewed_ids']))
        except Exception:
            self.store.finish_projection(subject, task, success=False)
            raise
        self.store.finish_projection(subject, task, success=True)

    compact_materials = staticmethod(outcome_prompt.project)

    def export_ratings(self, subject, task, answer, reviewed):
        """One per-activity projection for quality analysis, never an independent score."""
        from jshi.models import MemoryRating, MemoryRatings
        outcome = json.loads(task.get('outcome', '{}'))
        main = outcome.get('main_ratings') or {}
        visible = set(outcome.get('model_visible_ids', ()))
        ratings = {item['ref']: MemoryRating(**item) for item in main.get('items', ())
                   if item.get('ref') in visible}
        has_followup = bool(outcome.get('recall_followup'))
        for item in answer.get('feedback', ()):
            ident = item.get('event_id')
            if ident not in visible or ident not in reviewed:
                continue
            judgment = item.get('judgment')
            if judgment not in {'helpful', 'irrelevant', 'misleading'}:
                continue
            if ident in ratings:
                if judgment == 'misleading':
                    ratings[ident] = replace(
                        ratings[ident],
                        misleading=True,
                        relevance='partial' if ratings[ident].relevance == 'related' else ratings[ident].relevance,
                    )
                elif has_followup and judgment == 'irrelevant':
                    ratings[ident] = replace(ratings[ident], relevance='unrelated')
                continue
            ratings[ident] = MemoryRating(ref=ident,
                relevance='related' if judgment == 'helpful' else 'unrelated' if judgment == 'irrelevant' else 'partial',
                misleading=judgment == 'misleading')
        if has_followup and answer.get('coverage') in {'missing', 'thin'}:
            coverage = answer['coverage']
        else:
            coverage = main.get('coverage') or answer.get('coverage', '')
        if coverage == 'unknown':
            coverage = ''
        gap_query = ((answer.get('gap_query') if has_followup and answer.get('gap_query') else '')
                     or main.get('gap_query') or answer.get('gap_query', ''))
        value = MemoryRatings(items=tuple(ratings.values()), coverage=coverage,
                              gap_query=gap_query)
        effectiveness = getattr(self.process, 'effectiveness', None)
        if effectiveness is not None and value.has_content():
            effectiveness.record_ratings(subject, task['activity_id'], value)

    def reprocess(self, subject, task):
        self._record_activity_id = task.get('activity_id') or 'reflection-' + str(task['id'])
        materials = self.materials(subject, task, reprocess=True)
        if not materials or not materials['events']:
            reason = ((getattr(self, '_last_materials_skip_reason', '') or 'materials_unavailable')
                      if not materials else 'no_reprocess_material')
            self.audit(subject, 'recall_reprocess_skipped', {'observation': task.get('id'), 'reason': reason})
            self.store.finish_stage(task['id'], 'done', outcome_updates={'reprocess_skipped': reason})
            return
        answer, references = self._ask_outcome('reprocess', subject, materials)
        if references:
            answer['candidates'] = [dict(item, source_ids=[references[ref] for ref in item.get('source_ids', ())])
                                    for item in answer['candidates'] if isinstance(item, dict)
                                    and item.get('source_ids') and all(ref in references for ref in item['source_ids'])]
        events = materials['events']
        candidates = self.result_evaluator.recall_proposals(answer['candidates'], events)
        followup = materials['main_cognition'].get('recall_followup') or {}
        if followup.get('kind') == 'previous_correction':
            # Never synthesize an update from the old version alone, or from
            # an uncorroborated new utterance after its source was withdrawn.
            later = {e['event_id'] for e in events if e.get('kind') == 'later_user_statement'}
            candidates = [c for c in candidates if later.intersection(c['source_ids'])
                          and set(c['source_ids']).difference(later)]
        # 查询对象可能只是被提及的人。相处经验要求所引事件能归到同一交往对象。
        actors, evidence = {}, {}
        for event in events:
            people = set(event.get('interlocutor_object_ids') or ())
            if not people and event.get('object_id') and event.get('query_object_role') == 'interlocutor':
                people.add(event['object_id'])
            actors[event['event_id']] = people
            evidence[event['event_id']] = event.get('content') or event.get('text', '')
        candidates = [dict(item) for item in candidates]
        for item in candidates:
            item.pop('person_scope', None)
            refs = item.get('source_ids')
            if isinstance(refs, list) and refs and all(isinstance(ref, str) for ref in refs):
                groups = [actors.get(ref, set()) for ref in refs]
                if len(groups[0]) == 1 and all(group == groups[0] for group in groups):
                    person = next(iter(groups[0]))
                    if not task['object_id'] or task['object_id'] == person:
                        item['person_scope'] = person
        items = self.store.prepare_candidates(candidates, set(evidence), task['object_id'], subject, evidence=evidence)
        ids = [item['id'] for item in items]
        self.store.set_proposals(task['id'], items)
        self.audit(subject, 'recall_reprocessing', {'observation': task['id'], 'candidate_ids': ids,
                                                   **answer, 'evidence_ids': materials['source_ids']})

    def queue_behavior_result(self, run, scene):
        from .scene import segment_text
        references = {}
        for index, segment in enumerate(scene.segments, 1):
            references[f'E{index}'] = (segment.segment_id, segment_text(segment), segment.actor_object_id)
        for index, item in enumerate(scene.recalled, 1):
            if item.kind != 'reflection_insight' and not item.event_id.startswith('insight:'):
                people = item.interlocutor_object_ids
                person = people[0] if len(people) == 1 else None
                references[f'M{index}'] = (item.event_id, item.content or item.text, person)
        subject = run.request.subject_id
        items = self.behavior_proposals(run.request, run.answer, references, fallback_source=run.cognitive_content_id)
        if items:
            job = self.store.enqueue_thought(subject, 'review_behavior_result', {'proposals': items}, run.activity_id)
            if job is None:
                self.audit(subject, 'result_review_skipped', {'activity_id': run.activity_id, 'reason': 'queue_full'})

    def behavior_proposals(self, request, answer, references, *, fallback_source=None):
        """Resolve only references in the frozen input. Legacy self-citations are explicit."""
        if not references:
            return []
        evidence = {ident: text for ident, text, _ in references.values()}
        if fallback_source:
            evidence[fallback_source] = answer.choice_and_result
        candidates = []
        for item in answer.candidates:
            codes = item.get('source_refs', [])
            if not isinstance(codes, list) or any(not isinstance(code, str) or code not in references for code in codes):
                continue
            if not codes and not fallback_source:
                continue
            cited = [references[code] for code in codes]
            people = {person for _, _, person in cited}
            candidates.append(dict(content=item.get('content'), relation=answer.why,
                source_ids=[ident for ident, _, _ in cited] or [fallback_source],
                person_scope=next(iter(people)) if len(people) == 1 else None))
        candidates = self.result_evaluator.recall_proposals(candidates, [{'text': t} for t in evidence.values()])
        return self.store.prepare_candidates(candidates, set(evidence), request.object_id, request.subject_id,
                                             evidence=evidence)

    def compare(self, subject, task):
        self._record_activity_id = task.get('activity_id') or ('reflection-' + str(task['id']) if task.get('id') else '')
        proposals = task.get('proposals', [])
        if isinstance(proposals, str):
            proposals = json.loads(proposals)
        rows = self.store.samples(subject)
        previous_ids = {row['id'] for row in rows}
        rows.extend({'id': item['id'], 'bucket': 'pending', 'item': item}
                    for item in proposals if item['id'] not in previous_ids)
        new_ids = ({item['id'] for item in proposals} if proposals
                   else set(json.loads(task.get('candidate_ids', '[]'))))
        if not rows:
            if task.get('id'):
                self.store.finish_stage(task['id'], 'done')
            return
        cap = int(param('REFLECTION_COMPARE_ITEMS'))
        # 新内容 + 两桶首尾 + 中间轮换；保证有竞争压力而不是只比较最前排。
        sample = [row for row in rows if row['id'] in new_ids][:cap // 2]
        rotation = self.store.comparison_position(subject) % len(rows)
        middle = rows[rotation:] + rows[:rotation]
        edges = []
        for bucket in ('A', 'B'):
            group = [r for r in rows if r['bucket'] == bucket]
            edges.extend(group[:1] + group[-1:])
        for row in edges + middle:
            if len(sample) >= cap:
                break
            if row not in sample:
                sample.append(row)
        previous = self.store.latest_standard(subject)
        due = self.store.standard_due(subject) or (previous is None and len(rows) >= 4)
        limits, existing = retention.alternatives(self.store, subject, sample)
        sample[0] = dict(sample[0], budget=limits, existing=existing)
        decision = self.result_evaluator.compare(sample, previous['text'] if previous else '', due,
                                                 lambda payload: self.ask('compare', subject, payload))
        visible = {row['id'] for row in sample}
        if not decision.ordered or not set(decision.ordered) <= visible or (proposals and not new_ids.intersection(decision.ordered)):
            raise SkillError('result review did not cover the pending sample')
        decision.validate(decision.ordered, update_standard=due)
        base_bytes = 0  # New decisions use independent growth limits, never a fraction of the raw store.
        self.checkpoint()
        committed = self.store.commit_review(subject, task, proposals, decision, base_bytes, update_standard=due)
        if committed is not None:
            admitted, updated, delivered = committed
            from .experience_intake import ROUTES
            if any(kind in ROUTES for outlets in delivered.values() for kind in outlets):
                self._handoffs.add(subject)
            published = self._publish(subject)
            self.audit(subject, 'pressure_comparison', {
                'index_status': published.get('status'), 'budget': limits, 'choices': decision.choices,
                'observation': task.get('id'), 'job_id': task.get('job_id'), 'origin_activity': task.get('activity_id'),
                'sample_ids': list(decision.ordered), 'ordered_ids': list(decision.ordered),
                'standard_updated': updated, 'standard': decision.standard, 'admitted_ids': admitted,
                'admit_ids': list(decision.admit), 'discard_ids': list(decision.discard),
                'outlets': decision.outlets, 'delivered_outlets': delivered, 'reasons': [{'id': key, 'reason': reason}
                                                        for key, reason in decision.reasons.items()]})

    def behavior(self, subject, task):
        self.checkpoint()
        self.legacy.enqueue_idle(subject)
        self._drain_legacy(subject)

    def _drain_legacy(self, subject):
        with self.inner.internal_read():
            return self.legacy.drain(subject, limit=1)

    def audit(self, subject, mode, content):
        from jshi.subject.domain import Activity, ActivityKind, CognitiveContent, CognitiveKind, EpistemicStatus, EvidenceKind, HistoryKind, HistoryRecord
        activity = Activity(subject_id=subject, kind=ActivityKind.INTERNAL, trigger='reflection:' + mode)
        self.process.repository.add_activity(activity)
        cognition = CognitiveContent(subject_id=subject, activity_id=activity.id, kind=CognitiveKind.EVALUATION,
            content=dump(content), epistemic_status=EpistemicStatus.CONSIDERING,
            evidence_kind=EvidenceKind.COGNITIVE_REASONING,
            source_ids=tuple(dict.fromkeys([*content.get('visible_ids', content.get('sample_ids', [])),
                                             *content.get('evidence_ids', [])])),
            model=getattr(self.model, 'name', None))
        self.process.repository.add_cognitive_content(cognition)
        self.process.repository.add_history(HistoryRecord(subject_id=subject, kind=HistoryKind.SUBJECT,
            event_type='reflection_' + mode, content={'activity_id': activity.id, **content},
            source_ids=(activity.id, *cognition.source_ids) if mode == 'recall_inquiry' else cognition.source_ids))
        self.process.activity_close.close(subject, activity.id, final_response_statuses=(), action_id='', reason='reflection_finished')
