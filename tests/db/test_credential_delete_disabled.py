"""删除禁用账号仓储逻辑：不复查上游，仅原子删除 disabled=1 凭证并清模型冷却。"""

from __future__ import annotations


def test_delete_disabled_only_removes_disabled_credentials(memory_repo):
    credentials, db = memory_repo
    disabled_id = credentials.add(provider="miora", credential_data={"access_token": "t1"})
    active_id = credentials.add(provider="miora", credential_data={"access_token": "t2"})
    paused_id = credentials.add(provider="miora", credential_data={"access_token": "t3"})
    conn = db.connect()
    conn.execute("UPDATE credentials SET disabled = 1 WHERE id = ?", (disabled_id,))
    conn.execute("UPDATE credentials SET enabled = 0 WHERE id = ?", (paused_id,))
    conn.execute(
        "INSERT INTO credential_model_cooldowns(credential_id, model, cooling_until) "
        "VALUES (?, 'm1', 999999)",
        (disabled_id,),
    )
    conn.commit()

    assert credentials.delete_disabled("missing") == "凭证不存在"
    assert credentials.delete_disabled(active_id) == "账号未禁用"
    assert credentials.delete_disabled(paused_id) == "账号未禁用"
    assert credentials.delete_disabled(disabled_id) is None

    remaining = {row["id"] for row in credentials.list_all()}
    assert disabled_id not in remaining and active_id in remaining and paused_id in remaining
    cooldowns = conn.execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns WHERE credential_id = ?",
        (disabled_id,),
    ).fetchone()[0]
    assert cooldowns == 0
