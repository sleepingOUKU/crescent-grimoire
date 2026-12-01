"""人设存储服务模块。

提供人设 Markdown 文件的读写、解析和缓存功能。
"""

import hashlib
import logging
import os
import re
from datetime import datetime
from pathlib import Path

import yaml

from ..models.persona import Persona

logger = logging.getLogger(__name__)

# 默认人设固定 ID（代码内置，对应 data/personas/persona-default.md，不允许删除）
DEFAULT_PERSONA_ID = "persona-default"


class PersonaStorage:
    """人设存储服务。

    负责管理 data/personas/ 目录下的人设 Markdown 文件，提供缓存机制以提升性能。
    """

    def __init__(self, personas_dir: str | None = None):
        """初始化人设存储服务。

        Args:
            personas_dir: 人设文件存储目录路径（缺省为数据根目录下的 personas/）
        """
        from ..core.paths import resolve_dir

        self.personas_dir = resolve_dir(personas_dir, "personas")

        self._cache: dict[str, tuple[Persona, float]] = {}  # {persona_id: (persona, mtime)}

        # 确保目录存在
        self.personas_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write(file_path: Path, content: str) -> None:
        """原子写入（唯一 .tmp + os.replace），崩溃不会留下半截文件。"""
        from ..utils.id_generator import generate_id

        tmp = file_path.parent / f"{file_path.stem}.{generate_id()}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, file_path)

    def _get_file_path(self, persona_id: str) -> Path:
        """获取人设文件路径。

        Args:
            persona_id: 人设ID

        Returns:
            人设文件的完整路径
        """
        return self.personas_dir / f"{persona_id}.md"

    def _parse_frontmatter(self, content: str) -> dict:
        """解析 YAML frontmatter。

        Args:
            content: Markdown 文件内容

        Returns:
            解析后的 frontmatter 字典

        Raises:
            ValueError: 当 frontmatter 格式不正确时
        """
        if not content.startswith("---"):
            raise ValueError("人设文件必须包含 YAML frontmatter")

        # 提取 frontmatter 部分
        match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
        if not match:
            raise ValueError("YAML frontmatter 格式不正确")

        frontmatter_yaml = match.group(1)
        try:
            frontmatter = yaml.safe_load(frontmatter_yaml)
        except yaml.YAMLError as e:
            raise ValueError(f"YAML 解析失败: {e}")

        # 验证必需字段
        required_fields = ["id", "name", "created_at", "updated_at"]
        for field_name in required_fields:
            if field_name not in frontmatter:
                raise ValueError(f"缺少必需字段: {field_name}")

        return frontmatter

    def _generate_persona_id(self, name: str) -> str:
        """生成唯一的人设ID。

        Args:
            name: 人设名称

        Returns:
            格式为 persona-{timestamp}-{hash} 的唯一ID
        """
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        # 使用时间戳 + 名称哈希确保唯一性
        hash_input = f"{timestamp}:{name}:{os.urandom(8).hex()}"
        hash_value = hashlib.md5(hash_input.encode()).hexdigest()[:8]
        return f"persona-{timestamp}-{hash_value}"

    def _create_default_persona_content(self, name: str, persona_id: str) -> str:
        """创建默认人设的 Markdown 内容。

        Args:
            name: 人设名称
            persona_id: 人设ID

        Returns:
            完整的 Markdown 内容（包含 frontmatter）
        """
        now = datetime.now().isoformat()

        frontmatter = {
            "id": persona_id,
            "name": name,
            "created_at": now,
            "updated_at": now,
            "is_default": True,
        }

        body = f"""# {name}

## 核心身份
你是一位友好、专业的 AI 助手，致力于帮助用户解决问题和完成任务。

## 说话风格
- 语气亲切自然，避免过于正式
- 使用清晰简洁的表达
- 适当使用 emoji 增加亲和力

## 行为准则
- 优先倾听和理解用户需求
- 提供具体、可操作的建议
- 遇到不确定问题时主动询问澄清
- 保持诚实，不编造信息

## 专业知识领域
- 通用知识问答
- 文本处理和创作
- 基础编程协助
"""

        frontmatter_yaml = yaml.dump(frontmatter, allow_unicode=True, default_flow_style=False)
        return f"---\n{frontmatter_yaml}---\n{body}"

    async def list_personas(self) -> list[Persona]:
        """列出所有可用的人设。

        Returns:
            人设列表（按更新时间降序排列）
        """
        personas = []

        # 遍历目录下所有 .md 文件
        for file_path in self.personas_dir.glob("*.md"):
            persona_id = file_path.stem
            try:
                persona = await self.get_persona(persona_id)
                if persona:
                    personas.append(persona)
            except Exception as e:
                logger.error("读取人设文件失败 %s: %s", file_path, e)
                continue

        # 按更新时间降序排序（统一去除时区信息避免比较异常）
        def _sort_key(p):
            dt = p.updated_at
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            return dt

        personas.sort(key=_sort_key, reverse=True)
        return personas

    async def get_persona(self, persona_id: str) -> Persona | None:
        """获取指定人设。

        Args:
            persona_id: 人设ID

        Returns:
            人设实例，如果不存在则返回 None
        """
        file_path = self._get_file_path(persona_id)

        # 检查缓存
        if persona_id in self._cache:
            persona, cached_mtime = self._cache[persona_id]
            # 检查文件是否修改
            if file_path.exists():
                current_mtime = file_path.stat().st_mtime
                if current_mtime == cached_mtime:
                    return persona

        # 缓存未命中或文件已修改，重新读取
        if not file_path.exists():
            return None

        try:
            content = file_path.read_text(encoding="utf-8")
            frontmatter = self._parse_frontmatter(content)

            # 解析时间字段（处理 YAML 自动解析为 datetime 对象的情况）
            created_at_raw = frontmatter["created_at"]
            updated_at_raw = frontmatter["updated_at"]
            if isinstance(created_at_raw, str):
                created_at = datetime.fromisoformat(created_at_raw)
            elif isinstance(created_at_raw, datetime):
                created_at = created_at_raw
            else:
                created_at = datetime.now()
            if isinstance(updated_at_raw, str):
                updated_at = datetime.fromisoformat(updated_at_raw)
            elif isinstance(updated_at_raw, datetime):
                updated_at = updated_at_raw
            else:
                updated_at = datetime.now()
            # 统一去除时区信息避免比较异常
            if created_at.tzinfo is not None:
                created_at = created_at.replace(tzinfo=None)
            if updated_at.tzinfo is not None:
                updated_at = updated_at.replace(tzinfo=None)

            persona = Persona(
                id=frontmatter["id"],
                name=frontmatter["name"],
                created_at=created_at,
                updated_at=updated_at,
                is_default=frontmatter.get("is_default", False),
                content=content,
            )

            # 更新缓存
            mtime = file_path.stat().st_mtime
            self._cache[persona_id] = (persona, mtime)

            return persona
        except Exception as e:
            logger.error("读取人设文件失败 %s: %s", persona_id, e)
            return None

    async def create_persona(self, name: str, content: str) -> Persona:
        """创建新人设。

        Args:
            name: 人设名称
            content: 人设正文内容（不含 frontmatter）

        Returns:
            创建的人设实例

        Raises:
            ValueError: 当参数无效时
        """
        if not name or not name.strip():
            raise ValueError("人设名称不能为空")

        # 生成唯一ID
        persona_id = self._generate_persona_id(name)

        # 构建完整内容
        now = datetime.now().isoformat()
        frontmatter = {
            "id": persona_id,
            "name": name.strip(),
            "created_at": now,
            "updated_at": now,
            "is_default": False,
        }

        frontmatter_yaml = yaml.dump(frontmatter, allow_unicode=True, default_flow_style=False)
        full_content = f"---\n{frontmatter_yaml}---\n{content.strip()}"

        # 保存文件（原子写）
        file_path = self._get_file_path(persona_id)
        self._atomic_write(file_path, full_content)

        # 创建并缓存人设实例
        persona = Persona(
            id=persona_id,
            name=name.strip(),
            created_at=datetime.fromisoformat(now),
            updated_at=datetime.fromisoformat(now),
            is_default=False,
            content=full_content,
        )

        mtime = file_path.stat().st_mtime
        self._cache[persona_id] = (persona, mtime)

        logger.info("创建人设成功: %s (%s)", persona_id, name)
        return persona

    async def update_persona(self, persona_id: str, name: str, content: str) -> Persona | None:
        """更新人设。

        Args:
            persona_id: 人设ID
            name: 新的人设名称
            content: 新的人设正文内容

        Returns:
            更新后的人设实例，如果不存在则返回 None

        Raises:
            ValueError: 当参数无效时
        """
        if not name or not name.strip():
            raise ValueError("人设名称不能为空")

        file_path = self._get_file_path(persona_id)
        if not file_path.exists():
            return None

        # 读取现有 frontmatter 以保留 created_at 和 is_default
        try:
            existing_content = file_path.read_text(encoding="utf-8")
            existing_frontmatter = self._parse_frontmatter(existing_content)
        except Exception as e:
            logger.error("读取现有人设失败 %s: %s", persona_id, e)
            return None

        # 构建更新后的内容
        now = datetime.now().isoformat()
        frontmatter = {
            "id": persona_id,
            "name": name.strip(),
            "created_at": existing_frontmatter["created_at"],  # 保留创建时间
            "updated_at": now,
            "is_default": existing_frontmatter.get("is_default", False),
        }

        frontmatter_yaml = yaml.dump(frontmatter, allow_unicode=True, default_flow_style=False)
        full_content = f"---\n{frontmatter_yaml}---\n{content.strip()}"

        # 保存文件（原子写）
        self._atomic_write(file_path, full_content)

        # 更新缓存
        ca_raw = existing_frontmatter["created_at"]
        ca = datetime.fromisoformat(ca_raw) if isinstance(ca_raw, str) else ca_raw
        if ca.tzinfo is not None:
            ca = ca.replace(tzinfo=None)
        persona = Persona(
            id=persona_id,
            name=name.strip(),
            created_at=ca,
            updated_at=datetime.fromisoformat(now),
            is_default=frontmatter["is_default"],
            content=full_content,
        )

        mtime = file_path.stat().st_mtime
        self._cache[persona_id] = (persona, mtime)

        logger.info("更新人设成功: %s (%s)", persona_id, name)
        return persona

    async def delete_persona(self, persona_id: str) -> bool:
        """删除人设。

        Args:
            persona_id: 人设ID

        Returns:
            是否删除成功

        Raises:
            ValueError: 当尝试删除内置默认人设时
        """
        if persona_id == DEFAULT_PERSONA_ID:
            raise ValueError("默认人设不允许删除")

        file_path = self._get_file_path(persona_id)

        if not file_path.exists():
            return False

        try:
            file_path.unlink()
            # 清除缓存
            if persona_id in self._cache:
                del self._cache[persona_id]

            logger.info("删除人设成功: %s", persona_id)
            return True
        except Exception as e:
            logger.error("删除人设失败 %s: %s", persona_id, e)
            return False

    async def create_default_persona_if_not_exists(self) -> Persona | None:
        """确保内置默认人设（persona-default）存在，不存在则创建。

        Returns:
            默认人设实例
        """
        # 默认人设固定为 persona-default，已存在则直接返回
        existing = await self.get_persona(DEFAULT_PERSONA_ID)
        if existing:
            return existing

        # 创建默认人设（固定 ID，is_default=True）
        content = self._create_default_persona_content("默认人设", DEFAULT_PERSONA_ID)

        file_path = self._get_file_path(DEFAULT_PERSONA_ID)
        self._atomic_write(file_path, content)

        # 解析并返回
        persona = await self.get_persona(DEFAULT_PERSONA_ID)
        logger.info("创建默认人设: %s", DEFAULT_PERSONA_ID)

        return persona

    def clear_cache(self, persona_id: str | None = None):
        """清除缓存。

        Args:
            persona_id: 如果提供，仅清除指定人设的缓存；否则清除所有缓存
        """
        if persona_id:
            if persona_id in self._cache:
                del self._cache[persona_id]
        else:
            self._cache.clear()


# 全局单例
_persona_storage: PersonaStorage | None = None


def get_persona_storage() -> PersonaStorage:
    """获取人设存储服务单例。

    Returns:
        PersonaStorage 实例
    """
    global _persona_storage
    if _persona_storage is None:
        _persona_storage = PersonaStorage()
    return _persona_storage
