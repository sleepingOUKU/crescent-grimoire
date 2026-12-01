"""LifecycleMixin — 启动 / 优雅停机 / 信号接管。"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class LifecycleMixin:
    """启动 / 停机 / 信号处理。"""

    async def start(self) -> None:
        """启动所有服务。"""
        import uvicorn

        logger.info("=== CrescentApp 启动中 ===")

        # 收敛上次中断的自动更新（断电/被杀遗留的中间态，见 updater.recover_if_needed）
        update_service = self._components.get("update_service")
        if update_service:
            update_service.recover_if_needed()

        llm_engine = self._components["llm_engine"]
        await llm_engine.initialize()

        # 恢复 TaskQueue 排队状态（重启恢复，多任务队列设计 §3.5）
        task_queue = self._components.get("task_queue")
        if task_queue:
            await task_queue.initialize()

        # 恢复 waiting_children 父任务监听（原生 delegation，设计大纲 §4.5.2）
        delegation_watcher = self._components.get("delegation_watcher")
        if delegation_watcher:
            await delegation_watcher.recover()

        # 启动 ChannelService（发现、实例化、注册回调、订阅 task_completed）
        channel_service = self._components.get("channel_service")
        if channel_service:
            await channel_service.initialize()

        # ── MCP Client 初始化（异步连接 MCP 服务器 + 注册工具）──
        await self._init_mcp_tools()

        # 启动 ListenerManager（初始化渠道组件 + 启动长轮询）
        listener_mgr = self._components.get("listener_manager")
        if listener_mgr:
            await listener_mgr.start_all()

        # 启动 SchedulerAgent
        scheduler = self._components.get("scheduler_agent")
        if scheduler:
            await scheduler.start()

        # 启动 ProactiveChatAgent
        proactive = self._components.get("proactive_agent")
        if proactive:
            await proactive.start()

        # 启动 MemoryMaintainer 定期清理任务（每6小时）
        memory_maintainer = self._components.get("memory_maintainer")
        if memory_maintainer:
            memory_maintainer.start_periodic_cleanup()
            logger.info("MemoryMaintainer 定期清理任务已启动")

        # 启动 SessionManager 会话空闲检测（P1-3: SESSION_IDLE 发布）
        # 空闲阈值走 SessionManager 内置默认（5 分钟，已无 compression 配置项）；
        # SESSION_IDLE 现在只喂记忆链路（记忆抽取/合并），不再触发任何折叠。
        session_manager = self._components.get("session_manager")
        if session_manager:
            session_manager.start_idle_monitor()
            logger.info("SessionManager 会话空闲检测已启动")

        # 记忆提取启动补扫：SESSION_IDLE 与静默封口钟都只在进程内，重启前就安静
        # 下来的会话收不到事件 → 这里后台补一次尾段提取（不阻塞启动）
        memory_extractor = self._components.get("memory_extractor")
        if memory_extractor and hasattr(memory_extractor, "startup_sweep"):
            asyncio.create_task(memory_extractor.startup_sweep(), name="memory_startup_sweep")
            logger.info("记忆提取启动补扫已排队")

        # P2-11: 启动时标记中断的流式草稿（上次崩溃/重启遗留的 streaming 草稿）
        stream_manager = self._components.get("stream_manager")
        if stream_manager:
            await stream_manager.mark_interrupted_drafts()

        # 启动 UsageTracker 定时归档任务（启动时执行 + 每小时）
        usage_tracker = self._components.get("usage_tracker")
        if usage_tracker:
            await usage_tracker.load_today_cache()  # 恢复当天缓存（重启不丢统计）
            usage_tracker.start_periodic_archive()

        host = self._components["config_manager"].get("web.host", "0.0.0.0")
        port = self._components["config_manager"].get("web.port", 8127)
        logger.info("启动 HTTP 服务: %s:%s", host, port)
        config = uvicorn.Config(
            self._app,
            host=host,
            port=port,
            log_config=None,  # 禁用 uvicorn 默认日志配置，使用项目统一日志
        )
        server = uvicorn.Server(config)
        self._server = server
        self._install_signal_handlers()
        # 更新服务的停机回调：uvicorn 主循环检测到 should_exit 后优雅退出
        if update_service:
            update_service.set_shutdown_callback(self.request_shutdown)
        try:
            await server.serve()
        finally:
            if server.force_exit:
                # 连续两次信号（用户明确要求强退 / 托管系统超时强杀）时不再做清理
                logger.warning("收到强制退出信号，跳过优雅停机清理")
            else:
                await self.stop()

    def _install_signal_handlers(self) -> None:
        """把 SIGINT / SIGTERM 接管为优雅停机。

        uvicorn 在 serve() 退出时会重抛捕获到的信号（capture_signals），默认处置下
        进程直接终止、serve() 不会正常返回，stop() 的监听器停止与任务队列收尾全部
        跳过。托管环境（systemd / launchd）的 restart 恰恰发 SIGTERM，因此这里用
        事件循环级处理器（经 wakeup fd 投递、不抛异常）吞掉重抛。
        """
        import signal

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_running_loop().add_signal_handler(sig, self.request_shutdown)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows 事件循环 / 非主线程不支持，退化为同步处理器（Ctrl+C 仍有效）
                try:
                    signal.signal(sig, lambda *_: self.request_shutdown())
                except (ValueError, OSError) as e:
                    logger.warning("信号 %s 处理器注册失败: %s", sig.name, e)

    def request_shutdown(self) -> None:
        """请求优雅停机（信号处理与自动更新重启流程调用）。"""
        if self._server is not None:
            logger.info("收到停机请求，uvicorn 将在处理完当前请求后退出")
            self._server.should_exit = True

    async def stop(self) -> None:
        """优雅关闭所有服务。"""
        logger.info("Shutting down CrescentApp...")
        # Stop listeners
        listener_mgr = self._components.get("listener_manager")
        if listener_mgr:
            try:
                await listener_mgr.stop_all()
            except Exception as e:
                logger.error("Failed to stop listeners: %s", e)
        # Stop scheduler
        scheduler = self._components.get("scheduler_agent")
        if scheduler:
            try:
                await scheduler.stop()
            except Exception as e:
                logger.error("Failed to stop scheduler: %s", e)
        # Stop proactive agent
        proactive = self._components.get("proactive_agent")
        if proactive:
            try:
                await proactive.stop()
            except Exception as e:
                logger.error("Failed to stop proactive agent: %s", e)

        # 停止 MemoryMaintainer 定期清理任务
        memory_maintainer = self._components.get("memory_maintainer")
        if memory_maintainer:
            try:
                await memory_maintainer.stop_periodic_cleanup()
                logger.info("MemoryMaintainer 定期清理任务已停止")
            except Exception as e:
                logger.error("Failed to stop MemoryMaintainer: %s", e)

        # 停止 UsageTracker 定时归档任务
        usage_tracker = self._components.get("usage_tracker")
        if usage_tracker:
            usage_tracker.stop_periodic_archive()

        # 停止 MCP Client
        mcp_client = self._components.get("mcp_client")
        if mcp_client:
            try:
                await mcp_client.shutdown()
                logger.info("MCP Client 已关闭")
            except Exception as e:
                logger.error("Failed to stop MCP client: %s", e)

        # 停止日志文件监听（logs 频道 watcher）
        try:
            from crescent.web.ws_event_bridge import stop_all_log_watches

            stop_all_log_watches()
        except Exception as e:
            logger.error("Failed to stop log watches: %s", e)

        logger.info("CrescentApp shutdown complete")
