"""Recall orchestration shared by assembly, cognition, and background evaluation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
import logging
from itertools import zip_longest
from time import perf_counter

from jshi.core.params import reflection_param as param
from .contracts import RecallCandidateBatch
from .selection import select_candidates, applicable
from .port import RecalledFragment
from .shell import visible_to_request

logger = logging.getLogger(__name__)

_PREFETCH_POOL = None


class RecallPrefetch:
    """One recall started before assembly; it is used only for identical inputs."""

    def __init__(self, flow, request, extra_queries=(), legacy_excerpts=()):
        global _PREFETCH_POOL
        if _PREFETCH_POOL is None:
            _PREFETCH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='recall-prefetch')
        self.key = (request, tuple(extra_queries), tuple(legacy_excerpts))
        self.started = perf_counter()
        from .early import take_search
        search = take_search(request)
        self._future = _PREFETCH_POOL.submit(flow.load_candidates, request, extra_queries, legacy_excerpts,
                                              **({'early': search} if search else {}))

    def take(self, request, extra_queries=(), legacy_excerpts=()):
        """Return the early batch, or None when inputs changed or the early run failed."""
        if (request, tuple(extra_queries), tuple(legacy_excerpts)) != self.key:
            return None
        waited = perf_counter()
        try:
            batch = self._future.result()
        except Exception:
            logger.exception('recall prefetch failed')
            return None
        self.wait_ms = round((perf_counter() - waited) * 1000, 3)
        return batch


class RecallFlow:
    def __init__(self, memory, store, working_set):
        self.memory, self.store, self.working_set = memory, store, working_set

    def load_candidates(self, request, extra_queries=(), legacy_excerpts=(), *, early=None):
        started = perf_counter()
        rows, reused, query_runs, errors = [], [], [], []
        pools, lineage = [], []
        version = 0
        check = getattr(self.memory, 'backend_quarantined', None)
        quarantined = callable(check) and check(request.subject_id)
        if not quarantined and param('RECALL_WORKING_ENABLED'):
            try:
                version, reused = self.working_set.load_scope(request,
                    ttl=float(param('RECALL_WORKING_TTL_SECONDS')),
                    similarity=float(param('RECALL_REUSE_SIMILARITY')), reserve=request.mode == 2)
            except Exception:
                logger.exception('recall working set read failed')
        if not request.enabled or not request.query_text.strip():
            reused = ()
        if request.enabled and request.query_text.strip():
            queries = tuple(dict.fromkeys((request.query_text, *extra_queries)))[:int(param('RECALL_QUERY_LIMIT'))]
            queries = [q for q in queries if q.strip()]

            def lookup(query):
                sub = replace(request, query_text=query,
                              object_ids=request.object_ids if query == request.query_text else (),
                              interlocutor_object_id=request.interlocutor_object_id if query == request.query_text else None)
                query_started = perf_counter()
                try:
                    fn = getattr(self.memory, 'recall_candidates', None)
                    traced = getattr(self.memory, 'traced_candidates', None)
                    trace = None
                    if callable(traced):
                        # A gap may be about anyone. Only ordinary events get a broader search.
                        if query != request.query_text and getattr(self.memory, 'supports_derived_scope', False):
                            result, trace = traced(sub, derived_request=request)
                        elif early and query == request.query_text:
                            result, trace = traced(sub, early=early)
                        else:
                            result, trace = traced(sub)
                    else:
                        result = tuple(fn(sub) if callable(fn) else self.memory.recall(
                            sub.subject_id, sub.query_text, object_ids=sub.object_ids,
                            interlocutor_object_id=sub.interlocutor_object_id,
                            level=sub.level, limit=sub.candidate_limit))
                    outcome = dict(status='completed' if result else 'empty', returned=len(result))
                except Exception as exc:
                    logger.exception('recall candidate query failed')
                    result, trace = (), None
                    outcome = dict(status='error', error=type(exc).__name__, returned=0)
                return result, trace, dict(query=query, elapsed_ms=round((perf_counter()-query_started)*1000, 3), **outcome)

            # Keep the primary query on the caller thread. The prefetch pool can
            # itself be saturated by these callers, so never submit back to it.
            if len(queries) > 1:
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix='recall-gap') as pool:
                    extra = [pool.submit(copy_context().run, lookup, q) for q in queries[1:]]
                    results = [lookup(queries[0]), *(job.result() for job in extra)]
            else:
                results = map(lookup, queries)
            # Ranking, scope and diagnostics follow request order, not completion order.
            for result, trace, outcome in results:
                if trace is not None:
                    lineage.append(dict(trace, query_index=len(query_runs)))
                query_runs.append(outcome)
                if 'error' in outcome:
                    errors.append(outcome['error'])
                else:
                    rows.extend(result)
                    pools.append(result)
        if request.enabled and request.object_ids and not quarantined:
            from .prose import recalled_text
            legacy = []
            for ref, text in legacy_excerpts:
                text = recalled_text(text) or ''
                if (ref.startswith('memory:') and text.strip()
                        and applicable(request.query_text, text, '', float(param('RECALL_REUSE_SIMILARITY')))):
                    legacy.append(RecalledFragment(ref.removeprefix('memory:'), 'legacy_excerpt', text,
                        content='旧摘录（归属及版本待核实）：' + text, kind='recall_excerpt', source_ids=(ref,)))
            pools.append(tuple(legacy))
            rows.extend(legacy)
        # Fresh representations win over cached ones, without inventing corrections.
        fresh_ids = {item.event_id for item in rows}
        reused = tuple(item for item in reused if item.event_id not in fresh_ids)
        # Query lanes and relevant retained evidence get a chance within the same cap.
        lanes = [pool for pool in (*pools, reused) if pool]
        merged = tuple(item for group in zip_longest(*lanes) for item in group if item is not None)
        policy = getattr(self.store, 'withdrawal_policy', None)
        if policy and request.subject_id in policy.refs:
            merged = tuple(item for item in merged if policy.visible(request.subject_id, item))
            reused = tuple(item for item in reused if policy.visible(request.subject_id, item))
        # Check legacy backends and cache entries before hydrating any derived records.
        merged = tuple(item for item in merged if visible_to_request(request, item))
        if self.store is not None and hasattr(self.store, 'current_fragments'):
            merged = self.store.current_fragments(request.subject_id, merged)
        reused = tuple(item for item in reused if item in merged)
        invalidated = tuple(dict.fromkeys(
            ref for item in merged
            for ref in (*item.supersedes, *((item.event_id,) if item.validity == 'superseded' else ()))
        ))
        candidates, skipped = select_candidates(merged,
            max_items=request.candidate_limit, max_chars=int(param('RECALL_CANDIDATE_CHARS')))
        status = ('disabled' if not request.enabled else 'empty_query' if not request.query_text.strip()
                  else 'partial_error' if errors and rows else 'error' if errors
                  else 'completed' if candidates else 'empty')
        return RecallCandidateBatch(request=request, candidates=candidates,
            invalidated_ids=invalidated, lineage=tuple(lineage),
            reused_ids=tuple(item.event_id for item in reused),
            base_version=version, status=status, error=','.join(errors), query_runs=tuple(query_runs),
            skipped=skipped, truncated=any(reason == 'budget' for _, reason in skipped) or len(rows) >= request.candidate_limit,
            elapsed_ms=round((perf_counter() - started) * 1000, 3))

    def record_visible(self, batch, visible):
        self.store.observe_run(batch, visible)

    def complete(self, batch, visible, response, reference_map):
        from dataclasses import asdict
        from jshi.models import MemoryRatings
        visible_ids = {item.event_id for item in visible}
        ratings = getattr(response, 'memory_ratings', MemoryRatings())
        valid = []
        invalid = set(batch.invalidated_ids)
        invalid.update(ref for item in batch.candidates for ref in item.supersedes)
        for item in ratings.items:
            ident = reference_map.get(item.ref, '')
            if ident not in visible_ids:
                continue
            valid.append(replace(item, ref=ident))
            if item.misleading:
                invalid.add(ident)
        normalized = replace(ratings, items=tuple(valid), previous_correction='')
        plan = [{'channel': item.channel, 'text': item.text}
                for item in response.response_plan.items]
        feedback = asdict(normalized) if normalized.has_content() else {}
        feedback.pop('previous_correction', None)
        if ratings.previous_correction:
            feedback['previous_correction'] = ratings.previous_correction
        self.store.link_run_outcome(batch.request.run_id, plan, feedback)
        if batch.request.mode == 2 and param('RECALL_WORKING_ENABLED'):
            committed = self.working_set.commit_visible(batch.request, visible,
                expected_version=batch.base_version, invalid_ids=invalid,
                max_items=int(param('RECALL_WORKING_ITEMS')),
                ttl=float(param('RECALL_WORKING_TTL_SECONDS')))
            self.store.note_working_result(batch.request.run_id, committed)
        return normalized
