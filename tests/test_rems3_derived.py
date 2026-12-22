"""300 → REMS 协议。整链路联调只使用 pytest 临时目录和离线向量。"""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from jshi.core.withdrawal import apply_withdrawal
from jshi.experienceledger import SqliteExperienceLedger
from jshi.memory.rems3 import Rems3MemoryBackend, RemsUnavailableError, neighbor_rems_src
from jshi.memory.shell import MemoryShell
from jshi.reflection.memory_store import ReflectionMemoryStore


def test_legacy_backend_never_investigates_by_ordinary_recall(tmp_path):
    old = SimpleNamespace(recall=lambda *a, **kw: pytest.fail("ordinary recall would reinforce"))
    backend = Rems3MemoryBackend(old, data_dir=tmp_path)
    try:
        assert not backend.supports_derived
        with pytest.raises(RemsUnavailableError):
            backend.sync_derived("stone", [])
        assert backend.investigate("stone", "请补查")["errors"] == {"backend": "unsupported"}
    finally:
        backend.close()


@contextmanager
def isolated_shell(root, monkeypatch, *, semantic=False):
    source = neighbor_rems_src()
    if source:
        monkeypatch.syspath_prepend(str(source))
    rems = pytest.importorskip("rems.pipeline")
    if not hasattr(rems.REMSPipeline, "sync_derived"):
        pytest.skip("requires the derived-memory API in JShi_memory_old_days")
    monkeypatch.delenv("JSHI_REMS_SKIP_EMBEDDING", raising=False)
    config = rems.REMSConfig(_env_file=None)
    if semantic:
        config.embedding.model_name = "BAAI/bge-small-zh-v1.5"
        config.recall_rerank_enabled = False
        assert config.embedding.provider != "hash"
    else:
        config.embedding.provider = "hash"
    config.storage.database_url = f"sqlite:///{root / 'rems.db'}"
    config.storage.qdrant_path = str(root / "qdrant")
    config.recent_memory.enabled = False
    config.memory_refinement.enabled = False
    engine = rems.REMSPipeline.from_config(config, llm=SimpleNamespace())
    try:
        adapter = Rems3MemoryBackend(engine, data_dir=root)
    except BaseException:
        engine.close()
        raise
    try:
        shell = MemoryShell(adapter)
        shell.reflection_store = ReflectionMemoryStore(root / "reflection_memory.sqlite3")
        yield shell
    finally:
        adapter.close()


def test_admit_index_scope_replace_and_offline_withdrawal(tmp_path, monkeypatch):
    ledger = SqliteExperienceLedger(tmp_path / "subject.sqlite3")
    segment = ledger.append_external("stone", actor_object_id="a", text_raw="改约本周三")
    source = segment.segment_id

    def proposal(text):
        return {"content": text, "source_ids": [source], "relation": "合并相同约定"}

    with isolated_shell(tmp_path, monkeypatch) as shell:
        store = shell.reflection_store
        assert not store.add_candidates("stone", [proposal("无依据")], set(), "a")
        key, = store.add_candidates("stone", [proposal("咖啡约定改到周三")], {source}, "a")
        assert store.admit("stone", [key], 0, choices={}) == [key]
        assert not shell.recall("stone", "咖啡约定", object_id="a")
        receipt = shell.sync_derived("stone")
        assert receipt["ids"] == ["insight:" + key] and receipt["active"] == 1
        assert receipt["full"] and receipt["indexed"] == 1
        assert shell.sync_derived("stone")["status"] == "unchanged"
        assert shell.sync_derived("stone", full=True)["indexed"] == 0
        assert not shell.recall("other", "咖啡约定", object_id="a")
        assert not shell.recall("stone", "咖啡约定", object_id="b")
        assert not shell.recall("stone", "咖啡约定")
        assert not shell.recall("stone", "咖啡约定", object_ids=("a", "b"))
        assert shell.recall("stone", "咖啡约定", object_ids=("b",), interlocutor_object_id="a")
        # Voice prefetch only fingerprints real event records.
        assert shell.prepare_recall("stone", "咖啡约定", "a") == ((), {})
        trace = {}
        fragment, = shell.recall("stone", "咖啡约定", interlocutor_object_id="a", _trace=trace)
        assert fragment.event_type == fragment.kind == "reflection_insight"
        assert fragment.source_ids == (source,) and "事后整理" in fragment.text
        assert trace["lanes"]["long_term"]["ids"] == ["insight:" + key]
        assert not shell.investigate("stone", "咖啡约定", object_id="a")["fragments"]
        with store.connect() as db:
            created, = db.execute("SELECT created FROM insights WHERE id=?", (key,)).fetchone()
        new, = store.add_candidates("stone", [proposal("咖啡约定仅本周改到周三")], {source}, "a")
        assert store.admit("stone", [new], 0, choices={new: {"replace": [(key, created)]}}) == [new]
        # Retired bindings are already blocked even before the background index catches up.
        assert not shell.recall("stone", "咖啡约定", object_id="a")
        change = shell.sync_derived("stone")
        assert not change["full"] and change["removed"] == change["indexed"] == 1
        updated, = shell.recall("stone", "咖啡约定", object_id="a")
        assert updated.event_id == "insight:" + new and updated.supersedes == ("insight:" + key,)
        assert updated.source_ids == (source,)

    apply_withdrawal(tmp_path, "stone", "insight", new)
    with isolated_shell(tmp_path, monkeypatch) as shell:
        assert not shell.recall("stone", "咖啡约定", object_id="a")
        receipt = shell.sync_derived("stone")
        assert receipt["active"] == 0 and receipt["removed"] == 1
        assert not shell._backend.recall("stone", "咖啡约定", object_id="a")
        assert not shell.reflection_store.add_candidates(
            "stone", [proposal("咖啡约定仅本周改到周三")], {source}, "a"
        )

    apply_withdrawal(tmp_path, "stone", "segment", source, "derived")
    with isolated_shell(tmp_path, monkeypatch) as shell:
        assert shell.backend_quarantined("stone")
        assert shell.sync_derived("stone")["status"] == "unavailable"
        assert not shell.reflection_store.add_candidates("stone", [proposal("新的表述")], {source}, "a")


