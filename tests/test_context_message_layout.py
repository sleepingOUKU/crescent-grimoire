"""上下文组装布局测试 — 验证主人 2026-09-03 改动的 5 个点：

1. 用户记忆移到会话历史之后（不是 system 后立即）
2. 自动匹配 skill 移到会话历史之后（与记忆一起作为 task 级稳定段，
   最终位置：全部 detail_loops 之后、tail 之前）
3. user 发言（创建任务那条）带发言时间戳
4. 「【当前用户最新消息】」标签去掉，改为**每个用户输入统一加「【用户消息】」前缀**
   （当前任务实时组装与前序任务回灌共用同一渲染，字节一致 → 任务切换缓存不失效；
   独立 user message 置于 loops 之前，从第 2 轮起进入缓存前缀）
5. token_budget 唯一配置（context_window 来源），代码默认 200k

验证策略：mock 重型加载，直接调用 ContextManager.build() 检查 messages 结构。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.context_manager import ContextManager
from crescent.models.context import ChatMessage, StableContext
from crescent.models.task import AgentLoop, Task


def _make_manager() -> ContextManager:
    """构造一个 IO 全 mock 的 ContextManager。"""
    storage = MagicMock()
    storage.read_session_pinned = AsyncMock(return_value=[])
    memory_store = MagicMock()
    memory_store.version = 0
    memory_store.get_new_entries_since = MagicMock(return_value=[])
    return ContextManager(storage_manager=storage, memory_store=memory_store), storage


def _fold_record(text: str) -> dict:
    """一条折叠记录（coverage + 正文），对应 models.context.FoldRecord。"""
    return {
        "id": 1,
        "coverage": {
            "from": {"task_id": "t0", "loop_index": 1},
            "to": {"task_id": "t0", "loop_index": 2},
        },
        "text": text,
    }


def _patch_heavy_loaders(
    cm: ContextManager,
    *,
    user_memory: str = "用户记忆示例",
    workspace_memory: str = "",
    skill_guidance: str = "# 任务指导（Skill 示例）\n\n描述",
    prev_task_turns: list | None = None,
    fold_records: list | None = None,
    task_index: list | None = None,
) -> None:
    """mock 重型加载，直接给定稳定字段。"""

    async def fake_build_stable(task, slim=False, dialect=None, **_kwargs):
        # chat 模式会额外传 memory_exclude_keys / related_memory_n（⑥ 合并召回），
        # 本 mock 直接给定稳定字段，忽略这两个参数。
        return StableContext(
            system_prompt="人设系统提示",
            user_memory_text=user_memory,
            workspace_memory_text=workspace_memory,
            skill_guidance=skill_guidance,
        )

    cm._build_stable_context = AsyncMock(side_effect=fake_build_stable)
    cm._load_session_context = AsyncMock(
        return_value={
            "fold_records": fold_records or [],
            "task_index": task_index or [],
            "prev_task_turns": prev_task_turns or [],
            "cursor": {},
        }
    )
    cm._resolve_dynamic_tools_instruction = MagicMock(return_value="")
    cm._process_images = AsyncMock(side_effect=lambda msgs: msgs)


def _msg_texts(messages: list[ChatMessage]) -> list[str]:
    return [m.text_content for m in messages]


# ═══════════════════════════════════════════════════════════════════════════════
# 1 + 2：记忆 / Skill 在会话历史之后
# ═══════════════════════════════════════════════════════════════════════════════


class TestMemoryAndSkillPosition:
    @pytest.mark.asyncio
    async def test_memory_skill_after_session_history(self):
        """用户记忆 + 工作区记忆 + Skill 应该出现在 prev_task_turns 之后，
        而不是紧跟 system 之后。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(
            cm,
            user_memory="用户养了一只猫",
            skill_guidance="## 任务指导\n示例 skill 内容",
            prev_task_turns=[
                {
                    "task_id": "t_prev_1",
                    "description": "上一个任务",
                    "result": "上轮结果",
                    "loops": [],
                },
            ],
            fold_records=[_fold_record("[执行概况] 游标之前历史的承接口")],
        )

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="当前任务",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)
        texts = _msg_texts(ctx.messages)

        # 定位关键段
        system_idx = 0  # system 永远是 [0]
        prev_idx = next(i for i, t in enumerate(texts) if "上一个任务" in t)
        # task_context = memory + skill 合并为同一 message，所以 mem_idx 和 skill_idx 相等
        mem_idx = next(i for i, t in enumerate(texts) if "用户养了一只猫" in t)
        skill_idx = next(i for i, t in enumerate(texts) if "## 任务指导" in t)
        assert mem_idx == skill_idx, "memory 和 skill 应在同一 message（task_context）"
        tail_idx = next(i for i, t in enumerate(texts) if "## 当前时间" in t)

        # 顺序：system → fold_records → prev_task_turns → task_context(memory+skill) → tail
        assert system_idx < prev_idx < mem_idx < tail_idx, (
            f"顺序错乱: system={system_idx}, prev={prev_idx}, "
            f"task_context={mem_idx}, tail={tail_idx}"
        )
        # 折叠记录紧跟 system，作为游标之前历史的承接口
        overview_idx = next(i for i, t in enumerate(texts) if "[执行概况]" in t)
        assert overview_idx == 1 < prev_idx

    @pytest.mark.asyncio
    async def test_memory_skill_after_prev_task_turns(self):
        """回归保护：memory + skill 必须出现在 prev_task_turns 之后。

        即使没有执行概况（尚未发生过折叠），prev_task 描述之后才是 task_context，
        而不是把 task_context 放在 history 之前（旧的 [2] 设计 bug）。
        """
        cm, _storage = _make_manager()
        _patch_heavy_loaders(
            cm,
            user_memory="用户养了一只猫",
            skill_guidance="skill 内容",
            prev_task_turns=[
                {"task_id": "t_prev_1", "description": "前序任务描述", "result": "", "loops": []},
            ],
        )

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="当前任务",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)
        texts = _msg_texts(ctx.messages)

        # 定位关键段
        system_idx = 0  # system 永远是 [0]
        prev_idx = next(i for i, t in enumerate(texts) if "前序任务描述" in t)
        task_ctx_idx = next(i for i, t in enumerate(texts) if "用户养了一只猫" in t)

        # task_context 应该在 prev_task 之后，不应该比 system 之后立即更靠前
        assert system_idx < prev_idx < task_ctx_idx, (
            f"task_context 应在 prev_task 之后: "
            f"system={system_idx}, prev={prev_idx}, task_ctx={task_ctx_idx}"
        )
        # 且 task_context 不应该是 system 后立即（除非 prev_task 为空）
        # 由于有 prev_task，task_context 至少在 [2] 之后
        assert task_ctx_idx >= 2, (
            f"task_context 应在 prev_task 之后，至少索引 2；实际: {task_ctx_idx}"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# 3：user 发言带时间戳
# ═══════════════════════════════════════════════════════════════════════════════


class TestTaskInputTimestamp:
    @pytest.mark.asyncio
    async def test_task_input_includes_creation_time(self):
        """task.description 应该带 `## 发言时间：` 前缀，时间来自 task.created_at。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm, prev_task_turns=[])

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="你好啊",
            created_at="2026-09-03T09:45:33.123456+08:00",
        )
        ctx = await cm.build(task)
        text = "\n".join(_msg_texts(ctx.messages))

        # 合并到 tail 后，task_input 出现在 tail message 内
        assert "## 发言时间：2026-09-03 09:45:33" in text
        assert "你好啊" in text

    @pytest.mark.asyncio
    async def test_task_input_time_strips_microseconds_and_timezone(self):
        """时间戳去掉微秒和时区（减少 token）。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm, prev_task_turns=[])

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="hi",
            created_at="2026-09-03T09:45:33.987654+08:00",
        )
        ctx = await cm.build(task)
        text = "\n".join(_msg_texts(ctx.messages))

        # 不应包含微秒和时区标记
        assert ".987654" not in text
        assert "+08:00" not in text
        assert "## 发言时间：2026-09-03 09:45:33" in text

    @pytest.mark.asyncio
    async def test_sub_agent_task_input_includes_boundary_label(self):
        """子 Agent 的 task_input 仍带「【你的任务】」边界标注（不丢功能）。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm)

        task = Task(
            task_id="parent_001__sub_0_agent_1",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="子任务目标",
            created_at="2026-09-03T09:45:33",
            metadata={"is_sub_agent": True, "parent_snapshot": "父快照"},
        )
        ctx = await cm.build(task)
        text = "\n".join(_msg_texts(ctx.messages))

        assert "## 发言时间：2026-09-03 09:45:33" in text
        assert "【你的任务】" in text
        assert "子任务目标" in text


# ═══════════════════════════════════════════════════════════════════════════════
# 4：「【当前用户最新消息】」去掉，每个用户输入统一加「【用户消息】」前缀
# ═══════════════════════════════════════════════════════════════════════════════


class TestUnifiedUserMessagePrefix:
    @pytest.mark.asyncio
    async def test_no_current_user_latest_message_label(self):
        """消息流中不应该出现「【当前用户最新消息】」标签。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm, prev_task_turns=[])

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="你好啊",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)
        text = "\n".join(_msg_texts(ctx.messages))

        assert "【当前用户最新消息】" not in text

    @pytest.mark.asyncio
    async def test_task_input_is_standalone_user_message(self):
        """task_input 是独立的 user message（【用户消息】+ 发言时间 + 内容），
        位于 tail 之前——从第 2 轮循环起进入缓存前缀，而不是每轮随 tail 重发。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm, prev_task_turns=[])

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="你好啊",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)

        msg_with_time = None
        msg_with_tail = None
        for msg in ctx.messages:
            if msg.role != "user":
                continue
            if "## 发言时间：" in msg.text_content:
                msg_with_time = msg
            if "## 当前时间" in msg.text_content:
                msg_with_tail = msg

        assert msg_with_time is not None, "找不到带发言时间戳的用户消息"
        assert msg_with_tail is not None, "找不到带当前时间的尾消息"
        assert msg_with_time is not msg_with_tail, (
            "task_input 应为独立 user message（tail 每轮重生成且位置随 loop 后移，"
            "合并进 tail 会让 task_input 每轮都是新内容，缓存收益为零）"
        )
        # task_input 位于 tail 之前（进入缓存前缀）
        assert ctx.messages.index(msg_with_time) < ctx.messages.index(msg_with_tail)
        # 统一前缀 + 发言时间 + 内容
        expected_prefix = "【用户消息】\n## 发言时间：2026-09-03 09:45:33\n"
        assert msg_with_time.text_content.startswith(expected_prefix)
        assert "你好啊" in msg_with_time.text_content

    @pytest.mark.asyncio
    async def test_task_input_stable_across_loops_in_same_task(self):
        """同一 task 内多轮循环，task_input 消息内容字节一致（append-only 前缀）。"""
        cm, _storage = _make_manager()
        _patch_heavy_loaders(cm, prev_task_turns=[])

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="稳定任务",
            created_at="2026-09-03T09:45:33",
        )

        # loop 1
        ctx1 = await cm.build(task)
        input1 = next(
            m for m in ctx1.messages if m.role == "user" and "## 发言时间：" in m.text_content
        )

        # 模拟执行一轮后，loops 增加
        task.agent_loops = [
            AgentLoop(
                loop_index=1,
                thinking={"thinking": "思考1", "result": ""},
                execute={"tool_name": "echo", "tool_params": {}, "tool_result": "ok"},
            )
        ]

        # loop 2
        ctx2 = await cm.build(task)
        input2 = next(
            m for m in ctx2.messages if m.role == "user" and "## 发言时间：" in m.text_content
        )

        # task_input 消息在 loop 1 和 loop 2 之间字节一致（缓存前缀）
        assert input1.text_content == input2.text_content
        assert "稳定任务" in input1.text_content

    @pytest.mark.asyncio
    async def test_prev_task_replay_matches_live_form(self):
        """前序任务回灌与实时组装字节一致（任务切换缓存不失效的核心）。

        实时：_build_messages 用 task.created_at 渲染当前输入；
        回灌：_build_prev_task_messages 用 task_result.created_at 渲染同一描述。
        两者必须产出相同的「【用户消息】\n## 发言时间：...」形态。
        """
        cm, _storage = _make_manager()
        _patch_heavy_loaders(
            cm,
            prev_task_turns=[
                {
                    "task_id": "t_prev",
                    "description": "帮我查天气",
                    "result": "结果",
                    "created_at": "2026-09-03T09:45:33",
                    "loops": [],
                },
            ],
        )

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="帮我查天气",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)

        user_msgs = [
            m.text_content
            for m in ctx.messages
            if m.role == "user" and "【用户消息】" in m.text_content
        ]
        assert len(user_msgs) == 2, "应有 2 条【用户消息】（前序回灌 + 当前任务）"
        assert user_msgs[0] == user_msgs[1], (
            "同一描述 + 同一发言时间，回灌与实时形态必须字节一致"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# 5：token_budget 唯一配置（context_window 来源），代码默认 100k
# ═══════════════════════════════════════════════════════════════════════════════


class TestCompressionConfigDefaults:
    def test_compression_config_default_token_budget(self):
        """CompressionConfig 默认 token_budget = 100000。"""
        from crescent.models.context import CompressionConfig

        cfg = CompressionConfig()
        assert cfg.token_budget == 100000
        assert cfg.compress_trigger_ratio == 0.85
        # 默认触发阈值 = 100000 * 0.85 = 85000（远高于普通任务 token 数）
        assert int(cfg.token_budget * cfg.compress_trigger_ratio) == 85000

    def test_config_manager_default_token_budget(self):
        """ConfigManager.get_compression_config 默认值 100000（不是 8000）。

        修复前 bug：默认值 8000 远低于设计的全窗口装载，导致 trigger_threshold 极低，
        普通任务也会触发压缩（实际日志显示 total_tokens 只有几千）。
        """
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager(config_path="/nonexistent/path.json")
        # config 中没有 compression.sync_token_threshold 也没有 context.token_budget 时
        cm._data = {}  # 强制空配置
        cfg = cm.get_compression_config()
        assert cfg.token_budget == 100000
        # 未显式配置 → 允许被模型 context_window 覆盖
        assert cfg.token_budget_from_config is False

    def test_config_manager_picks_up_explicit_token_budget(self):
        """config 中显式配置时优先使用，并标记为不可被模型窗口覆盖。"""
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager(config_path="/nonexistent/path.json")
        cm._data = {"compression": {"sync_token_threshold": 128000}}
        cfg = cm.get_compression_config()
        assert cfg.token_budget == 128000
        assert cfg.token_budget_from_config is True

    def test_legacy_context_token_budget_is_ignored(self):
        """旧 context.token_budget 不再参与（P0-A：曾以 65536 静默压低窗口）。

        预算唯一来源改为：compression.sync_token_threshold → 模型 context_window
        → 代码默认 100K；保留旧字段读取会使前端看不到的隐藏配置压低全窗口装载。
        """
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager(config_path="/nonexistent/path.json")
        cm._data = {"context": {"token_budget": 96000}}
        cfg = cm.get_compression_config()
        assert cfg.token_budget == 100000
        assert cfg.token_budget_from_config is False

    def test_new_takes_precedence_over_legacy(self):
        """compression.sync_token_threshold 优先于已废弃的 context.token_budget。"""
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager(config_path="/nonexistent/path.json")
        cm._data = {
            "compression": {"sync_token_threshold": 100000},
            "context": {"token_budget": 50000},
        }
        cfg = cm.get_compression_config()
        assert cfg.token_budget == 100000

    def test_dynamic_budget_follows_model_context_window(self):
        """未显式配置时，预算按实际路由模型的 context_window 校正。"""
        cm, _storage = _make_manager()
        engine = MagicMock()
        engine.get_context_window = MagicMock(return_value=128000)
        cm._llm_engine = engine

        cm._apply_dynamic_token_budget()

        assert cm._config.token_budget == 128000
        engine.get_context_window.assert_called_once_with("agent_loop")

    def test_dynamic_budget_respects_explicit_config(self):
        """用户显式配置（token_budget_from_config）时不被模型窗口覆盖。"""
        cm, _storage = _make_manager()
        cm._config.token_budget = 60000
        cm._config.token_budget_from_config = True
        engine = MagicMock()
        engine.get_context_window = MagicMock(return_value=128000)
        cm._llm_engine = engine

        cm._apply_dynamic_token_budget()

        assert cm._config.token_budget == 60000
        engine.get_context_window.assert_not_called()

    def test_dynamic_budget_tolerates_engine_without_window(self):
        """拿不到模型窗口（引擎不支持/未注册）时沿用当前预算，不抛异常。"""
        cm, _storage = _make_manager()
        engine = MagicMock()
        engine.get_context_window = MagicMock(side_effect=RuntimeError("no model"))
        cm._llm_engine = engine
        before = cm._config.token_budget

        cm._apply_dynamic_token_budget()

        assert cm._config.token_budget == before


# ═══════════════════════════════════════════════════════════════════════════════
# 整体消息顺序
# ═══════════════════════════════════════════════════════════════════════════════


class TestOverallMessageLayout:
    @pytest.mark.asyncio
    async def test_message_order(self):
        """完整消息顺序：system → fold_records → prev_tasks → task_input → loops → memory/skill → tail。

        task_input 为独立 user message（【用户消息】+ 发言时间）；memory/skill
        置于全部 detail_loops 之后、tail 之前（任务内字节稳定，跨任务变化只
        影响 tail 前这一段）：
        - [0] system
        - [1..k] fold_records（折叠记录，仅在发生过折叠后出现）
        - [k+1] 任务索引（已折叠覆盖的已完成任务）
        - [2..K] prev_task_turns
        - [K+1] task_input（【用户消息】+ 发言时间）
        - [K+2..N] detail_loops
        - [N+1] memory + skill (task_context)
        - [N+2] tail = Pinned + 动态工具 + 时间 + 格式提醒
        """
        cm, _storage = _make_manager()
        _patch_heavy_loaders(
            cm,
            user_memory="记忆",
            skill_guidance="skill",
            prev_task_turns=[
                {"task_id": "t1", "description": "前序描述", "result": "前序结果", "loops": []},
            ],
            fold_records=[_fold_record("[执行概况]")],
            task_index=[
                {
                    "task_id": "t0",
                    "description": "已折叠任务",
                    "result": "已折叠结论",
                    "created_at": "2026-09-03T09:00:00",
                }
            ],
        )

        task = Task(
            task_id="t_now",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="当前任务描述",
            created_at="2026-09-03T09:45:33",
        )
        ctx = await cm.build(task)
        texts = _msg_texts(ctx.messages)

        # 1. system 在 [0]
        assert texts[0].startswith("人设系统提示")

        # 2. 折叠记录紧跟 system，任务索引紧随其后，二者都在前序任务轮次之前
        assert texts[1] == "【历史折叠记录 1｜覆盖 t0#1 → t0#2】\n[执行概况]"
        summary_idx = 1
        index_idx = next(i for i, t in enumerate(texts) if t.startswith("## 任务索引"))
        assert "已折叠任务" in texts[index_idx]
        assert "已折叠结论" in texts[index_idx]
        assert summary_idx < index_idx
        prev_idx = next(i for i, t in enumerate(texts) if "前序描述" in t)
        assert index_idx < prev_idx

        # 3. task_input 独立消息，位于前序任务之后
        task_input_idx = next(
            i for i, t in enumerate(texts) if "## 发言时间：2026-09-03 09:45:33" in t
        )
        tail_idx = next(i for i, t in enumerate(texts) if "## 当前时间" in t)
        assert prev_idx < task_input_idx < tail_idx
        assert texts[task_input_idx].startswith("【用户消息】")
        assert "当前任务描述" in texts[task_input_idx]
        # task_input 不在 tail 内（tail 每轮重生成）
        assert "当前任务描述" not in texts[tail_idx]

        # 4. memory/skill 在 task_input 之后、tail 之前
        task_ctx_idx = next(
            i for i, t in enumerate(texts) if "记忆" in t and "skill" in t
        )
        assert task_input_idx < task_ctx_idx < tail_idx


# ═══════════════════════════════════════════════════════════════════════════════
# 6：子 Agent slim 路径的系统角色（方案 A：固定执行规范替代人设）
# ═══════════════════════════════════════════════════════════════════════════════


class TestSubAgentStableContextRole:
    """子 Agent（slim=True）不加载工作区/全局人设，系统角色为固定执行规范。

    子 Agent 输出仅被父 Agent 消费：表达类人设规则是死重，「主动向用户
    澄清」类规则与子任务自主完成契约冲突（详见 _SUB_AGENT_ROLE_PROMPT 注释）。
    """

    @pytest.mark.asyncio
    async def test_slim_uses_fixed_spec_not_persona(self):
        cm, _ = _make_manager()
        cm._load_workspace_persona = AsyncMock(return_value="工作区人设内容")
        cm._load_user_memories = AsyncMock(return_value="用户记忆内容")
        cm._resolve_workspace_context = AsyncMock(return_value=("", "", None, None))

        sub_task = Task(
            task_id="t1__sub_0_a",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            description="查数据",
            metadata={"is_sub_agent": True},
        )
        stable = await cm._build_stable_context(sub_task, slim=True)

        # 人设与用户记忆均不加载
        cm._load_workspace_persona.assert_not_awaited()
        cm._load_user_memories.assert_not_awaited()
        # 系统角色是固定执行规范，不含任何人设内容
        assert "子 Agent 执行规范" in stable.system_prompt
        assert "工作区人设内容" not in stable.system_prompt

    @pytest.mark.asyncio
    async def test_main_task_still_loads_persona(self):
        cm, _ = _make_manager()
        cm._load_workspace_persona = AsyncMock(return_value="工作区人设内容")
        cm._load_user_memories = AsyncMock(return_value="")
        cm._resolve_workspace_context = AsyncMock(return_value=("", "", None, None))

        task = Task(
            task_id="t1",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            description="查数据",
        )
        stable = await cm._build_stable_context(task)

        cm._load_workspace_persona.assert_awaited_once()
        assert stable.system_prompt.startswith("工作区人设内容")
        assert "子 Agent 执行规范" not in stable.system_prompt


class TestSystemTriggerInjection:
    """系统触发（主动消息/定时触发）以 system 角色注入，不冒充用户发言。

    2026-10-13 修复：主动消息曾被当作用户输入送进 agent_loop，Agent 于是
    「回答自己说的话」（日志 reasoning 明确感到 odd）。现在其 content 是系统指令，
    当前轮注入与历史回灌都按 system 角色 /【系统触发】渲染。
    """

    def test_proactive_task_injects_system_role(self):
        cm, _ = _make_manager()
        task = Task(
            task_id="t1",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            description="请顺着最近的话题主动开口说句话。",
            metadata={"trigger_type": "proactive"},
        )

        msg = cm._build_user_input_message(task)

        assert msg.role == "system"
        assert "【系统触发·主动聊天】" in msg.content
        assert msg.content.endswith("请顺着最近的话题主动开口说句话。")

    def test_schedule_task_injects_system_role(self):
        cm, _ = _make_manager()
        task = Task(
            task_id="t2",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            description="提醒用户喝水。",
            metadata={"trigger_type": "schedule"},
        )

        msg = cm._build_user_input_message(task)

        assert msg.role == "system"
        assert "【系统触发·定时任务】" in msg.content

    def test_normal_user_task_keeps_user_role(self):
        cm, _ = _make_manager()
        task = Task(
            task_id="t3",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            description="你好",
        )

        msg = cm._build_user_input_message(task)

        assert msg.role == "user"
        assert "【用户消息】" in msg.content

    def test_prev_turn_renders_system_trigger(self):
        cm, _ = _make_manager()
        turns = [
            {
                "task_id": "t1",
                "description": "请顺着最近的话题说句话。",
                "result": "今天天气不错呀",
                "created_at": "2026-10-13T10:00:00",
                "message_type": "proactive_message",
                "loops": [],
            },
            {
                "task_id": "t2",
                "description": "你好",
                "result": "你好呀",
                "created_at": "2026-10-13T10:05:00",
                "message_type": "user_text",
                "loops": [],
            },
        ]

        messages = cm._build_prev_task_messages(turns)

        # 第一轮（系统触发）以 system 角色回灌，第二、三轮（用户）仍是 user
        assert messages[0].role == "system"
        assert "【系统触发·主动聊天】" in messages[0].content
        assert "user" in [m.role for m in messages]
        assert any("【用户消息】" in m.content for m in messages)
