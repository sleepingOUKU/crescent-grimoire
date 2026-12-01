#!/usr/bin/env python3
"""
检查插件系统状态并给出修复建议。

此脚本检查:
1. 插件搜索目录是否存在（内置 src/crescent/plugins/ + 用户 data/plugins/）
2. PluginManager 是否能发现并加载插件
3. API 是否返回插件列表
4. 应用是否正在运行

提示：新增/修改插件后无需重启，调用 POST /api/plugins/reload 或在插件页
点击「重新扫描」即可运行时加载。
"""

import subprocess
import sys


def print_section(title):
    """打印分隔线标题。"""
    print("\n" + "=" * 70)
    print(f" {title}".center(70))
    print("=" * 70)


def check_plugin_directories():
    """检查插件搜索目录与已发现的插件文件夹。"""
    print_section("步骤 1: 检查插件搜索目录")

    try:
        from crescent.capability.extension.plugin_loader import PluginLoader

        loader = PluginLoader()
        directories = loader.directories
        if not directories:
            print("❌ 未配置任何插件搜索目录")
            return False

        print(f"✓ 插件搜索目录 ({len(directories)} 个):")
        for directory in directories:
            mark = "✓" if directory.is_dir() else "（不存在）"
            print(f"  {mark} {directory}")

        infos = loader.discover_all()
        if not infos:
            print("\n⚠️  warning: 未发现任何插件文件夹")
            print("\n解决方案:")
            print("  1. 目录结构须为 <dir>/<plugin_id>/plugin.py")
            print("  2. plugin.py 须导出 get_plugin_class()")
            return False

        print(f"\n✓ 发现 {len(infos)} 个插件:")
        for info in infos:
            location = info.path or info.entry_point
            print(f"  - {info.plugin_id} [{info.source}] {location}")

        debug_plugin_found = any(info.plugin_id == "debug_logger" for info in infos)
        if debug_plugin_found:
            print("\n✓ debug_logger 插件文件夹已发现")
            return True
        print("\n⚠️  warning: 未发现 debug_logger 插件文件夹")
        return False
    except Exception as e:
        print(f"❌ 检查插件目录时出错: {e}")
        return False


def test_plugin_manager():
    """测试 PluginManager 是否能发现并加载插件。"""
    print_section("步骤 2: 测试 PluginManager")

    try:
        from crescent.capability.extension.plugin_manager import PluginManager

        pm = PluginManager()
        pm.discover()

        plugins = pm.list_plugins()
        if not plugins:
            print("❌ PluginManager 未发现任何插件")
            print("\n可能原因:")
            print("  1. 插件文件夹结构不正确（缺少 plugin.py）")
            print("  2. 插件加载过程中发生错误（见上面的 WARNING 日志）")
            return False

        print(f"✓ PluginManager 加载了 {len(plugins)} 个插件:")
        for plugin in plugins:
            print(f"  - {plugin['name']}: {plugin['description']}")

        debug_plugin_loaded = any(p["name"] == "debug_logger" for p in plugins)
        if debug_plugin_loaded:
            print("\n✓ debug_logger 插件已成功加载")
            return True
        print("\n⚠️  warning: debug_logger 插件未加载")
        return False
    except ImportError as e:
        print(f"❌ 导入 PluginManager 失败: {e}")
        print("\n请确保项目已正确安装: pip install -e .")
        return False
    except Exception as e:
        print(f"❌ 测试 PluginManager 时出错: {e}")
        import traceback

        traceback.print_exc()
        return False


def check_api_endpoint():
    """检查 API 是否返回插件列表。"""
    print_section("步骤 3: 检查 API 端点")

    result = None
    try:
        result = subprocess.run(
            ["curl", "-s", "http://localhost:8127/api/plugins"],
            capture_output=True,
            text=True,
            timeout=5,
        )

        if result.returncode != 0:
            print("❌ 无法连接到 API 服务器")
            print("\n可能原因: 应用未启动，或端口 8127 被占用")
            print("解决方案: 启动应用 python3 -m crescent.main")
            return None

        import json

        plugins = json.loads(result.stdout)
        if not plugins:
            print("❌ API 返回空插件列表")
            print("\n解决方案: 调用 POST /api/plugins/reload 重新扫描插件目录")
            return False

        print(f"✓ API 返回 {len(plugins)} 个插件:")
        for plugin in plugins:
            print(
                f"  - {plugin['name']}: enabled={plugin.get('enabled', 'N/A')}, "
                f"source={plugin.get('source', 'N/A')}, "
                f"hooks={len(plugin.get('hooks', []))}个"
            )

        if any(p["name"] == "debug_logger" for p in plugins):
            print("\n✓ debug_logger 插件可通过 API 访问")
            return True
        print("\n⚠️  warning: debug_logger 插件不在 API 响应中")
        return False
    except subprocess.TimeoutExpired:
        print("❌ API 请求超时")
        return None
    except Exception as e:
        if result is not None:
            import json

            try:
                json.loads(result.stdout)
            except json.JSONDecodeError:
                print("❌ API 返回无效的 JSON")
                print(f"\n原始响应: {result.stdout[:200]}")
                return None
        if isinstance(e, FileNotFoundError):
            print("❌ curl 命令未找到")
            print("\n请安装 curl 或直接访问 http://localhost:8127/api/plugins")
            return None
        print(f"❌ 检查 API 时出错: {e}")
        return None


def check_app_running():
    """检查应用是否正在运行。"""
    print_section("步骤 4: 检查应用状态")

    try:
        result = subprocess.run(["ps", "aux"], capture_output=True, text=True)
        app_processes = [
            line
            for line in result.stdout.split("\n")
            if "python" in line.lower()
            and ("main.py" in line or "crescent" in line)
            and "grep" not in line
        ]

        if not app_processes:
            print("⚠️  warning: 未发现正在运行的应用进程")
            print("\n建议: 启动应用 python3 -m crescent.main")
            return False

        print(f"✓ 发现 {len(app_processes)} 个应用进程")
        print("\n💡 提示: 新增/修改插件后无需重启，调用 POST /api/plugins/reload")
        print("   或在插件管理页面点击「重新扫描」即可运行时加载")
        return True
    except Exception as e:
        print(f"❌ 检查应用状态时出错: {e}")
        return None


def main():
    """运行所有检查步骤。"""
    print("\n" + "🔍 Crescent Grimoire 插件系统状态检查".center(70))

    results = []
    results.append(("插件目录", check_plugin_directories()))
    results.append(("PluginManager 加载", test_plugin_manager()))

    api_result = check_api_endpoint()
    results.append(("API 端点", api_result))
    results.append(("应用状态", check_app_running()))

    print_section("检查结果汇总")

    all_passed = True
    for test_name, passed in results:
        if passed is None:
            status = "⚠️  跳过"
        elif passed:
            status = "✅ 通过"
        else:
            status = "❌ 失败"
            all_passed = False
        print(f"{test_name:<20} {status}")

    print()
    if all_passed:
        print("🎉 所有检查通过！插件系统工作正常。")
        print("您应该能在插件管理页面看到 debug_logger 插件。")
        print()
        return 0

    print("⚠️  部分检查失败，请查看上述错误信息。")
    print()
    print("常见解决方案:")
    print("  1. 确认插件结构: <dir>/<plugin_id>/plugin.py (含 get_plugin_class())")
    print("  2. 运行时重新扫描: POST /api/plugins/reload")
    print("  3. 查看文档: src/crescent/plugins/README.md")
    print()
    return 1


if __name__ == "__main__":
    sys.exit(main())
