---
name: file-helper
title: 文件助手
version: "1.0.0"
description: 帮助用户管理文件：搜索、整理、重命名、归档等操作
tags: [file, manage, organize, clean]
trigger_types: [user_command, scheduled, event]
applicable_tasks:
  - 文件管理
  - 整理文件
  - 查找文件
  - 重命名
  - 归档
  - 清理
required_tools: [file_list, file_read, file_write, file_edit, file_move, file_delete, archive_manager, file_restore]
source: builtin
enabled: true
---

# 文件助手

帮助用户进行文件管理操作，包括搜索、整理、批量重命名和归档。

## 适用场景

- "帮我找一下上周的那个报告"
- "把这个目录里的图片按日期分类"
- "帮我把这些文件压缩打包"
- "清理下载文件夹里超过30天的文件"

## 执行步骤

### 第一步：理解需求

确认用户想要的操作类型：
- **搜索**：按名称/内容/日期查找文件
- **整理**：按规则分类、重命名、移动
- **归档**：压缩打包
- **清理**：删除过期/重复文件

### 第二步：评估范围

- 先用 `file_list` 查看目标目录概况（glob 模式 + `include_mtime` 可获取修改时间）
- 用 `file_read` 抽查关键文件内容确认
- 评估操作的影响范围

### 第三步：执行操作

根据需求调用对应工具：

**搜索文件**：
- `file_list`：按 glob 模式搜索（`pattern` 参数，`recursive=True` 递归）
- `file_grep`：按内容搜索
- `file_read`：查看文件内容确认

**批量重命名/移动**：
- `file_list`：获取文件列表
- `file_move`：移动/重命名（同目录 move 即重命名；目标已存在会拒绝，不覆盖）

**归档**：
- `archive_manager`：压缩/解压

**清理**：
- `file_list`：找到目标文件
- `file_delete`：删除（需确认）

**误操作恢复**：
- `file_restore`：查看历史快照并回滚（file_write/file_edit 覆盖前自动快照）

### 第四步：汇报结果

```
✅ 操作完成！

📊 统计：
- 处理文件：X 个
- 总大小：XXX
- 耗时：约 X 秒

📁 详情：
{操作前后的对比}
```
