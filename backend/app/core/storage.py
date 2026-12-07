"""持久化数据目录选择并在后端空闲时复制业务数据。"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path


POINTER_NAME = "data-location.json"
INSTALL_CHOICE_NAME = "data-location-choice.txt"
_DB_NAME = "dramatear.db"
_EXCLUDED = {POINTER_NAME, INSTALL_CHOICE_NAME, "backend.lock", "backend.lock.guard", _DB_NAME,
             f"{_DB_NAME}-wal", f"{_DB_NAME}-shm", f"{_DB_NAME}-journal"}


def _install_choice_paths(bootstrap: Path) -> list[Path]:
    # 安装器会同时写 bootstrap 与安装目录；frozen sidecar 的 exe 目录就是安装目录。
    paths = [bootstrap / INSTALL_CHOICE_NAME]
    executable_choice = Path(sys.executable).parent / INSTALL_CHOICE_NAME
    if executable_choice != paths[0]:
        paths.append(executable_choice)
    return paths


def _clear_install_choices(bootstrap: Path) -> None:
    for path in _install_choice_paths(bootstrap):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            # 安装目录可能不允许用户态进程删除；残留内容与本次 active 相同，不应阻断启动。
            print(f"[storage] 无法删除安装器选择文件 {path}: {exc}", flush=True)


def storage_state(bootstrap: Path) -> dict:
    result: dict
    try:
        raw = (bootstrap / POINTER_NAME).read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # NSIS 安装器的 Unicode 页面以 UTF-16LE 写入，需兼容中文路径。
            text = raw.decode("utf-16")
        state = json.loads(text)
        active = Path(state["active_path"])
        pending = state.get("pending_path")
        if pending is not None and not Path(pending).is_absolute():
            raise ValueError("待迁移目录必须是绝对路径")
        if not active.is_absolute():
            raise ValueError("活动数据目录必须是绝对路径")
        result = {key: state.get(key) for key in ("active_path", "pending_path", "error")}
    except FileNotFoundError:
        result = {"active_path": str(bootstrap), "pending_path": None, "error": None}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"active_path": str(bootstrap), "pending_path": None, "error": f"无法读取数据目录设置：{exc}"}
    choice_path = next(
        (path for path in _install_choice_paths(bootstrap) if path.is_file()), None
    )
    try:
        if choice_path is not None:
            target = Path(choice_path.read_text(encoding="utf-16").strip())
            if not target.is_absolute():
                raise ValueError("安装器选择的数据目录必须是绝对路径")
            if target.resolve() != Path(result["active_path"]).resolve():
                result["pending_path"] = str(target)
    except (OSError, ValueError) as exc:
        result["error"] = f"无法读取安装器数据目录选择：{exc}"
    return result


def _write_state(bootstrap: Path, state: dict) -> None:
    bootstrap.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=bootstrap, prefix=".data-location-", encoding="utf-8", delete=False,
    ) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(bootstrap / POINTER_NAME)
        finally:
            tmp.unlink(missing_ok=True)


def _validate_target(bootstrap: Path, source: Path, target: Path) -> None:
    if not target.is_absolute():
        raise ValueError("请选择绝对路径")
    if any(target == base or target.is_relative_to(base) or base.is_relative_to(target)
           for base in (bootstrap, source)):
        raise ValueError("目标目录不能与当前目录或启动目录重叠")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("请选择空目录")


def schedule_storage(bootstrap: Path, active: Path, raw_path: str) -> dict:
    target = Path(raw_path.strip()).expanduser()
    if not target.is_absolute():
        raise ValueError("请选择绝对路径")
    target = target.resolve()
    if target != active:
        _validate_target(bootstrap, active, target)
    state = {"active_path": str(active), "pending_path": str(target) if target != active else None, "error": None}
    _write_state(bootstrap, state)
    return state


def _copy_database(source: Path, staging: Path, target: Path) -> None:
    old_db = source / _DB_NAME
    if not old_db.is_file():
        return
    # 必须用普通连接：只读连接在 Windows 上可能读不到 WAL 中尚未 checkpoint 的已提交行，
    # 备份会丢数据；普通连接会正常合并 WAL 内容。
    with closing(sqlite3.connect(str(old_db))) as old:
        with closing(sqlite3.connect(staging / _DB_NAME)) as new:
            old.backup(new)
            table = new.execute("PRAGMA table_info(videos)").fetchall()
            columns = {name for _, name, *_ in table}
            for column in ("file_path", "original_path"):
                if column not in columns:
                    continue
                rows = new.execute(f"SELECT id, {column} FROM videos WHERE {column} != ''")
                for video_id, path in rows.fetchall():
                    previous = Path(path)
                    if previous.is_absolute() and previous.is_relative_to(source):
                        relocated = target / previous.relative_to(source)
                        new.execute(f"UPDATE videos SET {column} = ? WHERE id = ?", (str(relocated), video_id))
            new.commit()


def migrate_pending_storage(
    bootstrap: Path, lock_directory: Callable[[Path], int],
) -> tuple[Path, list[int]]:
    state = storage_state(bootstrap)
    source = Path(state["active_path"]).resolve()
    print(
        f"[storage] migrate start: active_path={source} "
        f"pending_path={state['pending_path']} error={state['error']}",
        flush=True,
    )
    if source != bootstrap and not (source / _DB_NAME).is_file():
        message = (
            f"当前数据目录不可用或数据库缺失：{source}。请重新连接设备或恢复原目录后启动。"
        )
        print(f"[storage] migrate failed: {message}", flush=True)
        raise RuntimeError(message)
    source_lock = lock_directory(source)
    active_locks = [source_lock]
    pending = state["pending_path"]
    if not pending:
        _clear_install_choices(bootstrap)
        print(f"[storage] no pending migration; active_path={source}", flush=True)
        return source, active_locks

    target_lock = None
    try:
        target = Path(pending).resolve()
        _validate_target(bootstrap, source, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target_lock = lock_directory(target)
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".dramatear-move-") as temp:
            staging = Path(temp) / "data"
            shutil.copytree(
                source, staging, symlinks=True,
                ignore=lambda path, names: (
                    _EXCLUDED.intersection(names) | {name for name in names if name.startswith(("backend.lock.", ".data-location-"))}
                ) if Path(path) == source else (),
            )
            _copy_database(source, staging, target)
            if target.exists():
                target.rmdir()
            # 同卷发布目录；目标若在复制期间有新文件，rmdir 会拒绝，原址仍可使用。
            staging.rename(target)
        _write_state(bootstrap, {"active_path": str(target), "pending_path": None, "error": None})
        _clear_install_choices(bootstrap)
        print(f"[storage] migrated to {target}", flush=True)
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        if target_lock is not None:
            os.close(target_lock)
        _write_state(bootstrap, {**state, "pending_path": None, "error": f"迁移失败：{exc}"})
        print(f"[storage] migration failed: {exc}", flush=True)
        return source, active_locks
    active_locks.append(target_lock)
    return target, active_locks
