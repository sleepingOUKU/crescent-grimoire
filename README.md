# Crescent Grimoire · 月辉魔典

> 本地部署的 AI 陪伴机器人平台 —— 多模型路由、长期记忆、技能/工具编排、主动聊天，零外部数据库依赖。

[English README ↓](#english-readme)

---

## 简介

**Crescent Grimoire（月辉魔典）** 是一个面向本地/私有化部署的 AI 陪伴机器人（AI Companion）框架。它把「对话、记忆、技能、工具、主动聊天」组织成一套分层架构，可同时服务于网页端（Web UI）与多种 IM 渠道（QQ、微信等，可插拔）。

核心特性：

- **多模型路由**：统一接入主流 LLM（OpenAI / Anthropic / 本地模型等），按用途（purpose）自动选择模型。
- **长期记忆**：用户画像、对话摘要、知识沉淀，跨会话持久化。
- **技能与工具**：内置/自定义技能（skill）、工具（tool）与 AgentLoop 插件，支持中间件式编排。
- **主动聊天**：基于事件总线与定时任务的主动触达（proactive messaging）。
- **零外部依赖**：数据以 JSON / JSONL 文件存储，开箱即用，无需 MySQL / Redis / Mongo。
- **Web 管理界面**：原生 JS + Jinja2，内置对话、人设、技能、日程、配置等 12 个页面。
- **可插拔渠道**：QQ / 微信等渠道以可选依赖（extra）形式接入，按需安装。

## 技术栈

- 语言：Python 3.11+
- Web：FastAPI + Uvicorn，前端原生 JavaScript + Jinja2
- 存储：本地 JSON / JSONL 文件（无外部数据库）
- 配置：JSON 文件，敏感字段 `enc:` 前缀加密

## 架构概览

```
请求 → 路由层(Routing)
         ↓
      执行层(AgentLoop)：中间件、工具调用、技能编排
         ↓
      能力层(Capability)：上下文 / 记忆 / 技能 / 工具
         ↓
      核心层(Core)：LLM 引擎 / 配置 / 事件总线
         ↓
      IO 层 / 主动层 / 存储层 / Web 层
```

更详细的架构与数据流转说明见 [`docs/设计文档/系统架构与数据流转.md`](docs/设计文档/系统架构与数据流转.md)。

## 快速开始

### 1. 安装（Python 3.11+）

```bash
# 克隆仓库
git clone <repo-url>
cd crescent-grimoire

# 一键安装：环境检查 → uv sync → 初始化配置（推荐，幂等可重跑）
python scripts/install.py

# 或手动安装
uv sync
```

> 渠道为可插拔模块，按需安装可选依赖（安装脚本 `--extras` 或手动）：
> - QQ 渠道：`uv sync --extra qq`
> - 开发依赖：`uv sync --extra dev`
>
> 依赖更新必须与运行环境是同一个 `.venv`，否则一键更新的依赖同步不会生效（详见 [部署指南](docs/开发与部署/部署指南.md)）。

### 2. 配置

编辑 `config/global_config.yaml`（带注释，若不存在会由程序从模板生成）：

- `llm`：配置默认模型与用途路由（参见 [`docs/设计文档/配置说明.md`](docs/设计文档/配置说明.md)）。
- `auth`：启用 Web 登录鉴权（见下方「安全」一节）。

### 3. 启动

```bash
crescent            # 通过入口脚本启动
# 或
python -m crescent  # 直接启动模块
```

启动后访问 <http://127.0.0.1:8127>，默认端口可在配置（`web.port`）中调整。

### 4. 启用登录鉴权（强烈建议）

在 `config/global_config.yaml` 中开启：

```json
{
  "auth": {
    "enabled": true,
    "username": "admin",
    "password_hash": "<由 auth.hash_password 生成的哈希，参见下方>"
  }
}
```

- 密码以**带盐自适应慢哈希（scrypt）**存储，无需在配置中写明文。
- 首次登录后若标记为 `must_change_password`，会强制修改密码。
- 登录接口内置频率限制与防爆破（连续失败触发限流）。

生成密码哈希（开发/部署脚本）：

```python
from crescent.web.auth import hash_password
print(hash_password("你的密码"))
```

### 5. 自动更新

以 git 方式部署时，Web 界面「系统页 → 版本与更新」支持在线更新：

- **检查更新**：`git fetch` 后与更新目标分支（默认跟随当前分支 upstream）对比，列出落后的提交。
- **一键更新**：应用自动 `git pull --ff-only` 拉取代码 → 备份配置 → 优雅退出 → 分离的
  worker 进程执行 `data/` 快照 → `uv sync` 同步依赖（自动保留已安装的可选 extra）→ 重启
  → 健康检查；新版本启动失败时**自动回滚**到更新前的 commit。
- 更新进度落盘于 `data/update_state.json`，重启窗口内刷新页面可查看结果；
  worker 日志见 `logs/update_worker.log`。
- 系统页同时展示**部署环境自检**结果（运行环境是否为项目 `.venv`、uv/git 可用性、
  托管方式、认证状态等），接口 `GET /api/system/env`。

说明：

- `config/global_config.yaml` 与 `config/.secret_key` **不入库**（仅提交
  `config/global_config.example.yaml` 模板），更新流程会在 git 操作前后
  备份/恢复它们，不会丢失本地配置。
- 由 systemd / launchd 托管时（或设置环境变量 `CRESCENT_SUPERVISED=1`），
  worker 只做快照、依赖同步与监控，重启交给服务管理器，避免双实例。
  托管单元的 `Restart=always` / `KeepAlive=true` 不可省略，否则更新会卡在等待重启。
- 非 git 部署（如直接下载压缩包）时更新功能自动降级为不可用。
- 更新目标分支、uv 路径、快照策略可通过 `update` 配置段调整
  （见 [`docs/设计文档/配置说明.md`](docs/设计文档/配置说明.md)）；`data/.data_version` 记录数据格式
  代次，回滚到旧代码时若数据已被新版升级会拒绝启动，避免写坏数据。
- 手动更新等价命令：`git pull --ff-only && uv sync`。

### 6. 部署与托管

长期运行建议用 systemd（Linux）或 launchd（macOS）托管，并配合反向代理暴露服务：

```bash
python scripts/install.py --render-unit systemd > crescent.service   # 渲染托管单元
```

完整步骤（含反代/HTTPS、私有仓库凭据、更新与回滚、备份恢复、故障排查）见
[**部署指南**](docs/开发与部署/部署指南.md)。

## 目录结构

```
crescent-grimoire/
├── config/            # 运行配置（global_config.yaml，可直接写注释）
├── data/              # 运行时数据（会话 / 人设 / 记忆，JSON/JSONL）
├── deploy/            # 托管单元模板（systemd / launchd）
├── docs/              # 设计文档、部署指南、验证报告
├── scripts/           # 安装与运维脚本（install.py / update_worker.py）
├── src/crescent/      # 源码
│   ├── core/          # LLM 引擎、配置、事件总线
│   ├── capability/    # 上下文 / 记忆 / 技能 / 工具
│   ├── execution/     # AgentLoop 执行层
│   ├── channels/      # IM 渠道（QQ / 微信）
│   ├── storage/       # 存储层
│   └── web/           # FastAPI 应用、路由、静态资源、模板
└── tests/             # 测试
```

完整设计文档索引见 [`docs/`](docs/)。

## 开发

```bash
uv sync --extra dev   # 安装开发依赖
pytest                # 运行测试
ruff check src        # 代码检查
```

开发指南见 [`docs/开发与部署/开发指南.md`](docs/开发与部署/开发指南.md)；提交前必读的工程约束见 [`docs/开发与部署/开发规范.md`](docs/开发与部署/开发规范.md)（检查清单见 [部署指南](docs/开发与部署/部署指南.md) §11）。

## 文档

| 文档 | 说明 |
|------|------|
| [`docs/设计文档/项目概览.md`](docs/设计文档/项目概览.md) | 项目总览 |
| [`docs/设计文档/快速开始.md`](docs/设计文档/快速开始.md) | 快速开始 |
| [`docs/设计文档/系统架构与数据流转.md`](docs/设计文档/系统架构与数据流转.md) | 系统架构 |
| [`docs/设计文档/配置说明.md`](docs/设计文档/配置说明.md) | 配置说明 |
| [`docs/提示词指南/提示词编写说明.md`](docs/提示词指南/提示词编写说明.md) | 人设/提示词编写指南（人设与工作空间的内容归属） |
| [`docs/开发与部署/开发指南.md`](docs/开发与部署/开发指南.md) | 开发指南 |
| [`docs/开发与部署/开发规范.md`](docs/开发与部署/开发规范.md) | 开发规范（工程约束基线） |
| [`docs/开发与部署/部署指南.md`](docs/开发与部署/部署指南.md) | 部署、托管、更新回滚与排查（维护者/开发者） |
| [`docs/开发与部署/非开发者部署手册.md`](docs/开发与部署/非开发者部署手册.md) | 按系统（Windows / macOS / Linux）的安装使用手册（非开发者） |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本变更记录 |

其余设计与分析文档见 [`docs/`](docs/)（含 `设计文档/`、`实现细节/`、`审查与方案/`、`其他文档/`、`开发与部署/` 等子目录）。

## 安全说明

- 密码使用标准库 `hashlib.scrypt` 加盐慢哈希存储，不依赖第三方加密库。
- 旧版 `sha256:` 明文哈希在首次成功登录后自动迁移为 scrypt 格式。
- 登录接口内置基于客户端 IP 的滑动窗口频率限制（默认 5 分钟内最多 10 次失败，超限返回 429）。
- Web 鉴权基于内存态 Session Token（Bearer），重启后需重新登录；生产环境建议配合反向代理（HTTPS / WAF）。

## 语言与国际化（i18n）

本项目当前为**中文优先（Chinese-first）**定位：界面与文档以中文为主。完整国际化（i18n，中/英切换）已列入后续迭代规划，不阻塞当前开源发布。欢迎社区贡献翻译资源。

## 贡献

欢迎 Issue / PR。提交前请运行 `pytest` 与 `ruff check`，并确保新增功能有对应测试或验证记录。

## 反馈与联系

有问题、建议，或想交流使用经验，欢迎发邮件到 **1904887652@qq.com**。这是本项目唯一公开的联系方式，除此之外没有其他对外渠道。

## 许可证

[MIT License](LICENSE) © sleepingOUKU

---

# English README

**Crescent Grimoire** is a locally-deployable AI companion bot platform. It provides multi-model routing, long-term memory, skill/tool orchestration, and proactive messaging — with **zero external database dependencies** (data is stored as local JSON / JSONL files).

## Highlights

- Multi-model LLM routing by *purpose* (OpenAI / Anthropic / local models…)
- Persistent long-term memory (user profile, conversation summaries, knowledge)
- Skill / tool / AgentLoop plugin orchestration
- Proactive chat via event bus & scheduled tasks
- Pluggable IM channels (QQ / WeChat) via optional extras
- Native FastAPI web UI (12 pages), no heavy frontend framework
- Secure login: salted **scrypt** password hashing + login rate limiting

## Quick Start

```bash
python scripts/install.py              # check env → uv sync → init config
uv sync --extra qq                     # + QQ channel
.venv/bin/python -m crescent           # start the server
```

Open <http://127.0.0.1:8127>. Long-running deployments (systemd / launchd, reverse proxy,
update & rollback, backups) are covered in [`docs/开发与部署/部署指南.md`](docs/开发与部署/部署指南.md) (Chinese).
Other docs are currently Chinese-primary; i18n is on the roadmap.

## Security

- Passwords are stored as salted **scrypt** hashes (stdlib `hashlib.scrypt`), never plaintext.
- Legacy `sha256:` hashes auto-migrate to scrypt on first successful login.
- Login endpoint enforces an IP-based sliding-window rate limit (default: ≤10 failures / 5 min → HTTP 429).

## Contact

Questions, suggestions, or just want to share how you use it? Email **1904887652@qq.com** — this is the project's only public contact channel.

## License

[MIT](LICENSE) © sleepingOUKU
