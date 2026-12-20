"""Validate a writable data space before opening any business database."""
from __future__ import annotations

import atexit
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
from uuid import uuid4

from jshi import __version__

PURPOSES = ("live", "trial", "test", "replay", "benchmark")
MANIFEST = "space_manifest.json"
STORE_MARKER = ".jshi-store.json"
LOCK = ".jshi-run.lock"
_active: dict[Path, DataSpace] = {}
_guard = threading.RLock()
# Only pytest's own newly allocated temporary root can contain prebuilt fixtures.
_fixture_root: Path | None = None


class DataSpaceError(ValueError):
    pass


def default_root() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "JShi" / "profiles" / "default"


def _now():
    return datetime.now(timezone.utc).isoformat()


def write_manifest(path: Path, value: dict) -> None:
    """Replace atomically; a torn update must never look like a fresh space."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def check_tree(root: Path, *, benchmark_children=False) -> None:
    """Detect linked files, redirected subtrees and other spaces before a write."""
    def fail(exc):
        raise exc

    for folder, dirs, files in os.walk(root, onerror=fail):
        directory = Path(folder)
        if (directory != root and MANIFEST in files and
                not (benchmark_children and _read(directory)["run_purpose"] == "benchmark")):
            raise DataSpaceError(f"数据目录包含其他运行空间：{directory}")
        for name in (*dirs, *files):
            path = directory / name
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or (not stat.S_ISDIR(info.st_mode) and
                        (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1))):
                raise DataSpaceError(f"拒绝共用文件、链接或特殊文件：{path}")


def validate_root(path: Path, run_purpose: str, *, allow_existing=False, benchmark_children=False) -> Path:
    if run_purpose not in PURPOSES:
        raise DataSpaceError(f"未知运行用途：{run_purpose}")
    path = Path(path).expanduser().absolute()
    if run_purpose != "live" and any(
        part.casefold() == ".jshi" or part.casefold().startswith(".jshi-") for part in path.parts
    ):
        raise DataSpaceError(f"{run_purpose} 禁止写入 .jshi 等正式目录：{path}")
    root = path.resolve()
    if (root == Path(root.anchor) or root == Path.home().resolve() or path.is_symlink()
            or root.exists() and not root.is_dir()):
        raise DataSpaceError(f"无效数据目录或符号链接：{path}")
    if run_purpose != "live" and any(
        part.casefold() == ".jshi" or part.casefold().startswith(".jshi-") for part in root.parts
    ):
        raise DataSpaceError(f"{run_purpose} 禁止写入正式目录：{root}")
    for parent in root.parents:
        if any((parent / name).exists() for name in (MANIFEST, STORE_MARKER, "subject.sqlite3", "identities.json", "rems.db")):
            raise DataSpaceError(f"数据目录位于其他档案或记忆库中：{parent}")
    if root.exists():
        if (root / MANIFEST).is_file():
            if (root / MANIFEST).is_symlink():
                raise DataSpaceError("空间清单不可为符号链接")
            manifest = _read(root)
            if Path(manifest["root"]) != root or manifest["run_purpose"] != run_purpose:
                raise DataSpaceError(f"数据空间位置或用途不符：{root}，要求 {run_purpose}")
        if not (root / MANIFEST).exists() and not allow_existing:
            if any(item.name not in {LOCK, "memory-modules.json", ".DS_Store"} for item in root.iterdir()):
                hint = "。旧档请先核对路径，显式指定 --data-dir 登记" if run_purpose == "live" else ""
                raise DataSpaceError(f"拒绝使用没有清单的非空数据目录：{root}{hint}")
        check_tree(root, benchmark_children=benchmark_children and run_purpose == "benchmark")
    return root


@contextmanager
def offline_lock(root: Path):
    """An exclusive nonblocking profile lease. Never unlink a held lock file."""
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / LOCK
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise DataSpaceError(f"拒绝使用异常锁文件：{path}")
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DataSpaceError(f"档案正在使用或无法加锁：{root}") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read(root):
    try:
        manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
        if (manifest["schema_version"] != 1 or manifest["run_purpose"] not in PURPOSES
                or not isinstance(manifest["stores"], dict) or not manifest["space_id"]
                or not Path(manifest["root"]).is_absolute()):
            raise ValueError()
        for key, store in manifest["stores"].items():
            if (not store["storage_id"] or store["generation"] < 1 or not store["path"]
                    or store["cursor_namespace"] != f"{store['storage_id']}:{store['generation']}"
                    or ".." in Path(store["path"]).parts):
                raise ValueError(key)
        return manifest
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise DataSpaceError(f"空间清单损坏或版本不支持：{root / MANIFEST}") from exc


def relocate_space(root: Path, *, trial=False, destination=None, fork_benchmark=False) -> dict:
    """Only for an offline, independently copied snapshot, before installation."""
    root = Path(root).resolve()
    manifest = _read(root)
    target = Path(destination or root).resolve()
    if fork_benchmark and manifest["run_purpose"] != "benchmark":
        raise DataSpaceError("只能复制基准运行到独立测评空间")
    if (trial or fork_benchmark) and target == Path(manifest["root"]):
        raise DataSpaceError("试用副本不得覆盖原档")
    if trial or fork_benchmark:
        manifest.update(source_space_id=manifest["space_id"], space_id=uuid4().hex,
                        created_at=_now(), run_purpose="trial" if trial else "benchmark")
    for store in manifest["stores"].values():
        relative = Path(store["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise DataSpaceError("外置记忆尚未纳入快照，不能直接恢复或试用")
        marker = root / relative / STORE_MARKER
        if marker.is_file() and (trial or fork_benchmark):
            write_manifest(marker, dict(space_id=manifest["space_id"], storage_id=store["storage_id"],
                                        generation=store["generation"]))
    manifest["root"] = str(target)
    write_manifest(root / MANIFEST, manifest)
    return manifest


def _configuration(root, purpose):
    keys = ("JSHI_MEMORY_BACKEND", "JSHI_MEMORY_MODULE", "JSHI_MODEL_NAME", "JSHI_TOOL_ENGINE",
            "JSHI_VISION_ENABLED", "JSHI_DIAGNOSTICS")
    digest = hashlib.sha256(json.dumps([purpose, *(os.getenv(key) for key in keys)]).encode())
    for name in ("memory-modules.json", "param_overlay.json", "skills.json", "decision_settings.local.json"):
        path = root / name
        if path.is_file():
            digest.update(name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:20]


def context_for(path=None) -> DataSpace | None:
    """Look up a verified context. Never discover or create one from disk here."""
    with _guard:
        if path is None:
            return next(iter(_active.values())) if len(_active) == 1 else None
        if not _active:
            return None
        absolute = Path(path).absolute()
        for root, space in _active.items():
            if absolute.is_relative_to(root):
                space.assert_writable(absolute)
                return space
        resolved = absolute.resolve()
        return next((space for root, space in _active.items() if resolved.is_relative_to(root)), None)

@dataclass
class DataSpace:
    root: Path
    space_id: str
    run_id: str
    run_purpose: str
    subject_id: str
    entrypoint: str
    code_version: str
    config_version: str
    manifest: dict
    _run: dict
    _lease: ExitStack = field(repr=False)
    _resources: ExitStack = field(default_factory=ExitStack, repr=False)

    @property
    def run_path(self):
        return self.root / "runs" / self.run_id / "run_manifest.json"

    def assert_writable(self, path) -> Path:
        target = Path(path).resolve()
        if _active.get(self.root) is not self:
            raise DataSpaceError("运行已结束或已切换空间，拒绝迟到写入")
        if not target.is_relative_to(self.root) or (
            target.is_file() and target.stat().st_nlink > 1
        ):
            raise DataSpaceError(f"写入位置超出当前数据空间：{target}")
        return target

    def save(self):
        write_manifest(self.assert_writable(self.root / MANIFEST), self.manifest)

    def record_store(self, module):
        record = self.manifest["stores"][module]
        self._run["memory_store"] = dict(module=module, storage_id=record["storage_id"],
                                         generation=record["generation"])
        write_manifest(self.assert_writable(self.run_path), self._run)

    def on_close(self, callback):
        self._resources.callback(callback)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close(failed=exc_type is not None)

    def close(self, *, failed=False):
        if _active.get(self.root) is not self:
            return
        try:
            try:
                self._resources.close()
            except BaseException:
                failed = True
                raise
            finally:
                from .diagnostics import flush_diagnostics
                flush_diagnostics(self.root, close=True)
                self._run.update(ended_at=_now(), status="failed" if failed else "completed")
                write_manifest(self.assert_writable(self.run_path), self._run)
        finally:
            with _guard:
                _active.pop(self.root, None)
                self._lease.close()
                atexit.unregister(self.close)


def prepare_space(root: Path, *, run_purpose="live", entrypoint="runtime", subject_id="",
                  allow_legacy=False, expected_space_id=None, owner_id="") -> DataSpace:
    """Lease and validate one space, registering callbacks until close()."""
    from .withdrawal import assert_usable

    fixture = (run_purpose == "test" and _fixture_root is not None
               and Path(root).resolve().parent == _fixture_root)
    root = validate_root(root, run_purpose, allow_existing=fixture or (allow_legacy and run_purpose == "live"))
    with _guard, ExitStack() as lease:
        if any(root.is_relative_to(other) or other.is_relative_to(root) for other in _active):
            raise DataSpaceError(f"档案正在使用：{root}")
        lease.enter_context(offline_lock(root))
        assert_usable(root)
        if (root / MANIFEST).exists():
            manifest = _read(root)
            if Path(manifest["root"]) != root or manifest["run_purpose"] != run_purpose:
                raise DataSpaceError(f"数据空间位置或用途不符：{root}，要求 {run_purpose}")
            if owner_id and owner_id != manifest.get("owner_id"):
                raise DataSpaceError("档案所属用户不符")
        else:
            if expected_space_id is not None:
                raise DataSpaceError("续跑缺少空间清单")
            legacy = any((root / name).exists() for name in ("subject.sqlite3", "identities.json", "rems"))
            manifest = dict(schema_version=1, space_id=uuid4().hex, run_purpose=run_purpose,
                            owner_id=owner_id or uuid4().hex, subject_id="", created_at=_now(),
                            root=str(root), stores={}, legacy_origin="unknown" if legacy else None)
        if expected_space_id is not None and manifest["space_id"] != expected_space_id:
            raise DataSpaceError("续跑空间与原运行不符")
        identities = root / "identities.json"
        if identities.is_file():
            ids = {item["subject_id"] for item in json.loads(identities.read_text(encoding="utf-8"))}
            if len(ids) > 1:
                raise DataSpaceError(
                    f"旧档包含多个主体（identities.json 有 {len(ids)} 个不同的主体编号），不能自动认领。"
                    f'请停写后先运行 python -m jshi.data audit "{root}" 盘点，'
                    "备份并按主体核对、分离资料后再启动。仅切换主体或删除身份不能分离资料。"
                )
            if ids:
                existing = next(iter(ids))
                if manifest["subject_id"] and existing != manifest["subject_id"]:
                    raise DataSpaceError("主体与原空间不符")
                manifest["subject_id"] = existing
        if subject_id and manifest["subject_id"] and subject_id != manifest["subject_id"]:
            raise DataSpaceError(f"主体 {subject_id} 与档案主体 {manifest['subject_id']} 不符")
        manifest["subject_id"] = subject_id or manifest["subject_id"]
        run = dict(schema_version=1, run_id=uuid4().hex, space_id=manifest["space_id"],
                   subject_id=manifest["subject_id"], run_purpose=run_purpose, entrypoint=entrypoint,
                   started_at=_now(), ended_at=None, status="running",
                   code_version=os.getenv("JSHI_CODE_VERSION") or __version__,
                   config_version=_configuration(root, run_purpose),
                   sampling_policy=os.getenv("JSHI_DIAGNOSTICS", "full"))
        space = DataSpace(root, run["space_id"], run["run_id"], run_purpose, run["subject_id"],
                          entrypoint, run["code_version"], run["config_version"], manifest, run, lease)
        write_manifest(root / MANIFEST, manifest)
        write_manifest(space.run_path, run)
        space._lease = lease.pop_all()
        _active[root] = space
        atexit.register(space.close)
        return space
