"""API Key 迁出 SQLite：明文转入凭证库，任务快照的 Key 原地加密。"""

import json

import sqlalchemy as sa
from alembic import op

revision = "4bd90f2b9df9"
down_revision = "a2753290a011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 迁移在应用启动路径上运行，凭证库可用性与正式运行一致
    from core.services import secret_store

    connection = op.get_bind()
    for row_id, default_key, asr_key, overrides_raw in connection.execute(
        sa.text("SELECT id, default_api_key, asr_api_key, layer_overrides FROM settings")
    ).fetchall():
        if default_key:
            secret_store.set_secret("settings/default", str(default_key).strip())
        if asr_key:
            secret_store.set_secret("settings/asr", str(asr_key).strip())
        overrides = json.loads(overrides_raw) if isinstance(overrides_raw, str) and overrides_raw else {}
        if isinstance(overrides, dict):
            changed = False
            for layer, item in list(overrides.items()):
                if isinstance(item, dict) and str(item.get("api_key") or "").strip():
                    secret_store.set_secret(f"layer/{layer}", str(item["api_key"]).strip())
                    item.pop("api_key", None)
                    item["has_api_key"] = True
                    changed = True
            if changed:
                connection.execute(
                    sa.text("UPDATE settings SET layer_overrides = :ov WHERE id = :rid"),
                    {"ov": json.dumps(overrides, ensure_ascii=False), "rid": row_id},
                )
        connection.execute(
            sa.text("UPDATE settings SET default_api_key = '', asr_api_key = '' WHERE id = :rid"),
            {"rid": row_id},
        )

    for service_id, api_key in connection.execute(
        sa.text("SELECT id, api_key FROM model_services")
    ).fetchall():
        if api_key:
            secret_store.set_secret(f"service/{service_id}", str(api_key).strip())
            connection.execute(
                sa.text("UPDATE model_services SET api_key = '' WHERE id = :sid"),
                {"sid": service_id},
            )

    for task_id, snapshot_raw in connection.execute(
        sa.text("SELECT id, config_snapshot_json FROM tasks")
    ).fetchall():
        snapshot = json.loads(snapshot_raw) if isinstance(snapshot_raw, str) and snapshot_raw else None
        if not isinstance(snapshot, dict):
            continue
        changed = False
        if str(snapshot.get("api_key") or "").strip():
            snapshot["api_key"] = secret_store.encrypt_token(str(snapshot["api_key"]).strip())
            changed = True
        overrides = snapshot.get("layer_overrides")
        if isinstance(overrides, dict):
            for item in overrides.values():
                if isinstance(item, dict) and str(item.get("api_key") or "").strip():
                    item["api_key"] = secret_store.encrypt_token(str(item["api_key"]).strip())
                    changed = True
        if changed:
            connection.execute(
                sa.text("UPDATE tasks SET config_snapshot_json = :sn WHERE id = :tid"),
                {"sn": json.dumps(snapshot, ensure_ascii=False), "tid": task_id},
            )


def downgrade() -> None:
    # 反向搬回明文：降级恢复旧行为，凭证库条目保留不删
    from core.services import secret_store

    connection = op.get_bind()
    for row_id, overrides_raw in connection.execute(
        sa.text("SELECT id, layer_overrides FROM settings")
    ).fetchall():
        overrides = json.loads(overrides_raw) if isinstance(overrides_raw, str) and overrides_raw else {}
        if isinstance(overrides, dict):
            changed = False
            for layer, item in list(overrides.items()):
                if isinstance(item, dict) and item.get("has_api_key"):
                    item["api_key"] = secret_store.get_secret(f"layer/{layer}") or ""
                    item.pop("has_api_key", None)
                    changed = True
            if changed:
                connection.execute(
                    sa.text("UPDATE settings SET layer_overrides = :ov WHERE id = :rid"),
                    {"ov": json.dumps(overrides, ensure_ascii=False), "rid": row_id},
                )
        connection.execute(
            sa.text(
                "UPDATE settings SET default_api_key = :dk, asr_api_key = :ak WHERE id = :rid"
            ),
            {
                "dk": secret_store.get_secret("settings/default") or "",
                "ak": secret_store.get_secret("settings/asr") or "",
                "rid": row_id,
            },
        )
    for service_id, in connection.execute(sa.text("SELECT id FROM model_services")).fetchall():
        connection.execute(
            sa.text("UPDATE model_services SET api_key = :k WHERE id = :sid"),
            {"k": secret_store.get_secret(f"service/{service_id}") or "", "sid": service_id},
        )
    for task_id, snapshot_raw in connection.execute(
        sa.text("SELECT id, config_snapshot_json FROM tasks")
    ).fetchall():
        snapshot = json.loads(snapshot_raw) if isinstance(snapshot_raw, str) and snapshot_raw else None
        if not isinstance(snapshot, dict):
            continue
        changed = False
        if snapshot.get("api_key"):
            snapshot["api_key"] = secret_store.decrypt_token(str(snapshot["api_key"]))
            changed = True
        overrides = snapshot.get("layer_overrides")
        if isinstance(overrides, dict):
            for item in overrides.values():
                if isinstance(item, dict) and item.get("api_key"):
                    item["api_key"] = secret_store.decrypt_token(str(item["api_key"]))
                    changed = True
        if changed:
            connection.execute(
                sa.text("UPDATE tasks SET config_snapshot_json = :sn WHERE id = :tid"),
                {"sn": json.dumps(snapshot, ensure_ascii=False), "tid": task_id},
            )
