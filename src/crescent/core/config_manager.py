"""全局配置管理器 — 读写 config/global_config.yaml。

支持点号分隔的键访问与敏感字段加密；配置模板（YAML，带注释）用于
首次初始化与版本升级时的缺失项补齐。按扩展名分流解析：.yaml/.yml
走 ruamel round-trip（读写均保留注释与引号风格），.json 走 JSON
（存量兼容，新配置一律使用 YAML）。

字段说明以配置文件内的注释为准（config/global_config.yaml 与
global_config.example.yaml 逐字段标注）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from crescent.models.context import CompressionConfig

logger = logging.getLogger(__name__)

# 需要加密的敏感字段名（匹配字段名包含这些关键词）
_SENSITIVE_KEY_PATTERNS = ("api_key", "secret", "token", "password")
_ENCRYPTED_PREFIX = "enc:"

# 配置模板命名：按配置文件后缀推导（global_config.yaml ↔
# global_config.example.yaml；存量 .json 配置 ↔ .example.json）

_YAML_SUFFIXES = (".yaml", ".yml")


def _example_path(config_path: str | Path) -> Path:
    """按配置文件路径推导同目录模板路径（后缀一致）。"""
    p = Path(config_path)
    return p.parent / f"{p.stem}.example{p.suffix}"


def _new_yaml() -> YAML:
    """ruamel round-trip 实例：读/写都保留注释与引号风格。"""
    y = YAML()  # typ='rt'（默认），CommentedMap/Seq 承载注释
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def load_config_file(path: str | Path) -> Any:
    """按扩展名解析配置文件：.yaml/.yml → YAML（保留注释），其余 → JSON。

    YAML 分支返回 ruamel CommentedMap（dict 子类，注释附着其上），
    供 round-trip 保存时还原；JSON 分支返回普通 dict。
    """
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).suffix.lower() in _YAML_SUFFIXES:
        data = _new_yaml().load(text)
        return {} if data is None else data
    return json.loads(text)


def dump_config_file(data: Any, path: str | Path) -> str:
    """按扩展名序列化配置：YAML 走 ruamel（保留注释），JSON 走 json.dumps。

    注意：只有「从同一文件 round-trip 加载的 CommentedMap」才带注释；
    对普通 dict（如程序内新造的配置）写入 YAML 不产生注释。
    """
    if Path(path).suffix.lower() in _YAML_SUFFIXES:
        import io

        buf = io.StringIO()
        _new_yaml().dump(data, buf)
        return buf.getvalue()
    return json.dumps(data, ensure_ascii=False, indent=4)


def _merge_danger_rules(
    default_rules: list[dict[str, Any]], user_rules: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """危险规则按 pattern 粒度合并：用户规则优先，默认规则补缺。

    旧语义是按工具整体替换——用户配置里一旦固化了某工具的规则（通常是首装时
    抄下的一份旧默认），后续新增的默认安全规则就永远到不了这个实例。改为
    pattern 粒度后：
      - 用户规则保持原有顺序与内容（评估顺序在前，先命中先生效）；
      - 内置默认里 pattern 与用户规则重复的条目不追加（用户版本生效）；
      - 其余默认规则追加到末尾，新增保护对已装实例自动生效；
      - 想彻底停用某个默认 pattern，写一条同 pattern、`action: "allow"` 的规则。
    """
    user_patterns = {
        r.get("pattern") for r in user_rules if isinstance(r, dict) and r.get("pattern")
    }
    merged = list(user_rules)
    merged.extend(
        r
        for r in default_rules
        if not (isinstance(r, dict) and r.get("pattern") in user_patterns)
    )
    return merged


def strip_jsonc(text: str) -> str:
    """剥离 JSONC 注释（`//` 行注释与 `/* */` 块注释），返回纯 JSON 文本。

    逐字符扫描并区分字符串字面量：模板中的 URL（`http://…`）与字符串内的
    注释符号不会被误删。仅处理注释，不处理尾随逗号等其它 JSONC 扩展。
    """
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                # 转义序列：连同下一个字符一起原样保留
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def ensure_config_from_example(config_path: str | Path) -> bool:
    """配置文件不存在时，从同目录的 example 模板初始化一份。

    YAML 模板原样复制（注释保留）；JSON 模板剥离注释后落盘（存量兼容）。

    Returns:
        是否实际创建了配置文件。
    """
    path = Path(config_path)
    if path.exists():
        return False
    example = _example_path(path)
    if not example.exists():
        return False
    try:
        text = example.read_text(encoding="utf-8")
        if example.suffix.lower() in _YAML_SUFFIXES:
            _new_yaml().load(text)  # 先校验再落盘
            content = text
        else:
            content = strip_jsonc(text)
            json.loads(content)
    except (OSError, json.JSONDecodeError, YAMLError) as e:
        logger.warning("配置模板 %s 解析失败，跳过初始化: %s", example, e)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    logger.info("配置文件不存在，已从模板初始化: %s -> %s", example, path)
    return True


class ConfigManager:
    """全局配置管理器 — 管理 global_config.yaml。

    支持点号分隔的键访问（如 "llm.provider"）。
    """

    def __init__(self, config_path: str) -> None:
        self._config_path: str = config_path
        self._data: dict = {}
        self._encryption_key: bytes | None = None

    def load(self) -> None:
        """从磁盘加载配置（sync: 启动时调用，事件循环未启动）。"""
        path = Path(self._config_path)
        if not path.exists():
            # 首次启动：从 example 模板初始化（失败则走空配置降级）
            if not ensure_config_from_example(self._config_path):
                logger.warning("配置文件不存在: %s，使用空配置", self._config_path)
                self._data = {}
                return
        self._data = load_config_file(path)

        # 加载加密密钥并解密敏感字段
        self._encryption_key = self._load_or_create_key()
        self._decrypt_sensitive_fields(self._data)
        logger.info("已加载配置: %s", self._config_path)

    def get(self, key: str, default: Any = None) -> Any:
        """点号分隔键访问（如 "llm.provider"）。"""
        parts = key.split(".")
        current: Any = self._data
        for part in parts:
            if isinstance(current, dict):
                current = current.get(part)
            else:
                return default
            if current is None:
                return default
        return current

    def set(self, key: str, value: Any) -> None:
        """设置配置值。"""
        parts = key.split(".")
        current = self._data
        for part in parts[:-1]:
            if part not in current or not isinstance(current[part], dict):
                current[part] = {}
            current = current[part]
        current[parts[-1]] = value

    def save(self) -> None:
        """写入磁盘（原子写入 + 敏感字段加密）。

        YAML 文件走 ruamel round-trip：注释与引号风格随 CommentedMap
        保留（前提是本次数据来自对同一文件的 load）。敏感字段在深拷贝
        上加密，内存中的明文不受影响。
        """
        import copy

        from crescent.utils.id_generator import generate_id

        path = Path(self._config_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f"{path.stem}.{generate_id()}.tmp"
        # 深拷贝后加密，不修改内存中的明文数据
        data_to_save = copy.deepcopy(self._data)
        self._encrypt_sensitive_fields(data_to_save)
        tmp.write_text(dump_config_file(data_to_save, path), encoding="utf-8")
        os.replace(tmp, path)

    def reload(self) -> None:
        """重新从磁盘读取。"""
        self.load()

    def merge_missing_from_template(self) -> list[str]:
        """把模板中有、当前配置缺失的项补进内存配置（只补不改）。

        新版新增配置段时，老用户的 global_config.yaml 不会自动获得这些 key，
        行为会静默走代码默认值。这里以 example 模板为准做深度补齐：
        已存在的 key（含显式 null）一律保留用户取值，只新增缺失项。

        Returns:
            补入的 dotted path 列表；调用方在非空时负责 save()，本方法不写盘。
        """
        example = _example_path(self._config_path)
        if not example.is_file():
            return []
        try:
            template = load_config_file(example)
        except (OSError, json.JSONDecodeError, YAMLError) as e:
            logger.warning("配置模板 %s 不可用，跳过缺失项补齐: %s", example, e)
            return []
        if not isinstance(template, dict):
            logger.warning("配置模板 %s 顶层不是对象，跳过缺失项补齐", example)
            return []
        added: list[str] = []
        self._merge_missing(template, self._data, "", added)
        return added

    @staticmethod
    def _merge_missing(
        template: dict[str, Any], target: dict[str, Any], prefix: str, added: list[str]
    ) -> None:
        """递归补齐 template 中 target 缺失的 key（两侧同为 dict 时继续下钻）。"""
        for key, value in template.items():
            path = f"{prefix}{key}"
            if key not in target:
                target[key] = value
                added.append(path)
            elif isinstance(value, dict) and isinstance(target[key], dict):
                ConfigManager._merge_missing(value, target[key], f"{path}.", added)

    def get_compression_config(self, mode: str = "task") -> CompressionConfig:
        """返回类型化的压缩配置（compression 段）。

        token_budget 来源优先级（G1：全窗口装载）：
          1. compression.sync_token_threshold（用户显式配置，最高优先）
          2. 模型 context_window（由 ContextManager 按实际路由模型动态注入）
          3. CompressionConfig 默认值 100000

        默认值策略（2026-09-21 统一）：**所有字段的 fallback 一律取
        `CompressionConfig()` 的 dataclass 默认值**，不再在方法体内硬编码字面量。
        此前两套默认值并存（如 `blob_threshold` dataclass=10000 / 此处硬编码=2000），
        导致「读代码以为 10000、实际生效 2000」的落差；现在 dataclass 是唯一真源。

        模式专属覆盖（docs/审查与方案/上下文管线架构方案.md §4）：`mode` 指定压缩模式（task/chat），
        取值优先级为 ``compression.<mode>.<key>`` → ``compression.<key>``（旧平铺键
        继续生效）→ dataclass 默认。例如 ``compression.chat.keep_min_loops`` 只覆盖
        chat 模式的该字段，其余字段仍取公共段/默认值。
        """
        c = self._data.get("compression", {})
        if not isinstance(c, dict):
            c = {}
        section = c.get(mode)
        if not isinstance(section, dict):
            section = {}

        # sync_token_threshold 为 0 / None / 缺失 均视为「未显式配置」，交给模型窗口
        explicit_budget = (
            section.get("sync_token_threshold") or c.get("sync_token_threshold") or None
        )

        # 唯一默认真源：dataclass 字段默认值
        base = CompressionConfig()

        def pick(name: str) -> Any:
            """取值优先级：compression.<mode> 段 → compression 段 → dataclass 默认。"""
            if name in section:
                return section[name]
            if name in c:
                return c[name]
            return getattr(base, name)

        # 记忆口径的必现池名额：兼容旧的顶层 memory.core_max_* 键（优先级最低）
        memory_section = self._data.get("memory", {})
        if not isinstance(memory_section, dict):
            memory_section = {}

        def pick_memory(name: str, legacy: str) -> Any:
            """记忆口径：compression 段优先，其次顶层 memory.<legacy>，最后 dataclass 默认。"""
            if name in section:
                return section[name]
            if name in c:
                return c[name]
            if legacy in memory_section:
                return memory_section[legacy]
            return getattr(base, name)

        return CompressionConfig(
            token_budget=explicit_budget or base.token_budget,
            token_budget_from_config=explicit_budget is not None,
            compress_trigger_ratio=pick("compress_trigger_ratio"),
            compress_target_ratio=pick("compress_target_ratio"),
            keep_min_loops=pick("keep_min_loops"),
            overview_max_chars=pick("overview_max_chars"),
            overview_tolerance_ratio=pick("overview_tolerance_ratio"),
            fold_max_records=pick("fold_max_records"),
            fold_min_records=pick("fold_min_records"),
            fold_input_max_chars=pick("fold_input_max_chars"),
            fold_text_hint=pick("fold_text_hint"),
            task_index_max_entries=pick("task_index_max_entries"),
            task_index_desc_chars=pick("task_index_desc_chars"),
            task_index_result_chars=pick("task_index_result_chars"),
            loops_cache_max_tasks=pick("loops_cache_max_tasks"),
            # ━━ chat 模式专属（compression.chat.*，见 docs/审查与方案/上下文压缩定稿速查.md chat 节） ━━
            chat_round_gap_minutes=pick("chat_round_gap_minutes"),
            chat_round_max_tasks=pick("chat_round_max_tasks"),
            chat_heavy_loops=pick("chat_heavy_loops"),
            chat_keep_recent_rounds=pick("chat_keep_recent_rounds"),
            chat_keep_recent_tokens=pick("chat_keep_recent_tokens"),
            chat_memory_recent_n=pick("chat_memory_recent_n"),
            chat_memory_related_n=pick("chat_memory_related_n"),
            chat_memory_scan_depth=pick("chat_memory_scan_depth"),
            chat_fold_target_ratio=pick("chat_fold_target_ratio"),
            blob_threshold=pick("blob_threshold"),
            blob_preview_chars=pick("blob_preview_chars"),
            blob_retention_days=pick("blob_retention_days"),
            pinned_max_count=pick("pinned_max_count"),
            workspace_memory_budget=pick("workspace_memory_budget"),
            user_memory_budget=pick("user_memory_budget"),
            task_results_budget=pick("task_results_budget"),
            session_memory_budget=pick("session_memory_budget"),
            tool_result_max_chars=pick("tool_result_max_chars"),
            tool_preview_chars=pick("tool_preview_chars"),
            prev_result_max_chars=pick("prev_result_max_chars"),
            old_loop_summary_chars=pick("old_loop_summary_chars"),
            full_detail_loops=pick("full_detail_loops"),
            brief_summary_loops=pick("brief_summary_loops"),
            session_message_max_tokens=pick("session_message_max_tokens"),
            periodic_hours=pick("periodic_hours"),
            memory_tau_recall=pick("memory_tau_recall"),
            memory_tau_hit=pick("memory_tau_hit"),
            memory_prior_alpha=pick("memory_prior_alpha"),
            memory_weight_hysteresis=pick("memory_weight_hysteresis"),
            memory_half_life_days=pick("memory_half_life_days"),
            memory_must_include_cap_user=pick_memory(
                "memory_must_include_cap_user", "core_max_user"
            ),
            memory_must_include_cap_workspace=pick_memory(
                "memory_must_include_cap_workspace", "core_max_workspace"
            ),
            memory_weight5_cap=pick("memory_weight5_cap"),
            memory_must_include_budget_ratio=pick("memory_must_include_budget_ratio"),
            memory_archive_freq=pick("memory_archive_freq"),
            memory_archive_min_exposure=pick("memory_archive_min_exposure"),
            memory_archive_idle_days=pick("memory_archive_idle_days"),
            memory_revive_on_hit=pick("memory_revive_on_hit"),
            memory_cluster_min_size=pick("memory_cluster_min_size"),
            memory_cluster_min_similarity=pick("memory_cluster_min_similarity"),
            memory_habit_upgrade_min_events=pick("memory_habit_upgrade_min_events"),
            memory_habit_upgrade_min_span_days=pick("memory_habit_upgrade_min_span_days"),
            memory_habit_stale_event_days=pick("memory_habit_stale_event_days"),
        )

    def get_intent_config(self) -> dict:
        """返回 IntentResolver 配置段（intent）。"""
        return self._data.get("intent", {})

    def get_knowledge_config(self) -> dict:
        """返回知识库（RAG）配置段（缺省时返回内置默认值）。"""
        defaults = {
            "enabled": True,
            "default_collection": "",
            "chunk": {
                "target_chars": 1000,
                "overlap_chars": 150,
                "min_chars": 120,
                "max_chars": 2000,
            },
            "embed": {
                "batch_size": 16,
                "max_concurrency": 2,
                "max_retries": 3,
                "dim": 1024,
                "normalize": True,
            },
            "retrieve": {
                "dense_k": 40,
                "bm25_k": 40,
                "candidate_k": 30,
                "rerank_top_n": 6,
                "min_score": 0.2,
                "rerank_char_limit": 1200,
                "hybrid": True,
            },
            "output": {
                "max_chars_per_chunk": 600,
                "max_total_chars": 3000,
            },
            "ingest": {
                "max_file_mb": 20,
                "allowed_ext": [
                    ".md",
                    ".txt",
                    ".rst",
                    ".pdf",
                    ".html",
                    ".htm",
                    ".json",
                    ".csv",
                    ".py",
                ],
            },
            "route": {
                "enabled": True,
                "max_collections": 2,
                "keyword_min_score": 1.0,
                "margin": 1.5,
                "use_llm_fallback": True,
                "max_fanout": 3,
            },
        }
        cfg = self._data.get("knowledge", {})
        # 逐段合并：用户配置覆盖默认值，缺失字段用默认补齐
        for section in ("chunk", "embed", "retrieve", "output", "ingest", "route"):
            merged = dict(defaults[section])
            merged.update(cfg.get(section, {}) or {})
            cfg[section] = merged
        for key in ("enabled", "default_collection"):
            cfg.setdefault(key, defaults[key])
        return cfg

    def get_llm_config(self) -> dict:
        """返回主对话模型的合并配置（provider 账户 + 模型条目）。

        优先取 llm_routing["agent_loop"] 对应模型（所有对话均走 agent_loop），
        否则取第一个模型条目。
        """
        cfg = self._resolve_model_entry("agent_loop")
        if cfg:
            return cfg
        models = self._data.get("models", {})
        if models:
            name = next(iter(models))
            return self._merge_model_cfg(name)
        return {}

    def get_providers_config(self) -> dict:
        """返回 providers 账户池配置（type/api_key/base_url 等连接信息）。"""
        return self._data.get("providers", {})

    def get_models_config(self) -> dict:
        """返回 models 模型条目池配置（provider 引用 + 模型参数）。"""
        return self._data.get("models", {})

    def _merge_model_cfg(self, model_name: str) -> dict:
        """合并指定模型条目与其所属 provider 账户配置（模型条目优先）。"""
        models = self._data.get("models", {})
        entry = models.get(model_name)
        if not isinstance(entry, dict):
            return {}
        providers = self._data.get("providers", {})
        account = providers.get(entry.get("provider", ""), {})
        merged = dict(account)
        merged.update(entry)
        return merged

    def _resolve_model_entry(self, purpose: str) -> dict:
        """按 llm_routing 解析用途对应的模型合并配置；未配置路由时取第一个模型。"""
        models = self._data.get("models", {})
        if not models:
            return {}
        routing = self._data.get("llm_routing", {})
        route = routing.get(purpose)
        if isinstance(route, list) and route:
            model_name = route[0]
        elif isinstance(route, str):
            model_name = route
        else:
            model_name = next(iter(models), None)
        return self._merge_model_cfg(model_name) if model_name else {}

    def get_llm_routing_config(self) -> dict[str, str]:
        """返回 LLM 路由表配置。"""
        return self._data.get("llm_routing", {})

    def supports_multimodal(self, purpose: str = "agent_loop") -> bool:
        """检查指定用途的模型是否支持多模态输入。

        根据 llm_routing 表查找对应模型条目，读取其 supports_multimodal 字段。

        Args:
            purpose: 用途标识，默认 "agent_loop"（主对话链路）。
        """
        cfg = self._resolve_model_entry(purpose)
        return bool(cfg.get("supports_multimodal", False))

    def get_llm_content_types(self, purpose: str = "agent_loop") -> list[str]:
        """返回指定用途的 LLM 支持的内容类型列表（如 ['text', 'image']）。"""
        cfg = self._resolve_model_entry(purpose)
        types = cfg.get("content_types", None)
        if isinstance(types, list) and types:
            return types
        return ["text"]

    def get_listener_config(self) -> dict:
        """返回 Listener 配置段。"""
        return self._data.get("listeners", {})

    def get_reply_splitting_config(self, channel_type: str) -> dict:
        """返回回复分段投递配置（三级字段级合并）。

        优先级: 渠道覆盖字段 > reply_splitting 全局段 > 代码内置默认值。
        渠道覆盖采用扁平键（前端配置表单仅支持扁平字段），位于
        listeners.{channel}.config 下：
            reply_splitting_enabled / reply_splitting_pattern /
            reply_splitting_max_segments / reply_splitting_min_split_chars /
            reply_splitting_max_split_chars /
            reply_splitting_interval_per_char_ms / reply_splitting_interval_max_ms /
            reply_splitting_split_active
        值为 None/空串视为未覆盖（继承全局段）。
        """
        # 延迟导入：避免 core 层在导入期耦合 channels 包
        from crescent.channels.reply_split import DEFAULT_SPLITTING_CONFIG

        merged = dict(DEFAULT_SPLITTING_CONFIG)
        global_cfg = self._data.get("reply_splitting")
        if isinstance(global_cfg, dict):
            merged.update(global_cfg)

        inner = self.get(f"listeners.{channel_type}.config")
        if isinstance(inner, dict):
            flat_map = {
                "reply_splitting_enabled": "enabled",
                "reply_splitting_pattern": "pattern",
                "reply_splitting_max_segments": "max_segments",
                "reply_splitting_min_split_chars": "min_split_chars",
                "reply_splitting_max_split_chars": "max_split_chars",
                "reply_splitting_interval_per_char_ms": "interval_per_char_ms",
                "reply_splitting_interval_max_ms": "interval_max_ms",
                "reply_splitting_split_active": "split_active_messages",
            }
            for src, dst in flat_map.items():
                value = inner.get(src)
                if value is not None and value != "":
                    merged[dst] = value
        return merged

    # 电脑能力权限级别内置默认值（与 global_config.example.yaml 保持一致）
    # command_executor 的危险规则唯一真源在 danger_guard.DEFAULT_COMMAND_RULES，
    # 延迟导入组装（core 不在导入期依赖 capability，避免循环导入）。

    # 系统目录保护：POSIX 侧与 Windows 侧各一条。Windows 专属规则标 platforms
    # 限定平台，避免在 POSIX 上误命中；POSIX 侧规则不限定 —— Windows 上出现
    # /etc 之类的路径（多来自混淆的平台路径）同样该拦。
    # 平台名写成字面量而不 import platform_utils 常量，避免 core 在导入期依赖
    # capability（循环导入）。
    _POSIX_SYSTEM_PATH_PATTERN = r"^/(etc|usr|bin|sbin|boot|dev|sys|System|Library)(/|$)"
    _WINDOWS_SYSTEM_PATH_PATTERN = (
        r"^[a-zA-Z]:[\\/](?:Windows|Program Files(?: \(x86\))?)(?:[\\/]|$)"
    )

    _COMPUTER_ACCESS_DEFAULTS_STATIC: dict = {
        "default_level": "local",
        # 只读命令（ls / cat / git log / grep 等）跳过逐次审批：分类器从严
        # （见 command_policy），任何不确定都归写操作；approve 级别与
        # danger confirm 不豁免。设 false 可恢复「一切命令都要确认」。
        "readonly_skip_approval": True,
        "levels": {
            "local": {"capabilities": ["file", "network"], "extra_allow": [], "extra_deny": []},
            "approve": {"capabilities": ["*"], "extra_allow": [], "extra_deny": []},
            "full": {"capabilities": ["*"], "extra_allow": [], "extra_deny": []},
        },
        "danger_rules": {
            "file_delete": [
                {
                    "pattern": _POSIX_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",

                    "description": "禁止删除系统目录",
                },
                {
                    "pattern": _WINDOWS_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",
                    "platforms": ["windows"],
                    "description": "禁止删除系统目录（Windows）",
                },
            ],
            "file_write": [
                {
                    "pattern": _POSIX_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",

                    "description": "禁止写入系统目录",
                },
                {
                    "pattern": _WINDOWS_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",
                    "platforms": ["windows"],
                    "description": "禁止写入系统目录（Windows）",
                },
            ],
            "file_edit": [
                {
                    "pattern": _POSIX_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",

                    "description": "禁止编辑系统目录内的文件",
                },
                {
                    "pattern": _WINDOWS_SYSTEM_PATH_PATTERN,
                    "match": "path",
                    "action": "block",
                    "platforms": ["windows"],
                    "description": "禁止编辑系统目录内的文件（Windows）",
                },
            ],
        },
    }

    @classmethod
    def _computer_access_defaults(cls) -> dict[str, Any]:
        """内置默认配置（含 command_executor 危险规则的首个真源引用）。"""
        import copy

        from crescent.capability.tool.builtins.danger_guard import DEFAULT_COMMAND_RULES

        defaults = copy.deepcopy(cls._COMPUTER_ACCESS_DEFAULTS_STATIC)
        defaults["danger_rules"]["command_executor"] = copy.deepcopy(DEFAULT_COMMAND_RULES)
        return defaults

    def get_computer_access_config(self) -> dict:
        """返回电脑能力权限级别配置（与内置默认值逐段合并）。

        结构: default_level + readonly_skip_approval（只读命令跳过逐次审批）
        + levels（local/approve/full 各自的 capabilities/extra_allow/extra_deny）
        + danger_rules（按工具名分组的危险指令规则）。用户配置缺失的段用内置
        默认补齐。

        danger_rules 按 **pattern** 粒度合并：用户规则优先（评估顺序在前），
        内置默认里同 pattern 的条目不重复追加。这样新增的默认安全规则能到达
        已安装实例（旧配置里通常已固化了一份旧默认），同时用户可用
        `action: "allow"` 显式停用某个默认 pattern。
        """
        defaults = self._computer_access_defaults()
        cfg = self._data.get("computer_access", {}) or {}

        merged: dict = {
            "default_level": cfg.get("default_level", defaults["default_level"]),
            "readonly_skip_approval": cfg.get(
                "readonly_skip_approval", defaults["readonly_skip_approval"]
            ),
            "levels": {},
            "danger_rules": {},
        }
        user_levels = cfg.get("levels", {}) or {}
        for level, level_def in defaults["levels"].items():
            user_level = user_levels.get(level, {}) or {}
            merged_level = dict(level_def)
            merged_level.update(user_level)
            merged["levels"][level] = merged_level

        user_rules = cfg.get("danger_rules", {}) or {}
        for tool_name, rules in defaults["danger_rules"].items():
            merged["danger_rules"][tool_name] = _merge_danger_rules(
                rules, user_rules.get(tool_name) or []
            )
        # 保留用户自定义的额外工具规则（不在内置默认中）
        for tool_name, rules in user_rules.items():
            if tool_name not in merged["danger_rules"]:
                merged["danger_rules"][tool_name] = rules
        return merged

    # 自动更新配置的内置默认值（与 config/global_config.example.json 的 update 段一致）
    _UPDATE_DEFAULTS: dict[str, Any] = {
        "remote": "origin",
        "branch": "",  # 留空 = 跟随当前分支的 upstream
        "uv_path": "",  # 留空 = 从 PATH 查找 uv
        "snapshot_data": True,  # 升级前对 data/ 做快照
        "keep_snapshots": 3,
        "snapshot_max_mb": 2048,
    }

    def get_update_config(self) -> dict[str, Any]:
        """自动更新配置（update 段），缺失字段用内置默认值补齐（无副作用）。"""
        merged = dict(self._UPDATE_DEFAULTS)
        user = self._data.get("update")
        if isinstance(user, dict):
            merged.update(user)
        return merged

    def get_slash_command_config(self) -> dict:
        """返回斜杠指令配置段。"""
        return self._data.get("slash_commands", {})

    def get_persona_config(self) -> dict:
        """返回人设配置。

        Returns:
            包含 current_persona_id 的字典
        """
        return self._data.get("persona", {"current_persona_id": None})

    def set_current_persona_id(self, persona_id: str) -> None:
        """设置当前激活的人设ID。

        Args:
            persona_id: 人设ID
        """
        self.set("persona.current_persona_id", persona_id)

    # ── 敏感字段加密/解密 ──────────────────────────────────────────

    def _load_or_create_key(self) -> bytes:
        """加载或创建加密密钥文件。"""
        key_path = Path(self._config_path).parent / ".secret_key"
        if key_path.exists():
            try:
                return key_path.read_bytes().strip()
            except Exception as e:
                logger.warning(
                    "读取密钥文件失败: %s, 将重新生成。注意：此前加密的 enc: 配置将无法解密，"
                    "需要重新配置明文。",
                    e,
                )
        # 生成新密钥
        key = secrets.token_bytes(32)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(key)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        logger.info("已生成新的加密密钥: %s", key_path)
        return key

    def _derive_pad(self, length: int) -> bytes:
        """从密钥派生指定长度的加密填充。"""
        assert self._encryption_key is not None
        pad = b""
        counter = 0
        while len(pad) < length:
            block = hashlib.sha256(self._encryption_key + counter.to_bytes(4, "big")).digest()
            pad += block
            counter += 1
        return pad[:length]

    def _encrypt_value(self, plaintext: str) -> str:
        """加密单个值，返回 enc:<base64> 格式。"""
        data = plaintext.encode("utf-8")
        pad = self._derive_pad(len(data))
        encrypted = bytes(a ^ b for a, b in zip(data, pad))
        return _ENCRYPTED_PREFIX + base64.urlsafe_b64encode(encrypted).decode("ascii")

    def _decrypt_value(self, ciphertext: str) -> str:
        """解密 enc:<base64> 格式的值。

        解密失败时抛错而不是静默返回原始密文：否则 api_key 会变成
        字面量 "enc:..." 传给 LLM Provider，产生难以排查的静默 401。
        """
        if not ciphertext.startswith(_ENCRYPTED_PREFIX):
            return ciphertext
        encoded = ciphertext[len(_ENCRYPTED_PREFIX) :]
        try:
            encrypted = base64.urlsafe_b64decode(encoded)
            pad = self._derive_pad(len(encrypted))
            decrypted = bytes(a ^ b for a, b in zip(encrypted, pad))
            return decrypted.decode("utf-8")
        except Exception as e:
            logger.error(
                "配置敏感字段解密失败（可能 .secret_key 已丢失/更换）: %s。"
                "该值无法恢复，请重新配置明文后保存，或将 api_key 改为明文。",
                e,
            )
            raise ValueError(f"Failed to decrypt config secret (key may have changed): {e}") from e

    def _is_sensitive_key(self, key: str) -> bool:
        """判断字段名是否为敏感字段。"""
        key_lower = key.lower()
        return any(pattern in key_lower for pattern in _SENSITIVE_KEY_PATTERNS)

    def _encrypt_sensitive_fields(self, data: Any) -> None:
        """递归加密所有敏感字段（原地修改）。"""
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            if isinstance(value, dict):
                self._encrypt_sensitive_fields(value)
            elif isinstance(value, str) and value and not value.startswith(_ENCRYPTED_PREFIX):
                if self._is_sensitive_key(key):
                    data[key] = self._encrypt_value(value)

    def _decrypt_sensitive_fields(self, data: Any) -> None:
        """递归解密所有敏感字段（原地修改）。"""
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            if isinstance(value, dict):
                self._decrypt_sensitive_fields(value)
            elif isinstance(value, str) and value.startswith(_ENCRYPTED_PREFIX):
                if self._is_sensitive_key(key):
                    data[key] = self._decrypt_value(value)

    def get_all(self) -> dict:
        """返回完整配置（脱敏副本）。

        递归对所有敏感字段（api_key/secret/token/password 相关键名）打码，
        避免 Web 端暴露明文密钥。仅保留前 4 位便于辨认。
        """
        import copy

        data = copy.deepcopy(self._data)

        def _mask(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: _mask(v) if not self._is_sensitive_key(k) else _mask_secret(v)
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_mask(v) for v in obj]
            return obj

        def _mask_secret(v: Any) -> Any:
            if isinstance(v, str) and v:
                return v[:4] + "****"
            return v

        return _mask(data)
