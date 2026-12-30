from __future__ import annotations

from typing import Sequence
from dataclasses import replace
import logging
from math import isfinite
import sqlite3
import threading
from jshi.core.params import reflection_param as param

from .backend import MemoryBackendPort
from .contracts import BackendIngestResult, MemoryBatch
from .port import RecalledFragment
from .prose import readable_fragments, understanding


def _episode_context(item, rows):
    """Separate the environment known then from a later, source-specific interpretation."""
    from .ambient import is_sensor_boilerplate
    from jshi.situation.store import SPATIAL_SCOPE, SUMMARY_SCOPE, VISUAL_INTERACTION

    refs = {item.segment_id, *item.source_ids} - {None, ''}
    peers = set((item.objects or {}).values()) - {item.subject_id, '', None}
    # Older ledger entries have no interlocutor. A single matching object can
    # corroborate a cited field, but a mention alone never establishes presence.
    owner = item.interlocutor or (next(iter(peers)) if len(peers) == 1 else None)
    ambient = []
    note = ''
    place = ''
    seen = set()
    # for_sources presents newest evidence first. Never complete a partially
    # described visit with fields from the previous room.
    for row in rows:
        known = row.get('known_at_cutoff') is True
        selected = {}
        for field, value in row['changes'].items():
            detail = row.get('field_details', {}).get(field, {})
            people = set(detail.get('person_ids', row.get('person_ids', ())))
            if people and (not owner or people != {owner}):
                continue
            if field in seen:
                continue
            if field in (SPATIAL_SCOPE, '地点'):
                # A pending or withdrawn location also supersedes an older
                # differently formatted location for this same source.
                seen.update((SPATIAL_SCOPE, '地点'))
            else:
                seen.add(field)
            # for_sources can return a whole event when only its shared activity
            # matches. Do not borrow an individual line from that wider scope.
            evidence = detail.get('evidence', row.get('evidence', ()))
            if not refs.intersection(evidence) or not value or detail.get('decision') == 'unknown':
                continue
            location = detail.get('place_id', row.get('place_id', ''))
            if location:
                if place and place != location:
                    continue
                place = location
            if field in (SPATIAL_SCOPE, '地点', '天气', '温度', '室温', '气温'):
                space = detail.get('support', {}).get('space') or {}
                if known and not space.get('pending'):
                    selected[field] = detail
                continue
            # At most one directly attributable interpretation, never a live
            # camera description, an unresolved question or a general recap.
            if (note or not owner or not detail or detail.get('live') or len(evidence) != 1
                    or field in (VISUAL_INTERACTION, SUMMARY_SCOPE)
                    or detail.get('kind') in ('待核', '疑问') or row.get('source') in ('visual_space', '快看', '慢看')
                    or is_sensor_boilerplate(value) or (not people and not item.media)):
                continue
            candidate = understanding(value, known=known)
            if len(candidate) <= 240:
                note = candidate
        if selected:
            ambient.append({'field_details': selected, 'changes': {k: row['changes'][k] for k in selected}})
    return ambient, note


def allows_derived(request):
    """Mentioning someone does not identify the speaker or the audience."""
    return (getattr(request, 'single_speaker_input', True)
            and (bool(request.interlocutor_object_id) or not any(request.object_ids)))


def visible_to_request(request, item):
    if item.kind != 'reflection_insight' and not item.event_id.startswith('insight:'):
        return True
    return allows_derived(request) and (item.object_id or '') == (request.interlocutor_object_id or '')


