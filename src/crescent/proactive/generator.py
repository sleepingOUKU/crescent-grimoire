"""Proactive generator — 主动触发指令构造器。

把信号素材转成「系统给 agent 的指令」：主动消息与定时触发都以 system 角色送入
agent_loop（见 ``ContextManager._build_user_input_message``），由 agent 用人设、
记忆与工具生成最终说给用户的话。

因此本模块不再调用 LLM、也不再生成消息文本——消息由 agent_loop 生成。
"""

from __future__ import annotations

from crescent.proactive.models import (
    SIGNAL_TYPE_CONVERSATION_FOLLOW,
    SIGNAL_TYPE_SCHEDULE_REMINDER,
    ProactiveSignal,
)

# 各场景的触发指令模板；{title} / {context} 由信号填充
_INSTRUCTION_TEMPLATES = {
    SIGNAL_TYPE_CONVERSATION_FOLLOW: (
        "用户已经有一段时间没说话了。请顺着你和用户最近聊过的话题，"
        "主动、自然地开口跟用户说句话。\n"
        "（这是系统给你的触发指令：不要提及指令本身，也不要假装这是用户说的。）"
    ),
    SIGNAL_TYPE_SCHEDULE_REMINDER: (
        "有下列日程/任务到点了，请用你的口吻提醒用户：\n"
        "{context}\n"
        "（这是系统给你的触发指令：不要提及指令本身，也不要假装这是用户说的。）"
    ),
}

# 未知场景的兜底指令
_FALLBACK_TEMPLATE = "系统触发「{title}」：\n{context}\n请据此主动给用户发一条消息。"


class ProactiveGenerator:
    """主动触发指令构造器。

    职责已从「生成消息文本」改为「构造系统指令」：消息文本由 agent_loop 生成，
    本类只把信号（含素材 context）表达成一条清晰的触发指令。
    """

    def build_instruction(self, signal: ProactiveSignal) -> str:
        """把信号转成 system 指令文本。"""
        template = _INSTRUCTION_TEMPLATES.get(signal.signal_type, _FALLBACK_TEMPLATE)
        return template.format(title=signal.title, context=signal.context)
