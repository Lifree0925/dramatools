"""持久化数据目录选择并在后端空闲时复制业务数据。"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

POINTER_NAME = "data-location.json"
INSTALL_CHOICE_NAME = "data-location-choice.txt"
_DB_NAME = "dramatools.db"
_LEGACY_DB_NAME = "dramatear.db"
_EXCLUDED = {POINTER_NAME, INSTALL_CHOICE_NAME, "backend.lock", "backend.lock.guard", _DB_NAME,
             f"{_DB_NAME}-wal", f"{_DB_NAME}-shm", f"{_DB_NAME}-journal"}


def _pointer_path(bootstrap: Path) -> Path:
    # Windows 卸载器清理 bootstrap（%APPDATA%\com.dramatools.desktop）时会连指针一并删除，
    # 放到同级独立目录后，用户选择的数据位置才能跨安装/卸载存活。
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(bootstrap))) / "DramaTools" / POINTER_NAME
    return bootstrap / POINTER_NAME


def migrate_legacy_db_file(data_dir: Path) -> None:
    """产品改名后数据库文件名变化；旧库不迁移会被当成全新空库。"""
    new_db = data_dir / _DB_NAME
    if new_db.exists() or not (data_dir / _LEGACY_DB_NAME).is_file():
        return
    for suffix in ("", "-wal", "-shm", "-journal"):
        source = data_dir / f"{_LEGACY_DB_NAME}{suffix}"
        target = data_dir / f"{_DB_NAME}{suffix}"
        if not source.exists():
            continue
        try:
            source.rename(target)
        except Exception as exc:  # noqa: BLE001 迁移失败只告警，启动流程仍按新库名继续

            print(f"[storage] 旧数据库文件迁移失败 {source} -> {target}: {exc}", flush=True)


def _read_pointer(path: Path) -> dict:
    raw = path.read_bytes()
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
    return {key: state.get(key) for key in ("active_path", "pending_path", "error")}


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
    pointer = _pointer_path(bootstrap)
    legacy_pointer = bootstrap / POINTER_NAME
    try:
        result = _read_pointer(pointer)
    except FileNotFoundError:
        if legacy_pointer != pointer and legacy_pointer.is_file():
            # 旧版本的指针留在 bootstrap 里，读到后迁移到稳定路径；
            # 否则下次卸载清空应用数据时用户的数据位置选择会再次丢失。
            try:
                result = _read_pointer(legacy_pointer)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                return {"active_path": str(bootstrap), "pending_path": None, "error": f"无法读取数据目录设置：{exc}"}
            # 迁移失败不影响本次启动，旧指针仍在，下次启动可再试。
            with suppress(OSError):
                _write_state(bootstrap, result)
        else:
            result = {"active_path": str(bootstrap), "pending_path": None, "error": None}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"active_path": str(bootstrap), "pending_path": None, "error": f"无法读取数据目录设置：{exc}"}
    choice_path = next(
        (path for path in _install_choice_paths(bootstrap) if path.is_file()), None
    )
    if choice_path is not None:
        target: Path | None = None
        try:
            target = Path(choice_path.read_text(encoding="utf-16").strip())
        except (OSError, ValueError) as exc:
            result["error"] = f"无法读取安装器数据目录选择：{exc}"
        if target is not None:
            if not target.is_absolute():
                result["error"] = "安装器选择的数据目录必须是绝对路径"
            elif target.resolve() != Path(result["active_path"]).resolve():
                result["pending_path"] = str(target)
    return result


def _write_state(bootstrap: Path, state: dict) -> None:
    pointer = _pointer_path(bootstrap)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    # 临时文件必须与目标同目录，rename 才是原子操作；卸载清理也覆盖不到稳定目录。
    with tempfile.NamedTemporaryFile(
        mode="w", dir=pointer.parent, prefix=".data-location-", encoding="utf-8", delete=False,
    ) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(pointer)
        finally:
            tmp.unlink(missing_ok=True)
    # NSIS 安装器读取的纯文本副本：UTF-16LE 与安装器写入选择文件的编码一致，
    # 覆盖安装时数据位置页据此预填用户当前使用的目录。
    # 副本只服务于安装器预填，写入失败不应影响指针与启动。
    active_txt = pointer.with_name("active-path.txt")
    tmp_txt = active_txt.with_name(active_txt.name + ".tmp")
    try:
        tmp_txt.write_text(f'{state.get("active_path") or ""}\n', encoding="utf-16")
        os.replace(tmp_txt, active_txt)
    except OSError:
        pass


def _validate_target(bootstrap: Path, source: Path, target: Path) -> None:
    if not target.is_absolute():
        raise ValueError("请选择绝对路径")
    if any(target == base or target.is_relative_to(base) or base.is_relative_to(target)
           for base in (bootstrap, source)):
        raise ValueError("目标目录不能与当前目录或启动目录重叠")
    if target.exists() and not target.is_dir():
        raise ValueError("请选择空目录")
    if target.is_dir() and any(target.iterdir()) and not (target / _DB_NAME).is_file():
        # 已含 DramaTools 数据库说明是用户的旧数据目录，允许接管；
        # 其它非空目录仍拒绝，避免误选普通文件夹后把业务文件混进去。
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
    with (
        closing(sqlite3.connect(str(old_db))) as old,
        closing(sqlite3.connect(staging / _DB_NAME)) as new,
    ):
        old.backup(new)
        table = new.execute("PRAGMA table_info(videos)").fetchall()
        columns = {name for _, name, *_ in table}
        for column in ("file_path", "original_path"):
            if column not in columns:
                continue
            # 列名来自上方固定白名单，拼接安全
            rows = new.execute(f"SELECT id, {column} FROM videos WHERE {column} != ''")  # noqa: S608
            for video_id, path in rows.fetchall():
                previous = Path(path)
                if previous.is_absolute() and previous.is_relative_to(source):
                    relocated = target / previous.relative_to(source)
                    new.execute(f"UPDATE videos SET {column} = ? WHERE id = ?", (str(relocated), video_id))  # noqa: S608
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
        # 无迁移也要在稳定路径留档：指针只在迁移/变更时写入的话，一直使用默认
        # 目录的用户卸载清理应用数据后，数据位置选择将无从找回。
        if state.get("error") is None and not _pointer_path(bootstrap).is_file():
            try:
                _write_state(
                    bootstrap,
                    {"active_path": str(source), "pending_path": None, "error": None},
                )
            except OSError as exc:
                # 留档失败不阻断启动，下次启动再试
                print(f"[storage] 无法写入数据位置留档: {exc}", flush=True)
        _clear_install_choices(bootstrap)
        print(f"[storage] no pending migration; active_path={source}", flush=True)
        return source, active_locks

    target_lock = None
    try:
        target = Path(pending).resolve()
        _validate_target(bootstrap, source, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target_lock = lock_directory(target)
        if (target / _DB_NAME).is_file():
            # 用户是在指回旧数据目录，直接接管；复制会覆盖目标库并丢掉其中已有数据。
            _write_state(
                bootstrap,
                {"active_path": str(target), "pending_path": None, "error": None},
            )
            _clear_install_choices(bootstrap)
            print(f"[storage] adopted existing data directory {target}", flush=True)
            active_locks.append(target_lock)
            return target, active_locks
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".dramatools-move-") as temp:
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
