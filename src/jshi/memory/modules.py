"""Named memory modules: code, independent storage and ingestion progress."""
from __future__ import annotations

import json
import os
import atexit
import hashlib
import sqlite3
from contextlib import closing
from uuid import uuid4
from pathlib import Path

_runtime_leases = {}


def acquire_module_runtime(data_dir: Path):
    """A shared JShi ledger has one writer runtime even across different modules."""
    if not os.getenv('JSHI_MEMORY_MODULE'):
        return
    import portalocker
    from .factory import MemoryStorageInUseError
    path=(Path(data_dir)/'.memory-module.lock').resolve()
    if path in _runtime_leases:
        return
    path.parent.mkdir(parents=True,exist_ok=True)
    handle=path.open('a+b')
    try:
        portalocker.lock(handle,portalocker.LOCK_EX|portalocker.LOCK_NB)
    except portalocker.exceptions.LockException:
        handle.close()
        raise MemoryStorageInUseError('同一份 JShi 经历台账已有运行实例，请正常退出后再切换记忆模块。') from None
    _runtime_leases[path]=handle
    def release():
        portalocker.unlock(handle)
        handle.close()
        _runtime_leases.pop(path,None)
    from jshi.core.data_space import context_for
    space = context_for(data_dir)
    if space:
        space.on_close(release)
    else:
        atexit.register(release)


def read_modules(data_dir: Path, path: Path | None = None) -> dict:
    path = path or Path(data_dir)/'memory-modules.json'
    if not path.is_file():
        return {'default': None, 'modules': {}}
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value.get('modules'), dict):
        raise ValueError('memory-modules.json needs a modules mapping')
    value['_base'] = str(path.resolve().parent)
    return value


def select_module(requested: str | None, data_dir: Path, path: Path | None = None) -> dict | None:
    registry=read_modules(data_dir,path)
    name=requested or os.getenv('JSHI_MEMORY_MODULE') or registry.get('default')
    if not name:
        return None
    entries=registry['modules']
    matched=[key for key,row in entries.items() if name.casefold() in
             {key.casefold(),*(str(alias).casefold() for alias in row.get('aliases',[]))}]
    if len(matched)!=1:
        raise ValueError(f'未知或重复的记忆模块 {name!r}；可选：'+', '.join(entries))
    key=matched[0]
    row=entries[key]
    backend=row.get('backend','rems3')
    if backend not in ('rems3','inprocess'):
        raise ValueError(f'记忆模块 {key} 使用了尚未注册的适配器：{backend}')
    base=Path(registry['_base'])
    source=(base/row['source_root']).resolve() if row.get('source_root') else None
    storage=(base/row['data_dir']).resolve()
    if backend == "rems3" and not source and row.get("source_required"):
        raise ValueError(f"记忆模块 {key} 未移交本机代码，请核对版本并重新配置 source_root")
    if backend=='rems3' and (source is None or not (source/'src'/'rems'/'port.py').is_file()):
        raise ValueError(f'记忆模块 {key} 缺少 REMS 接口：{source}')
    # Reject accidental sharing between named modules; aliases belong to one row.
    for other,entry in entries.items():
        other_store=(base/entry['data_dir']).resolve()
        if other!=key and (other_store==storage or other_store in storage.parents or storage in other_store.parents):
            raise ValueError(f'记忆模块 {key} 与 {other} 共用了数据目录')
    settings=row.get('settings',{})
    all_keys={setting for entry in entries.values() for setting in entry.get('settings',{})}
    if any(not setting.startswith('REMS_') for setting in all_keys):
        raise ValueError('模块 settings 只接受 REMS_ 配置；JShi 通用凭据保留在 .env')
    seeds={_legacy_key(module,entry,base):(None if entry['bootstrap_cursor']=='current' else entry['bootstrap_cursor'])
           for module,entry in entries.items() if 'bootstrap_cursor' in entry}
    for seed in seeds.values():
        values=seed.values() if isinstance(seed,dict) else [seed]
        if any(v is not None and (type(v) is not int or v<0) for v in values):
            raise ValueError('bootstrap_cursor 必须是 current、非负整数或主体到序号的映射')
    for setting in all_keys | {'JSHI_REMS_SOURCE_ROOT','JSHI_REMS_DATA_DIR',
                              'JSHI_INPROCESS_MEMORY_DATA_DIR','REMS_RECENT_MEMORY__PATH'}:
        os.environ.pop(setting,None)
    for setting,value in settings.items():
        if setting == "REMS_RECENT_MEMORY__PATH" and row.get("paths_relative_to_registry"):
            value = str((base / value).resolve())
        os.environ[setting]=str(value).lower() if isinstance(value,bool) else str(value)
    os.environ['JSHI_MEMORY_MODULE']=key
    os.environ['JSHI_MEMORY_CURSOR_NAMESPACE']=_legacy_key(key,row,base)
    os.environ['JSHI_MEMORY_BACKEND']=backend
    if backend=='rems3':
        os.environ['JSHI_REMS_SOURCE_ROOT']=str(source)
        os.environ['JSHI_REMS_DATA_DIR']=str(storage)
    else:
        os.environ['JSHI_INPROCESS_MEMORY_DATA_DIR']=str(storage)
    os.environ['JSHI_MEMORY_CURSOR_SEEDS']=json.dumps(seeds)
    return {'name':key,'backend':backend,'source_root':str(source) if source else None,
            'data_dir':str(storage),'description':row.get('description','')}