@pytest.mark.rems
def test_cached_bge_paraphrases_in_temporary_index(tmp_path, monkeypatch):
    """A synthetic smoke test, not a population-level estimate of recall performance."""
    import os
    from jshi.memory.rems3 import embedding_weights_present
    if os.getenv('HF_HUB_OFFLINE') != '1' or not embedding_weights_present('BAAI/bge-small-zh-v1.5'):
        pytest.skip('run offline with cached BGE weights')
    pytest.importorskip('sentence_transformers')
    cases = [
        ('平时周五下午两点开评审会，这个星期推迟至三点，下周恢复。', '咱们这回讨论方案要几点到？'),
        ('出差时优先选择火车靠过道的座位。', '买高铁票你记得我喜欢坐哪儿吗？'),
        ('海鲜过敏，聚餐别点虾蟹。', '晚饭订餐有哪些忌口？'),
        ('雨伞放在进门左手边的鞋柜上。', '下雨了，出门挡雨的东西在哪？'),
        ('搬家后快递寄到新公寓门卫室。', '网购物流包裹送去哪里？'),
        ('周末喜欢爬山，不安排办公室加班。', '休息日喜欢什么户外运动？'),
    ]
    with isolated_shell(tmp_path, monkeypatch, semantic=True) as shell:
        shell._backend.prepare_local_recall()
        assert shell.supports_derived
        store = shell.reflection_store
        targets = {}
        for n, (text, question) in enumerate(cases):
            sources = [f'e{n}.a', f'e{n}.b']
            item = dict(content=text, source_ids=sources, relation='同一事项有共同依据')
            key, = store.add_candidates('stone', [item], set(sources), 'A')
            assert store.admit('stone', [key], 0, choices={}) == [key]
            targets[question] = 'insight:' + key
        assert shell.sync_derived('stone')['indexed'] == len(cases)
        from jshi.assembly import AssemblyContext, AssemblyFragment, CurrentStateAssembler, MemorySource
        from jshi.assembly.port import LoadResult
        from jshi.memory.contracts import RecallRequestContext
        from jshi.memory.recall_flow import RecallFlow
        from jshi.memory.working_set import RecallWorkingSetStore
        memory = MemorySource(None, memory=shell)
        memory.recall_flow = RecallFlow(shell, store, RecallWorkingSetStore(store))
        portrait = AssemblyFragment('person_portrait', 'portrait', '甲' * 800, 'person_portrait')
        before = SimpleNamespace(name='person_portrait', status='implemented',
                                 load=lambda ctx:LoadResult(fragments=(portrait,)))
        assembler = CurrentStateAssembler((before, memory))
        monkeypatch.setattr(store, 'recall_insights', lambda *a, **k:pytest.fail('legacy lookup'))
        for question, target in targets.items():
            request = RecallRequestContext('stone', 'trial', 'session', question, object_ids=('A',),
                                           interlocutor_object_id='A', selected_limit=5)
            result = assembler.assemble(AssemblyContext('stone',question,working_set_limit=1500,
                                                        recall_request=request))
            assert result.recall_batch.assembly['memory_chars'] == 700
            assert result.fragments[1].id == 'memory:' + target
            assert sum(len(item.content) for item in result.fragments) <= 1500
            rows = shell.recall('stone', question, object_id='A', limit=6, _candidate_mode=True)
            assert rows and rows[0].event_id == target
            assert not shell.recall('stone', question, object_id='B', limit=6, _candidate_mode=True)
            assert not shell.investigate('stone', question, object_id='A')['fragments']
