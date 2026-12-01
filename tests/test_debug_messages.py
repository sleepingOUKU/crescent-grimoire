"""会话消息加载测试 —— 覆盖元数据、消息尾读与消息计数的一致性。

历史背景：本文件原先是排查「聊天记录没显示」的一次性诊断脚本，指向一台
Windows 开发机的硬编码绝对路径（``D:\\code\\...\\data``），在 macOS/Linux
上会在仓库里创出同名字面目录。此处改写为自包含的正式测试：数据目录由
``tmp_path`` 提供，断言加载链路而非打印日志。
"""

from __future__ import annotations

import pytest

from crescent.storage.storage_manager import StorageManager


@pytest.fixture()
def storage_manager(tmp_path) -> StorageManager:
    return StorageManager(base_dir=str(tmp_path))


async def test_load_messages(storage_manager: StorageManager) -> None:
    """会话创建 → 追加消息 → 尾读 / 计数 / 元数据三者一致。"""
    session_id = "test_session_msg"
    await storage_manager.update_session(
        session_id,
        {
            "session_id": session_id,
            "user_id": "default",
            "channel_type": "web",
            "session_type": "regular",
            "workspace_id": "default",
            "created_at": "2026-01-01T00:00:00",
            "last_active_at": "2026-01-01T00:00:00",
            "message_count": 0,
            "status": "active",
        },
    )

    session = await storage_manager.get_session(session_id)
    assert session is not None
    assert session["session_id"] == session_id
    assert session["message_count"] == 0

    for i in range(3):
        await storage_manager.append_session_message(
            session_id, {"role": "user", "content": f"msg-{i}"}
        )
        await storage_manager.increment_message_count(session_id)

    messages = await storage_manager.get_recent_messages(session_id, 100)
    assert [m["content"] for m in messages] == ["msg-0", "msg-1", "msg-2"]

    # 尾读只取最后 N 条，且顺序保持写入顺序
    assert [m["content"] for m in await storage_manager.get_recent_messages(session_id, 2)] == [
        "msg-1",
        "msg-2",
    ]

    assert await storage_manager.get_session_message_count(session_id) == 3
    assert (await storage_manager.get_session(session_id))["message_count"] == 3
