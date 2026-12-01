"""LoopGuardMixin — 循环终止 / 卡死 / 工具过度使用启发式。

判定哲学：异常循环的本质判据是「本轮没有带来新信息」，而非「调用长得像以前」。
据此分三层判据（全部只做**跨轮**判定；单轮并行调用是提示词鼓励的设计内行为）：

1. 结果指纹零增益（主判据）：本轮全部执行都存在「等价历史调用 + 相同结果」
   → 零增益轮。连续 2 轮软警告（loop.stuck_warning），第 3 轮强停。
2. 停止信号快速路径：工具通过 ToolCallResult.stop_signal 显式声明
   （StopSignalCode 封闭枚举——no_new_info / already_exists / unchanged）
   最近 5 轮内 ≥2 次 → 强停。**判定只读结构化字段，不扫描结果文本**
   （2026-09-20 误报：file_read 读入 loop_guard.py 源码/机制文档时结果文本
   恰好引用旧关键词被误判，见 models/stop_signal.py）。
3. 失败风暴：连续 4 次执行失败 → 强停（与循环分开定性，话术引导换方法）。
4. 写回归检测（M2c，doc 09）：病态写循环的定义是**状态不收敛**而非次数——
   file_write 内容 hash 回退到历史值（震荡 A→B→A）、写后内容与写前相同
   （无效写）、file_edit 恰好撤销此前编辑（反转）→ 首个事件软警告，
   累计 3 个事件强停。合法多编辑（内容单调演进）零误伤。

历史教训（2026-09-17 误报，日志 session 35d88408）：旧实现「同工具+参数相似
≥3 次」把当前轮自身也计入统计，一轮并行读 3 个文件即自我凑满阈值；且
token overlap 对路径类参数失效（共享目录前缀淹没文件名的区分度），同仓库
任意两个路径都被判「相似」。本版两个修正：只认跨轮等价 + 参数按语义分类
比较（结构性键精确相等，仅自由文本键模糊）。

硬上限口径（2026-09-18 重构，doc 09）：排除被裁槽位（culled_by_planner，
从未执行，与零增益判定同口径）；读写差异化——读类幂等不设上限（合法批量读
由 30 轮天花板 + 零增益 + 失败风暴兜底），写类保留计数刹车（阈值 20，定位是
「盲量刹车」，不是病态写循环的定义）。
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

from crescent.core.observability_log import truncate_middle
from crescent.models.task import AgentLoop, Task, loop_executes

logger = logging.getLogger(__name__)

# ── 循环防护常量（原散落在 task_agent.py，统一归口于此） ──
#: 写类工具累计调用硬上限（doc 09 D5：原 10 → 20。定位是「盲量刹车」——
#: 移除写独占裁剪后批量写合法化，满负荷每轮 5 写，20 = 4 轮撞线，正当批量
#: （重构/脚手架）通常 <20，更大的量本应走 delegation 或 command_executor
#: 脚本。读类不设上限（幂等，误杀合法批量读是 C4 教训）。
_TOOL_HARD_LIMIT_WRITE = 20
#: 写回归检测阈值（M2c）：首个回归事件软警告，累计 ≥ STOP 强停。
#: 3 的容忍度：偶发的「重写相同配置文件」只警告不停；真震荡循环
#: （A→B→A→B→…）每 2 次写产生 1 个事件，很快触顶。
_WRITE_REGRESSION_WARN = 1
_WRITE_REGRESSION_STOP = 3
_SIMILARITY_THRESHOLD = 0.6  # 自由文本参数相似度阈值（overlap coefficient）
_TOKEN_SPLIT_RE = re.compile(
    r'[\s,，。、;；:：!！?？""' "【】\\[\\]{}()（）/\\|·\\-_=+%&^$#@~`<>《》.]+"
)

# 零增益升级阈值：连续 N 轮零增益先警告，达到 STOP 强停
_ZERO_GAIN_WARN = 2
_ZERO_GAIN_STOP = 3
# 等价历史调用回看窗口（轮数，含当前轮）
_LOOKBACK_ROUNDS = 8
# 失败风暴：连续 N 次执行失败（跨轮累计，任一成功清零）
_FAILURE_STREAK = 4
# 停止信号：最近 N 轮内出现 ≥M 次工具自报停止信号
_STOP_SIGNAL_ROUNDS = 5
_STOP_SIGNAL_COUNT = 2
# 自由文本键：允许同义改写的自然语言参数，用 token overlap 比较；
# 其余键（path/url/pattern/id 等结构性标识）一律精确相等
_FREE_TEXT_KEYS = frozenset(
    {"query", "q", "keyword", "keywords", "content", "text", "command"}
)
# 天然变化键：比较时忽略（沿用旧 _params_similar 的剔除集）
_VOLATILE_KEYS = frozenset(
    {"run_at", "timestamp", "ts", "created_at", "updated_at", "schedule_id"}
)
# 规划器裁剪标记（response_parser._plan_tool_calls 的 err_slot.error）：
# 模型下一轮重发被裁调用是设计内重试，不计入重复或失败
_CULLED_ERROR = "culled_by_planner"
# 结果文本中天然变化的模式（command_executor 的 elapsed 行等）——参与指纹
# 前剔除，否则重复执行同一条命令永远判「结果不同」，零增益永远不触发
_VOLATILE_RESULT_RE = re.compile(r"elapsed[：:]?\s*\d+(?:\.\d+)?s", re.IGNORECASE)


def _tokenize_for_similarity(text: str) -> set[str]:
    """将文本分词为 token 集合，用于自由文本参数的模糊相似度比较。

    策略：按空白/标点切分为词元；对含 CJK 的长词元额外生成字符 bigram，
    使「最新位置」与「最新动态」能通过共享「最新」的 bigram 产生交集。
    """
    tokens = _TOKEN_SPLIT_RE.split(text.lower())
    result: set[str] = set()
    for t in tokens:
        if not t:
            continue
        result.add(t)
        # 含 CJK 且长度 > 2 的词元：追加字符 bigram 提升部分匹配的召回
        if len(t) > 2 and any("\u4e00" <= c <= "\u9fff" for c in t):
            for i in range(len(t) - 1):
                result.add(t[i : i + 2])
    return result


def _text_similar(v1: str, v2: str) -> bool:
    """自由文本相似：token overlap coefficient ≥ _SIMILARITY_THRESHOLD。"""
    t1 = _tokenize_for_similarity(v1)
    t2 = _tokenize_for_similarity(v2)
    if not t1 or not t2:
        return False
    return len(t1 & t2) / min(len(t1), len(t2)) >= _SIMILARITY_THRESHOLD


class LoopGuardMixin:
    """AgentLoop 循环终止与防护判定。"""

    def _should_continue(
        self, task: Task, loop: AgentLoop, max_iterations: int = 30
    ) -> bool:
        """判断是否需要继续下一轮循环。

        终止条件:
        1. 达到最大循环次数（max_iterations，配置化，默认 30）
        2. LLM 未调用工具（输出最终回复）
        3. 连续零增益 / 失败风暴 / 工具自报停止 / 工具过度使用（陷入循环）
        """
        if max_iterations is not None and loop.loop_index >= max_iterations - 1:
            logger.info(
                "Task %s 达到最大循环次数 %d，停止", task.task_id, max_iterations
            )
            return False
        if not loop_executes(loop):
            logger.debug(
                "Task %s loop %d: 无工具调用，停止循环", task.task_id, loop.loop_index
            )
            return False

        # 循环检测（零增益升级 / 停止信号 / 失败风暴），命中时自行设置
        # loop.force_stop / force_stop_reason / stuck_warning
        if self._detect_stuck_loop(task, loop):
            logger.info(
                "Task %s: 检测到循环（loop %d，原因 %s），标记 force_stop，下一轮注入提示",
                task.task_id,
                loop.loop_index,
                loop.force_stop_reason or "repeat",
            )
            return True  # 继续下一轮，让 LLM 生成最终回复

        # 单工具累计调用硬上限（写类专用，覆盖交替调用不同参数绕过相似检测的场景）
        if self._tool_overuse_hard_limit(task, loop):
            loop.force_stop = True
            loop.force_stop_reason = "overuse"
            logger.info(
                "Task %s: 写类工具超出累计硬上限 %d（loop %d），标记 force_stop，下一轮注入提示",
                task.task_id,
                _TOOL_HARD_LIMIT_WRITE,
                loop.loop_index,
            )
            return True  # 继续下一轮，让 LLM 生成最终回复

        return True

    @staticmethod
    def _tool_overuse_hard_limit(task: Task, current_loop: AgentLoop) -> bool:
        """硬限制：写类单工具累计调用达到上限时强制终止循环。

        口径（2026-09-18 重构，doc 09）：
        - 只统计**写类**调用（复用规划器的 _is_side_effect_call 分类，槽位
          结构 {tool_name, tool_params} 与 call 兼容）；读类幂等不设上限，
          否则满负荷批量读（每轮 5 个）3 轮撞线，误杀代码库分析这类最常见
          工作流（C4 教训）。
        - 排除被裁槽位（error == culled_by_planner，从未执行）——与零增益
          判定 _effective_execs 同口径；被裁调用多烧几轮不再提前掐死真实
          执行不足额度的任务（C2 修复）。
        - 失败执行仍计数（真实消耗了资源）；阈值 `>` 判定（第 21 次触发）。
        - 统计范围任务全生命周期：单轮多调用场景下只看 `loop.execute`
          （首条视图）会绕过上限（R5）。
        """
        from crescent.execution.agent_parts.response_parser import _is_side_effect_call

        current_execs = LoopGuardMixin._effective_execs(current_loop)
        if not current_execs:
            return False

        counts: dict[str, int] = {}
        for loop in task.agent_loops:
            for ex in LoopGuardMixin._effective_execs(loop):
                if not _is_side_effect_call(ex):
                    continue  # 读类不限（D3：幂等，其它层已兜底）
                name = ex.get("tool_name", "")
                if name:
                    counts[name] = counts.get(name, 0) + 1

        for tool_name in {
            ex.get("tool_name", "") for ex in current_execs if ex.get("tool_name")
        }:
            count = counts.get(tool_name, 0)
            if count > _TOOL_HARD_LIMIT_WRITE:
                logger.info(
                    "Task %s: 写类工具 %s 累计调用 %d 次（超出硬上限 %d），强制停止（loop %d）",
                    task.task_id,
                    tool_name,
                    count,
                    _TOOL_HARD_LIMIT_WRITE,
                    current_loop.loop_index,
                )
                return True
        return False

    @staticmethod
    def _detect_stuck_loop(task: Task, current_loop: AgentLoop) -> bool:
        """结果感知的循环检测：零增益升级 / 停止信号 / 失败风暴。

        重复的定义是「等价历史调用 + 相同结果」：调用等价用 _params_equivalent
        （结构性键精确、自由文本键模糊），结果相同用内容 hash。二者同时命中
        才算零增益——参数相同但结果在变（合法轮询、写后回读验证）不算循环。

        升级路径：连续 _ZERO_GAIN_WARN 轮零增益 → loop.stuck_warning（软提示，
        下一轮注入，给模型自行收敛的机会，且增益恢复后可重新警告）；连续
        _ZERO_GAIN_STOP 轮 → loop.force_stop。失败风暴优先定性（话术引导换
        方法，而非笼统「陷入循环」）。
        """
        current_execs = LoopGuardMixin._effective_execs(current_loop)
        if not current_execs:
            return False

        if LoopGuardMixin._check_stop_signal(task, current_loop):
            return True
        if LoopGuardMixin._check_failure_storm(task, current_loop, current_execs):
            return True
        if LoopGuardMixin._check_write_regression(task, current_loop, current_execs):
            return True
        return LoopGuardMixin._check_zero_gain(task, current_loop, current_execs)

    @staticmethod
    def _check_stop_signal(task: Task, current_loop: AgentLoop) -> bool:
        """快速路径：工具结果自报「已重复/请停止」连续命中 → 强停。"""
        if LoopGuardMixin._stop_signal_hit(task, current_loop):
            current_loop.force_stop = True
            current_loop.force_stop_reason = "repeat"
            return True
        return False

    @staticmethod
    def _check_failure_storm(
        task: Task, current_loop: AgentLoop, current_execs: list[dict[str, Any]]
    ) -> bool:
        """失败风暴：跨轮按执行顺序累计，任一成功清零（裁剪槽位已排除）。"""
        for ex in current_execs:
            if ex.get("success", True):
                setattr(task, "_failure_streak", 0)
            else:
                setattr(
                    task,
                    "_failure_streak",
                    getattr(task, "_failure_streak", 0) + 1,
                )
        failure_streak = getattr(task, "_failure_streak", 0)
        if failure_streak >= _FAILURE_STREAK:
            current_loop.force_stop = True
            current_loop.force_stop_reason = "failure"
            logger.warning(
                "Task %s: 连续 %d 次工具执行失败（loop %d），判定失败风暴，强制停止。"
                "证据: %s",
                task.task_id,
                failure_streak,
                current_loop.loop_index,
                LoopGuardMixin._evidence(current_execs),
            )
            return True
        return False

    @staticmethod
    def _check_write_regression(
        task: Task, current_loop: AgentLoop, current_execs: list[dict[str, Any]]
    ) -> bool:
        """写回归检测（M2c，doc 09）：状态不收敛的写循环 —— 首个事件软警告，
        累计 _WRITE_REGRESSION_STOP 个事件强停。排在零增益之前：内容级
        信号比「参数等价+结果相同」更早、更准地抓住震荡写循环。
        """
        regressions = LoopGuardMixin._write_regression(task, current_loop)
        if regressions >= _WRITE_REGRESSION_STOP:
            current_loop.force_stop = True
            current_loop.force_stop_reason = "write_regression"
            logger.warning(
                "Task %s: 累计 %d 次写回归（震荡/无效写/编辑反转，loop %d），"
                "判定状态不收敛，强制停止。证据: %s",
                task.task_id,
                regressions,
                current_loop.loop_index,
                LoopGuardMixin._evidence(current_execs),
            )
            return True
        if regressions >= _WRITE_REGRESSION_WARN and not getattr(
            task, "_write_warned", False
        ):
            setattr(task, "_write_warned", True)
            current_loop.stuck_warning = (
                f"检测到 {regressions} 次写回归（把文件写回历史内容、写入与"
                "现状相同的内容、或编辑恰好撤销了此前的修改）。文件状态没有"
                "向目标收敛，请先重新读取文件确认现状，再决定下一步；"
                "不要反复提交相同或回退性的修改。"
            )
            logger.info(
                "Task %s: %d 次写回归（loop %d），注入软警告。证据: %s",
                task.task_id,
                regressions,
                current_loop.loop_index,
                LoopGuardMixin._evidence(current_execs),
            )
        return False

    @staticmethod
    def _check_zero_gain(
        task: Task, current_loop: AgentLoop, current_execs: list[dict[str, Any]]
    ) -> bool:
        """零增益判定：本轮每条执行是否在更早位置存在「等价调用 + 相同结果」。

        连续 _ZERO_GAIN_WARN 轮先软警告（增益恢复后清除警告标记，可重新
        走升级路径），连续 _ZERO_GAIN_STOP 轮强停。
        """
        flat = LoopGuardMixin._flat_history(task, current_loop)
        zero_gain: list[dict] = []
        for pos, (_, ex) in enumerate(flat):
            if not flat[pos][0]:
                continue
            if LoopGuardMixin._has_equivalent_prior(flat, pos, ex):
                zero_gain.append(ex)

        zero_gain_round = len(zero_gain) == len(current_execs)
        streak = (getattr(task, "_zero_gain_streak", 0) + 1) if zero_gain_round else 0
        setattr(task, "_zero_gain_streak", streak)
        if not zero_gain_round:
            # 增益恢复：清警告标记，下次再恶化可重新走升级路径
            setattr(task, "_loop_warned", False)

        if streak >= _ZERO_GAIN_STOP:
            current_loop.force_stop = True
            current_loop.force_stop_reason = "zero_gain"
            logger.warning(
                "Task %s: 连续 %d 轮零增益（loop %d），判定陷入循环，强制停止。证据: %s",
                task.task_id,
                streak,
                current_loop.loop_index,
                LoopGuardMixin._evidence(zero_gain or current_execs),
            )
            return True

        if streak >= _ZERO_GAIN_WARN and not getattr(task, "_loop_warned", False):
            setattr(task, "_loop_warned", True)
            current_loop.stuck_warning = (
                f"最近 {streak} 轮的工具调用与历史完全重复（工具与参数等价、"
                "结果相同），没有产生任何新信息。"
            )
            logger.info(
                "Task %s: 连续 %d 轮零增益（loop %d），注入软警告。证据: %s",
                task.task_id,
                streak,
                current_loop.loop_index,
                LoopGuardMixin._evidence(zero_gain),
            )
        return False

    @staticmethod
    def _write_regression(task: Task, current_loop: AgentLoop) -> int:
        """写回归事件计数（M2c）：任务全生命周期的「状态不收敛」写操作。

        病态写循环的定义是状态不收敛而非次数（doc 09 D5）——合法多编辑
        （内容单调演进 A→B→C）与改稿震荡（A→B→A）在计数信号上无法区分，
        但内容 hash 可以。三类事件：

        - 震荡：file_write 的内容 hash 出现在该路径**更早**的写历史中
          （状态回退到以前的版本）；
        - 无效写：file_write 内容与该路径上一次写内容相同（no-op，
          连续重复 hash 同样命中「hash 在历史中」）；
        - 编辑反转：file_edit 的 (old_str→new_str) 恰好是某次历史编辑的
          (new_str→old_str)——精确撤销了此前的修改（含 old_str == new_str
          的无效编辑）。

        每次调用全量重算（与零增益判定同风格，无持久计数器）。file_edit
        无法从参数推知落盘全文，只做反转/无效检测；全文级震荡由 file_write
        覆盖。参数缺失（path/content/old_str/new_str 缺失或非字符串）的
        槽位跳过，不误判。
        """
        loops = list(task.agent_loops)
        if not loops or loops[-1] is not current_loop:
            loops = loops + [current_loop]

        events = 0
        content_history: dict[str, list[str]] = {}
        edit_pairs: dict[str, list[tuple[str, str]]] = {}
        for lp in loops:
            for ex in LoopGuardMixin._effective_execs(lp):
                name = ex.get("tool_name", "")
                params = ex.get("tool_params") or {}
                if name == "file_write":
                    path = params.get("path")
                    content = params.get("content")
                    if not isinstance(path, str) or not path:
                        continue
                    if not isinstance(content, str) or not content:
                        continue
                    h = LoopGuardMixin._content_hash(content)
                    hist = content_history.setdefault(path, [])
                    if h in hist:
                        events += 1  # 震荡（含连续相同 = 无效写）
                    hist.append(h)
                elif name == "file_edit":
                    path = params.get("path")
                    old = params.get("old_str")
                    new = params.get("new_str")
                    if not isinstance(path, str) or not path:
                        continue
                    if not isinstance(old, str) or not isinstance(new, str):
                        continue
                    if not old or not new:
                        continue
                    if old == new:
                        events += 1  # 无效编辑（替换前后相同）
                        continue
                    pairs = edit_pairs.setdefault(path, [])
                    if (new, old) in pairs:
                        events += 1  # 编辑反转：撤销了此前的修改
                    pairs.append((old, new))
        return events

    @staticmethod
    def _content_hash(content: str) -> str:
        """写内容指纹（判定「状态回退/无效写」）。"""
        return hashlib.sha256(
            content.encode("utf-8", errors="ignore")
        ).hexdigest()[:16]

    @staticmethod
    def _effective_execs(loop: AgentLoop) -> list[dict]:
        """本轮有效执行：排除被规划器裁剪的调用（error == _CULLED_ERROR）。

        模型下一轮重发被裁调用是设计内重试，不计入重复或失败。
        """
        return [ex for ex in loop_executes(loop) if ex.get("error") != _CULLED_ERROR]

    @staticmethod
    def _recent_loops(
        task: Task, current_loop: AgentLoop, count: int
    ) -> list[AgentLoop]:
        """回看窗口内的轮次列表（含当前轮）。

        当前轮通常已 append 到 task.agent_loops（execute_stream 先 append 再
        判定）；未 append 时（单测直调）补到末尾。
        """
        loops = list(task.agent_loops)
        if not loops or loops[-1] is not current_loop:
            loops = loops + [current_loop]
        return loops[-count:]

    @staticmethod
    def _flat_history(task: Task, current_loop: AgentLoop) -> list[tuple[bool, dict]]:
        """回看窗口内的执行序列，按执行顺序排列。

        元素为 (是否属于当前轮, 执行槽位)；同轮内靠后的执行能匹配到同轮内
        靠前的执行（一轮内原样重复两次同样没有信息增益）。
        """
        loops = LoopGuardMixin._recent_loops(task, current_loop, _LOOKBACK_ROUNDS)
        last = len(loops) - 1
        flat: list[tuple[bool, dict]] = []
        for i, lp in enumerate(loops):
            for ex in LoopGuardMixin._effective_execs(lp):
                flat.append((i == last, ex))
        return flat

    @staticmethod
    def _has_equivalent_prior(
        flat: list[tuple[bool, dict]], pos: int, ex: dict
    ) -> bool:
        """pos 之前是否存在与 ex 等价且结果相同的历史执行。"""
        tool = ex.get("tool_name", "")
        params = ex.get("tool_params", {})
        result_hash = LoopGuardMixin._result_hash(str(ex.get("tool_result", "")))
        for j in range(pos):
            prior = flat[j][1]
            if prior.get("tool_name", "") != tool:
                continue
            if not LoopGuardMixin._params_equivalent(
                prior.get("tool_params", {}), params
            ):
                continue
            if (
                LoopGuardMixin._result_hash(str(prior.get("tool_result", "")))
                == result_hash
            ):
                return True
        return False

    @staticmethod
    def _stop_signal_hit(task: Task, current_loop: AgentLoop) -> bool:
        """快速路径：最近窗口内 ≥ 阈值次结构化停止信号 → 强停。

        信号来源是工具返回的 ``ToolCallResult.stop_signal``（StopSignalCode
        封闭枚举）随执行槽位落盘；**只读该字段，不扫描结果文本**（2026-09-20
        误报复盘见 models/stop_signal.py）。
        """
        recent = LoopGuardMixin._recent_loops(task, current_loop, _STOP_SIGNAL_ROUNDS)
        count = sum(
            1
            for lp in recent
            for ex in LoopGuardMixin._effective_execs(lp)
            if ex.get("stop_signal")
        )
        if count >= _STOP_SIGNAL_COUNT:
            logger.info(
                "Task %s: 最近 %d 轮内 %d 次工具显式声明停止信号（loop %d），强制停止",
                task.task_id,
                _STOP_SIGNAL_ROUNDS,
                count,
                current_loop.loop_index,
            )
            return True
        return False

    @staticmethod
    def _params_equivalent(p1: dict, p2: dict) -> bool:
        """判断两组参数是否为同一调用的重复。

        结构性键（path/url/pattern/id 等）精确相等——其区分度集中在尾部
        （文件名、ID），token overlap 会被共享前缀淹没（2026-09-17 误报
        根因）；仅自由文本键（query/command 等措辞类）保留模糊匹配容忍
        同义改写。时间戳类天然变化键忽略。
        """
        k1 = {k for k in p1 if k not in _VOLATILE_KEYS}
        k2 = {k for k in p2 if k not in _VOLATILE_KEYS}
        if k1 != k2:
            return False
        for k in k1:
            v1, v2 = p1[k], p2[k]
            if isinstance(v1, str) and isinstance(v2, str):
                if v1 == v2:
                    continue
                if k not in _FREE_TEXT_KEYS or not _text_similar(v1, v2):
                    return False
            elif str(v1) != str(v2):
                return False
        return True

    @staticmethod
    def _result_hash(result: str) -> str:
        """执行结果内容指纹（判定「结果相同」）。

        先剔除 elapsed 等天然变化的文本，只对实质内容做指纹。
        """
        normalized = _VOLATILE_RESULT_RE.sub("", result)
        return hashlib.sha256(
            normalized.encode("utf-8", errors="ignore")
        ).hexdigest()[:16]

    @staticmethod
    def _evidence(execs: list[dict]) -> str:
        """判定证据摘要（进日志，避免排查时人肉翻全量日志）。

        ``tool_params`` 由打印点自行截断（长参数不撑爆系统日志）。
        """
        seen: list[str] = []
        for ex in execs:
            desc = (
                f"{ex.get('tool_name', '?')}"
                f"({truncate_middle(str(ex.get('tool_params', {})), 120)})"
            )
            if desc not in seen:
                seen.append(desc)
        return "; ".join(seen[:3]) + ("…" if len(seen) > 3 else "")
