"""ImageStorage — 入站媒体/文件本地存储服务。

图片与入站文件默认保存到 data/files/{session_id}/ 目录；
携带工作区归属时保存到 data/workspaces/{workspace_id}/files/{session_id}/，
与 local 权限级别的沙箱目录一致。消息中只存路径引用（ImageRef），
上下文组装时按需加载为 base64。
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime
from pathlib import Path

from crescent.models.context import ImageRef
from crescent.utils.id_generator import generate_id

logger = logging.getLogger(__name__)

# 支持的图片格式
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


class ImageStorage:
    """入站媒体/文件本地存储服务 — 统一保存到 data/files/ 目录。

    路径结构: files/{session_id}/{timestamp}_{uuid}.{ext}（图片）
              files/{session_id}/{timestamp}_{原始文件名}（文件）
    携带工作区时: workspaces/{workspace_id}/files/{session_id}/...
    """

    def __init__(self, data_dir: str | Path | None = None) -> None:
        """data_dir 缺省时落在数据根目录（跟随 CRESCENT_DATA_DIR）。"""
        from crescent.core.paths import resolve_dir

        self._data_dir = resolve_dir(data_dir)

    def _session_dir(self, session_id: str, workspace_id: str) -> Path:
        """按工作区归属解析会话媒体目录（布局定义见 core.paths.session_files_dir）。"""
        from crescent.core.paths import session_files_dir

        return session_files_dir(workspace_id, session_id, base=self._data_dir)

    @staticmethod
    def is_image_file(path: str | Path) -> bool:
        """检查文件是否为支持的图片格式。"""
        return Path(path).suffix.lower() in _IMAGE_EXTENSIONS

    @staticmethod
    def get_mime_type(path: str | Path) -> str:
        """根据文件扩展名获取 MIME 类型。"""
        return _MIME_MAP.get(Path(path).suffix.lower(), "image/jpeg")

    async def save(
        self,
        image_data: bytes,
        session_id: str,
        filename: str = "",
        mime_type: str = "image/jpeg",
        workspace_id: str = "",
    ) -> ImageRef:
        """保存图片字节数据，返回 ImageRef。

        路径: workspaces/{workspace_id}/files/{session_id}/{timestamp}_{uuid}.{ext}
        """
        if not workspace_id:
            raise ValueError("save() 需要非空 workspace_id")
        session_dir = self._session_dir(session_id, workspace_id)
        session_dir.mkdir(parents=True, exist_ok=True)

        ext = ".jpg"
        for e, m in _MIME_MAP.items():
            if m == mime_type:
                ext = e
                break

        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        unique_name = f"{ts}_{generate_id()}{ext}"
        dest = session_dir / unique_name
        dest.write_bytes(image_data)

        # 相对数据根目录的引用路径（由 dest 反推，避免与布局定义重复书写）
        rel_path = dest.relative_to(self._data_dir).as_posix()
        logger.info("Saved image: %s (%d bytes)", rel_path, len(image_data))

        return ImageRef(
            path=rel_path,
            mime_type=mime_type,
            size_bytes=len(image_data),
        )

    async def save_file(
        self,
        data: bytes,
        session_id: str,
        filename: str,
        workspace_id: str = "",
    ) -> Path:
        """保存入站文件（保留原始文件名），返回绝对路径。

        路径: workspaces/{workspace_id}/files/{session_id}/{timestamp}_{原始文件名}
        文件名取 basename 防路径穿越；目录在 data/ 下，file_read 工具可直接读取。
        """
        if not workspace_id:
            raise ValueError("save_file() 需要非空 workspace_id")
        session_dir = self._session_dir(session_id, workspace_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name or "file.bin"
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        dest = session_dir / f"{ts}_{safe_name}"
        dest.write_bytes(data)
        logger.info("Saved file: %s (%d bytes)", dest, len(data))
        return dest

    async def save_from_path(
        self,
        source_path: Path,
        session_id: str,
        workspace_id: str = "",
    ) -> ImageRef:
        """从已有文件路径保存图片（复制到工作区 files 目录）。"""
        if not workspace_id:
            raise ValueError("save_from_path() 需要非空 workspace_id")
        if not source_path.is_file():
            raise FileNotFoundError(f"Source file not found: {source_path}")

        mime_type = self.get_mime_type(source_path)
        image_data = source_path.read_bytes()
        return await self.save(
            image_data, session_id, source_path.name, mime_type, workspace_id
        )

    def get_absolute_path(self, image_ref: ImageRef) -> Path:
        """获取图片的绝对路径。"""
        return self._data_dir / image_ref.path

    async def load_base64(self, image_ref: ImageRef) -> str:
        """加载图片并编码为 data URL (base64)。

        返回格式: data:{mime_type};base64,{base64_data}
        """
        abs_path = self.get_absolute_path(image_ref)
        if not abs_path.is_file():
            raise FileNotFoundError(f"Image not found: {abs_path}")

        data = abs_path.read_bytes()
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:{image_ref.mime_type};base64,{b64}"

    async def delete(self, image_ref: ImageRef) -> bool:
        """删除图片文件。"""
        abs_path = self.get_absolute_path(image_ref)
        if abs_path.is_file():
            abs_path.unlink()
            logger.info("Deleted image: %s", image_ref.path)
            return True
        return False
