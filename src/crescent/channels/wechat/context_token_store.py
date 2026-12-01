"""context_token 内存 + 磁盘缓存。

微信协议要求出站消息必须携带对应入站消息的 context_token。
按 (account_id, user_id) 双键索引，内存字典 + 磁盘文件双写。

对应 openclaw-weixin/src/messaging/inbound.ts 中的 context_token 存储逻辑。
存储路径: data/wechat/accounts/{account_id}.context-tokens.json
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


class ContextTokenStore:
    """context_token 缓存管理器。

    内存结构: dict[str, str]  key = "{account_id}:{user_id}"
    磁盘格式: {user_id: context_token, ...}
    """

    def __init__(self, data_dir: str) -> None:
        self._store: dict[str, str] = {}
        self._data_dir = Path(data_dir) / "accounts"
        self._data_dir.mkdir(parents=True, exist_ok=True)

    def _key(self, account_id: str, user_id: str) -> str:
        return f"{account_id}:{user_id}"

    def _disk_path(self, account_id: str) -> Path:
        return self._data_dir / f"{account_id}.context-tokens.json"

    def set(self, account_id: str, user_id: str, token: str) -> None:
        """缓存 context_token（内存 + 磁盘双写）。"""
        self._store[self._key(account_id, user_id)] = token
        self._persist(account_id)

    def get(self, account_id: str, user_id: str) -> str | None:
        """查找 context_token（仅查内存，启动时需先调用 restore()）。"""
        return self._store.get(self._key(account_id, user_id))

    def restore(self, account_id: str) -> None:
        """从磁盘恢复到内存（启动时调用）。"""
        path = self._disk_path(account_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for user_id, token in data.items():
                    if isinstance(user_id, str) and isinstance(token, str):
                        self._store[self._key(account_id, user_id)] = token
                logger.info(
                    "Restored %d context_tokens from disk for account=%s",
                    len(data),
                    account_id,
                )
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning("Failed to restore context_tokens for account=%s: %s", account_id, e)

    def clear_for_account(self, account_id: str) -> None:
        """清除指定账号的所有 context_token（内存 + 磁盘）。"""
        prefix = f"{account_id}:"
        keys_to_remove = [k for k in self._store if k.startswith(prefix)]
        for k in keys_to_remove:
            del self._store[k]
        path = self._disk_path(account_id)
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def _persist(self, account_id: str) -> None:
        """将指定账号的 context_token 写入磁盘。"""
        prefix = f"{account_id}:"
        tokens: dict[str, str] = {}
        for k, v in self._store.items():
            if k.startswith(prefix):
                tokens[k[len(prefix) :]] = v
        path = self._disk_path(account_id)
        # 原子写入
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
        tmp_path.replace(path)
