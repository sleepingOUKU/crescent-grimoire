---
name: reminder-creator
title: 提醒创建
version: "1.0.0"
description: 帮助用户创建定时提醒和闹钟，解析自然语言中的时间表达
tags: [reminder, schedule, alarm, timer]
trigger_types: [user_command, scheduled, event]
applicable_tasks:
  - 提醒我
  - 闹钟
  - 定时
  - 记得
  - 别忘了
  - 几点叫我
required_tools: [schedule_manager]
source: builtin
enabled: true
---

# 提醒创建

当用户说"提醒我XX"、"XX点叫我"等时，解析时间表达并创建定时任务。

## 执行步骤

### 第一步：解析用户意图

从用户消息中提取三个关键信息：
1. **提醒内容**：用户想被提醒什么
2. **触发时间**：具体时间或相对时间
3. **重复模式**：单次还是每天/每周

### 第二步：时间表达转换

常见自然语言时间表达转换：

| 用户说法 | 任务类型 | Cron / run_at |
|---------|---------|---------------|
| "下午3点提醒我开会" | specific_time | run_at: 今天15:00 |
| "每天早上8点播报天气" | recurring | cron: 0 8 * * * |
| "每周一9点提醒写周报" | recurring | cron: 0 9 * * 1 |
| "30分钟后提醒我" | once | run_at: 当前+30分钟 |
| "今晚10点提醒我睡觉" | specific_time | run_at: 今天22:00 |
| "每小时提醒我喝水" | recurring | cron: 0 * * * * |

### 第三步：生成指导文本

为 `instruction` 字段生成清晰的任务指令，例如：
- "提醒我开会" → instruction: "提醒用户参加会议"
- "每天8点播报天气" → instruction: "执行早安播报：汇报今日天气、待办日程和头条新闻" + skill_name: "morning_brief"

### 第四步：排重查询（必须执行，避免被删除后残留）

**创建前必须先查询现有提醒**，因为用户可能在页面上删除过提醒，会话历史不可靠。

调用 `schedule_manager`（action="list"）获取实时提醒列表：
```json
{"thinking": "先查询当前已有提醒，避免重复创建", "tool_name": "schedule_manager", "tool_params": {"action": "list"}}
```
收到列表后：
- **已有相同提醒**：告知用户已存在，不重复创建，输出 result 终止
- **列表为空或不含此提醒**：进入下一步创建

### 第五步：调用工具创建

调用 `schedule_manager`（action="add"）创建定时任务：
- name: 简短描述（如"下午3点会议提醒"）
- task_type: recurring / once / specific_time
- cron_expression 或 run_at: 根据时间表达填充
- instruction: 生成的指导文本
- skill_name: 关联的技能（如有）

### 第六步：确认回复

```
✅ 已创建提醒！
📌 "{提醒内容}"
⏰ 时间：{友好时间描述}
🔁 重复：{单次/每天/每周...}

需要修改可以随时告诉我。
```

## 注意事项

- 时间敏感的任务（距离触发时间 < 5 分钟）建议用户稍等即可，不必创建
- 如果用户没有指定具体时间，主动询问
- cron 表达式格式为 "分 时 日 月 周"
