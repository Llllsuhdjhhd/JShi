"""把 REMS 人物经验映射为匠石稳定端口，复用同一记忆数据库。"""

from __future__ import annotations

from typing import Any

from .port import PersonExperience, PersonExperienceRefresh


class RemsLongTermExperience:
    def __init__(self, module: Any, query_type: type, portraits=None, *, db=None, events=None) -> None:
        self._module = module
        self._query_type = query_type
        self._portraits = portraits
        self._db = db
        self._events = events

    @classmethod
    def from_pipeline(cls, pipeline: Any) -> "RemsLongTermExperience":
        from rems.experience import (
            ExperienceModule,
            ExperienceRecallQuery,
            PersonExperienceRepository,
        )

        portraits = PersonExperienceRepository(pipeline.db)
        module = ExperienceModule.from_repositories(
            pipeline.config,
            pipeline.role_repo,
            portraits,
            llm=pipeline.llm,
        )
        return cls(module, ExperienceRecallQuery, portraits, db=pipeline.db, events=getattr(pipeline, "event_repo", None))

    def stored_portrait(self, subject_id, object_id):
        portrait = self._portraits.get_portrait(object_id) if self._portraits else None
        if portrait and portrait.subject_id == subject_id:
            return {'content': portrait.content, 'brief': portrait.brief, 'version': portrait.version,
                    'updated_at': portrait.updated_at.isoformat() if portrait.updated_at else None}

    def event_sources(self, subject, ids):
        if not self._events or not ids:
            return {}
        return {event.event_id: tuple(event.source_ids or ()) for event in
                self._events.list_by_ids(ids, subject_id=subject)}

    def next_portrait_review(self, subject, after):
        """Read one committed REMS decision, including confirmations that kept the same version."""
        if self._db is None:
            return None
        from sqlalchemy import literal_column
        from rems.storage.database import PersonExperienceEvidenceRecord as Painting, PersonExperienceRevisionRecord as Revision

        seq = literal_column('rowid')
        with self._db.session() as session:
            found = (session.query(seq, Revision).filter(Revision.subject_id == subject, seq > after)
                     .order_by(seq).first())
            if not found:
                return None
            cursor, row = found
            snapshot = row.snapshot or {}
            event_ids = row.evidence_event_ids or []
            pieces = (session.query(Painting.source_event_id, Painting.text)
                      .filter(Painting.subject_id == subject, Painting.object_id == row.object_id,
                              Painting.incorporated.is_(True), Painting.source_event_id.in_(event_ids))
                      .order_by(Painting.created_at, Painting.summary_id).all())
            material = {'本次修订': {'initial':'初次形成','confirm':'维持','extend':'补充','revise':'修正'}.get(row.kind, row.kind),
                        '修订理由': row.reason, '改动': row.revised_claims or (),
                        '仍有疑问': snapshot.get('uncertainties') or (), '本版相处经验': snapshot.get('content') or snapshot.get('brief', '')}
            return dict(origin='portrait', key=row.revision_id, seq=cursor, person=row.object_id,
                        material=material, at=row.created_at.timestamp(), sources=event_ids,
                        paintings=[(ident, text) for ident,text in pieces if text])

    def recall_experience(
        self,
        subject_id: str,
        query: str,
        *,
        object_ids: tuple[str, ...],
        budget_chars: int = 500,
    ) -> tuple[PersonExperience, ...]:
        ids = tuple(dict.fromkeys(oid for oid in object_ids if oid))
        if not ids or budget_chars <= 0:
            return ()
        links=getattr(self,'person_links',None)
        scope, project = links.recall_scope(subject_id, ids) if links is not None else (ids, None)
        added=set(scope)-set(ids)
        result = self._module.recall(
            self._query_type(
                subject_id=subject_id,
                query=query,
                object_ids=scope,
                budget_chars=budget_chars * (1 + len(added)),
                person_limit=len(scope),
                general_limit=0,
            )
        )
        entries=list(result.person)
        if project is not None:
            from dataclasses import replace
            project=links.projector(subject_id)
            projected=[]
            for item in entries:
                person=project(item.object_id,item.source_event_ids)
                if item.object_id in added and person not in ids: continue
                projected.append(replace(item,object_id=person))
            entries=projected
        used=0
        kept=[]
        seen=set()
        for item in entries:
            key=(item.object_id,item.content,tuple(item.source_event_ids))
            if key in seen: continue
            if used+len(item.content)>budget_chars: continue
            kept.append(item);used+=len(item.content);seen.add(key)
        return tuple(
            PersonExperience(
                object_id=item.object_id,
                content=item.content,
                variant=item.variant,
                source_event_ids=tuple(item.source_event_ids),
                updated_at=item.updated_at,
                score=float(item.score),
            )
            for item in kept
        )

    def refresh_person_experience(
        self, subject_id: str, object_id: str
    ) -> PersonExperienceRefresh:
        result = self._module.refresh_person(subject_id, object_id)
        return PersonExperienceRefresh(
            object_id=result.object_id,
            imported_white_paintings=result.imported_white_paintings,
            updated=result.updated,
            pending_white_paintings=result.pending_white_paintings,
            pending_chars=result.pending_chars,
            review_outcome=result.review_outcome,
        )
