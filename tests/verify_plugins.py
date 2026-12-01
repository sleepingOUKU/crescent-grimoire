#!/usr/bin/env python3
"""
快速验证插件系统是否正常工作。

此脚本检查:
1. 插件搜索目录与插件文件夹是否就位
2. PluginManager 是否能发现并加载插件
3. 所有钩子点是否都能被触发

使用方法:
    python3 tests/verify_plugins.py

预期输出:
    - 发现的插件列表
    - 每个钩子的调用日志
"""

import logging
import sys

# 配置日志
logging.basicConfig(level=logging.INFO, format="%(levelname)-5s | %(name)s | %(message)s")


def check_plugin_directories():
    """检查插件搜索目录与插件文件夹。"""
    print("=" * 60)
    print("步骤 1: 检查插件搜索目录")
    print("=" * 60)

    try:
        from crescent.capability.extension.plugin_loader import PluginLoader

        loader = PluginLoader()
        print(f"✓ 插件搜索目录 ({len(loader.directories)} 个):")
        for directory in loader.directories:
            mark = "✓" if directory.is_dir() else "（不存在）"
            print(f"  {mark} {directory}")

        infos = loader.discover_all()
        if not infos:
            print("❌ 未发现任何插件文件夹")
            return False

        print(f"\n✓ 发现 {len(infos)} 个插件:")
        for info in infos:
            print(f"  - {info.plugin_id} [{info.source}]: {info.description}")

        if any(info.plugin_id == "debug_logger" for info in infos):
            print("\n✓ debug_logger 插件文件夹已就位\n")
            return True
        print("\n⚠️  warning: 未发现 debug_logger 插件文件夹\n")
        return False
    except Exception as e:
        print(f"❌ 检查插件目录时出错: {e}\n")
        return False


def test_plugin_manager():
    """测试 PluginManager 是否能发现并加载插件。"""
    print("=" * 60)
    print("步骤 2: 测试 PluginManager")
    print("=" * 60)

    try:
        from crescent.capability.extension.plugin_manager import PluginManager

        pm = PluginManager()
        pm.discover()

        plugins = pm.list_plugins()
        if not plugins:
            print("❌ PluginManager 未发现任何插件")
            return False

        print(f"✓ PluginManager 加载了 {len(plugins)} 个插件:")
        for plugin in plugins:
            print(f"  - {plugin['name']}: {plugin['description']}")

        if any(p["name"] == "debug_logger" for p in plugins):
            print("\n✓ debug_logger 插件已成功加载\n")
            return True
        print("\n⚠️  warning: debug_logger 插件未加载\n")
        return False
    except ImportError as e:
        print(f"❌ 导入 PluginManager 失败: {e}\n")
        return False
    except Exception as e:
        print(f"❌ 测试 PluginManager 时出错: {e}\n")
        return False


async def test_all_hooks():
    """测试所有钩子点是否都能被触发。"""
    print("=" * 60)
    print("步骤 3: 测试所有钩子点")
    print("=" * 60)

    try:
        from crescent.capability.extension.base_plugin import HookContext
        from crescent.capability.extension.plugin_manager import PluginManager

        pm = PluginManager()
        pm.discover()

        hook_names = [
            "on_loop_start",
            "on_llm_request",
            "on_llm_response",
            "on_tool_call",
            "on_tool_result",
            "on_loop_end",
            "on_task_end",
        ]

        task_id = "verify-task-001"
        triggered_hooks = []

        for hook_name in hook_names:
            ctx = HookContext(task_id=task_id, loop_index=0, data={"test": "data"})
            await pm.fire(hook_name, ctx)
            triggered_hooks.append(hook_name)

        print(f"\n✓ 成功触发了 {len(triggered_hooks)}/{len(hook_names)} 个钩子点")
        if len(triggered_hooks) == len(hook_names):
            print("\n✓ 所有钩子点都正常工作\n")
            return True

        missing = set(hook_names) - set(triggered_hooks)
        print(f"\n⚠️  warning: 以下钩子点未被触发: {missing}\n")
        return False
    except Exception as e:
        print(f"❌ 测试钩子点时出错: {e}")
        import traceback

        traceback.print_exc()
        return False


async def main():
    """运行所有验证步骤。"""
    print("\n" + "🔍 Crescent Grimoire 插件系统验证工具".center(60))
    print()

    results = []
    results.append(("插件目录", check_plugin_directories()))
    results.append(("PluginManager 加载", test_plugin_manager()))
    results.append(("钩子点触发", await test_all_hooks()))

    print("=" * 60)
    print("验证结果汇总")
    print("=" * 60)

    all_passed = True
    for test_name, passed in results:
        status = "✅ 通过" if passed else "❌ 失败"
        print(f"{test_name:<20} {status}")
        if not passed:
            all_passed = False

    print()
    if all_passed:
        print("🎉 所有验证通过！插件系统工作正常。")
        print()
        print("下一步:")
        print("  1. 在实际应用中启用日志级别 INFO 或更低")
        print("  2. 新增/修改插件后调用 POST /api/plugins/reload 热加载")
        print("  3. 运行任务时观察日志输出，确认钩子被正确触发")
        print()
        return 0

    print("⚠️  部分验证失败，请检查上述错误信息。")
    print()
    print("故障排查:")
    print("  1. 插件结构须为 <dir>/<plugin_id>/plugin.py (含 get_plugin_class())")
    print("  2. 插件目录：src/crescent/plugins/ 与 data/plugins/")
    print("  3. 查看文档: src/crescent/plugins/README.md")
    print()
    return 1


if __name__ == "__main__":
    import asyncio

    sys.exit(asyncio.run(main()))
