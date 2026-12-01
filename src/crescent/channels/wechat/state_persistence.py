"""长轮询状态持久化（sync_buf 断点续传）。

对应 openclaw-weixin/src/storage/sync-buf.ts。
存储路径: data/wechat/accounts/{account_id}.sync.json
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class StatePersistence:
    """sync_buf 磁盘持久化管理器。

    get_updates_buf 是长轮询的断点续传标记，丢失会导致从最早未读消息
    重新开始拉取，可能产生大量重复消息。
    """

    def __init__(self, data_dir: str) -> None:
        self._accounts_dir = Path(data_dir) / "accounts"
        self._accounts_dir.mkdir(parents=True, exist_ok=True)

    def _sync_path(self, account_id: str) -> Path:
        return self._accounts_dir / f"{account_id}.sync.json"

    def load_sync_buf(self, account_id: str) -> str | None:
        """加载已持久化的 sync_buf（不存在或损坏时返回 None）。"""
        path = self._sync_path(account_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                buf = data.get("get_updates_buf")
                if isinstance(buf, str):
                    return buf
        except Exception:
            pass
        return None

    def save_sync_buf(self, account_id: str, buf: str) -> None:
        """持久化 sync_buf（原子写入）。"""
        path = self._sync_path(account_id)
        # 写入临时文件后重命名，确保原子性
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps({"get_updates_buf": buf}),
            encoding="utf-8",
        )
        tmp_path.replace(path)
        logger.debug("Saved sync_buf for account=%s (%d bytes)", account_id, len(buf))
