from __future__ import annotations

from typing import TYPE_CHECKING, Mapping, Protocol, Sequence

from .contracts import BackendIngestResult, MemoryBatch

if TYPE_CHECKING:
    from jshi.subject.repository import SubjectRepository

    from .port import RecalledFragment


class MemoryBackendPort(Protocol):
    """09 后端适配端口；不得新建对象系统，对象 id 一律使用 01。"""

    def remember_fact(
        self,
        subject_id: str,
        event_type: str,
        text: str,
        source_ids: tuple[str, ...] = (),
    ) -> str: ...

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
    ) -> Sequence[RecalledFragment]: ...

    def ingest_batch(self, batch: MemoryBatch) -> BackendIngestResult: ...

    def portrait(self, subject_id: str, object_id: str) -> dict | None:
        """对象人物肖像(REMS 特性)。进程内后端未实现返回 None。"""
        return None


class InProcessMemoryBackend:
    """最小后端：把 MemoryBatch 落为事实历史，不维护角色/对象系统。"""

    def __init__(self, repository: SubjectRepository) -> None:
        self._repository = repository
        from .port import InProcessHistoryMemory

        self._history = InProcessHistoryMemory(repository)

    def portrait(self, subject_id: str, object_id: str) -> dict | None:
        # 进程内实现未维护对象肖像；占位返回 None(协议兼容)。
        del subject_id, object_id
        return None

    def memory_bytes(self, subject_id: str) -> int:
        import json
        from jshi.subject.domain import HistoryKind
        return sum(len(json.dumps(row.content, ensure_ascii=False).encode())
                   for row in self._repository.list_history(subject_id, HistoryKind.FACT, limit=1000000))

    def remember_fact(
        self,
        subject_id: str,
        event_type: str,
        text: str,
        source_ids: tuple[str, ...] = (),
    ) -> str:
        return self._history.remember_fact(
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
    ) -> Sequence[RecalledFragment]:
        return self._history.recall(
            subject_id,
            query,
            limit=limit,
            object_id=object_id,
            object_ids=object_ids,
            interlocutor_object_id=interlocutor_object_id,
            level=level,
            anchor_event_ids=anchor_event_ids,
        )

    def investigate(self, subject_id, query, *, object_id=None, cutoff=None, limit=20):
        rows = tuple(self._history.recall(subject_id, query, object_id=object_id, cutoff=cutoff, limit=limit))
        # The in-process history reader examines a bounded recent window.
        lane = {'ids': [r.event_id for r in rows], 'truncated': True, 'status': 'ok', 'stage': 'recent'}
        return dict(fragments=rows, lanes={'recent': lane}, errors={}, historical=False, truncated=True, cutoff=cutoff)

    def ingest_batch(self, batch: MemoryBatch) -> BackendIngestResult:
        from jshi.subject.domain import HistoryKind, HistoryRecord

        records: list[HistoryRecord] = []
        stored_marks: dict[str, list[str]] = {}
        role_ids: list[str] = []
        # Keep the full batch cursor, but never create an empty memory or a false receipt.
        written = [item for item in batch.experiences if item.text.strip()]
        for experience in written:
            object_ids = tuple(dict.fromkeys((experience.objects or {}).values()))
            role_ids.extend(object_id for object_id in object_ids if object_id)

            record = HistoryRecord(
                subject_id=batch.subject_id,
                kind=HistoryKind.FACT,
                event_type=f"memory_{experience.origin}",
                content={
                    "text": experience.text,
                    "object_ids": list(object_ids),
                    "segment_id": experience.segment_id,
                    "origin": experience.origin,
                    "source_ids": list(experience.source_ids),
                    "occurred_at": (
                        experience.occurred_at.isoformat()
                        if experience.occurred_at
                        else None
                    ),
                },
                source_ids=(
                    *(item for item in (experience.segment_id,) if item),
                    *experience.source_ids,
                ),
            )
            records.append(record)

        memory_event_ids = self._repository.commit_memory_facts(records) if records else ()
        for experience, receipt in zip(written, memory_event_ids, strict=True):
            if experience.segment_id:
                stored_marks[experience.segment_id] = [receipt]

        return BackendIngestResult(
            subject_id=batch.subject_id,
            stored_marks=stored_marks,
            sealed_event_ids=tuple(memory_event_ids),
            batch_accepted=True,
            role_ids=tuple(dict.fromkeys(role_ids)),
            unclosed_count=0,
            errors=(),
        )