class MemoryShell:
    """09 薄壳：主流程只依赖此端口，内部适配可替换后端。"""

    name = "memory-shell"
    supports_derived_scope = True

    def __init__(self, backend: MemoryBackendPort) -> None:
        self._backend = backend
        self.reflection_store = None
        self.situation = None
        from .ambient import AmbientTracker
        self._ambient = AmbientTracker()
        self._reflection_local = threading.local()
        self._indexed = set()
        self._index_lock = threading.Lock()

    def backend_quarantined(self, subject_id):
        policy = getattr(self.reflection_store, 'withdrawal_policy', None)
        if not policy or not policy.quarantine_backend(subject_id):
            return False
        # A REMS call can itself update salience and indexes. Filtering its output
        # afterwards would leave withdrawn evidence in use inside that pipeline.
        from .rems3 import Rems3MemoryBackend
        return isinstance(getattr(self._backend, 'backend', self._backend), Rems3MemoryBackend)

    def remember_fact(
        self,
        subject_id: str,
        event_type: str,
        text: str,
        source_ids: tuple[str, ...] = (),
    ) -> str:
        if self.backend_quarantined(subject_id):
            raise ValueError('记忆后端待撤回复核，尚未写入')
        return self._backend.remember_fact(
            subject_id,
            event_type,
            text,
            source_ids,
        )

    def recall(
        self,
        subject_id: str,
        query: str,
        *,
        limit: int | None = None,
        object_id: str | None = None,
        object_ids: tuple[str, ...] = (),
        interlocutor_object_id: str | None = None,
        level: int = 1,
        anchor_event_ids: tuple[str, ...] = (),
        _candidate_mode: bool = False,
        _trace=None,
        _derived_request=None,
        _early=None,
    ) -> Sequence[RecalledFragment]:
        context_object = interlocutor_object_id or object_id
        store = self.reflection_store
        adjustments = {}
        if store is not None and (not _candidate_mode or param('RECALL_FEEDBACK_ENABLED')):
            try:
                adjustments = store.adjustments(subject_id, query, context_object, object_ids=object_ids)
            except Exception:
                logging.getLogger(__name__).exception('reflection feedback read failed')
        positive = tuple(key for key, value in adjustments.items() if value > 0)
        expanded = limit
        if adjustments and not _candidate_mode and limit is not None and limit > 0:
            expanded = limit * int(param('REFLECTION_CANDIDATE_MULTIPLIER'))
        links = getattr(self, 'person_links', None)
        requested = tuple(dict.fromkeys(filter(None, (interlocutor_object_id, object_id, *object_ids))))
        scope, project = links.recall_scope(subject_id, requested) if links is not None else (requested, None)
        added = set(scope) - set(requested)
        # Gather a single pool with the previous per-person candidate allowance.
        # Filtering/projection happens before the public result limit, not per link.
        candidate_limit = expanded
        if added and expanded is not None:
            candidate_limit = expanded * (1 + len(added))
        options = dict(
            limit=candidate_limit,
            object_id=object_id,
            object_ids=scope if added else object_ids,
            interlocutor_object_id=interlocutor_object_id,
            level=level,
            anchor_event_ids=tuple(dict.fromkeys((*anchor_event_ids, *positive))),
        )
        if _derived_request is not None:
            allow_derived = allows_derived(_derived_request)
            owner = _derived_request.interlocutor_object_id
        else:
            # A direct, explicitly targeted lookup is independent of conversation assembly.
            allow_derived = bool(context_object) or len(requested) <= 1
            owner = context_object or (requested[0] if requested else None)
        separate_owner = owner if not requested else None
        # Older engines cannot search a specific person's derived material
        # independently. Keep the ordinary search broad and use the local fallback.
        semantic_derived = self.supports_derived and (
            not separate_owner or getattr(self._backend, 'supports_derived_scope', False))
        if getattr(self._backend, 'supports_derived', False):
            if not allow_derived or not semantic_derived:
                options['include_derived'] = False
            elif separate_owner:
                options['derived_object_id'] = separate_owner
        trace = getattr(self._backend, 'recall_with_lanes', None)
        if self.backend_quarantined(subject_id):
            fragments = ()
            if _trace is not None:
                _trace['blocked'] = 'withdrawal'
        elif _trace is not None and callable(trace):
            if (_early and not added and not positive and _early.query.matches(_derived_request)
                    and self._combined_allowed(_early.query)):
                options['_early'] = _early
            fragments, _trace['lanes'] = trace(subject_id, query, **options)
            if _early:
                _trace['combined_event_reused'] = _early.used
                _trace['combined_embedding_reused'] = getattr(_early, 'embedding_used', False)
            fragments = tuple(fragments)
        else:
            fragments = tuple(self._backend.recall(subject_id, query, **options))
        if _derived_request is not None:
            fragments = tuple(x for x in fragments if visible_to_request(_derived_request, x))
        if hasattr(store, 'current_fragments'):
            fragments = store.current_fragments(subject_id, fragments)
        elif self.supports_derived:
            fragments = tuple(x for x in fragments if not x.event_id.startswith('insight:'))
        policy = getattr(store, 'withdrawal_policy', None)
        if policy and subject_id in policy.refs:
            fragments = tuple(item for item in fragments if policy.visible(subject_id, item))
        if project is not None:
            # A link may have been revoked while the backend was retrieving.
            project = links.projector(subject_id)
            combined={}
            for item in fragments:
                projected=project(item.object_id,item.source_ids)
                # Added old identities are only a search scope, not an identity assertion.
                if item.object_id in added and projected not in requested:
                    continue
                changed = projected != item.object_id
                combined.setdefault(item.event_id, replace(item,object_id=projected,
                    origin_object_id=(item.origin_object_id or item.object_id) if changed else item.origin_object_id,
                    identity_basis='provenance_link' if changed else item.identity_basis,
                    interlocutor=project(item.interlocutor,item.source_ids),
                    interlocutor_object_ids=tuple(dict.fromkeys(project(p,item.source_ids) for p in item.interlocutor_object_ids)),
                    query_object_role=('interlocutor' if projected==interlocutor_object_id else 'involved')
                        if changed and projected in requested else item.query_object_role))
            fragments=tuple(combined.values())
        fragments = tuple(readable_fragments(fragments))
        cap = len(fragments) if limit is None else max(0, limit)
        # 保留后端相关度不变，以归一化排名为基线，有限的反馈只改最终顺序。
        if _trace is not None:
            _trace['backend'] = type(getattr(self._backend, 'backend', self._backend)).__name__
            _trace['before_feedback'] = [item.event_id for item in fragments]
        if adjustments:
            count = max(1, len(fragments))
            fragments = tuple(item for _, item in sorted(enumerate(fragments),
                key=lambda pair: -(1 - pair[0] / count + adjustments.get(pair[1].event_id, 0))))
        result = list(fragments[:cap])
        if _trace is not None:
            _trace['after_feedback'] = [item.event_id for item in fragments]
        if store is not None:
            try:
                quota = min(cap, max(1, int(cap * float(param('REFLECTION_RECALL_RATIO'))))) if cap else 0
                insights = ()
                if allow_derived and not semantic_derived and not self.backend_quarantined(subject_id):
                    insights = tuple(readable_fragments(store.recall_insights(subject_id, query, owner, quota)))
                if insights:
                    result = result[:max(0, cap - len(insights))]
                    # 在旧经历之间留少量新认识的位置，避免全放尾部后被组装预算裁掉。
                    for index, insight in enumerate(insights):
                        result.insert(min(len(result), 2 + index * max(1, int(1 / float(param('REFLECTION_RECALL_RATIO'))))), insight)
                if not _candidate_mode and not getattr(self._reflection_local, 'internal', False):
                    store.observe(subject_id, query, context_object, fragments)
            except Exception:
                logging.getLogger(__name__).exception('reflection recall enrichment failed')
        if _trace is not None:
            _trace['returned_ids'] = [item.event_id for item in result]
        return tuple(result)

    @property
    def supports_derived(self):
        return bool(getattr(self._backend, 'supports_derived', False) and param('REFLECTION_SEMANTIC_ENABLED'))

    def sync_derived(self, subject_id, *, full=False):
        """Index committed changes only. Failed acknowledgements remain pending."""
        store = self.reflection_store
        if not self.supports_derived or store is None or self.backend_quarantined(subject_id):
            return {'status': 'unavailable'}
        from jshi.reflection.retention import synchronize
        with self._index_lock:
            result = synchronize(store, self._backend, subject_id,
                                 full=full or subject_id not in self._indexed)
            self._indexed.add(subject_id)
            return result

    def investigate(self, subject_id, query, *, object_id=None, cutoff=None, limit=20):
        """A missing read-only capability must never fall back to an ordinary query."""
        fn = getattr(self._backend, 'investigate', None)
        if not callable(fn) or self.backend_quarantined(subject_id):
            return {'fragments': (), 'lanes': {}, 'errors': {'backend': 'unavailable'},
                    'truncated': False, 'historical': False, 'cutoff': cutoff}
        result = fn(subject_id, query, object_id=object_id, cutoff=cutoff, limit=min(60, max(1, limit)))
        policy = getattr(self.reflection_store, 'withdrawal_policy', None)
        safe = tuple(x for x in result['fragments'] if x.kind != 'reflection_insight'
                     and not x.event_id.startswith('insight:')
                     and (not policy or policy.visible(subject_id, x)))
        safe = tuple(readable_fragments(safe))
        if self.backend_quarantined(subject_id):
            safe = ()
        if len(safe) != len(result['fragments']):
            return dict(result, fragments=safe, lanes={}, truncated=True)
        return dict(result, fragments=safe)

    def _combined_allowed(self, query):
        subject_id = query.subject
        policy = getattr(self.reflection_store, 'withdrawal_policy', None)
        links = getattr(self, 'person_links', None)
        return not (self.backend_quarantined(subject_id) or policy and subject_id in policy.refs
                    or links and any(query.speaker in (row['source'], row['target'])
                                         for row in links.links(subject_id)))

    def prepare_combined(self, query, *, cancelled=None):
        prepare = getattr(self._backend, 'prepare_combined', None)
        if callable(prepare) and self._combined_allowed(query):
            return prepare(query, cancelled=cancelled)

    def traced_candidates(self, request, *, derived_request=None, early=None):
        trace = {}
        fragments = self.recall(request.subject_id, request.query_text, object_ids=request.object_ids,
                                interlocutor_object_id=request.interlocutor_object_id,
                                level=request.level, limit=request.candidate_limit,
                                _candidate_mode=True, _trace=trace, _derived_request=derived_request or request,
                                _early=early)
        return fragments, trace

    def recall_candidates(self, request):
        """One bounded pool. Expansion belongs to the caller, never multiplies twice."""
        return self.recall(request.subject_id, request.query_text,
                           object_ids=request.object_ids,
                           interlocutor_object_id=request.interlocutor_object_id,
                           level=request.level, limit=request.candidate_limit,
                           _candidate_mode=True, _derived_request=request)

    def prepare_recall(self, subject_id, query, object_id):
        """Explicit read-only backend capability; never falls back to reinforcing recall."""
        policy = getattr(self.reflection_store, 'withdrawal_policy', None)
        if policy and subject_id in policy.refs:
            return (), {'__withdrawal__': 'refresh_required'}
        if getattr(self,'person_links',None) is not None and self.person_links.links(subject_id):
            return (), {'__person_links__':'refresh_required'}
        fn = getattr(self._backend, 'prepare_recall', None)
        if not callable(fn):
            return (), {}
        fragments, versions = fn(subject_id, query, object_id)
        return tuple(readable_fragments(fragments)), versions

    def validate_prepared(self, versions):
        if '__withdrawal__' in versions:
            return False
        if '__person_links__' in versions: return False
        fn = getattr(self._backend, 'validate_prepared', None)
        return bool(fn(versions)) if callable(fn) else not versions

    def memory_bytes(self, subject_id: str) -> int:
        if self.backend_quarantined(subject_id):
            return 0
        fn = getattr(self._backend, 'memory_bytes', None)
        return int(fn(subject_id)) if callable(fn) else 0

    def ingest_batch(self, batch: MemoryBatch) -> BackendIngestResult:
        if self.backend_quarantined(batch.subject_id):
            raise ValueError('记忆后端待撤回复核，保留未投递经历')
        if self.situation is not None:
            try:
                batch = replace(batch, experiences=tuple(
                    self._with_situation(batch, item) for item in batch.experiences
                ))
            except sqlite3.Error:
                logging.getLogger(__name__).exception("环境场暂不可读，按原经历投递本批记忆")
        result=self._backend.ingest_batch(batch)
        links=getattr(self,'person_links',None)
        if links is not None:
            for item in batch.experiences:
                links.provenance(batch.subject_id,item.segment_id,item.source_ids)
                for event in result.stored_marks.get(item.segment_id,()):
                    links.provenance(batch.subject_id,event,(item.segment_id,))
        return result

    def _with_situation(self, batch, item):
        if not item.occurred_at or item.origin != "external" or item.subject_id != batch.subject_id:
            return item
        try:
            occurred, batched = item.occurred_at.timestamp(), batch.created_at.timestamp()
        except (OverflowError, OSError, ValueError):
            return item
        if not all(isfinite(t) and t > 0 for t in (occurred, batched)):
            return item
        rows = self.situation.for_sources(
            batch.subject_id, (item.segment_id, *item.source_ids), at=occurred, known_by=batched, limit=4,
        )
        from .ambient import extract_ambient_snapshot
        ambient_rows, note = _episode_context(item, rows)
        participant_names = [
            name for name, oid in dict(item.objects or {}).items()
            if name and oid and oid == item.interlocutor and oid != batch.subject_id
        ]
        snapshot = extract_ambient_snapshot(
            ambient_rows,
            occurred_at=item.occurred_at,
            participants=participant_names,
        )
        ambient_line = self._ambient.render(batch.subject_id, snapshot, occurred)
        if not ambient_line and not note:
            return item
        if ambient_line:
            # Match REMS's explicit ledger boundary prefix contract so fresh
            # ingest and replay comparison both recognize the appended context.
            ambient_line = f"匠石当时认为，{ambient_line}"
        # ledger_text_chars identifies the unchanged original prefix.
        return replace(item, text="\n".join(filter(None, (item.text, ambient_line, note))))

    def portrait(self, subject_id: str, object_id: str) -> dict | None:
        """读取后端已形成的人物描述肖像。"""
        policy = getattr(self.reflection_store, 'withdrawal_policy', None)
        if policy and policy.quarantine_backend(subject_id):
            return None
        return self._backend.portrait(subject_id, object_id)