def _store_path(root: Path, backend: str) -> Path:
    if backend == "rems3":
        return Path(os.getenv("JSHI_REMS_DATA_DIR") or root / "rems").resolve()
    return Path(os.getenv("JSHI_INPROCESS_MEMORY_DATA_DIR") or root).resolve()


def _legacy_key(module, entry, base):
    identity = [
        entry.get("backend", "rems3"),
        os.path.normcase(str((base / entry["data_dir"]).resolve())),
        os.path.normcase(str((base / entry["source_root"]).resolve())) if entry.get("source_root") else None,
    ]
    return module + ":" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]


def _validate_paths(root, purpose, *, allow_external=False, read_only_voice_models=False):
    """Verify effective paths after CLI, environment and registry selection."""
    from jshi.core.data_space import DataSpaceError, validate_root

    if purpose != "live":
        for key in ("JSHI_REMS_DATA_DIR", "JSHI_INPROCESS_MEMORY_DATA_DIR",
                    "JSHI_PI_HOME", "JSHI_VOICE_LOCAL_DIR", "REMS_LOG_DIR", "REMS_RECENT_MEMORY__PATH"):
            if key == "JSHI_VOICE_LOCAL_DIR" and read_only_voice_models:
                continue
            value = os.getenv(key)
            if value and not Path(value).resolve().is_relative_to(root):
                detail = str(Path(value).resolve() / "qdrant") if key == "JSHI_REMS_DATA_DIR" else value
                raise DataSpaceError(f"{key} 超出 {purpose} 范围：{detail}。本次启动已退出")
    for key, value in os.environ.items():
        if key in {"REMS_STORAGE", "REMS_QDRANT", "REMS_RECENT_MEMORY"} and value:
            raise DataSpaceError(f"请移除无法验证归属的存储配置 {key}")
        if key.startswith("REMS_") and value and key.endswith(("_PATH", "_DIR", "_URL", "_ROOT")):
            if key in {"REMS_RECENT_MEMORY__PATH", "REMS_LOG_DIR"}:
                if not Path(value).resolve().is_relative_to(root):
                    raise DataSpaceError(f"{key} 必须位于档案内")
            elif "STORAGE" in key or "QDRANT" in key or "RECENT_MEMORY" in key:
                raise DataSpaceError(f"请移除无法验证归属的存储配置 {key}")
    from .factory import memory_backend_name
    backend = memory_backend_name()
    if backend not in {"inprocess", "rems3"}:
        from .factory import UnknownMemoryBackendError
        raise UnknownMemoryBackendError(f"未知记忆后端：{backend}")
    storage = _store_path(root, backend)
    if not storage.is_relative_to(root):
        if purpose != "live" or root.is_relative_to(storage) or not allow_external:
            raise DataSpaceError(f"未登记的外置记忆：{storage}；请核对 --allow-external-memory")
        validate_root(storage, purpose, allow_existing=True)
        if any((storage / name).exists() for name in ("subject.sqlite3", "identities.json", "space_manifest.json")):
            raise DataSpaceError(f"外置记忆指向其他档案：{storage}")
    if storage == root and (backend == "rems3" or os.getenv("JSHI_INPROCESS_MEMORY_DATA_DIR")):
        raise DataSpaceError("独立记忆库必须使用专属子目录")
    return backend, storage


