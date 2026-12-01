"""微信账号凭据持久化存储。

对应 openclaw-weixin/src/auth/accounts.ts。
存储路径: data/wechat/accounts/
  accounts.json      — 账号 ID 索引列表（按注册顺序）
  {account_id}.json  — 单个账号凭据（token, baseUrl, userId）
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import TypedDict

logger = logging.getLogger(__name__)


class AccountData(TypedDict, total=False):
    """账号凭据文件结构。"""

    token: str
    savedAt: str
    baseUrl: str
    userId: str


class AccountStore:
    """微信账号凭据持久化管理器。

    职责:
        - 维护账号 ID 索引文件 (accounts.json)
        - 读写单个账号凭据文件 ({id}.json)
        - 获取本地已登录 token 列表（供 QR 登录请求使用）
    """

    def __init__(self, data_dir: str) -> None:
        self._base_dir = Path(data_dir)
        self._accounts_dir = self._base_dir / "accounts"
        self._accounts_dir.mkdir(parents=True, exist_ok=True)
        # P2-2: 凭据目录收紧为仅属主可访问（内部所有凭据文件随之受保护）
        try:
            os.chmod(self._accounts_dir, 0o700)
        except Exception:
            pass
        self._index_path = self._accounts_dir / "accounts.json"

    # -----------------------------------------------------------------------
    # 账号 ID 索引
    # -----------------------------------------------------------------------

    def list_account_ids(self) -> list[str]:
        """获取所有已注册的账号 ID（按注册顺序）。"""
        if not self._index_path.exists():
            return []
        try:
            raw = self._index_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                return []
            return [x for x in parsed if isinstance(x, str) and x.strip()]
        except Exception:
            return []

    def register_account_id(self, account_id: str) -> None:
        """注册新账号 ID（幂等操作）。"""
        ids = self.list_account_ids()
        if account_id in ids:
            return
        ids.append(account_id)
        self._index_path.write_text(json.dumps(ids, indent=2), encoding="utf-8")
        # P2-2: 索引含账号 ID 列表，同样收紧为 0o600
        try:
            os.chmod(self._index_path, 0o600)
        except Exception:
            pass
        logger.info("Registered account: %s", account_id)

    def unregister_account_id(self, account_id: str) -> None:
        """注销账号 ID。"""
        ids = self.list_account_ids()
        updated = [x for x in ids if x != account_id]
        if len(updated) != len(ids):
            self._index_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
            # P2-2: 索引含账号 ID 列表，同样收紧为 0o600
            try:
                os.chmod(self._index_path, 0o600)
            except Exception:
                pass
            logger.info("Unregistered account: %s", account_id)

    # -----------------------------------------------------------------------
    # 账号凭据读写
    # -----------------------------------------------------------------------

    def load_account(self, account_id: str) -> AccountData | None:
        """加载账号凭据文件。"""
        path = self._accounts_dir / f"{account_id}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("Failed to read account file: %s", path)
            return None

    def save_account(
        self,
        account_id: str,
        token: str | None = None,
        base_url: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """保存账号凭据（合并写入，不覆盖已有字段为空值）。"""
        existing = self.load_account(account_id) or {}

        effective_token = (token or existing.get("token", "")).strip() or None
        effective_base_url = (base_url or existing.get("baseUrl", "")).strip() or None
        effective_user_id = (user_id or existing.get("userId", "")).strip() or None

        data: dict = {}
        if effective_token:
            data["token"] = effective_token
            data["savedAt"] = datetime.now().isoformat()
        if effective_base_url:
            data["baseUrl"] = effective_base_url
        if effective_user_id:
            data["userId"] = effective_user_id

        path = self._accounts_dir / f"{account_id}.json"
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        logger.info("Saved account credentials: %s", account_id)

    def clear_account(self, account_id: str) -> None:
        """删除账号关联的所有文件。"""
        files = [
            f"{account_id}.json",
            f"{account_id}.sync.json",
            f"{account_id}.context-tokens.json",
        ]
        for filename in files:
            path = self._accounts_dir / filename
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self.unregister_account_id(account_id)
        logger.info("Cleared all files for account: %s", account_id)

    # -----------------------------------------------------------------------
    # 辅助方法
    # -----------------------------------------------------------------------

    def list_bot_tokens(self, max_count: int = 10) -> list[str]:
        """获取本地已登录账号的 bot token 列表（从最新账号开始取，供 QR 登录请求使用）。"""
        ids = self.list_account_ids()
        tokens: list[str] = []
        for account_id in reversed(ids):
            if len(tokens) >= max_count:
                break
            data = self.load_account(account_id)
            if data:
                token = data.get("token", "").strip()
                if token:
                    tokens.append(token)
        return tokens
