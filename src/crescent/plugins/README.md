# Crescent Grimoire 插件系统

本目录存放内置的 **文件夹式插件**，由 `PluginManager` 自动发现并加载。
每个插件一个子文件夹，插件之间互不干扰，可在运行时热加载/卸载/重载。

## 目录约定

```
src/crescent/plugins/<plugin_id>/
├── __init__.py          # 元信息 + 可选导出插件类
├── plugin.py            # 必须导出 get_plugin_class()
├── plugin.json          # 可选清单（优先级高于 __init__.py 元信息）
└── config_schema.json   # 可选，插件配置表单 Schema
```

`plugin.json` 示例：

```json
{
  "name": "debug_logger",
  "description": "在每个钩子点打印详细日志",
  "version": "0.1.0",
  "entry": "plugin.py"
}
```

没有 `plugin.json` 时，`PluginLoader` 会用 AST **静态解析** `__init__.py` 中的
`__plugin_name__` / `__plugin_description__` / `__plugin_version__`，
因此插件页在加载前就能展示名称与描述（不会执行插件代码）。

## 插件搜索目录

| 来源 | 目录 | source |
|------|------|--------|
| 内置 | `src/crescent/plugins/` | `builtin` |
| 用户 | `data/plugins/` | `user` |
| 第三方 pip 包 | `entry_points: crescent.plugins` | `plugin` |

同名插件按「内置 → 用户」顺序覆盖，用户目录可覆盖内置插件。

## 现有插件

### DebugLoggerPlugin（debug_logger）

- **用途**：验证插件系统钩子映射是否正常
- **功能**：在所有 7 个 AgentLoop 钩子点打印详细日志，任务结束时输出调用统计
- **测试**：`tests/test_debug_logger_plugin.py`

## 创建新插件

### 步骤 1：创建插件文件夹

```bash
mkdir -p src/crescent/plugins/my_plugin        # 内置
# 或 mkdir -p data/plugins/my_plugin            # 用户插件（无需改仓库）
```

### 步骤 2：编写 plugin.py

```python
from crescent.capability.extension.base_plugin import BasePlugin, HookContext


class MyPlugin(BasePlugin):
    """我的自定义插件。"""

    name = "my_plugin"
    description = "插件的描述信息"
    version = "0.1.0"

    async def on_loop_start(self, ctx: HookContext) -> HookContext:
        print(f"任务 {ctx.task_id} 开始执行")
        return ctx


def get_plugin_class() -> type[MyPlugin]:
    """插件入口：返回 BasePlugin 子类。"""
    return MyPlugin
```

### 步骤 3：加载插件

**方式一：重启应用**（自动扫描发现）

```bash
python3 -m pytest tests/test_plugin_loader.py -v
```

**方式二：运行时热加载**（无需重启）

```bash
# 重新扫描插件目录并加载新插件
curl -X POST http://127.0.0.1:8127/api/plugins/reload

# 按目录加载指定插件
curl -X POST http://127.0.0.1:8127/api/plugins/load \
     -H 'Content-Type: application/json' \
     -d '{"path": "data/plugins/my_plugin"}'

# 热重载（改完代码后立即生效）
curl -X POST http://127.0.0.1:8127/api/plugins/my_plugin/reload

# 卸载
curl -X POST http://127.0.0.1:8127/api/plugins/my_plugin/unload
```

Web 插件页提供同名操作：**重新扫描 / 安装插件 / 重载 / 卸载 / 启停开关**。

### 步骤 4（可选）：第三方 pip 包

非本仓库的插件包仍可通过 `pyproject.toml` 注册：

```toml
[project.entry-points."crescent.plugins"]
my_plugin = "my_package.plugin:MyPlugin"
```

## 插件钩子说明

插件可在以下 9 个关键节点拦截和修改 AgentLoop 执行流程：

| 钩子名称 | 触发时机 | 用途 | 可阻断 |
|---------|---------|------|--------|
| `on_loop_start` | AgentLoop 每轮迭代开始 | 初始化、预处理 |  |
| `on_llm_request` | 调用 LLM 之前 | Prompt 审查、安全过滤 | ❌ |
| `on_llm_response` | LLM 返回响应后 | 响应质量检查、敏感信息过滤 | ❌ |
| `on_tool_call` | 调用工具之前 | 危险工具审批、参数校验 | ✅ |
| `on_tool_result` | 工具执行完成后 | 结果脱敏、格式化 | ❌ |
| `on_loop_end` | AgentLoop 每轮迭代结束 | 进度通知、压缩触发 |  |
| `on_task_end` | 任务完全结束时 | 结果通知、资源清理 | ❌ |
| `on_sub_agent_start` | 子 Agent 启动前 | 审计、拦截 | ✅ |
| `on_sub_agent_end` | 子 Agent 完成后 | 审计、日志 | ❌ |

## API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/plugins` | 已加载插件列表（含 source/path/hooks/version） |
| GET | `/api/plugins/available` | 已发现未加载插件 |
| POST | `/api/plugins/scan` | 重新扫描插件目录（不加载） |
| POST | `/api/plugins/load` | 运行时加载（`{"name": ...}` 或 `{"path": ...}`） |
| POST | `/api/plugins/reload` | 重新扫描并加载新插件 |
| POST | `/api/plugins/{name}/reload` | 热重载单个插件 |
| POST | `/api/plugins/{name}/unload` | 卸载单个插件 |
| PUT | `/api/plugins/{name}` | 更新配置 / 启停 |
| PUT | `/api/plugins/{name}/toggle` | 切换启用状态 |

## 故障排查

### 插件未被发现

1. 确认插件目录结构正确：`<dir>/<plugin_id>/plugin.py`（含 `get_plugin_class()`）
2. 目录名不要以 `_` 或 `.` 开头（会被扫描器跳过）
3. 调用 `POST /api/plugins/scan` 查看 `plugins[].error` 字段
4. 检查目录是否在搜索路径中：`POST /api/plugins/scan` 返回的 `directories`

### 插件未执行

1. 确认插件 `enabled` 为 `True`（插件页开关 / `PUT /api/plugins/{name}`）
2. 检查日志级别是否设置为 `INFO` 或更低
3. 确认 `PluginManager.discover()` 在启动时被调用

## 相关文档

- [能力层_技能工具与插件](../../../docs/设计文档/能力层_技能工具与插件.md) §3 — Plugin 中间件系统
- [开发指南](../../../docs/开发与部署/开发指南.md) §3 — Plugin 开发规范
- 用户插件目录：[`data/plugins/README.md`](../../../data/plugins/README.md)
- 示例插件：[`debug_logger/`](./debug_logger/)
