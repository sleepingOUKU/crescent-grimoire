"""启动真实服务器用于集成测试"""
import sys
sys.path.insert(0, r"D:\code\python\chat\crescent-grimoire\src")

import asyncio
import uvicorn
from crescent.main import CrescentApp, _setup_logging, _PROJECT_ROOT


async def _start(app: CrescentApp):
    # LLM Engine 的 initialize() 是 async 的，在此调用
    await app._components["llm_engine"].initialize()
    
    config = uvicorn.Config(
        app._app, host="127.0.0.1", port=18902,
        log_config=None,
    )
    server = uvicorn.Server(config)
    await server.serve()


if __name__ == "__main__":
    _setup_logging()
    # initialize() 内部使用 asyncio.run()，必须在同步上下文中调用
    app = CrescentApp(config_path=str(_PROJECT_ROOT / "config" / "global_config.yaml"))
    app.initialize()
    asyncio.run(_start(app))