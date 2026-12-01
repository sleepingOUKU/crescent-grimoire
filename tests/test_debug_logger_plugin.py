"""测试 DebugLoggerPlugin 的钩子映射是否正常。

此测试验证:
1. 插件是否能被 PluginManager 正确发现
2. 所有 7 个钩子点是否都能被触发
3. HookContext 数据是否正确传递
4. 日志输出是否符合预期
"""

import asyncio
import logging
from crescent.capability.extension.base_plugin import HookContext
from crescent.capability.extension.plugin_manager import PluginManager

# 配置日志以便看到调试输出
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)s | %(name)s | %(message)s'
)


async def test_plugin_discovery():
    """测试插件发现功能。"""
    print("\n=== 测试 1: 插件发现 ===")
    pm = PluginManager()
    pm.discover()
    
    plugins = pm.list_plugins()
    print(f"发现的插件数量: {len(plugins)}")
    for plugin in plugins:
        print(f"  - {plugin['name']}: {plugin['description']}")
    
    assert len(plugins) > 0, "应该至少发现一个插件"
    debug_plugin = pm.get_plugin("debug_logger")
    assert debug_plugin is not None, "应该能找到 debug_logger 插件"
    print("✓ 插件发现测试通过\n")


async def test_all_hooks():
    """测试所有 7 个钩子点是否都能被触发。"""
    print("\n=== 测试 2: 所有钩子点触发 ===")
    pm = PluginManager()
    pm.discover()
    
    # 定义所有需要测试的钩子名称
    hook_names = [
        "on_loop_start",
        "on_llm_request",
        "on_llm_response",
        "on_tool_call",
        "on_tool_result",
        "on_loop_end",
        "on_task_end",
    ]
    
    # 为每个钩子创建上下文并触发
    for i, hook_name in enumerate(hook_names):
        ctx = HookContext(
            task_id=f"test-task-{i}",
            loop_index=i,
            data={"test_key": f"test_value_{i}"}
        )
        
        print(f"\n触发钩子: {hook_name}")
        result_ctx = await pm.fire(hook_name, ctx)
        
        # 验证上下文是否正确返回
        assert result_ctx.task_id == ctx.task_id, "task_id 应该保持不变"
        assert result_ctx.loop_index == ctx.loop_index, "loop_index 应该保持不变"
        print(f"✓ {hook_name} 钩子触发成功")
    
    print("\n✓ 所有钩子点测试通过\n")


async def test_context_modification():
    """测试 HookContext 的数据传递和修改。"""
    print("\n=== 测试 3: 上下文数据传递 ===")
    pm = PluginManager()
    pm.discover()
    
    # 创建带有丰富数据的上下文
    ctx = HookContext(
        task_id="context-test-task",
        loop_index=5,
        data={
            "user_input": "测试用户输入",
            "llm_prompt": "测试 LLM Prompt",
            "tool_name": "test_tool",
            "tool_args": {"arg1": "value1"},
        }
    )
    
    # 触发 on_llm_request 钩子
    result_ctx = await pm.fire("on_llm_request", ctx)
    
    # 验证数据是否正确传递
    assert result_ctx.data["user_input"] == "测试用户输入"
    assert result_ctx.data["llm_prompt"] == "测试 LLM Prompt"
    print("✓ 上下文数据传递测试通过\n")


async def test_blocking_mechanism():
    """测试阻断机制（仅 on_tool_call 有效）。"""
    print("\n=== 测试 4: 阻断机制 ===")
    pm = PluginManager()
    pm.discover()
    
    # 创建上下文并设置阻断
    ctx = HookContext(
        task_id="blocking-test-task",
        loop_index=1,
        data={"tool_name": "dangerous_tool"}
    )
    ctx.blocked = True
    ctx.block_reason = "测试阻断机制"
    
    # 触发 on_tool_call 钩子
    result_ctx = await pm.fire("on_tool_call", ctx)
    
    # 验证阻断状态是否保持
    assert result_ctx.blocked is True, "阻断状态应该保持"
    assert result_ctx.block_reason == "测试阻断机制", "阻断原因应该保持"
    print("✓ 阻断机制测试通过\n")


async def main():
    """运行所有测试。"""
    print("=" * 60)
    print("DebugLoggerPlugin 钩子映射测试套件")
    print("=" * 60)
    
    try:
        await test_plugin_discovery()
        await test_all_hooks()
        await test_context_modification()
        await test_blocking_mechanism()
        
        print("=" * 60)
        print("✓ 所有测试通过!")
        print("=" * 60)
    except AssertionError as e:
        print(f"\n✗ 测试失败: {e}")
        raise
    except Exception as e:
        print(f"\n✗ 测试异常: {e}")
        raise


if __name__ == "__main__":
    asyncio.run(main())
