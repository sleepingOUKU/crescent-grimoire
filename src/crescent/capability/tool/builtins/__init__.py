"""Builtin tool implementations."""

from crescent.capability.tool.builtins.blob_tools import ReadBlobTool
from crescent.capability.tool.builtins.data_tools import (
    DataProcessorTool,
    DataQueryTool,
)
from crescent.capability.tool.builtins.file_tools import (
    ArchiveManagerTool,
    FileDeleteTool,
    FileEditTool,
    FileGrepTool,
    FileListTool,
    FileMoveTool,
    FileReadTool,
    FileRestoreTool,
    FileWriteTool,
)
from crescent.capability.tool.builtins.knowledge_tools import (
    KnowledgeCollectionTool,
    KnowledgeIngestTool,
    KnowledgeSearchTool,
)
from crescent.capability.tool.builtins.mcp_tools import (
    MCPCallTool,
    MCPServersTool,
    MCPToolsTool,
)
from crescent.capability.tool.builtins.memory_tools import (
    MemoryManagerTool,
    MemorySearchTool,
)
from crescent.capability.tool.builtins.platform_tools import PlatformManagerTool
from crescent.capability.tool.builtins.recall_tools import RecallTaskDetailTool
from crescent.capability.tool.builtins.rss_tools import RssReaderTool
from crescent.capability.tool.builtins.schedule_tools import ScheduleManagerTool
from crescent.capability.tool.builtins.send_file_tool import SendFileTool
from crescent.capability.tool.builtins.skill_helpers import SkillReadTool, SkillRunTool
from crescent.capability.tool.builtins.skill_tool import SkillTool
from crescent.capability.tool.builtins.special_tools import CustomerInputTool
from crescent.capability.tool.builtins.system_tools import (
    CommandExecutorTool,
    DesktopNotificationTool,
    NetworkToolsTool,
    ProcessManagerTool,
    SystemInfoTool,
)
from crescent.capability.tool.builtins.text_tools import TextAnalyzerTool
from crescent.capability.tool.builtins.web_tools import (
    HttpRequestTool,
    WeatherQueryTool,
    WebFetchTool,
    WebSearchTool,
)

__all__ = [
    # 文件操作
    "FileReadTool",
    "FileWriteTool",
    "FileEditTool",
    "FileListTool",
    "FileDeleteTool",
    "FileGrepTool",
    "FileMoveTool",
    "FileRestoreTool",
    "ArchiveManagerTool",
    # 系统操作
    "CommandExecutorTool",
    "SystemInfoTool",
    "ProcessManagerTool",
    "NetworkToolsTool",
    "DesktopNotificationTool",
    # 数据
    "DataQueryTool",
    "DataProcessorTool",
    "TextAnalyzerTool",
    # 网络/Web
    "HttpRequestTool",
    "WebFetchTool",
    "WebSearchTool",
    "WeatherQueryTool",
    "RssReaderTool",
    # 定时
    "ScheduleManagerTool",
    # 平台管理
    "PlatformManagerTool",
    "MemorySearchTool",
    "MemoryManagerTool",
    # 知识库
    "KnowledgeSearchTool",
    "KnowledgeIngestTool",
    "KnowledgeCollectionTool",
    # MCP 元工具（MCP 能力对 LLM 的唯一出口）
    "MCPServersTool",
    "MCPToolsTool",
    "MCPCallTool",
    # 回溯
    "RecallTaskDetailTool",
    # Blob
    "ReadBlobTool",
    # 交互
    "CustomerInputTool",
    # 多媒体
    "SendFileTool",
    # Skill 系统
    "SkillTool",
    "SkillReadTool",
    "SkillRunTool",
]
