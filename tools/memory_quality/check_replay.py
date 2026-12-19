"""Optional synthetic check of VisualMemory -> old_days -> native Mem0, with no user data."""
from __future__ import annotations

import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def check(root):
    import mem0
    from mem0.utils.factory import EmbedderFactory
    from rems.config import REMSConfig
    from rems.port import MemoryBatch as RemsBatch, MemoryExperience as RemsItem
    from rems.recall.providers import HashEmbedding
    from rems.services.recent_memory import Mem0RecentMemory
    from jshi.memory.contracts import BackendIngestResult, MemoryBatch, MemoryExperience
    from jshi.memory.rems3 import experience_payload
    from jshi.vision.config import VisionConfig
    from jshi.vision.memory import VisualMemory
    from jshi.vision.store import VisionStore

    class OfflineEmbedding:
        def embed(self, text, memory_action=None):
            return HashEmbedding().embed_query(text)

        def embed_batch(self, texts, memory_action=None):
            return [self.embed(text) for text in texts]

    store = VisionStore(root / "vision", VisionConfig())
    when = datetime.now(timezone.utc)
    with store.db() as conn:
        conn.execute("""INSERT INTO snapshots
            (id,subject,frame,captured,completed,description,detections,reason,model,described_at,description_frame)
            VALUES ('sample','demo','frame',?,?,'桌上有一本书','[]','scene_change','offline',?,'frame')""",
                     (when.timestamp(),) * 3)
    store.bind("demo", "input", "sample")
    config = REMSConfig(_env_file=None)
    config.storage.database_url = "sqlite:///:memory:"
    config.recent_memory.path = str(root / "recent")
    config.recent_memory.embedding_dims = 64
    config.recent_memory.search_threshold = 0
    config.recent_memory.process_isolation = False
    item = MemoryExperience("demo", "请记住这本书。", source_ids=("input",), segment_id="one", occurred_at=when)
    batch = MemoryBatch("batch", "demo", (item,), 1, 1)
    payloads = []

    class Backend:
        def ingest_batch(self, prepared):
            payload = experience_payload(prepared.experiences[0])
            payloads.append(payload["text"])
            recent.ingest_batch(RemsBatch(subject_id="demo", experiences=(RemsItem(**payload),)))
            # Simulate a successful long-term receipt so the real visual store marks delivery.
            return BackendIngestResult("demo", stored_marks={"one": ["event"]})

    with patch.object(EmbedderFactory, "create", return_value=OfflineEmbedding()), closing(
        Mem0RecentMemory(config, background=False)
    ) as recent:
        visual = VisualMemory(Backend(), store)
        visual.ingest_batch(batch)
        conflict = False
        try:
            visual.ingest_batch(batch)
        except ValueError as exc:
            if "Existing segment has different raw text" not in str(exc):
                raise
            conflict = True
        return {
            "mem0ai": mem0.__version__,
            "first_has_scene": "桌上有一本书" in payloads[0],
            "retry_has_scene": "桌上有一本书" in payloads[1],
            "same_text": payloads[0] == payloads[1],
            "raw_text_conflict": conflict,
            "original_retrievable": any(x.text == payloads[0] for x in recent.recall("demo", "这本书")),
        }


def main():
    with TemporaryDirectory(prefix="jshi-synthetic-") as tmp, patch.dict(os.environ, {
        "HOME": tmp, "MEM0_DIR": tmp, "MEM0_TELEMETRY": "false", "HF_HUB_OFFLINE": "1",
        "XDG_CACHE_HOME": tmp,
    }, clear=True):
        print(json.dumps(check(Path(tmp)), ensure_ascii=False))


if __name__ == "__main__":
    main()
