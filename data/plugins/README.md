# data/plugins — 用户插件目录

把自定义插件文件夹放到这里，即可被 Crescent Grimoire 发现并**运行时加载**，无需修改仓库或重新安装。

## 目录结构

```
data/plugins/<plugin_id>/
├── __init__.py     # 可选：__plugin_name__ / __plugin_description__ / __plugin_version__
├── plugin.py       # 必须：导出 get_plugin_class()
└── plugin.json     # 可选清单（优先级高于 __init__.py 元信息）
```

## 最小示例

```python
# data/plugins/my_plugin/plugin.py
from crescent.capability.extension.base_plugin import BasePlugin, HookContext


class MyPlugin(BasePlugin):
    name = "my_plugin"
    description = "阻止危险命令"

    async def on_tool_call(self, ctx: HookContext) -> HookContext:
        if ctx.data.get("tool_name") == "command_executor":
            params = ctx.data.get("params", {}) or {}
            if "rm -rf" in str(params.get("command", "")):
                ctx.blocked = True
                ctx.block_reason = "检测到危险命令"
        return ctx


def get_plugin_class() -> type[MyPlugin]:
    return MyPlugin
```

## 加载方式

- **运行时加载**（推荐，立即生效）：

  ```bash
  curl -X POST http://127.0.0.1:8127/api/plugins/reload
  ```

  或在「插件管理」页面点击 **重新扫描** / **安装插件 → 加载**。

- **重启后自动发现**：应用启动时会扫描 `data/plugins/`，无需额外操作。

## 注意

- 插件代码以 Python 直接执行，请只放可信插件。
- 修改插件源码后点击 **重载** 即可生效（会自动清理模块与字节码缓存）。
- 卸载插件只移出运行态，不会删除此目录下的文件。

完整开发说明见 [`src/crescent/plugins/README.md`](../../src/crescent/plugins/README.md)。
