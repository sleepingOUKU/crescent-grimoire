"""停止信号码（封闭枚举）。

循环守卫的"停止信号"快速路径只消费工具显式声明的结构化字段
``ToolCallResult.stop_signal``，**绝不**扫描工具结果文本中的关键词。

背景（2026-09-20 误报）：旧实现 `loop_guard._has_stop_signal` 对结果全文做
中文子串匹配（命中 `"已存在"+"跳过"` / `"请勿再次"` / `"无需重复"` /
`"无新增有效信息"`），而模型 `file_read` 读取 `loop_guard.py` 源码 / 机制
文档时，结果文本恰好引用了这些关键词，被误判为"工具自报停止信号"，累计
2 次即触发了循环强停（日志任务 2026092019461372457524）。

契约：需要告知 LLM"信息已齐 / 对象已存在 / 无需再次调用本工具"的**工具实现**
必须在返回的 ``ToolCallResult.stop_signal`` 中填写本枚举的值；结果文本里的
提示语只面向 LLM 可读性，不参与判定。
"""

from enum import StrEnum


class StopSignalCode(StrEnum):
    """工具显式声明的"停止重复"信号码。"""

    NO_NEW_INFO = "no_new_info"  # 结果与历史完全重复，无新增有效信息
    ALREADY_EXISTS = "already_exists"  # 目标已存在/已创建/已摄入，本次为幂等跳过
    UNCHANGED = "unchanged"  # 内容与上次读取一致（读取去重命中）
