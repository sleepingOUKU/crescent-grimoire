"""内置斜杠指令 handler 实现。

指令集（设计文档: docs/设计文档/IM端斜杠指令设计.md）：
  /help      — 列出本渠道可用指令
  /clear     — 清除当前会话上下文
  /status    — 系统概况（对齐 Web 系统页「概况」Tab）
  /tasks     — 运行中/排队任务一览
  /stop      — 停止任务（/stop [序号|ID]）
  /queue     — 排队任务管理（/queue [cancel|edit]）
  /remind    — 一次性提醒（/remind 30m <内容> / list / del）
  /cron      — 周期任务管理（/cron add|list|on|off|del）
  /skills    — 已启用技能列表
  /theme     — Web UI 主题（仅 Web 渠道）
  /workspace — 工作区信息（仅 Web 渠道）

输出规范：纯文本（IM 渠道不渲染 markdown），emoji + 序号组织，单条 ≤15 行。
scheduler_agent 等晚于路由层初始化的组件经 get_component 在调用时懒取。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable

from crescent.models.schedule import ScheduledTask
from crescent.core.slash_command import SlashCommand, SlashCommandContext, SlashCommandRegistry
from crescent.models.process import ProcessResult

if TYPE_CHECKING:
    from crescent.core.config_manager import ConfigManager
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)

# 启动时间戳（供 /status 使用）
_START_TIME = time.time()

# 组件懒取器签名: (key: str) -> object | None
ComponentGetter = Callable[[str], object]

# 列表类输出单条上限（超出截断并提示，见设计文档 §6.2）
_MAX_LIST_LINES = 10


# ── 输出辅助 ────────────────────────────────────────────────────────────────


def _reply(ctx: SlashCommandContext, content: str) -> ProcessResult:
    return ProcessResult(type="slash_command", content=content, session_id=ctx.session_id)


def _short(task_id: str) -> str:
    """任务 ID 展示前缀。"""
    return (task_id or "?")[:6]


def _humanize_uptime(seconds: int) -> str:
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _humanize_wait(seconds: int) -> str:
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟"


def _fmt_tokens(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _since_str(iso: str) -> str:
    """ISO 时间 → 「已等 X」片段；解析失败返回空串。"""
    if not iso:
        return ""
    try:
        delta = (datetime.now() - datetime.fromisoformat(iso)).total_seconds()
    except (ValueError, TypeError):
        return ""
    if delta < 0:
        delta = 0
    return _humanize_wait(int(delta))


def _version_line() -> str:
    """本地版本 + 短 commit（不做网络检查更新，检查更新留在 Web 系统页）。"""
    version = "?"
    try:
        from crescent import __version__

        version = __version__
    except Exception:
        pass
    commit = ""
    try:
        from crescent.core.updater import _run_git

        commit = (_run_git(["rev-parse", "--short", "HEAD"]) or "").strip()
    except Exception:
        pass
    return f"{version} ({commit})" if commit else version


def _queue_max_wait(task_queue) -> int:
    """排队最长等待秒数（与 GET /api/system/stats 同口径）。"""
    max_wait = 0
    try:
        from datetime import datetime as _dt

        for entry in task_queue.get_waiting_tasks():
            if not getattr(entry, "enqueued_at", ""):
                continue
            try:
                enq = _dt.fromisoformat(entry.enqueued_at)
                max_wait = max(max_wait, int((_dt.now() - enq).total_seconds()))
            except (ValueError, TypeError):
                continue
    except Exception:
        pass
    return max(max_wait, 0)


async def _last_task_result(storage, session_id: str) -> dict | None:
    """会话内最近一条 task_result 消息（供 /tasks「最近完成」）。"""
    if storage is None:
        return None
    try:
        msgs = await storage.get_recent_messages(session_id, 50)
    except Exception:
        return None
    for msg in reversed(msgs or []):
        if isinstance(msg, dict) and msg.get("type") == "task_result":
            return msg
    return None


def _first_line(text: str, limit: int = 40) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:limit] + ("…" if len(line) > limit else "")


# ── /help ───────────────────────────────────────────────────────────────────


def _make_help_handler(registry: SlashCommandRegistry):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        cmds = registry.list_enabled(channel=ctx.channel_type)
        if not cmds:
            return _reply(ctx, "📋 暂无可用的斜杠指令。")
        lines = ["📋 可用指令列表", ""]
        for c in cmds:
            lines.append(f"/{c.name} — {c.description}")
        if len(lines) > 14:
            lines = lines[:14] + [f"… 共 {len(cmds)} 个指令"]
        if ctx.channel_type != "web":
            lines += ["", "示例: /tasks /stop /remind"]
        return _reply(ctx, "\n".join(lines))

    return handler


# ── /clear ──────────────────────────────────────────────────────────────────


def _make_clear_handler(
    storage_manager: StorageManager, get_component: ComponentGetter | None = None
):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        try:
            # 注意：/clear 是用户主动丢弃历史，刻意**不做**记忆冲刷——清空即丢弃，
            # 剩下的尾段不再提取（游标一并删除，与「历史已清空」语义一致）
            await storage_manager.clear_session_messages(ctx.session_id)
            # NOTE 池是会话级集合（跨任务持久、落盘 pinned.json），清会话历史时一并重置
            context_manager = get_component("context_manager") if get_component else None
            if context_manager is not None:
                await context_manager.clear_note_pool(ctx.session_id)
            return _reply(
                ctx, "✅ 当前会话上下文已清除（历史消息、压缩记录与 NOTE 池一并重置）。"
            )
        except Exception as e:
            logger.warning("/clear 执行失败: %s", e)
            return _reply(ctx, f"❌ 清除失败: {e}")

    return handler


# ── /status — 系统概况（对齐 Web 系统页「概况」Tab）───────────────────────────


def _make_status_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        lines = ["📊 系统概况"]

        # 资源与运行时间（psutil 缺失时降级显示）
        cpu_s = mem_s = disk_s = "—"
        try:
            import psutil

            proc = psutil.Process()
            cpu_s = f"{proc.cpu_percent(interval=0.1):.0f}%"
            mem = proc.memory_info()
            mem_s = (
                f"{mem.rss // (1024 * 1024)}M/"
                f"{psutil.virtual_memory().total // (1024 * 1024)}M"
            )
            disk = psutil.disk_usage("/")
            disk_s = f"{disk.used // (1024**3)}G/{disk.total // (1024**3)}G"
        except Exception:
            pass
        lines.append(
            f"⏱ 运行 {_humanize_uptime(int(time.time() - _START_TIME))}"
            f" · CPU {cpu_s} · 内存 {mem_s} · 磁盘 {disk_s}"
        )

        # 任务队列
        tq = get_component("task_queue") if get_component else None
        if tq is not None:
            try:
                qs = tq.get_queue_status()
                lines.append(
                    f"📦 队列: 运行 {qs.get('running', 0)} · 排队 {qs.get('waiting', 0)}"
                    f" · 最长等待 {_humanize_wait(_queue_max_wait(tq))}"
                )
            except Exception:
                lines.append("📦 队列: —")
        else:
            lines.append("📦 队列: —")

        # LLM 今日统计（与 /api/system/stats 同口径）
        engine = get_component("llm_engine") if get_component else None
        if engine is not None:
            try:
                s = engine.get_stats()
                calls = s.get("total_call_count", 0)
                rate = s.get("success_rate", 0) if calls > 0 else 0
                cache = s.get("cache_hit_rate")
                cache_s = f"{cache * 100:.0f}%" if isinstance(cache, (int, float)) else "—"
                p95 = int(s.get("p95_first_token_ms", 0) or 0)
                lines.append(
                    f"🤖 LLM 今日: 调用 {calls} · 成功率 {rate * 100:.0f}%"
                    f" · 降级 {s.get('total_fail', 0)}"
                )
                lines.append(
                    f"🤖 Token {_fmt_tokens(s.get('total_tokens', 0))}"
                    f" · Cache 命中 {cache_s} · P95 首字 {p95}ms"
                )
            except Exception:
                lines.append("🤖 LLM: —")
        else:
            lines.append("🤖 LLM: —")

        lines.append(f"🏷 {_version_line()}")
        return _reply(ctx, "\n".join(lines))

    return handler


# ── /tasks — 运行中/排队任务一览 ────────────────────────────────────────────


def _make_tasks_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        tr = get_component("task_registry") if get_component else None
        tq = get_component("task_queue") if get_component else None
        storage = get_component("storage_manager") if get_component else None
        if tr is None or tq is None:
            return _reply(ctx, "❌ 任务组件不可用，请稍后再试。")

        running = tr.get_running_tasks(ctx.user_id, session_id=ctx.session_id) or []
        waiting = tq.get_waiting_for_session(ctx.session_id) or []

        lines = ["📋 当前任务"]
        idx = 0
        if running:
            lines += ["", "▶ 运行中"]
            for t in running:
                idx += 1
                meta_parts = []
                loop = getattr(t, "current_loop", 0) or 0
                if loop:
                    meta_parts.append(f"第 {loop} 轮")
                since = _since_str(getattr(t, "started_at", ""))
                if since:
                    meta_parts.append(f"已 {since}")
                meta = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
                lines.append(f"  {idx}. [#{_short(t.task_id)}] {t.description}{meta}")
        if waiting:
            lines += ["", "⏳ 排队"]
            for e in waiting:
                idx += 1
                since = _since_str(getattr(e, "enqueued_at", ""))
                meta = f"（已等 {since}）" if since else ""
                lines.append(f"  {idx}. [#{_short(e.task_id)}] {e.description}{meta}")

        if idx == 0:
            lines = ["📋 当前没有运行中或排队的任务。"]

        last = await _last_task_result(storage, ctx.session_id)
        if last:
            elapsed = last.get("elapsed")
            done_meta = f"（耗时 {elapsed}）" if elapsed else ""
            lines += ["", "✅ 最近完成", f"  [#{_short(last.get('task_id', ''))}] {last.get('description', '')}{done_meta}"]

        if idx:
            lines += ["", "提示: /stop 停止 · /queue 管理排队 · /remind 设提醒"]
        return _reply(ctx, "\n".join(lines))

    return handler


# ── /stop — 停止任务 ────────────────────────────────────────────────────────


def _make_stop_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        tr = get_component("task_registry") if get_component else None
        tq = get_component("task_queue") if get_component else None
        if tr is None or tq is None:
            return _reply(ctx, "❌ 任务组件不可用，请稍后再试。")

        running = tr.get_running_tasks(ctx.user_id, session_id=ctx.session_id) or []
        waiting = tq.get_waiting_for_session(ctx.session_id) or []
        # 序号与 /tasks 一致：运行中在前、排队在后连续编号
        combined = list(running) + list(waiting)

        target = None
        if not args:
            if not running:
                if waiting:
                    return _reply(
                        ctx,
                        f"ℹ️ 当前没有运行中的任务；有 {len(waiting)} 个任务在排队"
                        f"（/queue 查看）。",
                    )
                return _reply(ctx, "ℹ️ 当前没有运行中的任务。")
            if len(running) == 1:
                target = running[0]
            else:
                lines = ["多个任务运行中，请选择："]
                for i, t in enumerate(running, 1):
                    lines.append(f"  {i}. [#{_short(t.task_id)}] {t.description}")
                lines.append("回复 /stop <序号> 停止对应任务")
                return _reply(ctx, "\n".join(lines))
        else:
            token = args[0]
            if token.isdigit():
                i = int(token)
                if not (1 <= i <= len(combined)):
                    return _reply(
                        ctx, f"❌ 序号超出范围（1-{len(combined)}）。用 /tasks 查看当前列表。"
                    )
                target = combined[i - 1]
            else:
                prefix = token.lstrip("#").lower()
                matches = [t for t in combined if t.task_id.lower().startswith(prefix)]
                if len(matches) == 1:
                    target = matches[0]
                elif len(matches) > 1:
                    lines = ["匹配到多个任务，请用更长的 ID："]
                    for t in matches:
                        lines.append(f"  [#{_short(t.task_id)}] {t.description}")
                    return _reply(ctx, "\n".join(lines))
                else:
                    return _reply(ctx, f"❌ 未找到任务 {token}。用 /tasks 查看当前列表。")

        try:
            ok = await tq.cancel_task(target.task_id)
        except Exception as e:
            logger.warning("/stop 执行失败: %s", e)
            ok = False
        if ok:
            return _reply(ctx, f"✅ 已停止 [#{_short(target.task_id)}] {target.description}")
        return _reply(
            ctx, f"❌ 停止失败：任务 [#{_short(target.task_id)}] 可能刚结束，可用 /tasks 确认。"
        )

    return handler


# ── /queue — 排队任务管理 ───────────────────────────────────────────────────


def _make_queue_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        tq = get_component("task_queue") if get_component else None
        if tq is None:
            return _reply(ctx, "❌ 任务组件不可用，请稍后再试。")

        waiting = tq.get_waiting_for_session(ctx.session_id) or []

        if not args:
            if not waiting:
                return _reply(ctx, "📭 当前没有排队任务。")
            lines = [f"📭 排队任务（{len(waiting)}）", ""]
            for i, e in enumerate(waiting, 1):
                since = _since_str(getattr(e, "enqueued_at", ""))
                meta = f"（已等 {since}）" if since else ""
                lines.append(f"  {i}. [#{_short(e.task_id)}] {e.description}{meta}")
            lines += ["", "提示: /queue cancel <序号> · /queue edit <序号> <新描述>"]
            return _reply(ctx, "\n".join(lines))

        sub = args[0].lower()
        if sub == "cancel":
            if not waiting:
                return _reply(ctx, "📭 当前没有排队任务。")
            if len(args) < 2 or not args[1].isdigit():
                return _reply(ctx, "用法: /queue cancel <序号>（用 /queue 查看序号）")
            i = int(args[1])
            if not (1 <= i <= len(waiting)):
                return _reply(ctx, f"❌ 序号超出范围（1-{len(waiting)}）。")
            e = waiting[i - 1]
            try:
                ok = await tq.cancel_task(e.task_id)
            except Exception as ex:
                logger.warning("/queue cancel 执行失败: %s", ex)
                ok = False
            if ok:
                return _reply(
                    ctx,
                    f"🗑 已取消排队任务 [#{_short(e.task_id)}] {e.description}"
                    f"，剩余 {len(waiting) - 1} 个。",
                )
            return _reply(ctx, "❌ 取消失败，任务可能刚出队，用 /queue 确认。")

        if sub == "edit":
            if len(args) < 3 or not args[1].isdigit():
                return _reply(ctx, "用法: /queue edit <序号> <新描述>")
            if not waiting:
                return _reply(ctx, "📭 当前没有排队任务。")
            i = int(args[1])
            if not (1 <= i <= len(waiting)):
                return _reply(ctx, f"❌ 序号超出范围（1-{len(waiting)}）。")
            e = waiting[i - 1]
            new_desc = " ".join(args[2:]).strip()
            try:
                ok = await tq.update_waiting_task(e.task_id, new_desc)
            except Exception as ex:
                logger.warning("/queue edit 执行失败: %s", ex)
                ok = False
            if ok:
                return _reply(ctx, f"✏️ 已更新排队任务 [#{_short(e.task_id)}]：{new_desc}")
            return _reply(ctx, "❌ 修改失败，任务可能刚出队，用 /queue 确认。")

        return _reply(
            ctx,
            "用法:\n/queue — 查看排队任务\n/queue cancel <序号>\n/queue edit <序号> <新描述>",
        )

    return handler


# ── /remind — 一次性提醒 ────────────────────────────────────────────────────

_REL_TIME = re.compile(r"^(\d+)(s|m|h)$", re.IGNORECASE)
_HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")


def _parse_remind_args(args: list[str]) -> tuple[datetime | None, str]:
    """解析提醒时间与内容，返回 (run_at, content)；run_at=None 表示时间无法识别。

    支持: 30m / 2h / 90s、18:00（已过则顺延明天）、tomorrow|明天 09:00。
    """
    if not args:
        return None, ""
    first = args[0].lower()

    if first in ("tomorrow", "明天"):
        if len(args) < 2:
            return None, ""
        m = _HHMM.match(args[1])
        if not m:
            return None, ""
        try:
            day = datetime.now().date() + timedelta(days=1)
            run_at = datetime(
                day.year, day.month, day.day, int(m.group(1)), int(m.group(2))
            )
        except ValueError:
            return None, ""
        return run_at, " ".join(args[2:]).strip()

    m = _REL_TIME.match(args[0])
    if m:
        n = int(m.group(1))
        delta = {"s": timedelta(seconds=n), "m": timedelta(minutes=n), "h": timedelta(hours=n)}[
            m.group(2).lower()
        ]
        return datetime.now() + delta, " ".join(args[1:]).strip()

    m = _HHMM.match(args[0])
    if m:
        try:
            run_at = datetime.now().replace(
                hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0
            )
        except ValueError:
            return None, ""
        if run_at <= datetime.now():
            run_at += timedelta(days=1)
        return run_at, " ".join(args[1:]).strip()

    return None, ""


def _make_remind_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        sched = get_component("scheduler_agent") if get_component else None
        if sched is None:
            return _reply(ctx, "❌ 调度组件不可用，请稍后再试。")

        if not args:
            return _reply(
                ctx,
                "用法:\n/remind 30m 站起来走走\n/remind 18:00 接孩子\n"
                "/remind tomorrow 09:00 给房东发消息\n/remind list · /remind del <ID>",
            )

        sub = args[0].lower()
        if sub == "list":
            now = datetime.now()
            items = []
            for t in sched.list_tasks():
                if t.task_type != "once" or not t.enabled or not t.run_at:
                    continue
                try:
                    run_at = datetime.fromisoformat(t.run_at)
                except (ValueError, TypeError):
                    continue
                if run_at >= now:
                    items.append((run_at, t))
            if not items:
                return _reply(ctx, "⏰ 没有待触发的提醒。创建: /remind 30m <内容>")
            items.sort(key=lambda x: x[0])
            lines = [f"⏰ 待触发提醒（{len(items)}）", ""]
            shown = items[:_MAX_LIST_LINES]
            for i, (run_at, t) in enumerate(shown, 1):
                lines.append(
                    f"  {i}. [#{_short(t.schedule_id)}] {run_at.strftime('%m-%d %H:%M')}"
                    f" {t.instruction}"
                )
            if len(items) > len(shown):
                lines.append(f"… 共 {len(items)} 条")
            lines += ["", "删除: /remind del <ID>"]
            return _reply(ctx, "\n".join(lines))

        if sub == "del":
            if len(args) < 2:
                return _reply(ctx, "用法: /remind del <ID>（用 /remind list 查看）")
            prefix = args[1].lstrip("#").lower()
            matches = [
                t
                for t in sched.list_tasks()
                if t.task_type == "once" and t.schedule_id.lower().startswith(prefix)
            ]
            if not matches:
                return _reply(ctx, f"❌ 未找到提醒 {args[1]}。")
            if len(matches) > 1:
                lines = ["匹配到多个提醒，请用更长的 ID："]
                for t in matches:
                    lines.append(f"  [#{_short(t.schedule_id)}] {t.instruction}")
                return _reply(ctx, "\n".join(lines))
            t = matches[0]
            await sched.remove_task(t.schedule_id)
            return _reply(ctx, f"🗑 已删除提醒: {t.instruction}")

        # 创建一次性提醒
        run_at, content = _parse_remind_args(args)
        if run_at is None:
            return _reply(
                ctx,
                "❌ 无法识别时间。支持: 30m / 2h / 90s / 18:00 / tomorrow 09:00\n"
                "示例: /remind 30m 站起来走走",
            )
        if not content:
            return _reply(ctx, "❌ 请加上提醒内容。示例: /remind 30m 站起来走走")
        task = ScheduledTask(
            task_type="once",
            run_at=run_at.isoformat(timespec="seconds"),
            instruction=content,
            name=content[:20],
            target_channel="auto",
            user_id=ctx.user_id,
        )
        try:
            saved = await sched.add_task(task)
        except Exception as e:
            logger.warning("/remind 创建失败: %s", e)
            return _reply(ctx, f"❌ 创建提醒失败: {e}")
        return _reply(
            ctx,
            f"✅ 提醒已创建 [#{_short(saved.schedule_id)}]\n"
            f"时间: {run_at.strftime('%m-%d %H:%M')}\n"
            f"内容: {content}\n"
            f"删除: /remind del {_short(saved.schedule_id)}",
        )

    return handler


# ── /cron — 周期任务管理 ────────────────────────────────────────────────────

_WEEKDAY_ALIASES = {
    "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 0,
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0,
}
_CRON_PIECE = re.compile(r"^[\d*,/\-]+$")


def _alias_to_cron(alias: str) -> str | None:
    """固定别名 → cron 表达式。支持 daily@HH:MM / weekly@周X@HH:MM / hourly@MM。"""
    m = re.fullmatch(r"daily@(\d{1,2}):(\d{2})", alias, re.IGNORECASE)
    if m:
        return f"{int(m.group(2))} {int(m.group(1))} * * *"
    m = re.fullmatch(r"weekly@(\S+)@(\d{1,2}):(\d{2})", alias, re.IGNORECASE)
    if m:
        wd = _WEEKDAY_ALIASES.get(m.group(1).lower())
        if wd is None:
            return None
        return f"{int(m.group(3))} {int(m.group(2))} * * {wd}"
    m = re.fullmatch(r"hourly@(\d{1,2})", alias, re.IGNORECASE)
    if m:
        return f"{int(m.group(1))} * * * *"
    return None


def _extract_cron_and_content(tokens: list[str]) -> tuple[str | None, str]:
    """从 add 参数中提取 cron 与内容。兼容引号包裹与裸写（0 8 * * *）。"""
    cleaned = [t.strip("\"'") for t in tokens]
    if not cleaned:
        return None, ""
    first = cleaned[0]
    if "@" in first:
        cron = _alias_to_cron(first)
        return cron, " ".join(cleaned[1:]).strip()
    if len(cleaned) >= 5 and all(_CRON_PIECE.match(t) for t in cleaned[:5]):
        return " ".join(cleaned[:5]), " ".join(cleaned[5:]).strip()
    return None, " ".join(cleaned).strip()


def _make_cron_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        sched = get_component("scheduler_agent") if get_component else None
        if sched is None:
            return _reply(ctx, "❌ 调度组件不可用，请稍后再试。")

        if not args:
            return _reply(
                ctx,
                "用法:\n/cron list\n/cron add daily@8:00 播报天气\n"
                '/cron add "0 8 * * *" 播报天气\n/cron on|off <ID> · /cron del <ID>',
            )

        sub = args[0].lower()
        if sub == "list":
            items = [t for t in sched.list_tasks() if t.task_type == "recurring"]
            if not items:
                return _reply(ctx, "🔁 没有周期任务。创建: /cron add daily@8:00 <内容>")
            lines = [f"🔁 周期任务（{len(items)}）", ""]
            shown = items[:_MAX_LIST_LINES]
            for i, t in enumerate(shown, 1):
                state = "✅" if t.enabled else "⏸"
                nxt = f" · 下次 {t.next_run}" if t.next_run else ""
                lines.append(
                    f"  {i}. {state} [#{_short(t.schedule_id)}] {t.cron_expression}"
                    f" {t.instruction}{nxt}"
                )
                if t.last_error:
                    lines.append(f"     ⚠️ 最近错误: {_first_line(t.last_error, 60)}")
            if len(items) > len(shown):
                lines.append(f"… 共 {len(items)} 条")
            return _reply(ctx, "\n".join(lines))

        if sub == "add":
            cron, content = _extract_cron_and_content(args[1:])
            if cron is None:
                return _reply(
                    ctx,
                    "❌ 无法解析时间表达式。支持 5 段 cron 或别名:\n"
                    "daily@8:00 · weekly@一@9:00 · hourly@30",
                )
            if not content:
                return _reply(ctx, "❌ 请加上任务内容。示例: /cron add daily@8:00 播报天气")
            from crescent.io.scheduler_agent import SchedulerAgent

            next_run = SchedulerAgent._compute_next_run(cron)
            if next_run is None:
                return _reply(ctx, f"❌ 无效的 cron 表达式: {cron}")
            task = ScheduledTask(
                task_type="recurring",
                cron_expression=cron,
                instruction=content,
                name=content[:20],
                target_channel="auto",
                user_id=ctx.user_id,
            )
            try:
                saved = await sched.add_task(task)
            except Exception as e:
                logger.warning("/cron add 失败: %s", e)
                return _reply(ctx, f"❌ 创建周期任务失败: {e}")
            return _reply(
                ctx,
                f"✅ 周期任务已创建 [#{_short(saved.schedule_id)}]\n"
                f"计划: {cron}\n下次: {next_run}\n内容: {content}\n"
                f"删除: /cron del {_short(saved.schedule_id)}",
            )

        if sub in ("on", "off"):
            if len(args) < 2:
                return _reply(ctx, f"用法: /cron {sub} <ID>（用 /cron list 查看）")
            prefix = args[1].lstrip("#").lower()
            matches = [
                t
                for t in sched.list_tasks()
                if t.task_type == "recurring" and t.schedule_id.lower().startswith(prefix)
            ]
            if not matches:
                return _reply(ctx, f"❌ 未找到周期任务 {args[1]}。")
            if len(matches) > 1:
                lines = ["匹配到多个任务，请用更长的 ID："]
                for t in matches:
                    lines.append(f"  [#{_short(t.schedule_id)}] {t.instruction}")
                return _reply(ctx, "\n".join(lines))
            t = matches[0]
            want = sub == "on"
            if t.enabled == want:
                return _reply(
                    ctx, f"ℹ️ [#{_short(t.schedule_id)}] 已是{'启用' if want else '暂停'}状态。"
                )
            await sched.toggle_task(t.schedule_id)
            return _reply(
                ctx,
                f"{'▶ 已启用' if want else '⏸ 已暂停'} [#{_short(t.schedule_id)}]"
                f" {t.instruction}",
            )

        if sub == "del":
            if len(args) < 2:
                return _reply(ctx, "用法: /cron del <ID>（用 /cron list 查看）")
            prefix = args[1].lstrip("#").lower()
            matches = [
                t
                for t in sched.list_tasks()
                if t.task_type == "recurring" and t.schedule_id.lower().startswith(prefix)
            ]
            if not matches:
                return _reply(ctx, f"❌ 未找到周期任务 {args[1]}。")
            if len(matches) > 1:
                lines = ["匹配到多个任务，请用更长的 ID："]
                for t in matches:
                    lines.append(f"  [#{_short(t.schedule_id)}] {t.instruction}")
                return _reply(ctx, "\n".join(lines))
            t = matches[0]
            await sched.remove_task(t.schedule_id)
            return _reply(ctx, f"🗑 已删除周期任务: {t.instruction}")

        return _reply(
            ctx,
            "用法:\n/cron list\n/cron add daily@8:00 <内容>\n/cron on|off <ID>\n/cron del <ID>",
        )

    return handler


# ── /skills — 已启用技能 ────────────────────────────────────────────────────


def _make_skills_handler(get_component: ComponentGetter):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        sm = get_component("skill_manager") if get_component else None
        if sm is None:
            return _reply(ctx, "❌ 技能组件不可用，请稍后再试。")
        try:
            skills = sorted(sm.get_all_skills(), key=lambda s: s.name)
        except Exception as e:
            logger.warning("/skills 获取失败: %s", e)
            return _reply(ctx, "❌ 获取技能列表失败。")
        if not skills:
            return _reply(ctx, "🧩 暂无已启用技能。")
        lines = [f"🧩 已启用技能（{len(skills)}）", ""]
        shown = skills[:_MAX_LIST_LINES + 5]
        for s in shown:
            desc = _first_line(getattr(s, "description", ""), 40)
            lines.append(f"- {s.name} — {desc}" if desc else f"- {s.name}")
        if len(skills) > len(shown):
            lines.append(f"… 共 {len(skills)} 个")
        return _reply(ctx, "\n".join(lines))

    return handler


# ── Web 专属 ────────────────────────────────────────────────────────────────


def _make_theme_handler(config_manager: ConfigManager):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        if not args:
            current = config_manager.get("web.theme", "light")
            return _reply(
                ctx,
                f"🎨 当前主题: {current}\n可用选项: light / dark\n切换方式: /theme dark",
            )
        target = args[0].lower()
        if target not in ("light", "dark"):
            return _reply(ctx, f"❌ 无效主题: {target}。可用选项: light / dark")
        config_manager.set("web.theme", target)
        config_manager.save()
        logger.info("主题已通过斜杠指令切换: %s", target)
        return _reply(ctx, f"🎨 主题已切换为 {target}")

    return handler


def _make_workspace_handler(storage_manager: StorageManager):
    async def handler(args: list[str], ctx: SlashCommandContext) -> ProcessResult:
        from crescent.models.constants import OWNER_USER_ID

        if args and args[0] == "list":
            try:
                workspaces = await storage_manager.list_workspaces(OWNER_USER_ID)
                if not workspaces:
                    return _reply(ctx, "📁 暂无工作区。访问 /workspaces 页面创建。")
                lines = ["📁 工作区列表", ""]
                for ws in workspaces:
                    name = ws.get("name", ws.get("workspace_id", "?"))
                    if ws.get("is_system"):
                        emoji = "🔒"
                    elif ws.get("is_default"):
                        emoji = "⭐"
                    else:
                        emoji = "📂"
                    lines.append(f"- {emoji} {name}")
                lines.append("\n切换方式: 在左侧工作区下拉选择器中切换")
                return _reply(ctx, "\n".join(lines))
            except Exception as e:
                logger.warning("/workspace list 执行失败: %s", e)
                return _reply(ctx, f"❌ 获取工作区列表失败: {e}")
        return _reply(
            ctx,
            "📁 当前工作区信息请查看对话页顶部的路由标签。\n使用 /workspace list 查看所有可用工作区。",
        )

    return handler


# ── 注册入口 ────────────────────────────────────────────────────────────────


def register_builtin_commands(
    registry: SlashCommandRegistry,
    config_manager: ConfigManager,
    storage_manager: StorageManager,
    get_component: ComponentGetter | None = None,
) -> None:
    """向 Registry 注册全部内置斜杠指令。

    Args:
        registry: 斜杠指令注册表
        config_manager: 配置管理器（/theme、启用开关读取）
        storage_manager: 存储管理器（/clear、/workspace、/tasks）
        get_component: 组件懒取器（components.get）。scheduler_agent 等组件
            晚于路由层初始化，handler 调用时才解析（设计文档 §4.2）
    """
    _get = get_component or (lambda _key: None)
    commands = [
        SlashCommand(
            name="help",
            description="显示所有可用指令列表",
            handler=_make_help_handler(registry),
        ),
        SlashCommand(
            name="tasks",
            description="查看运行中/排队中的任务",
            handler=_make_tasks_handler(_get),
        ),
        SlashCommand(
            name="stop",
            description="停止任务: /stop [序号|ID]",
            handler=_make_stop_handler(_get),
        ),
        SlashCommand(
            name="queue",
            description="排队任务管理: /queue [cancel|edit]",
            handler=_make_queue_handler(_get),
        ),
        SlashCommand(
            name="remind",
            description="设提醒: /remind 30m <内容>",
            handler=_make_remind_handler(_get),
        ),
        SlashCommand(
            name="cron",
            description="周期任务管理: /cron add|list|on|off|del",
            handler=_make_cron_handler(_get),
        ),
        SlashCommand(
            name="skills",
            description="列出已启用技能",
            handler=_make_skills_handler(_get),
        ),
        SlashCommand(
            name="clear",
            description="清除当前会话上下文",
            handler=_make_clear_handler(storage_manager, get_component),
        ),
        SlashCommand(
            name="status",
            description="系统概况（资源/队列/LLM/版本）",
            handler=_make_status_handler(_get),
        ),
        SlashCommand(
            name="theme",
            description="查看或切换 UI 主题 (light/dark)",
            handler=_make_theme_handler(config_manager),
            channels=["web"],
        ),
        SlashCommand(
            name="workspace",
            description="查看当前工作区信息，/workspace list 列出所有",
            handler=_make_workspace_handler(storage_manager),
            channels=["web"],
        ),
    ]

    # 从配置读取启用/禁用状态
    sc_config = config_manager.get_slash_command_config()
    for cmd in commands:
        cmd_cfg = sc_config.get(cmd.name, {})
        if isinstance(cmd_cfg, dict) and "enabled" in cmd_cfg:
            cmd.enabled = bool(cmd_cfg["enabled"])

    for cmd in commands:
        registry.register(cmd)

    logger.info("已注册 %d 个内置斜杠指令: %s", len(commands), [f"/{c.name}" for c in commands])
