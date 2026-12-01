"""启动服务器用于配置页面检查"""
import sys
sys.path.insert(0, r"D:\code\python\chat\crescent-grimoire\src")

from crescent.main import CrescentApp
import uvicorn

app = CrescentApp(config_path=r"D:\code\python\chat\crescent-grimoire\config\global_config.yaml")
app.initialize()
print("Server starting on http://127.0.0.1:18903")
uvicorn.run(app._app, host="127.0.0.1", port=18903)
