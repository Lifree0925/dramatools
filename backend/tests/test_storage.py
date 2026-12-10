"""离线验证数据目录迁移。"""

import os
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from app.core import storage
from app.core.single_instance import lock_data_directory
from app.core.storage import migrate_pending_storage, schedule_storage, storage_state


def test_migration_copies_wal_and_rebases_only_managed_paths(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "目标"
    target.mkdir()
    video = source / "videos" / "one.mp4"
    video.parent.mkdir()
    video.write_bytes(b"video")
    for folder in ("work", "cache", "review_media"):
        (source / folder).mkdir()
        (source / folder / "asset").write_bytes(b"asset")
    (source / "backend.lock").write_text("old token")
    external = str(tmp_path / "external.mp4")
    connection = sqlite3.connect(source / "dramatools.db")
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("CREATE TABLE videos (id INTEGER PRIMARY KEY, file_path TEXT, original_path TEXT)")
        connection.executemany(
            "INSERT INTO videos VALUES (?, ?, ?)",
            [(1, str(video), external), (2, "", str(video))],
        )
        connection.commit()
        state = schedule_storage(source, source, str(target))
        assert state["active_path"] == str(source)
        assert state["pending_path"] == str(target)
        active, locks = migrate_pending_storage(source, lock_data_directory)
        try:
            assert active == target
            assert storage_state(source) == {
                "active_path": str(target), "pending_path": None, "error": None,
            }
            assert (target / "videos" / video.name).read_bytes() == b"video"
            assert video.read_bytes() == b"video"
            for folder in ("work", "cache", "review_media"):
                assert (target / folder / "asset").read_bytes() == b"asset"
            assert not (target / "backend.lock").exists()
            with sqlite3.connect(target / "dramatools.db") as target_db:
                assert target_db.execute("SELECT * FROM videos ORDER BY id").fetchall() == [
                    (1, str(target / "videos" / video.name), external),
                    (2, "", str(target / "videos" / video.name)),
                ]
        finally:
            for lock in locks:
                os.close(lock)
    finally:
        connection.close()


def test_migration_keeps_committed_rows_still_in_wal(tmp_path: Path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    connection = sqlite3.connect(source / "dramatools.db")
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        # 关闭自动 checkpoint，保证已提交数据停留在 WAL，复现迁移丢行场景。
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, title TEXT)")
        connection.execute(
            "CREATE TABLE videos (id INTEGER PRIMARY KEY, project_id INTEGER, file_path TEXT)"
        )
        connection.execute("INSERT INTO projects VALUES (1, '爆剧')")
        connection.executemany(
            "INSERT INTO videos VALUES (?, ?, ?)",
            [(1, 1, "videos/one.mp4"), (2, 1, "videos/two.mp4")],
        )
        connection.commit()
        wal = source / "dramatools.db-wal"
        assert wal.is_file() and wal.stat().st_size > 0

        schedule_storage(source, source, str(target))
        active, locks = migrate_pending_storage(source, lock_data_directory)
        try:
            assert active == target
            assert storage_state(source) == {
                "active_path": str(target), "pending_path": None, "error": None,
            }
            with sqlite3.connect(target / "dramatools.db") as migrated:
                assert migrated.execute("SELECT * FROM projects").fetchall() == [(1, "爆剧")]
                assert migrated.execute("SELECT * FROM videos ORDER BY id").fetchall() == [
                    (1, 1, "videos/one.mp4"),
                    (2, 1, "videos/two.mp4"),
                ]
        finally:
            for lock in locks:
                os.close(lock)
    finally:
        connection.close()


def test_destination_becoming_nonempty_preserves_original_data(tmp_path: Path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    schedule_storage(source, source, str(target))
    target.mkdir()
    (target / "existing").write_text("保留")
    active, locks = migrate_pending_storage(source, lock_data_directory)
    try:
        assert active == source
        assert storage_state(source)["pending_path"] is None
        assert "请选择空目录" in storage_state(source)["error"]
        assert (target / "existing").read_text() == "保留"
    finally:
        for lock in locks:
            os.close(lock)
    with pytest.raises(ValueError, match="重叠"):
        schedule_storage(source, source, str(source / "subfolder"))


def test_missing_active_directory_does_not_create_empty_database(tmp_path: Path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    schedule_storage(source, source, str(target))
    with sqlite3.connect(source / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
    active, locks = migrate_pending_storage(source, lock_data_directory)
    for lock in locks:
        os.close(lock)
    assert active == target

    target.rename(tmp_path / "disconnected")
    with pytest.raises(RuntimeError, match="当前数据目录不可用或数据库缺失"):
        migrate_pending_storage(source, lock_data_directory)
    assert not target.exists()
    assert storage_state(source)["active_path"] == str(target)


def test_storage_state_reads_installer_utf16_pointer(tmp_path: Path):
    active = tmp_path / "中文数据目录"
    target = tmp_path / "新数据目录"
    payload = {
        "active_path": str(active),
        "pending_path": str(target),
        "error": None,
    }
    (tmp_path / "data-location.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-16"
    )

    assert storage_state(tmp_path) == payload


def test_pointer_uses_stable_appdata_directory_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    appdata = tmp_path / "appdata"
    active = tmp_path / "用户数据"
    bootstrap.mkdir()
    appdata.mkdir()
    monkeypatch.setattr(storage.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(appdata))

    storage._write_state(
        bootstrap, {"active_path": str(active), "pending_path": None, "error": None}
    )

    # 稳定路径不随卸载清理 bootstrap 而消失
    assert (appdata / "DramaTools" / "data-location.json").is_file()
    assert not (bootstrap / "data-location.json").exists()
    assert storage_state(bootstrap) == {
        "active_path": str(active), "pending_path": None, "error": None,
    }


def test_legacy_bootstrap_pointer_migrates_to_stable_path_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    appdata = tmp_path / "appdata"
    active = tmp_path / "已有数据"
    bootstrap.mkdir()
    appdata.mkdir()
    (bootstrap / "data-location.json").write_text(
        json.dumps({"active_path": str(active), "pending_path": None, "error": None}),
        encoding="utf-8",
    )
    monkeypatch.setattr(storage.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(appdata))

    assert storage_state(bootstrap)["active_path"] == str(active)

    pointer = appdata / "DramaTools" / "data-location.json"
    assert pointer.is_file()
    assert json.loads(pointer.read_text(encoding="utf-8"))["active_path"] == str(active)


def test_installer_choice_overlays_existing_custom_active_directory(tmp_path: Path):
    bootstrap = tmp_path / "bootstrap"
    source = tmp_path / "old-data"
    target = tmp_path / "new-data"
    bootstrap.mkdir()
    source.mkdir()
    target.mkdir()
    (source / "sentinel.txt").write_text("preserved", encoding="utf-8")
    with sqlite3.connect(source / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO marker VALUES (1)")
    (bootstrap / "data-location.json").write_text(
        json.dumps({"active_path": str(source), "pending_path": None, "error": None}),
        encoding="utf-8",
    )
    (bootstrap / "data-location-choice.txt").write_text(str(target), encoding="utf-16")

    state = storage_state(bootstrap)
    assert state["active_path"] == str(source)
    assert state["pending_path"] == str(target)
    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == target
        assert (source / "sentinel.txt").read_text(encoding="utf-8") == "preserved"
        assert (target / "sentinel.txt").read_text(encoding="utf-8") == "preserved"
        assert storage_state(bootstrap)["active_path"] == str(target)
        assert not (bootstrap / "data-location-choice.txt").exists()
    finally:
        for lock in locks:
            os.close(lock)


def test_installer_choice_on_fresh_install_uses_bootstrap_as_migration_source(
    tmp_path: Path,
):
    bootstrap = tmp_path / "bootstrap"
    target = tmp_path / "用户数据"
    bootstrap.mkdir()
    target.mkdir()
    (bootstrap / "existing.txt").write_text("preserved", encoding="utf-8")
    (bootstrap / "data-location-choice.txt").write_text(str(target), encoding="utf-16")

    state = storage_state(bootstrap)
    assert state["active_path"] == str(bootstrap)
    assert state["pending_path"] == str(target)


def test_installer_choice_next_to_sidecar_triggers_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    install_dir = tmp_path / "install"
    target = tmp_path / "用户数据"
    bootstrap.mkdir()
    install_dir.mkdir()
    target.mkdir()
    (bootstrap / "sample.txt").write_text("sample", encoding="utf-8")
    (install_dir / "data-location-choice.txt").write_text(str(target), encoding="utf-16")
    monkeypatch.setattr(sys, "executable", str(install_dir / "dramatools-backend.exe"))

    state = storage_state(bootstrap)
    assert state["active_path"] == str(bootstrap)
    assert state["pending_path"] == str(target)
    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == target
        assert (target / "sample.txt").read_text(encoding="utf-8") == "sample"
        assert not (install_dir / "data-location-choice.txt").exists()
    finally:
        for lock in locks:
            os.close(lock)


def test_migration_clears_choices_from_bootstrap_and_install_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    install_dir = tmp_path / "install"
    source = tmp_path / "现有数据"
    target = tmp_path / "新数据"
    for path in (bootstrap, install_dir, source, target):
        path.mkdir()
    with sqlite3.connect(source / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO marker VALUES (1)")
    (bootstrap / "data-location.json").write_text(
        json.dumps({"active_path": str(source), "pending_path": None, "error": None}),
        encoding="utf-8",
    )
    (bootstrap / "data-location-choice.txt").write_text(str(target), encoding="utf-16")
    (install_dir / "data-location-choice.txt").write_text(str(target), encoding="utf-16")
    monkeypatch.setattr(sys, "executable", str(install_dir / "dramatools-backend.exe"))

    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == target
        assert not (bootstrap / "data-location-choice.txt").exists()
        assert not (install_dir / "data-location-choice.txt").exists()
    finally:
        for lock in locks:
            os.close(lock)


def test_matching_choice_is_cleared_from_both_locations_without_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    install_dir = tmp_path / "install"
    bootstrap.mkdir()
    install_dir.mkdir()
    (install_dir / "dramatools-backend.exe").write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(install_dir / "dramatools-backend.exe"))
    for folder in (bootstrap, install_dir):
        (folder / "data-location-choice.txt").write_text(
            str(bootstrap.resolve()), encoding="utf-16"
        )

    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == bootstrap.resolve()
        assert not (bootstrap / "data-location-choice.txt").exists()
        assert not (install_dir / "data-location-choice.txt").exists()
    finally:
        for lock in locks:
            os.close(lock)


def test_installer_choice_migrates_from_existing_custom_active_directory(
    tmp_path: Path,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    source = tmp_path / "现有数据"
    target = tmp_path / "新数据"
    bootstrap.mkdir()
    source.mkdir()
    target.mkdir()
    marker = source / "sentinel.txt"
    marker.write_text("keep me", encoding="utf-8")
    with sqlite3.connect(source / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO marker VALUES (1)")
    (bootstrap / "data-location.json").write_text(
        json.dumps({"active_path": str(source), "pending_path": None, "error": None}),
        encoding="utf-8",
    )
    (bootstrap / "data-location-choice.txt").write_text(
        str(target), encoding="utf-16"
    )

    state = storage_state(bootstrap)
    assert state["active_path"] == str(source)
    assert state["pending_path"] == str(target)
    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == target
        assert (target / "sentinel.txt").read_text(encoding="utf-8") == "keep me"
        assert marker.read_text(encoding="utf-8") == "keep me"
        assert not (bootstrap / "data-location-choice.txt").exists()
        assert storage_state(bootstrap)["active_path"] == str(target)
    finally:
        for lock in locks:
            os.close(lock)


def test_installer_blank_choice_preserves_existing_active_location(tmp_path: Path):
    bootstrap = tmp_path / "bootstrap"
    active = tmp_path / "already-custom"
    bootstrap.mkdir()
    active.mkdir()
    (bootstrap / "data-location.json").write_text(
        json.dumps({"active_path": str(active), "pending_path": None, "error": None}),
        encoding="utf-8",
    )
    assert storage_state(bootstrap) == {
        "active_path": str(active), "pending_path": None, "error": None,
    }


def test_installer_first_run_choice_moves_bootstrap_data(tmp_path: Path):
    bootstrap = tmp_path / "bootstrap"
    target = tmp_path / "new-user-data"
    bootstrap.mkdir()
    target.mkdir()
    (bootstrap / "sample.txt").write_text("sample", encoding="utf-8")
    (bootstrap / "data-location-choice.txt").write_text(
        str(target), encoding="utf-16"
    )

    state = storage_state(bootstrap)
    assert state["active_path"] == str(bootstrap)
    assert state["pending_path"] == str(target)
    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == target
        assert (target / "sample.txt").read_text(encoding="utf-8") == "sample"
        assert storage_state(bootstrap)["active_path"] == str(target)
    finally:
        for lock in locks:
            os.close(lock)


def test_pending_directory_with_existing_database_is_adopted_without_copy(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "旧数据"
    source.mkdir()
    target.mkdir()
    with sqlite3.connect(source / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
    with sqlite3.connect(target / "dramatools.db") as db:
        db.execute("CREATE TABLE marker (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO marker VALUES (1)")

    # 目标非空但已有数据库，应按接管处理而不是要求空目录
    schedule_storage(source, source, str(target))
    active, locks = migrate_pending_storage(source, lock_data_directory)
    try:
        assert active == target
        state = storage_state(source)
        assert state["active_path"] == str(target)
        assert state["pending_path"] is None
        with sqlite3.connect(target / "dramatools.db") as db:
            # 源库是空表；若发生复制，目标库中的记录会被覆盖丢失
            assert db.execute("SELECT * FROM marker").fetchall() == [(1,)]
        with sqlite3.connect(source / "dramatools.db") as db:
            assert db.execute("SELECT * FROM marker").fetchall() == []
    finally:
        for lock in locks:
            os.close(lock)


def test_no_pending_migration_writes_stable_pointer_for_recovery(
    tmp_path: Path,
) -> None:
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    (bootstrap / "sentinel.txt").write_text("keep", encoding="utf-8")

    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        assert active == bootstrap.resolve()
        assert storage_state(bootstrap) == {
            "active_path": str(bootstrap), "pending_path": None, "error": None,
        }
        assert (bootstrap / "sentinel.txt").read_text(encoding="utf-8") == "keep"
        # 无迁移启动也要留档，卸载清理应用数据后仍能找回数据位置选择
        assert (bootstrap / "data-location.json").is_file()
        assert json.loads(
            (bootstrap / "data-location.json").read_text(encoding="utf-8")
        )["active_path"] == str(bootstrap)
        assert [path for path in tmp_path.iterdir() if path.is_dir() and path != bootstrap] == []
    finally:
        for lock in locks:
            os.close(lock)


def test_write_state_writes_nsis_readable_active_path_copy(tmp_path: Path) -> None:
    bootstrap = tmp_path / "bootstrap"
    active = tmp_path / "用户数据"
    bootstrap.mkdir()

    storage._write_state(
        bootstrap, {"active_path": str(active), "pending_path": None, "error": None}
    )

    # 安装器用 NSIS FileRead 读取，编码必须是 UTF-16LE
    copy = bootstrap / "active-path.txt"
    assert copy.is_file()
    assert copy.read_text(encoding="utf-16").strip() == str(active)


def test_no_pending_keeps_corrupt_pointer_untouched(tmp_path: Path) -> None:
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    (bootstrap / "data-location.json").write_text("not-json", encoding="utf-8")

    active, locks = migrate_pending_storage(bootstrap, lock_data_directory)
    try:
        # 指针损坏时无法判定真实数据位置，不能拿默认目录覆盖留档
        assert active == bootstrap.resolve()
        assert (bootstrap / "data-location.json").read_text(encoding="utf-8") == "not-json"
    finally:
        for lock in locks:
            os.close(lock)
