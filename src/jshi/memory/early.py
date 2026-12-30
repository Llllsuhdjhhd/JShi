"""Speculate only on the long-term event search. Never reserve a working set."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from time import monotonic

_current = ContextVar('combined_event_search', default=None)


@contextmanager
def early_search(search):
    token = _current.set(search)
    try:
        yield
    finally:
        _current.reset(token)


def take_search(request):
    prepared = _current.get()
    if prepared is not None:
        _current.set(None)
        if prepared.query.matches(request):
            return prepared
    return None


@dataclass(frozen=True)
class Query:
    subject: str
    session: str
    speaker: str
    text: str
    level: int
    limit: int
    # A streamed plan may disambiguate a pronoun. Both inputs must still
    # agree exactly with the final request. Unplanned reads keep the old rule.
    original: str = ''

    def matches(self, request):
        return (request.mode == 2 and request.enabled and request.single_speaker_input
                and request.subject_id == self.subject and request.session_id == self.session
                and request.object_ids == (self.speaker,) and request.interlocutor_object_id == self.speaker
                and request.query_text == self.text and request.original_input == (self.original or self.text)
                and request.level == self.level and request.candidate_limit == self.limit)


def _versions(repo, subject, ids):
    from jshi.subject.preparation import fingerprint
    events = repo.list_by_ids(ids, subject_id=subject)
    return {e.event_id: fingerprint(e.model_dump(mode='json')) for e in events
            if not e.is_tombstoned and not e.refinement_hidden_by}


@dataclass
class PreparedEvents:
    """A one-call view of two read operations. No recalled text or model material."""
    query: Query
    engine: object
    count: int
    versions: dict
    vector: list
    hits: list
    filters: dict
    limit: int
    started: float
    used: bool = False
    embedding_used: bool = False

    def valid(self, pipeline):
        repo = pipeline.event_repo
        return (not self.used and not self.embedding_used and monotonic() - self.started < 15
                and pipeline.recall_pipeline is self.engine and _local_readers(self.engine, repo)
                and self.filters['payload_filter']['embedding_model'] == self.engine._embedding_model
                and self.filters['payload_filter']['embedding_version'] == self.engine._embedding_version
                and (not self.limit or (
                    self.count == repo.count_by_subject(self.query.subject)
                    and self.versions == _versions(repo, self.query.subject, tuple(self.versions)))))

    def for_call(self, pipeline):
        """Keep the real recall implementations, including live filtering, ranking,
        derived retrieval, recent fusion, traces and reinforcement. Share the same
        stores but provide private read handles even to a backend worker thread.
        """
        view = copy(pipeline)
        engine = copy(self.engine)
        if view is pipeline or engine is self.engine:
            return pipeline
        view.recall_pipeline = engine
        engine._embedding = self
        if self.limit:
            engine._vector_store = self
        return view

    def embed_query(self, text):
        if text == self.query.text.strip():
            self.embedding_used = True
            return self.vector
        return self.engine._embedding.embed_query(text)

    def search(self, vector, *, top_k, **filters):
        if (vector is self.vector and filters == self.filters
                and (top_k <= self.limit or len(self.hits) < self.limit)):
            self.used = True
            return self.hits[:top_k]
        return self.engine._vector_store.search(vector, top_k=top_k, **filters)

    def search_complete(self, vector, **filters):
        complete = getattr(self.engine._vector_store, 'search_complete', None)
        if not callable(complete):
            return None
        if vector is self.vector and filters == self.filters and len(self.hits) < self.limit:
            self.used = True
            return self.hits
        return complete(vector, **filters)


def _local_readers(engine, repo):
    """Opt in only the two known local REMS embedders and local storage.

    A cold SentenceTransformer may download weights. Leave its first call, any
    unknown provider and any remote store to the formal, authorized request.
    """
    import sys
    providers = sys.modules.get('rems.recall.providers')
    embedding = getattr(engine, '_embedding', None)
    store = getattr(engine, '_vector_store', None)
    if type(embedding) is not getattr(providers, 'HashEmbedding', None):
        if (type(embedding) is not getattr(providers, 'SentenceTransformerEmbedding', None)
                or getattr(embedding, '_model', None) is None):
            return False
    if type(store) is not getattr(providers, 'QdrantRecallVectorStore', None):
        return False
    client = getattr(getattr(store, '_client', None), '_client', None)
    db = getattr(getattr(repo, '_db', None), 'engine', None)
    return (type(client).__module__.startswith('qdrant_client.local.')
            and getattr(getattr(db, 'dialect', None), 'name', None) == 'sqlite'
            # An ordinary search can initialize an empty collection. Leave
            # creation to indexing or the first authorized formal search.
            and (store._dim is not None or store._client.collection_exists(store._collection)))


def prepare_events(pipeline, query, *, cancelled=None):
    """Only the ordinary, speaker-filtered event index. No recall/trace/derived calls."""
    engine = getattr(pipeline, 'recall_pipeline', None)
    repo = getattr(pipeline, 'event_repo', None)
    if (not engine or not repo or not getattr(engine, 'semantic_enabled', True)
            or not _local_readers(engine, repo)):
        return None
    started = monotonic()
    if cancelled and cancelled.is_set():
        return None
    count = repo.count_by_subject(query.subject)
    if not count:
        return None
    vector = engine._embedding.embed_query(query.text.strip())
    if cancelled and cancelled.is_set():
        return None
    filters = dict(payload_filter={'subject_id': query.subject, 'embedding_model': engine._embedding_model,
                                   'embedding_version': engine._embedding_version},
                   any_of={'object_ids': [query.speaker]}, ranges=None)
    limit = min(256, max(engine._candidate_vector_k, engine._top_k))
    # When the bounded event pool can be saturated, validating most of a
    # second batch is more expensive than querying the live index. Only the
    # query embedding is reusable then. No event can bypass a version check.
    if query.original and count >= limit:
        return PreparedEvents(query, engine, count, {}, vector, [], filters, 0, started)
    hits = engine._vector_store.search(vector, top_k=limit, **filters)
    if cancelled and cancelled.is_set():
        return None
    if query.original and len(hits) >= limit:
        return PreparedEvents(query, engine, count, {}, vector, [], filters, 0, started)
    ids = tuple(dict.fromkeys((h.get('payload') or {}).get('event_id') or h['event_id'] for h in hits))
    versions = _versions(repo, query.subject, ids)
    if len(versions) != len(ids):
        return None
    return PreparedEvents(query, engine, count, versions, vector, hits, filters, limit, started)