def _migrate_cursors(database, mapping):
    """Translate exact legacy identities in one transaction before ledger hydration."""
    if not database.is_file() or not mapping:
        return
    with closing(sqlite3.connect(database)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_ledger'").fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        for subject, raw in db.execute("SELECT subject_id,payload FROM experience_ledger"):
            payload = json.loads(raw)
            cursors = payload.get("memory_cursors", {})
            changed = False
            for old, new in mapping.items():
                if old in cursors:
                    if new in cursors and cursors[old] != cursors[new]:
                        raise ValueError("新旧记忆投递进度冲突，拒绝覆盖")
                    cursors[new] = cursors.pop(old)
                    changed = True
                elif new not in cursors and any(k.rsplit(":", 1)[0] == old.rsplit(":", 1)[0] for k in cursors):
                    raise ValueError("旧记忆库身份不能确认，请在原档登记映射后再移机")
            if changed:
                db.execute("UPDATE experience_ledger SET payload=? WHERE subject_id=?",
                           (json.dumps(payload, ensure_ascii=False), subject))


def _has_data(path):
    return path.is_dir() and any(p.is_file() and p.name != ".lock" for p in path.rglob("*"))


def _bind_storage(space, registry, backend, storage):
    """Bind every configured internal store before initializing any cursor."""
    from jshi.core.data_space import DataSpaceError, offline_lock, STORE_MARKER, write_manifest

    root = space.root
    stores = space.manifest["stores"]
    active = os.getenv("JSHI_MEMORY_MODULE") or "@default"
    selected = {active: (backend, storage)}
    base = Path(registry.get("_base", root))
    for key, item in registry["modules"].items():
        candidate = (base / item["data_dir"]).resolve()
        if key == "@default" or candidate == root:
            raise DataSpaceError("模块名称或记忆目录与内置记忆冲突")
        if candidate.is_relative_to(root):
            selected[key] = (item.get("backend", "rems3"), candidate)

    markers = {}
    initializations = []
    mapping = {}
    for key, (kind, path) in selected.items():
        if kind not in ("inprocess", "rems3"):
            raise DataSpaceError(f"未知记忆模块：{kind}")
        name = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
        if not path.is_relative_to(root):
            lease = offline_lock(path)
            lease.__enter__()
            space.on_close(lambda lock=lease: lock.__exit__(None, None, None))
        for other, value in stores.items():
            previous = root / value["path"]
            if (other != key and previous != root and path != root and
                    (previous.is_relative_to(path) or path.is_relative_to(previous))):
                raise DataSpaceError("多个模块不得绑定同一记忆库")
        marker = path / STORE_MARKER
        database = path / ("rems.db" if kind == "rems3" else
                           "subject.sqlite3" if path == root else "memory.sqlite3")
        record = stores.get(key)
        entry = registry["modules"].get(key, {})
        configured = entry.get("settings", {}).get("REMS_RECENT_MEMORY__PATH")
        if key == active:
            configured = os.getenv("REMS_RECENT_MEMORY__PATH")
        if configured:
            recent = ((base if entry.get("paths_relative_to_registry") else Path.cwd()) / configured).resolve()
            if kind != "rems3" or recent == path or not recent.is_relative_to(path) or not recent.is_relative_to(root):
                raise DataSpaceError("REMS_RECENT_MEMORY__PATH 必须位于对应的受管记忆库内")
            relative_recent = str(recent.relative_to(root))
            if record and record.get("recent_path", relative_recent) != relative_recent:
                raise DataSpaceError("记忆模块的近期库位置已改变")
        elif record and record.get("recent_path"):
            recent = root / record["recent_path"]
            if not recent.resolve().is_relative_to(path):
                raise DataSpaceError("近期记忆库不属于当前模块")
            if key == active:
                os.environ["REMS_RECENT_MEMORY__PATH"] = str(recent)
        if record:
            if (record["backend"], record["path"]) != (kind, name):
                raise DataSpaceError(f"记忆模块 {key} 的后端或路径已改变，请先核对库身份")
            if not marker.exists() or (record.get("initialized") and not database.is_file()):
                raise DataSpaceError(f"记忆模块 {key} 的原库缺失，禁止自动建立空库")
        else:
            if marker.exists():
                raise DataSpaceError("该记忆库已归属其他空间")
            storage_id = uuid4().hex
            record = dict(backend=kind, path=name, storage_id=storage_id, generation=1,
                          initialized=database.is_file(), cursor_namespace=f"{storage_id}:1")
        binding = dict(space_id=space.space_id, storage_id=record["storage_id"], generation=record["generation"])
        if marker.exists() and json.loads(marker.read_text(encoding="utf-8")) != binding:
            raise DataSpaceError("记忆库身份、代际或所属空间不符")
        if not marker.exists():
            markers[marker] = binding
        if configured:
            record["recent_path"] = relative_recent
        if record.get("recent_initialized") and not _has_data(root / record["recent_path"]):
            raise DataSpaceError("近期记忆库缺失，禁止自动建立空库")
        if record.get("qdrant_initialized") and not _has_data(path / "qdrant"):
            raise DataSpaceError("向量库缺失，禁止自动建立空库")
        stores[key] = record
        initializations.append((database, record))
        if key != "@default":
            mapping[_legacy_key(key, registry["modules"][key], base)] = record["cursor_namespace"]

    for marker, binding in markers.items():
        write_manifest(marker, binding)
    space.manifest["active_store"] = active
    space.save()
    space.record_store(active)

    def mark_initialized():
        changed = False
        for database, record in initializations:
            if database.is_file() and not record["initialized"]:
                record["initialized"] = changed = True
            if record.get("recent_path") and not record.get("recent_initialized") and _has_data(root / record["recent_path"]):
                record["recent_initialized"] = changed = True
            if record["backend"] == "rems3" and not record.get("qdrant_initialized") and _has_data(database.parent / "qdrant"):
                record["qdrant_initialized"] = changed = True
        if changed:
            space.save()

    space.on_close(mark_initialized)
    _migrate_cursors(root / "subject.sqlite3", mapping)
    seeds = json.loads(os.getenv("JSHI_MEMORY_CURSOR_SEEDS", "{}")) if active != "@default" else {}
    seeds = {mapping.get(key, key): value for key, value in seeds.items()}
    if active == "@default":
        seeds[stores[active]["cursor_namespace"]] = None
    for record in stores.values():
        if "verified_seed" in record:
            seeds[record["cursor_namespace"]] = record["verified_seed"]
    os.environ["JSHI_MEMORY_CURSOR_NAMESPACE"] = stores[active]["cursor_namespace"]
    os.environ["JSHI_MEMORY_CURSOR_SEEDS"] = json.dumps(seeds)


def _checked_db(path, tables):
    """Offline validation must not open a client or recover a pending transaction."""
    from jshi.core.data_space import DataSpaceError
    if (not path.is_file() or not path.stat().st_size
            or any(p.is_file() and p.stat().st_size for p in
                   (Path(str(path) + "-wal"), Path(str(path) + "-journal")))):
        raise DataSpaceError(f"数据库缺失、为空或未完成停写：{path}")
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        found = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not found.issuperset(tables) or db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise DataSpaceError(f"数据库结构或完整性校验失败：{path}")
    except BaseException:
        db.close()
        raise
    return closing(db)


def register_rebuilt_store(root, module, *, data_dir, seed, apply=False):
    """Bind a separately rebuilt database. Never edit either database or infer a seed."""
    from datetime import datetime, timezone
    from jshi.core.data_space import (DataSpaceError, MANIFEST, STORE_MARKER, _read, check_tree,
                                      offline_lock, write_manifest)
    from jshi.core.withdrawal import assert_usable
    from .factory import check_rems_storage_available

    root = Path(root).resolve(strict=True)
    if type(seed) is not int or seed < 0:
        raise DataSpaceError("需要明确核验过的非负接管序号")
    if not (root / MANIFEST).is_file():
        raise DataSpaceError("仅支持已经登记的独立档案")
    with offline_lock(root):
        check_tree(root)
        assert_usable(root)
        profile = _read(root)
        subject = profile["subject_id"]
        original = profile["stores"].get(module)
        if (Path(profile["root"]) != root or not subject or not original or not original["initialized"]
                or Path(original["path"]).is_absolute() or original["path"] == "."):
            raise DataSpaceError("需要已初始化的独立受管记忆库和明确主体")
        old = root / original["path"]
        storage_id, generation = original["storage_id"], original["generation"]
        expected = dict(space_id=profile["space_id"], storage_id=storage_id, generation=generation)
        if json.loads((old / STORE_MARKER).read_text(encoding="utf-8")) != expected:
            raise DataSpaceError("原记忆库标记不符")
        target = (root / data_dir).resolve()
        if (not target.is_dir() or not target.is_relative_to(root) or target == root
                or (target / "subject.sqlite3").exists() or (target / MANIFEST).exists()):
            raise DataSpaceError("新记忆库须位于当前档案内的独立目录")
        for entry in [*profile["stores"].values(), *profile.get("retired_stores", [])]:
            registered = root / entry["path"]
            if registered != root and (target.is_relative_to(registered) or registered.is_relative_to(target)):
                raise DataSpaceError("重建库与已登记目录重叠")
        rems = original["backend"] == "rems3"
        for path in (old, target):
            if rems:
                check_rems_storage_available(path)
            with _checked_db(path / ("rems.db" if rems else "memory.sqlite3"),
                             {"events"} if rems else {"histories", "activities"}):
                pass
        with _checked_db(root / "subject.sqlite3", {"experience_ledger", "experience_segments", "experience_ingest"}) as db:
            ledgers = db.execute("SELECT subject_id,payload FROM experience_ledger").fetchall()
            if len(ledgers) != 1 or ledgers[0][0] != subject:
                raise DataSpaceError("需要单一主体的明确历史进度")
            current = json.loads(ledgers[0][1])["memory_cursors"].get(original["cursor_namespace"])
            if type(current) is not int or seed > current:
                raise DataSpaceError("接管位置超过可验证的原库进度")
            count, head = db.execute("""SELECT count(*),coalesce(max(sequence),?)
                FROM experience_segments WHERE subject_id=? AND sequence>?""", (seed, subject, seed)).fetchone()
            if count != head - seed or head < current:
                raise DataSpaceError("经历序号不连续，不能安全补齐")
            from jshi.experienceledger.sqlite import unsettled_ingests
            if unsettled_ingests(db):
                raise DataSpaceError("当前存在未完成投递，拒绝切换")
        generation += 1
        marker = target / STORE_MARKER
        expected["generation"] = generation
        if marker.exists() and json.loads(marker.read_text(encoding="utf-8")) != expected:
            raise DataSpaceError("新库已有其他归属")
        updated = dict(original, path=str(target.relative_to(root)), generation=generation,
                       cursor_namespace=f"{storage_id}:{generation}", verified_seed=seed)
        if original.get("recent_path"):
            recent = target / (root / original["recent_path"]).relative_to(old)
            if not _has_data(recent):
                raise DataSpaceError("重建库缺少对应的近期记忆")
            updated["recent_path"] = str(recent.relative_to(root))
        if original.get("qdrant_initialized") and not _has_data(target / "qdrant"):
            raise DataSpaceError("重建库缺少对应的向量数据")
        if apply:
            profile.setdefault("retired_stores", []).append(dict(original, module=module,
                retired_at=datetime.now(timezone.utc).isoformat()))
            profile["stores"][module] = updated
            write_manifest(marker, expected)
            write_manifest(root / MANIFEST, profile)
        return dict(preview=not apply, module=module, generation=generation, path=updated["path"],
                    seed=seed, original_cursor=current, configure_data_dir=str(target))


def assert_memory_writable(root):
    """Recheck the selected backend after setup, including late environment changes."""
    from jshi.core.data_space import context_for, DataSpaceError
    root = Path(root).resolve()
    context = context_for(root)
    if context:
        active = os.getenv("JSHI_MEMORY_MODULE") or "@default"
        record = context.manifest["stores"].get(active)
        backend, storage = _validate_paths(root, context.run_purpose, allow_external=True)
        if (root != context.root or not record or backend != record["backend"]
                or storage != (root / record["path"])
                or record["cursor_namespace"] != os.getenv("JSHI_MEMORY_CURSOR_NAMESPACE")
                or active != context.manifest.get("active_store")):
            raise DataSpaceError("记忆目标与当前已验证空间不符")
        return context
    if (root / "space_manifest.json").exists():
        raise DataSpaceError("打开已登记档案的记忆库前必须先取得运行锁")
    if os.getenv("JSHI_RUN_PURPOSE") != "live":
        _validate_paths(root, "test")
    return None


def open_runtime_space(root, *, purpose, entrypoint, subject_id="", module=None,
                       registry_path=None, allow_legacy=False, allow_external=False,
                       expected_space_id=None):
    """Select a profile without opening storage, validate, then bind memory identity."""
    from jshi.core.data_space import DataSpaceError, prepare_space, validate_root

    root = validate_root(root, purpose, allow_existing=True)
    if purpose != "live":
        _validate_paths(root, purpose)
    if registry_path and not Path(registry_path).is_file():
        raise DataSpaceError("显式指定的记忆模块配置文件不存在")
    registry = read_modules(root, registry_path)
    if purpose != "live" and registry["modules"]:
        base = Path(registry["_base"])
        for name, entry in registry["modules"].items():
            if not (base / entry["data_dir"]).resolve().is_relative_to(root):
                raise DataSpaceError(f"模块 {name} 指向空间外的记忆目录")
    def managed(key):
        return key.startswith(("JSHI_MEMORY_", "JSHI_REMS_", "JSHI_INPROCESS_", "REMS_"))
    previous = {k: v for k, v in os.environ.items() if managed(k)}

    def restore():
        for key in list(os.environ):
            if managed(key):
                os.environ.pop(key)
        os.environ.update(previous)

    try:
        selected = select_module(module, root, registry_path)
        if not selected:
            from jshi.core.data_space import _read, MANIFEST
            if (root / MANIFEST).is_file():
                profile = _read(root)
                if profile.get("active_store") not in (None, "@default"):
                    raise DataSpaceError("需要明确指定已登记的记忆模块，不能自动切换到内置空库")
                previous_store = profile["stores"].get("@default")
                if previous_store:
                    os.environ.setdefault("JSHI_MEMORY_BACKEND", previous_store["backend"])
                    if previous_store["path"] != ".":
                        variable = ("JSHI_REMS_DATA_DIR" if previous_store["backend"] == "rems3"
                                    else "JSHI_INPROCESS_MEMORY_DATA_DIR")
                        os.environ.setdefault(variable, str(root / previous_store["path"]))
        backend, storage = _validate_paths(root, purpose, allow_external=allow_external)
        space = prepare_space(root, run_purpose=purpose, entrypoint=entrypoint, subject_id=subject_id,
                              allow_legacy=allow_legacy, expected_space_id=expected_space_id)
    except BaseException:
        restore()
        raise
    space.on_close(restore)
    try:
        if backend == "rems3":
            from .factory import check_rems_storage_available
            check_rems_storage_available(storage)
            os.environ.setdefault("REMS_LOG_DIR", str(root / "logs"))
        acquire_module_runtime(root)
        _bind_storage(space, registry, backend, storage)
        return space
    except BaseException:
        space.close(failed=True)
        raise


def _portable_settings(settings, key, removed):
    """Only portable scalar policy. Machine paths, arbitrary text and credentials stay behind."""
    import re
    from jshi.core.data_space import DataSpaceError
    result = {}
    for name, value in settings.items():
        if not name.startswith("REMS_"):
            raise DataSpaceError("仅支持 REMS 配置")
        if name == "REMS_RECENT_MEMORY__PATH":
            continue
        if re.search(r"(?:API_KEY|PASSWORD|SECRET|TOKEN|CREDENTIAL|DEVICE|AUTH|ENDPOINT|LOG_DIR)", name):
            removed.append(f"{key}.local_settings")
        elif name.startswith(("REMS_STORAGE", "REMS_QDRANT")) or name.endswith(("_PATH", "_ROOT", "_URL", "_DIR")):
            raise DataSpaceError(f"模块 {key} 含未登记的外置路径配置，不能移植")
        elif name == "REMS_RECALL_EVENT_INDEX_LEVEL" and value in ("L0", "L1", "L2"):
            result[name] = value
        elif (name.startswith(("REMS_RECENT_MEMORY__", "REMS_MEMORY_REFINEMENT__", "REMS_RECALL_",
                               "REMS_EMBEDDING__", "REMS_EVENT_", "REMS_PORTRAIT_"))
              and (type(value) in (bool, int, float) or
                   (isinstance(value, str) and re.fullmatch(r"true|false|\d+(?:\.\d+)?", value.lower())))):
            result[name] = value
        else:
            raise DataSpaceError(f"模块 {key} 有未核验的本机专用设置，请先从注册表移出")
    return result


def portable_config(source, stage, manifest):
    """Verify a staged copy, writing only a sanitized, relocatable module registry.

    Source is an original path label for path mapping. Never open a database or
    read a credential file at that location during restoration.
    """
    import re
    from jshi.core.data_space import DataSpaceError, STORE_MARKER, write_manifest

    source, stage = Path(source), Path(stage).resolve()
    if source == stage:
        raise DataSpaceError("只能整理独立副本的配置")
    registry = read_modules(stage)
    target = stage / "memory-modules.json"
    entries = registry["modules"]
    stores = manifest["stores"]
    if set(entries) != set(stores).difference({"@default"}):
        raise DataSpaceError("模块注册表与已登记记忆库不全一致，请先在原档核验外置配置")
    removed, rows = [], {}
    for key, record in stores.items():
        relative = Path(record["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise DataSpaceError("外置库不在快照中")
        path = stage / relative
        if not (path / STORE_MARKER).is_file() or not path.resolve().is_relative_to(stage):
            raise DataSpaceError("移植副本缺少库标记或数据目录")
        rems = record["backend"] == "rems3"
        database = path / ("rems.db" if rems else "subject.sqlite3" if path == stage else "memory.sqlite3")
        if record["initialized"] and (not database.is_file() or not database.stat().st_size):
            raise DataSpaceError(f"移植副本缺少已初始化的数据：{key}")
        if record.get("qdrant_initialized") and not _has_data(path / "qdrant"):
            raise DataSpaceError("移植副本缺少向量库")
        entry = entries.get(key, {})
        settings = entry.get("settings", {})
        recent = record.get("recent_path")
        configured = settings.get("REMS_RECENT_MEMORY__PATH")
        if configured:
            candidate = Path(configured)
            if candidate.is_absolute():
                if not candidate.is_relative_to(source):
                    raise DataSpaceError("近期记忆位于原档外，不能直接移植")
                candidate = candidate.relative_to(source)
            if recent and Path(recent) != candidate:
                raise DataSpaceError("近期记忆位置与清单不符")
            recent = str(candidate)
        if recent:
            location = (stage / recent).resolve()
            if not location.is_relative_to(path) or location == path or not _has_data(location):
                raise DataSpaceError("近期记忆目录缺件或不属于已登记的独立库")
        elif (record["initialized"] and str(settings.get("REMS_RECENT_MEMORY__ENABLED", "")).lower()
              in {"true", "1", "yes"}):
            raise DataSpaceError("近期记忆已启用但位置未核验，请在原档确认后再移植")
        if key == "@default":
            continue
        if ((source / entry["data_dir"]) != source / relative
                or entry.get("backend", "rems3") != record["backend"]):
            raise DataSpaceError(f"模块 {key} 的代码配置和已登记的存储位置不一致")
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list) or not all(re.fullmatch(r"[\w.-]{1,80}", name) for name in [key, *aliases]):
            raise DataSpaceError("模块名或别名不可移植")
        clean = _portable_settings(settings, key, removed)
        row = dict(backend=record["backend"], data_dir=relative.as_posix(), settings=clean, aliases=aliases)
        if rems:
            removed.append(f"{key}.source_root")
            row["source_required"] = True
        if recent:
            clean["REMS_RECENT_MEMORY__PATH"] = Path(recent).as_posix()
            row["paths_relative_to_registry"] = True
        if "bootstrap_cursor" in entry:
            seed = entry["bootstrap_cursor"]
            if isinstance(seed, dict):
                seed = seed.get(manifest["subject_id"], 0)
            if seed != "current" and (type(seed) is not int or seed < 0):
                raise DataSpaceError("无法移植无效的初始化进度")
            row["bootstrap_cursor"] = seed
        rows[key] = row
    if target.exists():
        active = manifest.get("active_store")
        default = active if active in rows else None
        write_manifest(target, dict(default=default, modules=rows))
    return sorted(set(removed))
