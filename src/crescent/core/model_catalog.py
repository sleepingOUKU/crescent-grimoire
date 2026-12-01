"""模型目录加载器 — 读取 config/model_catalog.json。

用途：前端「添加模型」时，按模型名自动填充其固定属性
（context_window / supports_multimodal / capability 等），免去每次手填。

设计要点：
- Key 为**归一化后的裸模型名**（按 '/' 取最后一段），不区分所属 provider。
  例：``Qwen/Qwen2.5-VL-72B-Instruct`` 与 ``Pro/Qwen2.5-VL-72B-Instruct``
  均归一化为 ``Qwen2.5-VL-72B-Instruct`` 后查表。
- 该文件与 global_config.json 解耦，**不走** ConfigManager 的加密路径，
  因此 catalog 缺失/损坏不影响系统启动，仅退回空目录（前端手动填写）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# src/crescent/core/model_catalog.py -> 项目根 (4 层 parent)
_CATALOG_PATH = Path(__file__).resolve().parent.parent.parent.parent / "config" / "model_catalog.json"

_cached: dict[str, Any] | None = None


def normalize_model_name(model_id: str) -> str:
    """模型名归一化：按 '/' 取最后一段并去除首尾空白。

    例：``Qwen/Qwen2.5-VL-72B-Instruct`` -> ``Qwen2.5-VL-72B-Instruct``
    """
    if not model_id:
        return ""
    return model_id.split("/")[-1].strip()


def load_model_catalog() -> dict[str, Any]:
    """加载模型目录；文件缺失或损坏时返回空字典（不抛错）。"""
    global _cached
    if _cached is not None:
        return _cached
    try:
        if _CATALOG_PATH.exists():
            with open(_CATALOG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _cached = data
                logger.info("已加载模型目录: %d 条", len(data))
                return data
    except Exception as e:  # noqa: BLE001 — 目录是可选增强，失败必须软降级
        logger.warning("加载 model_catalog.json 失败 (%s): %s", _CATALOG_PATH, e)
    _cached = {}
    return _cached


def lookup(model_id: str) -> dict[str, Any] | None:
    """按模型 id 归一化后在目录中查找属性；未命中返回 None。"""
    catalog = load_model_catalog()
    return catalog.get(normalize_model_name(model_id))
