"""人设数据模型模块。

定义 Person 类，用于表示 AI 伴侣的人设信息。
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass
class Persona:
    """人设数据模型。

    Attributes:
        id: 人设唯一标识符，格式为 persona-{timestamp}-{random}
        name: 人设名称
        created_at: 创建时间（ISO 8601格式）
        updated_at: 更新时间（ISO 8601格式）
        is_default: 是否为默认人设
        content: 人设的完整 Markdown 内容（包含 frontmatter 和正文）
    """

    id: str
    name: str
    created_at: datetime
    updated_at: datetime
    is_default: bool = False
    content: str = ""

    def to_dict(self) -> dict:
        """转换为字典格式。

        Returns:
            包含人设信息的字典
        """
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "is_default": self.is_default,
            "content": self.content,
        }

    def to_list_dict(self) -> dict:
        """转换为列表项字典（不含完整 content，仅保留预览）。"""
        d = self.to_dict()
        d["content_preview"] = self.get_body_content()[:200]
        d.pop("content", None)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Persona":
        """从字典创建人设实例。

        Args:
            data: 包含人设信息的字典

        Returns:
            Persona 实例
        """
        return cls(
            id=data["id"],
            name=data["name"],
            created_at=datetime.fromisoformat(data["created_at"]),
            updated_at=datetime.fromisoformat(data["updated_at"]),
            is_default=data.get("is_default", False),
            content=data.get("content", ""),
        )

    def get_body_content(self) -> str:
        """获取人设正文内容（不含 YAML frontmatter）。

        Returns:
            去除 frontmatter 后的 Markdown 正文
        """
        if not self.content:
            return ""

        # 查找 frontmatter 结束标记
        if self.content.startswith("---"):
            parts = self.content.split("---", 2)
            if len(parts) >= 3:
                return parts[2].strip()

        return self.content.strip()
