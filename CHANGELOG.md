# 变更日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，版本号语义化（`主.次.补丁`）。

版本号的唯一真源是 `src/crescent/__init__.py` 的 `__version__`（`pyproject.toml` 动态读取）。

## [Unreleased]

### 文档

- **文档体系整理（2026-10-17）**：
  - **命名去编号**：`docs/` 下 50 个文件的数字前缀（`01_`、`12_`、`21_` 等）全部去除，H1 标题里的编号一并去掉；文档之间、README、CHANGELOG 以及源码注释里对文档路径的引用同步改写。
  - **代码引用改为方法级**：全仓约 1400 处 `文件:行号` 形式的代码引用改写为「文件路径 + 方法/符号」（如 `src/crescent/capability/context/base.py::BaseContextStrategy.check_and_compress()`），重构后行号漂移不再导致引用失效。
  - **编号式引用消解**：正文里「21 号文档」「docs/06」这类靠编号指代的写法全部换成真实文档链接。
  - **「问题修复分析」并入说明文档**：原 `docs/问题修复分析/` 10 篇中已在代码中落实的内容，分别并入 `设计文档/`、`实现细节/` 与 `其他文档/` 对应文档（文末新增 `## 问题修复落实（原「…」）` 一节）；仍未落实的条目集中到新增的 [遗留问题清单](docs/审查与方案/遗留问题清单.md)，原目录删除。
  - **按代码校正**：逐篇核对 `src/crescent/` 实际实现，修正了存储已切换为「SQLite 元数据 + 文件内容」、上下文压缩已重构为 `ContextPipeline` + 策略类（`compressor.py` 已删除）、默认端口为 `web.port: 8127`、配置真源为 `config/global_config.yaml` 等一批与代码不符的描述；方案/调研类文档统一补「实施状态（2026-10-17 核对）」标注。
  - **新增/恢复**：`docs/审查与方案/遗留问题清单.md`（未落实项汇总）；原纯文本速查 `docs/下一步任务.txt` 转为 `docs/审查与方案/上下文压缩定稿速查.md`（task / chat 两套压缩定稿，正文未改写）；`scripts/log_inventory.py` 产物更名并重新生成 `docs/日志打印点清单.md`。

### 新增

- **双远端发布链路：Gitee 日常开发 + GitHub 大版本发布**【2026-12-01】：新增 `scripts/publish_github.py`
  与 [双远端发布流程](docs/开发与部署/双远端发布流程.md)。默认 `snapshot` 模式只取源分支**当前文件树**，
  在 GitHub 侧以「一次发布一个提交」重建发布分支（默认跟随远端默认分支，空仓库退回 `main`）并打 `v<版本>` 标签，不搬运历史——因为历史里
  `config/.secret_key`（与当前在用密钥逐字节一致）与含 5 条 `enc:` 密文的 `config/global_config.json`
  仍在（`32392e5` 才移出跟踪），全历史镜像等于公开密钥与其密文；同时首次推送从 35MB 全量历史降到几 MB，
  对不稳网络的容错高一个量级。脚本内置超时、按 5s→10s→20s 退避重试、`BatchMode`/`ConnectTimeout` 快速失败、
  `--force-with-lease` 与 `ls-remote` 回读校验、发布内容敏感文件兜底扫描；`--mode mirror` 保留原样推送真实历史的出口。
- **危险指令拦截按平台分流，补齐 Windows 侧规则**【2026-10-18】：`danger_rules` 的默认规则此前清一色
  POSIX 语义（`rm -rf /`、`sudo`、`chmod 777`、`crontab`…），Windows 上 `format C:`、`diskpart`、
  `vssadmin delete shadows`、`bcdedit`、`rmdir /s /q C:\`、`Remove-Item -Recurse -Force C:\`、
  `del /f /s /q C:\*` 等灾难级操作**全无拦截**。现为规则新增可选 `platforms` 字段（`windows` /
  `linux` / `macos` / `all`；缺省、空值或含 `all` 一律按全平台处理，**旧配置无需改动、行为不变**），
  `check_danger()` 增加 `platform_name` 参数并按平台过滤（`danger_guard.rule_supports_platform()`；
  平台名拼错时按全平台生效并告警——安全规则不能因一个拼写错误静默失效）。内置默认只用它给
  **Windows 专属语法**标 `platforms: ["windows"]`（这些命令在 POSIX 上本就不存在，限定平台可免正则
  误命中）；**POSIX 语义规则一律不限定平台**——Windows 上仍可能经 WSL / Git Bash 执行 `rm -rf /`、
  `mkfs` 这类命令，按平台把 POSIX 规则关掉就是保护缺口（`linux` / `macos` 取值依然合法，供用户配置
  按需收窄，内置默认不使用）。默认规则扩到 **40 条**：block 12 条（POSIX 语义 5 + Windows 专属 7）、
  confirm 28 条（全平台 14 + Windows 专属 14）。同时补齐
  `file_delete` / `file_write` / `file_edit` 的系统目录保护：原判据只认 `/etc`、`/usr` 这类 POSIX
  路径，现各补一条 Windows 系统目录（`^[a-zA-Z]:[\\/](?:Windows|Program Files(?: \(x86\))?)`，
  `platforms: [windows]`），POSIX 侧那条不限定平台。命令执行的**受保护目录守卫**（`system_tools.check_protected_root_deletion()`）
  同样按平台分流（`_recursive_delete_targets()`）：POSIX 认 `rm -rf`（含 `sudo`/`env` 包装与前缀
  通配符），Windows 认 `rmdir /s`、`rd /s`、`del|erase /s`、`Remove-Item -Recurse`（含 `cmd /c`、
  `powershell -Command` 外壳与整条引号包裹），两侧互不误判。实现细节：Windows 侧切词不能用 shlex 的
  POSIX 模式（反斜杠会被当转义符，`C:\data` 变成 `C:data`），改用 `posix=False` 切词后手工去引号；
  `C:`、`C:\` 这类盘根先归一为 `C:\` 再比对（`Path("C:")` 表示「该盘的当前目录」，直接 resolve 会算错）。
  `config/global_config.example.yaml` 与 `ConfigManager._COMPUTER_ACCESS_DEFAULTS_STATIC` 已与代码默认
  逐条同步（有测试守住二者一致）。见 `docs/实现细节/工具调用拦截机制现状全景.md` §3.2、§6 D4。

- **记忆类型的语义补全（事件 / 状态二分、习惯升级、跨批次证据）**【2026-10-15】：`MemoryEntry`
  新增 `fact_kind`（`event` / `state`）与 `evidence_count` 两个字段。在此之前「事件型 fact」与
  「状态型 fact」的唯一判据只是 `occurred_at` 是否为空，漏填日期的事件会被当成状态型，并在「同实体
  保留最新」的合并里直接丢掉。现由抽取输出格式、准入护栏、`MemoryEntry` 归一三处共同落地，非 `fact`
  类型强制清空 `fact_kind`。配套把合并分簇从「同 `type` 一个桶」升级为三层「`type` → 近似实体
  （`ranking.entity_key`，取 tags 中字典序最小的标签，将来换 LLM 抽实体名只需替换这一个函数）→
  组内相似度」，并新增「同实体事件型 fact ≥ `memory_habit_upgrade_min_events` 条且时间跨度 ≥
  `memory_habit_upgrade_min_span_days` 天 → 升级为 `habit`」的路径：LLM 复核 prompt 追加升级指令，
  产物清 `fact_kind`、`occurred_at` 取最早、`evidence_count` 累加。`habit` 准入的「跨批次重复证据」
  也由 `evidence_count` 承接（≥2 次独立出现即算证据），不再只看单批对话。存储无需迁移：两个新字段
  落在 payload（`meta_db` 的 `_TableSpec` 之外），`asdict` 往返自动带上。

- **MCP 工具接入改为元工具（稳定前缀解耦，全量切换）**：MCP 工具集合随服务器启停/增删/重连
  运行期变化，而 provider 把 API `tools` 渲染在 prompt 最前部，留在 tools 段会让 system 与
  全部会话历史随之整体 cache miss。现 MCP 工具**一律不进入 LLM 可见集合**（`ToolFilter.
  _is_disclosable` 按 `source != "mcp"` 剔除，native 全量下发与文本方言稳定层/动态层共用同一
  判据），MCP 能力改由三个常驻 core 元工具承载：`mcp_servers`（服务器清单与启停/连接状态）、
  `mcp_tools(server, method=)`（该服务器全部方法 → 每个方法给出「调用类型 + 调用参数」，
  紧凑签名而非原始 JSON Schema；单次上限 6000 字符，超长退化为「仅名称」）、
  `mcp_call(call_type, args)`（按调用类型精确查表路由到 MCP 适配器）。查询结果以工具结果消息
  留在会话历史中，同服务器后续调用无需重查，随压缩自然回收。配套修复与加固：
  - **注销判据从前缀改为来源**（`ToolRegistry.unregister_by_source`）：`sync_mcp_tools` 原先按
    `mcp_` 前缀整体注销，会把同前缀的常驻元工具一并删除（每次 reload/启停触发一次）；
  - **执行前门控**：服务器已停用（保留「最后已知 schema」以区分「已停用」与「未知调用类型」）、
    已从配置移除、未连接、工作区黑名单 `tool_bindings`、渠道不支持，均返回明确原因；
    `call_type` 必须是 `source="mcp"` 的适配器，杜绝经元工具路由到任意内置工具；
  - **执行仍走既有链路**（`ToolManager.execute`：权限级别 → 危险规则 → 审批 → 执行 → Blob 化 →
    事件流），与 MCP 工具此前被直接调用时行为一致。
  设计记录与实施偏离见 `docs/其他文档/MCP工具接入方案（稳定前缀解耦与元工具对）.md` §12；
  披露策略见 `docs/设计文档/能力层_技能工具与插件.md` §2A.5.1。
- **MCP：调用失败自愈（自动重连 + 清单自愈）**：MCP 端方法更新此前**完全不可感知**——
  工具清单只在连接建立与显式 reload/reconnect 时刷新，没有订阅也没有定时刷新。现补上两条
  不依赖服务端配合的自愈路径：
  - **传输层断开 → 自动重连**：按**错误码**分类失败（`-32000` 连接关闭与其它非协议异常属传输层；
    `MCPError` 的文档语义包含 error response / read timeout / connection closed，**不能按异常类型分类**），
    重连（含重新发现）后重试一次，仍失败则给出明确原因与下一步；`-32001` 读超时与本地超时同策略
    不重连，避免慢工具触发重连风暴。工具层在"未连接"分支也先尝试重连再拒绝，否则一次连接失败会让
    该服务器直到人工重连前都不可用；
  - **服务端业务错误 → 清单自愈**：原地重新 `tools/list` 并比对工具集指纹，清单确实变了则同步注册表
    并提示模型重查「调用类型/调用参数」，没变则原样回灌服务端错误（属参数问题，不误导模型重查）；
  - **限频**：重连 30s / 清单刷新 10s 冷却。重连冷却依据"最近一次传输层失败的时刻"而非"上次重连是否
    成功"——对"能连上但每次调用都断"的 flaky 服务器（尤其 stdio 子进程），只看重连结果会退化成每次
    调用都重起一次进程；显式 reconnect/reload 清空冷却；
  - **注册表同步**：自愈路径经 `MCPClient` 的「工具集变化回调」（bootstrap 接到 `sync_mcp_tools`），
    否则会出现「`mcp_tools` 列出新方法、`mcp_call` 说未注册」的死结；原地刷新前会先清掉该 server 的
    旧方法条目（`_discover_tools` 原实现不清理已删除方法）；
  - **顺带修复**：`call_tool` 所有失败分支统一带 `[MCP Error]` 前缀。此前超时/未连接/未知方法走
    `Error:` 前缀而 `MCPToolAdapter` 只认 `[MCP Error]`，导致这些**失败被上报成 `success=True`**
    （前端显示成功、循环守卫的失败风暴数不到）。
  仍未做：订阅服务端 `notifications/tools/list_changed`（可选能力，且修不了会话历史里的旧清单）、
  清单指纹一致性校验（D6/D7，见方案文档 §11）。
- **文档**：`docs/其他文档/MCP工具接入方案（稳定前缀解耦与元工具对）.md`（方案 B 设计与决策记录）：
  **方案 A（全量直接注入）已否决**——MCP 的启用/停用、新增/删除、重连刷新都是常规操作，
  每一次都改写位于 prompt 最前部的 tools 段，使该会话此前的 system 与全部会话历史缓存失效，
  断裂代价随会话长度增长且与 MCP 规模无关，故不设"监测规模再切换"的过渡期、不保留开关。
  文档记录决策框架、已否决的中间路线（任务级冻结子集、物化式 tool search、混合模式直插）、
  治理映射，并新增 §12 实施记录与 §12.1 tools 段前后实测（常规 builtin 6837 → 含三元工具
  7403 token / +8.3%；1 个 12 工具服务器在 A 模式下另加 1386 token）。
- **Web：MCP 全局与单服务器启停**：能力页 MCP 工具栏新增总开关（`PUT /api/mcp/enabled`，写
  `config.mcp.enabled` 并热应用：停用断开全部连接、启用按配置重连）——此前 `mcp.enabled` 只能手改
  配置文件，无任何 UI 入口；服务器卡片新增启用/停用开关（`POST /api/mcp/servers/{name}/enabled`：
  停用立即断开并注销其工具、配置保留，启用立即重连）。配套：`MCPServerConfig.enabled`
  （reload 跳过并断开停用服务、connect 拒绝停用服务）、添加/编辑表单「启用该服务器」项
  （修复编辑停用状态服务器保存后被静默重新启用）、JSON 导入识别配置中的 `enabled` 字段。
- **Web：MCP 配置 JSON 快速导入**（能力页「添加 MCP 服务器」弹窗）：粘贴常见 MCP JSON 配置即可解析并自动
  填充表单。兼容 `{"mcpServers": {...}}`（Claude Desktop / Cursor / ZCode 风格）、本项目
  `{"servers": {...}}` 包裹格式、单服务器裸配置与 `名称→配置` 映射；`type`/`transport` 别名
  （`http`/`sse`/`stdio` 等）自动归一，传输方式缺省时按 command/url 推断；多服务器 JSON 提供名称
  chips 一键切换填充，并容错 markdown 代码围栏。表单同步补齐「环境变量 env」字段（后端 schema
  早已支持，此前编辑带 env 的服务器保存时会被静默丢弃），「参数」输入框兼收 JSON 数组以保留含
  逗号的参数。
- **工具：`knowledge_collection`**（盘点 §5.1 死路）：知识库生命周期工具（`action=list|create|delete`）；
  此前 create/delete 仅存在于 KnowledgeManager 与 Web 路由，工具层无入口——无库时
  `knowledge_ingest` 必失败而 Agent 无法自建库。`delete` 连同库内文档删除、不可恢复，
  挂 `requires_confirmation=True`。
- **工具：`file_move`**（盘点 §5.3 缺口）：跨平台移动/复制/重命名/建目录
  （`action=move|copy|mkdir`，`shutil` 免 shell，Windows/macOS/Linux 行为一致）；
  目标已存在拒绝覆盖、目录环形移动防护、确认门控。
- **工具：`file_restore`**（盘点 §5.4 未闭环）：历史快照查询与回滚
  （`action=list|restore`，编号 0=最新）；`file_write`/`file_edit` 写前快照从此有了消费入口；
  回滚前先快照当前内容，回滚本身可撤销。
- **清理上下文层的死方法**：删除 `ContextManager._build_env_stable`/`_build_env_volatile`
  （零调用；此前所谓的平台信息注入实际从未进入任何组装路径）。平台/shell 提示经复议
  **定案不另注入**：`command_executor` 的 description 已含动态 `_SHELL_DESC`
  （按 `platform.system()` 分支：Windows cmd.exe / POSIX sh），schema 层即始终可见。
- **部署与托管**：`deploy/crescent.service`（systemd）与 `deploy/com.crescent.grimoire.plist`（launchd）
  托管模板；`scripts/install.py` 首次安装脚本（环境检查 → `uv sync` → 配置初始化 → 后续步骤/单元渲染）。
- **部署环境自检**：系统页「版本与更新」展示解释器是否为项目 `.venv`、uv/git 可用性、托管方式、
  更新目标分支、认证状态、数据格式版本等潜在问题；接口 `GET /api/system/env`。
- **`update` 配置段**：`remote` / `branch` / `uv_path` / `snapshot_data` / `keep_snapshots` /
  `snapshot_max_mb`，更新目标分支不再硬编码 `origin/master`。
- **升级前数据快照**：更新流程在旧进程退出后、依赖同步前把 `data/` 快照到
  `data/update_backup/data-<commit>-<时间戳>/`（排除可再生的用量统计等）。
- **数据格式版本标记**：`data/.data_version` + 迁移注册表；数据来自更新版本时拒绝启动（回滚保护）。
- **配置模板补齐**：启动时以 `global_config.example.json` 补齐用户配置中缺失的配置项（只补不改）。
- **一键更新**：升级前数据快照、目标分支可配置、重启优先使用项目 `.venv` 解释器。
- **文档**：`docs/开发与部署/部署指南.md`（维护者向）、`docs/开发与部署/非开发者部署手册.md`（按系统分章的安装使用手册）、本变更日志。
- **IM 端斜杠指令集**（设计文档 `docs/设计文档/IM端斜杠指令设计.md`）：新增 `/tasks`（运行中/排队
  任务一览）、`/stop [序号|ID]`（停止任务）、`/queue cancel|edit`（排队管理）、`/remind`（一次性提醒，
  支持 `30m`/`18:00`/`tomorrow 09:00`）、`/cron add|list|on|off|del`（周期任务，支持 `daily@8:00`
  等别名）、`/skills`（已启用技能）；`/status` 输出对齐 Web 系统页「概况」Tab（资源/队列/LLM 今日/
  版本）。机制上 `SlashCommand` 增加 `channels` 适用渠道声明（`/theme`、`/workspace` 限 Web，IM 端
  视同未注册降级为普通消息），handler 签名迁移为 `(args, ctx)`（ctx 携带 session/channel/user），
  全部输出改纯文本（IM 渠道不渲染 markdown），`GET /api/slash-commands` 支持 `channel` 过滤；
  `scheduler_agent` 等晚于路由层初始化的组件经 `get_component` 懒取。
- **IM 回复分段增加长度上限 `max_split_chars`（默认 200，`0` = 不设上限）**：分段此前只有
  下限（`min_split_chars=30`），超过 200 字的**解释性长文**（方案说明、步骤讲解）也被切成 4 条
  IM 消息，割裂阅读顺序且挤占 QQ 被动回复配额。现 `split_reply` 增加门控：全文**达到**
  `max_split_chars` 即整条发出，判断只看长度、不引入任何 LLM 调用。覆盖链路（全局段
  `reply_splitting.max_split_chars` / 渠道扁平键 `reply_splitting_max_split_chars` / Web 设置页
  「最大分段字符数」输入框）与既有字段一致；`ReplySplitConfig.from_dict` 下限钳到 0，负数视为
  不设上限。文件：`channels/reply_split.py`、`core/config_manager.py`、`config/global_config*.yaml`、
  `channels/{wechat,qq}/config_schema.json`、`web/templates/settings.html`、`web/static/js/settings.js`。

- **记忆冲突检测：同实体同维度互斥的条目不再并存**【2026-10-15】：此前两条互斥事实（例如
  「用户偏好深色主题」与「用户偏好浅色主题」）可以同时 `active`，两段互相矛盾的文本会一起进上下文。
  现合并节点把候选簇交 LLM 复核时**一并**要求它报出冲突组（prompt 只对标注「冲突可判」的条目要求
  判断），`maintainer._resolve_conflicts` 保留一条、其余归档为 `conflict`；被归档的一方仍可手动恢复
  或命中即复活。参与判定仅限 `preference` / `relationship` / **状态型** `fact`——事件型 fact（只是
  时间不同）、`habit`（行为规律）、`correction`（规则）分别交给合并、证据累加与 supersede。胜者用
  纯确定性规则（`pinned` → `weight` → `importance` → `ts` 新者），重跑结果一致；`ConsolidationPlan`
  升级为 `merges` + `conflicts` 两组，解析器兼容旧裸数组格式。
- **记忆页补齐时效与 v2 语义字段的展示 / 编辑，写入侧加日期校验**【2026-10-15】：记忆页此前既不
  显示 `occurred_at` / `valid_until`，也不显示事件 / 状态二分与证据次数，编辑只能走 API。现卡片展示
  「事件型 / 状态型」「发生 / 有效期至 / 证据 N 次」与「已过期」徽章，归档 / 软删原因翻成中文 tooltip；
  模态框新增两个 `type="date"` 输入（创建与编辑都提交）。写入侧 `web/schemas/memory.py` 新增
  `_validate_day`（非法格式 / 非法日期 → 422，空串 = 清空），创建请求补上 `valid_until`；更新按
  `model_fields_set` 判断字段是否提供，**显式 `null` = 清空**（此前空值无法清掉已填日期，且乱填的
  字符串会让 `is_expired` / `filter_expired` 的字符串比较静默失效、永远不过期）。
- **新增旧记忆一次性重分类脚本 `scripts/reclassify_memory.py`**【2026-10-15】：迁移脚本按原样导入的
  旧条目仍是改造前口径（`habit` 装一次性事件等）。脚本只做**单条文本可判定**的确定性重分类：type
  白名单归一、`habit` 无自述 / 频率证据 → `fact`、`correction` 无规则词 → `fact`、`fact_kind` 与
  `occurred_at` 保持一致（有过去时间词但无日期时按写入时间推定，**不猜「今天」**）、旧 `active` →
  `status`；默认 dry-run，`--apply` 才落库、可重复执行，结尾列出无法确定性判定的条目供人工复核。
  对真实数据执行结果：18 条中 2 条 `habit → fact`。

### 变更

- **作者与版权信息统一为 `sleepingOUKU`**【2026-12-01】：`LICENSE` 的版权人、`pyproject.toml` 的 `authors`、
  `README.md` 中英两处许可证行、`src/crescent/plugins/debug_logger/plugin.json` 的 `author` 原先都是自动生成的
  「Crescent Grimoire Team」，现全部对齐到实际维护者。同时新增 `scripts/publish_github.py --retag`：
  同版本重发时把已存在的标签移到新发布提交，避免标签停在不含后续修复的旧快照上。

- **工具协议方言的全局默认正式切到 `native`**【2026-11-03】：`config/tool_dialects.json` 的
  `default_dialect` 自 2026-10-18（提交 `6acdebd`「人设同步优化」）起实际就是 `native`，但当时
  只改了配置文件——`registry.py::DialectRegistry._DEFAULT_CONFIG`、模块 docstring、设计大纲 §5
  与 24 条用例仍按 `text` 默认编写，测试因此长期飘红。本次把 `native` 确立为**正式默认**：
  `_DEFAULT_CONFIG`、docstring、设计大纲 §5 与 `config/tool_dialects.json` 的 `_doc` 同步改写为
  「未命中任何规则即 `native`，工具经 provider 的 `tools` 通道下发；`fallback_chain`（text → xml）
  只服务**解析侧**——存量历史回放、旧版 XML/哨兵输出」。两条行为边界随之明确：
  ① 未在 `rules` 里显式声明的模型一律走 native，若某模型族不支持 function calling，需在
  `config/tool_dialects.json` 按 `models`/`prefixes` 覆写为 `"text"`（配置即文档，不加全局开关）；
  ② 解析侧对 native 主方言**不做** text 兜底（`response_parser.py::ResponseParserMixin._parse_tool_calls_with_fallback()`
  遇 native 直接返回空，避免把结构化调用误吞成文本调用），哨兵文本只有在显式声明 text 方言时才会被识别。
  用例侧同步收口（消除 24 条存量失败）：`tests/test_tool_dialects.py` 的注册表决议用例改为期望
  native、text 方言本体用例改为显式 `DialectRegistry.get_dialect("text")`；两个 `ResponseParserMixin`
  端到端用例、`tests/test_answer_finish.py::TestResponseParserFinish`、
  `tests/test_long_task_execution.py::MockLLMEngine.get_tool_dialect()`、`tests/test_capability.py`
  的前序任务回放用例，统一用引擎桩把 `agent_loop` 钉在 text（它们喂的都是哨兵文本协议，与生产
  路由无关）。全量 `pytest tests`：2354 passed / 27 skipped / 0 failed。
- **单轮工具调用上限写进提示词**【2026-10-26】：`MAX_TOOLS_PER_LOOP`（=5）此前只存在于执行侧
  （`response_parser.py::ResponseParserMixin._plan_tool_calls()` 截断），模型对上限一无所知，
  常一口气列出十几个调用，超出部分被静默裁掉、白费一次往返。现由
  `src/crescent/core/tool_dialects/base.py::ToolDialect.max_tools_rule()` 统一渲染出
  「同一轮最多输出 5 个工具调用，超出部分不会执行（需下一轮再发出）」，并入 `render_instruction()`
  的规则段（text / xml 为规则 7，native 为规则 6），三类方言共用同一句、数字不漂移。
  常量定义点同时从 `execution/agent_parts/response_parser.py` 迁到 `src/crescent/models/task.py`
  （core 层渲染提示词需要它，不能让 dialect 反向导入 execution），`response_parser` 保留同名
  re-export，既有 `from ...response_parser import MAX_TOOLS_PER_LOOP` 引用不受影响。

- **`task_submitted` 回执不再落会话历史**【2026-10-15】：`session_messages.jsonl` 现在只记录**对话
  内容**。`routing/parts/message_store.py` 新增 `NON_PERSISTED_RESULT_TYPES`（当前仅 `task_submitted`），
  `_save_response` 命中即整条跳过——不写行、不递增 `message_count`、不刷 `last_active_at`（会话元数据
  里的 `message_count` 与消息文件物理行数成对维护：`clear_session_messages` 清空文件时一并清零，
  空增会让会话列表的计数虚高）。该行只是 `TaskQueue.submit()` 的同步回执，
  没有任何读取方依赖它落盘：LLM 上下文只认 `role="user"` 与 `type="task_result"` 两类行
  （`context_manager._collect_task_turns`）；IM 渠道在 `channels/service._on_inbound` 本就对它提前
  `return`，最终结果经 `TASK_COMPLETED` 事件回投；前端运行态由 `task_started` 推送与
  `/api/tasks/running` 兜底。**IM 端收到的文字逐字不变**（即时回复取内存 `ProcessResult`、任务结果取
  事件 payload，均与落盘解耦；任务生成侧上下文同样不受影响）。存量数据里的旧占位行保持原样，相关
  过滤逻辑（前端同 task_id 去重、主动聊天「可用行」口径）作为兼容保留。见
  `docs/设计文档/路由与会话管理.md` §2.2、`docs/设计文档/渠道体系.md` §3.1。

- **`memory_*` 可调项全部进入配置模板**【2026-10-15】：`config/global_config.example.yaml` 与本地
  `config/global_config.yaml` 的 `compression` 段补齐 §9.7 剩余 13 个键（`memory_tau_recall` /
  `memory_tau_hit` / `memory_prior_alpha` / `memory_weight_hysteresis` / `memory_half_life_days` /
  `memory_must_include_cap_user` / `memory_must_include_cap_workspace` / `memory_weight5_cap` /
  `memory_must_include_budget_ratio` / `memory_archive_freq` / `memory_archive_min_exposure` /
  `memory_archive_idle_days` / `memory_revive_on_hit`），并实测 `yaml → CompressionConfig →
  MemoryPolicy` 取值一致。此前只有合并 / 升级相关的 5 个键在模板里，其余只能靠代码默认值调。

- **记忆升级判据收紧：独立出现次数 + 同一实体证明 + 按实际合并子集重算**【2026-10-15】：
  `maintainer._should_upgrade_to_habit` 原先按「组内条目数」判定、且只看「组里有 `occurred_at`」——
  于是两条互不相干又都没 tags 的事件型 fact 也会被升成 `habit`；而 `_consolidate_cluster` 实际只合并
  LLM 认可的子集，4 条同实体事件里只并 2 条时产物照样被硬升级。现改为：① 判据用**独立出现次数合计**
  （`Σ evidence_count`，抽取阶段按「本批 N 条重复」写入，缺省每条按 1 计）；② 补两道「同一实体」证明
  （非空实体键 + 组内相似度 ≥ `memory_cluster_min_similarity`，无向量时用 tags 交集兜底）；③ 判定下沉到
  `_consolidate_cluster(..., upgrade_allowed=)`，只对**真正被合并的条目**重算。另外
  `MemoryPolicy.__post_init__` 会自动纠正两处会「静默失效」的参数组合：`memory_habit_stale_event_days`
  ≤ `memory_habit_upgrade_min_span_days` 时提到 `span + 1`；`memory_must_include_budget_ratio` 越界回落 `1/3`。
- **记忆合并阈值收编为配置；提取侧「已有记忆」的其他段改按相关性排序**【2026-10-15】：
  `maintainer` 里的硬编码常量 `_CLUSTER_MIN_SIZE` / `_CLUSTER_MIN_SIMILARITY` 收编为
  `memory_cluster_min_size` / `memory_cluster_min_similarity`（`MemoryPolicy` + `CompressionConfig`
  + 两份 `config/global_config*.yaml`），同时删掉两个**从来没有读取者**的死键
  `memory_consolidation_threshold` / `memory_consolidation_interval_hours`（此前只出现在文档与配置
  模板里，让人误以为「攒够 80 条才合并」是活阈值）。提取 prompt 里「已有其他记忆」的 top-N 选取从
  稳定排序改为相关性排序（复用注入侧同一套打分口径 `ranking.relevance_similarity`，query = 本批对话
  尾部 + 关键词，取向量失败则退化为词面），必现 core 段仍全量注入、不参与竞争。
- **`consolidate_*` 的候选池补上过期过滤**【2026-10-15】：`consolidate_user` /
  `consolidate_workspace` 原先只过滤 `_is_active`，没有 `filter_expired`——此前靠「周期清理里
  `settle_all()` 先归档到期条目」兜住，一旦单独调用合并就是漏洞。现按与注入侧同一口径
  （`ranking.is_expired` + `today`）过滤，顺带把「老事件型 fact」排除出候选池
  （`ranking.is_stale_event`，时限 = 独立键 `memory_habit_stale_event_days`，默认 180 天；它必须严格大于
  升级跨度 `memory_habit_upgrade_min_span_days`，否则升级永不触发——这是实现时确认过的口径）。

- **属性插值补转义 + 选择器插值补 `CSS.escape`（全站扫一遍）**（2026-10-13）：上一条留的尾巴
  「全站还有 116 处 `attr="${expr}"` 没做 HTML 转义」已逐条判定并处理完。三类上下文分开办：
  - **HTML 属性里有 51 处插的是数据/自由文本，一律包 `escapeAttr(...)`**：`capabilities.js` 9（技能触发
    字典 `value="${o.value}"`、`data-id="${s.id}"`/`"${t.name}"`、`title="仅支持渠道：${label}"`、
    `id="param-${name}"` 4 处与参数默认值 `value`）、`channels.js` 8（渠道图标 `href`、数字输入 `value`
    改 `escapeAttr(String(value))`、四处 `placeholder="${prop['ui:placeholder']}"`、二维码 `src`/`href`）、
    `memory.js` 9（类型/层级/工作区 `<option value>`、`title` 2、`data-id` 3）、`chat.js` 7（`src` 2、
    `data-session` 与会话行的 `data-session`/`data-workspace`/`data-session-type`）、`settings.js` 7
    （供应商/能力组 `<option value>`、`data-purpose` 3）、`personas.js` 4、`workspaces.js` 3、
    `schedules.js` 3、`slash-autocomplete.js` 1（`data-cmd`）。
  - **数值属性与字面量三元刻意不包**：`min`/`max`/`step`/`rowspan`/`data-index` 等数字、以及
    `settings.js` 的 `timeout_seconds ?? 60` / `temperature ?? 0.7` / `max_tokens ?? ''` 保持原样 ——
    `escapeAttr` 的实现是 `text || ''`，包上反而会把合法的 `0` 变成空串。
  - **查询选择器是另一类漏洞**（`querySelector(`[data-x="${值}"]`)` 里带引号会直接抛 `SyntaxError`，
    与 HTML 转义互不通用）：新增 `window.cssEscape`（`static/js/app.js`，优先原生 `CSS.escape`，
    无该 API 时退化为转义 `"` 与 `\`，见 doc10），**34 处**改用：`chat.js` 16（`data-session` /
    `data-task-id` / `data-sub-id` / `data-tool` / `data-parent-task-id`）、`settings.js` 14
    （`data-provider*` / `data-model*` / `data-ca-*` / `data-field`）、`capabilities.js` 2、
    `app.js` 1、`schedules.js` 1。值取自 DOM class 名的（`chat.js` 的 `.seg-inst-${seg.inst}`）与纯数字
    下标（`data-call-index` / `data-loop-index` / `#tab-${tab}`）判断为不可能含引号，保留原样。
  - 模板无需改动：13 个 HTML 里没有 `{{ }}` 出现在 HTML 属性中（只有 `login.html` 的 fetch header 与
    `capabilities.html` 的 placeholder 含字面 `${}`），且 `Jinja2Templates` 默认 `autoescape=True`。
  - **文本节点（`<span>${自由文本}</span>`）也补 `escapeHtml`**：另写扫描器按 HTML 状态机把每个
    `${}` 判成「属性 / 文本节点 / 标签内」三种上下文（`${}` 里的嵌套模板递归扫），全站文本节点插值
    367 处、未转义 229 处；逐条判定后**真要修的 15 处**已补：`settings.js` 5（能力组 `g.label`、
    供应商类型 `t.label`、能力 `<option>` 文本 `c.value`、Provider 名 `p`、能力标签 `c.label`）、
    `capabilities.js` 6（技能/工具卡片的触发方式与平台、渠道徽章 `label`、平台不兼容提示、MCP `args`）、
    `channels.js` 2（参数单位 `unit`、渠道动作 `icon`）、`system.js` 1（日志时间戳与级别，
    `message` 原本就转了）、`slash-autocomplete.js` 1（`/${c.name}`）。其余未转义项判定为安全 ——
    数字/时长/日期、字面量三元（`success ? '✓' : '✗'`）、枚举（`source`/`status`/`transport`）、纯数字
    下标，以及**回填 HTML 的片段变量**：`nameHtml`/`descHtml`（`highlightText` 内部已转义）、
    `cardInner`/`taskDesc`/`footerMeta`/`paramsText`/`tagsHtml`/`optionsHtml` 等，片段只在**定义处**
    转义叶子、**使用处绝不再包**（会双重转义）；`svgIcon(...)` 与 marked 结果（`_renderMarkdown`）
    源自信任常量，保持原样。模板中 `attr="${expr}"` 之外的拼接（`innerHTML = '...' + x`）逐处核对
    未发现漏网。
  - 资源版本号：`app.js?v=18`、`capabilities.js?v=25`、`channels.js?v=6`、`chat.js?v=41`、
    `slash-autocomplete.js?v=4`、`memory.js?v=26`、`personas.js?v=14`、`schedules.js?v=16`、
    `settings.js?v=30`、`system.js?v=9`、`workspaces.js?v=16`。

- **列表内联事件全部改为事件委托（`data-action`）**（2026-10-13）：上一条把 `escapeHtml` 的引号补上后，
  还剩一类救不了的情况 —— `onclick="foo('${escapeHtml(x)}')"`：属性值里的 `&#39;` 会**先被浏览器解码回
  `'`，再交给 JS 解析**，值里带单引号就把内联脚本截断（技能名、MCP 服务器名、插件 ref、任务 ID 都可能含
  引号）。现：
  - `static/js/app.js` 新增通用委托设施 `window.bindActions(root, handlers, eventName = 'click')`：
    `root` 支持元素 id 或元素本身，容器内用 `event.target.closest('[data-action]')` 找目标，
    按 `handlers[target.dataset.action]` 分派；**init 阶段对稳定容器挂一次**，容器之后重写 `innerHTML`
    不用重挂；`closest` 保证内层按钮优先于卡片级 `data-action`（渠道卡片「选择」与配置按钮共存）。
  - 6 个页面 JS 文件、**48 处带插值的内联事件**改为 `data-action` + `data-*`（动态值一律
    `escapeAttr(...)`）：`system.js`（3，运行中/排队任务「取消」与 LLM 用时统计弹窗）、
    `plugins.js`（8）、`channels.js`（5）、`chat.js`（2，任务详情）、`settings.js`（17，供应商/模型、
    路由、搜索链）、`capabilities.js`（13，技能/工具/MCP/导入候选）。复选框类走 `bindActions(..., 'change')`，
    处理函数里读 `el.checked`。
  - **不再需要把处理函数挂到 `window`**（原先内联脚本要求全局可见）；仅 `settings.js` 里少数下划线前缀
    的既有全局函数保持 `window._xxx` 调用。
  - 顺带修掉改造引出的隐患：MCP 五个函数体里的 `name = decodeURIComponent(name)` 删除（调用方已不再
    `encodeURIComponent`，服务器名含字面 `%` 时反而会抛 `URIError`）；`copyToolName` 现在拿到原始工具名
    （原先传的是转义后的字符串，复制到剪贴板会带 `&quot;`）。
  - **刻意保留** 4 处不含插值的常量内联事件（`chat.js` 的 `toggleSubAgentItem(this)` /
    `window.open(this.src)` / `toggleTaskResult(this)` 等）与 `schedules.js` 原有的手工
    `closest('[data-action]')` 委托（本就是 data 属性写法，无引号风险）。
  - 资源版本号：`app.js?v=17`、`system.js?v=8`、`capabilities.js?v=23`、`settings.js?v=28`、
    `channels.js?v=4`、`plugins.js?v=7`、`chat.js?v=40`。
  - 另记一笔已知未修：全站还有 116 处 `attr="${expr}"` 的属性插值**没做 HTML 转义**（多为数字/内部 id，
    但 `capabilities.js` 的 `data-id="${t.name}"`、`channels.js` 的 `placeholder="${prop['ui:placeholder']}"`、
    `chat.js` 的 `data-session="${sessionId}"` 等自由文本进属性的位置仍有风险）—— 已在下一条统一处理完毕。

- **HTML 转义补齐引号（全站口径统一）**（2026-10-13）：`escapeHtml` 此前走 `textContent → innerHTML`，
  只转义 `& < >`、**不转义引号**；而全站有 17 处 `title="${escapeHtml(…)}"` 和大量
  `onclick="foo('${escapeHtml(…)}')"` / `href="${escapeHtml(…)}"`，值里一旦出现双引号（LLM 正文、
  异常文本、文件路径都很常见）就会截断属性，把后面的内容当新属性解析。现：
  - `static/js/app.js` 的 `escapeHtml` 改为**同时转义 `"`→`&quot;`、`'`→`&#39;`**，
    文本节点与属性值两种上下文都安全（文本节点里的 `&quot;` 由浏览器还原成 `"`，显示效果不变）；
  - 页面自带的四份局部实现统一口径：`personas.js:276`、`slash-autocomplete.js:71` 补引号转义，
    `settings.js:696` 补 `'`，`knowledge.js:18` 本就完整未动（新增转义实现时别再各写一套）；
  - `window.escapeAttr` 保留为**属性场景的语义别名**（与 `escapeHtml` 同一个函数），
    调用点写 `escapeAttr(...)` 只是读代码时更自解释；
  - 顺带修掉 `system.js` 两处把 `escapeHtml` 结果塞进 `textContent` 的写法（转义结果会被当字面量显示，
    且 `textContent` 本就会自行转义）；
  - 资源版本号：`app.js?v=16`、`personas.js?v=13`、`settings.js?v=27`、`system.js?v=7`、
    `slash-autocomplete.js?v=2`。

- **列表长文本统一做前端截断**（2026-10-13）：记忆卡片的正文是 LLM 抽取的自由文本，重复/啰嗦时
  能把卡片撑成两三行大字（用户截图里「用户有喝咖啡的习惯…」被复读 3 遍），且右侧类型徽章被挤压成
  「习/惯」竖排。现：
  - `style.css` 新增长文本工具类 `.text-clamp`（多行省略，`-webkit-line-clamp: var(--clamp, 2)`，
    行数用 `style="--clamp:3"` 覆盖）与 `.text-truncate`（单行省略）；
  - 记忆（用户记忆 / 项目记忆，同一个 `renderCompactList`）正文限 2 行省略，`title` 悬停看全文，
    右侧徽章列改 `flex-shrink:0` + `nowrap`，不再被长文本挤变形；会话历史卡片本就单行省略，补上 `title`；
  - 截断处的 `title` 用 `window.escapeAttr` 写（转义口径见上一条「HTML 转义补齐引号」）；
  - 排查了其余列表页，**均已有截断**（技能/工作区描述按字数 `slice`、人设预览 `max-height:80px`、
    知识库文档标题与会话历史 `.task-card-title` 单行省略、日程任务指令 `slice(0,60)`），未再改动；
  - 资源版本号：`style.css?v=38`、`login.html` 的 `style.css?v=35`、`memory.js?v=25`
    （`app.js` 也动过，版本号并入上一条）。

- **列表页统一加「刷新」按钮**（2026-10-13）：此前所有列表页只在进入页面时加载一次，想看最新数据
  只能重新进页面（或按 F5）。现覆盖记忆（用户记忆 / 项目记忆 / 会话历史三个 Tab）、日程（定时任务 +
  执行记录）、能力（技能 / 工具 / MCP）、渠道、知识库、人设、工作区共 12 处；插件页保留它自己的
  「重新扫描」不动。交互统一为**点击后图标转圈 + 成功后 toast「已刷新」**：
  - 公共设施放在 `static/js/app.js`：`window.bindRefreshButton(buttonId, loader, options)` 负责禁用按钮、
    挂 `is-refreshing`（转圈动画复用既有 `@keyframes spin`，CSS 见 `style.css` 的
    `.btn.is-refreshing`）、恢复状态与提示文案；
  - **失败必须如实反馈**：各页 loader 原本把异常吞在 catch 里只 `console.log` + 渲染空列表，
    因此统一让这些 catch 补上 `return false`，由 `bindRefreshButton` 判定 `ok === false` 后弹
    「刷新失败，请稍后重试」（抛异常则带上 `e.message`）；
  - 刷新按各页当前上下文重查：日程任务列表沿用当前筛选与页码（`loadSchedules`）、执行记录回第一页、
    能力页读当前激活的筛选 chip + 搜索框、知识库先刷集合再刷当前集合的文档、项目记忆先刷项目列表
    再刷记忆（否则卡片上的项目徽章会退化成裸 id）；
  - 静态资源版本号同步 +1（`style.css` 36→37 / 登录页 33→34、`app.js` 13→14 及各页 JS）。

- **定时任务列表改为分页 + 服务端筛选**（2026-10-13）：`GET /api/schedules` 从「全量返回数组」改成
  `{items, total, page, page_size}` 信封（`page` 默认 1、`page_size` 默认 20 / 上限 200），并新增
  `q`（命中 name / instruction / skill_name）、`status`（all|enabled|disabled）、`type`
  （all|recurring|once）三个筛选参数。**筛选和排序都挪到服务端**：前端只在当前页内筛选会漏数据，
  `total` 也必须是筛选后的总数；排序沿用原前端口径（启用优先 → 下次执行升序 → 名称，
  `_schedule_sort_key`），顺序稳定翻页才不会跳。前端 `static/js/schedules.js` 删掉本地的
  `applyScheduleFilters` / `compareSchedules`，改存 `schedulePage` / `scheduleTotal`，筛选条件一变就
  回到第一页重拉；分页控件照记忆页 `renderPagination` 的样子（`共 N 条 · 第 x/y 页` + 上一页/下一页，
  只有一页时不显示），挂在 `#schedules-pagination`；删掉当前页最后一条导致页码越界时自动回退到最后一页。
  `editSchedule` 不再为找一条任务去拉全量列表（分页后那不成立），改为复用已加载的当前页数据，找不到时
  提示「该任务不在当前页」。测试：`test_schedules_api.py` 新增分页/筛选用例（TC-SCH-009）、
  `test_web_api_coverage.py` 补参数分支、`test_integration_real.py` 适配信封。
  文件：`web/routers/schedules.py`、`templates/schedules.html`（脚本 `?v=13`）、`static/js/schedules.js`。
- **日程页拆成「定时任务 / 执行记录」两个 Tab**（2026-10-13）：任务一多，配置列表和执行记录挤在同一页、
  只靠一条分割线分隔，找记录要一路滚。改用记忆页同款的 `.tabs`（`tab-btn` + `tab-panel`，切换由
  `app.js` 的 `initTabs()` 统一接管，无需页面自己写 JS）：`#tab-tasks` 收工具条 + 任务表格 + 空态，
  `#tab-runs` 收「一行 = 一次运行」的六列记录表 + 「刷新 / 加载更多」。执行记录改成**首次切到该 Tab
  才请求**（`historyLoaded` 标志 + `tab-btn[data-tab="runs"]` 监听），避免一进页面白发一次请求；之后
  用「刷新」重拉第一页。文件：`templates/schedules.html`（脚本 `?v=12`）、`static/js/schedules.js`。
  （当时任务列表接口还是全量返回，当天稍后已改为分页 + 服务端筛选，见上一条。）
- **定时任务执行记录独立成 JSONL + 调度配置迁入 SQLite `schedule` 表**（2026-10-13 定案，见
  `docs/审查与方案/存储选型评估.md` §3.7）：执行历史此前读 `queue.jsonl` 的事件流再在内存里
  归并，而那是**重启恢复 journal** —— `archive_queue` 每 6 小时清掉已完成任务的事件，历史会归零。
  两件事一起改：
  - **执行记录 == `data/schedule_runs/YYYY-MM-DD.jsonl`，一行 = 一次运行**：字段
    `schedule_id / schedule_name / task_type / task_id / status / channel / description /
    triggered_at / finished_at / duration_ms`。写入点在 `task_queue._append_event`，只在
    终态事件（`completed/failed/interrupted/cancelled`）且来源为调度时追加一行；写失败只
    `logger.warning`（执行记录是观测数据，不许带崩调度）。按天翻滚，每天首次写入时清掉保留期
    （30 天）外的文件。
  - **分页换成时间戳游标，接口换成 `GET /api/schedules/runs?limit=&before=&schedule_id=`**：
    `before` 取上一页最后一条的 `finished_at`（无状态、跨天不用特判）。旧的
    `GET /api/schedules/history` 与 `GET /api/schedules/{id}/history` 已删除；前端删掉
    `groupHistoryRuns` 跨事件归并，改「加载更多」按钮，状态只保留终态（完成 / 失败 / 已取消 /
    已中断，不再出现「排队 / 执行中 / 已更新」这类半截运行）。
  - **调度配置从 `data/schedules.json`（整文件 RMW）迁到 SQLite `schedule` 表**：
    `ScheduleMixin` 对外签名不变（`get_scheduled_tasks` / `save_scheduled_task` /
    `delete_scheduled_task`），故 `SchedulerAgent` 零改动；表只提 `schedule_id`（主键）与
    `user_id`（过滤列），其余字段进 `payload` 无损往返。旧文件**读时迁移**（只在表为空时
    导入后删除，避免已删任务被旧文件复活），沿用 `SessionMixin._migrate_legacy_fold_records`
    先例，不另写一次性脚本；`ensure_state_files()`（只为创建 `schedules.json` 而存在）随之删除。
  - **`queue.jsonl` 与 `archive_queue` 一行未动**（仍是重启恢复 journal）。
  - 测试：新增 `tests/test_schedule_storage.py`（schedule 表往返 / UPSERT / 用户过滤 / 旧文件
    迁移 / 表非空不迁移 + 执行记录倒序·游标·筛选·保留清理 + 终态才写记录·非调度来源不写·
    写失败不带崩）；`GET /api/schedules/runs` 覆盖 `tests/test_schedules_api.py`、
    `tests/test_web_api_coverage.py`（含游标参数）、`tests/test_http_live.py`。
- **日程页列表改表格（搜索 / 筛选 / 排序）+ 执行历史按任务归并**：任务一多卡片墙就撑不住；
  而且同一次触发在 `queue.jsonl` 里写了两条事件（`dequeued` + `completed`），历史表原样直出，
  于是同一件事显示两行、状态中英混排、任务 ID 只截 8 位还无法复制。
  - **列表**：卡片网格 → `.data-table`，六列＝任务（名称 + 类型徽章 + 指导文本预览）/ 状态
    （启用开关 + 上次出错时的「异常」徽章）/ 触发规则（人类可读描述 + cron 原文 + 剩余次数）/
    下次执行 / 上次执行（+ 已触发次数）/ 操作（图标按钮：编辑 · 立即执行 · 删除）；
    顶部工具条＝搜索（名称 / 指导文本 / 技能名，150ms 防抖）+ 启用状态筛选 + 类型筛选 + 计数；
    默认排序＝启用优先 → 下次执行升序 → 名称。
  - **执行历史**：按 `task_id` 把同一次触发的多条队列事件归并为一行（触发时间 / 任务名称 / 类型 /
    耗时 / 状态 / 任务 ID），状态中文化（排队 / 执行中 / 完成 / 失败 / 已取消），任务名优先取当前
    任务列表里的名称、任务不存在时回退到事件描述；任务 ID 悬停显示全量、点击复制。
  - **`describeCron` 顺带补齐**：`*/n * * * *` 这类间隔表达式此前拼成「每天 \*:\*/30」，现输出
    「每 30 分钟」；分/时字段非数字时回退「自定义周期」。
  - **交互**：启停开关走 `change` 事件、切换失败时重载列表回滚开关（避免 UI 与后端不一致）；
    删除后同时刷新历史；窄屏（<768px）经 `.table-cards` 回退为卡片（`td[data-label]` 作字段名）。
  - 纯前端改动：`web/templates/schedules.html`、`web/static/js/schedules.js`（缓存版本号 `?v=10`）、
    `web/static/css/style.css`；后端与 API 零改动。
  - 未做（P1，**已由本版上一条完成**）：执行历史原读 `queue.jsonl`，`archive_queue`（默认每 6 小时）会把已完成任务的
    事件整批删掉，页面历史随之清空；要长期留存需新增独立的执行记录存储，见
    `docs/审查与方案/存储选型评估.md`（该文档「不进 DB 清单」点名 `schedules.json`、`queue.jsonl`，
    本次已一并修订 —— 实测落地方案是「调度进表 + 执行记录独立 JSONL」，不是 `schedule_runs` 表）。

- **主动聊天事件驱动触发整体删除（只剩周期性评估一条入口）**：`ProactiveChatAgent` 曾额外订阅
  `TASK_COMPLETED`，由 `SignalProviderManager.from_event()` 即时造信号。实测日志（2026-10-13 11:49）
  暴露两个硬伤：**分不出任务来源**——用户 11:49:13 说「你好呀」，他自己那个任务 11:49:15 完成，
  事件路径造出 0.75 的「任务完成」信号、指令是「请提醒用户：任务已完成: 2026101311491356807146」，
  3 秒后助手又追一句「对了，顺带提一句：你之前那条消息我已经处理完啦…」，模型 reasoning 自陈
  `The system triggered a reminder that a task was completed. This seems odd — there's no actual task
  information. The user just said hello...`，还白调一次 `schedule_manager`（「定时任务不存在」），
  这条链路烧了 16580 tokens；**且不经过静默门槛**——事件路径只查活跃渠道 + 频控，没有
  `min_interval_minutes` 与最近对话窗口判定，「刚聊完立刻搭话」拦不住。而在系统触发任务
  （`metadata["trigger_type"]` 非空）已被忽略之后，这条分支只剩「用户自己发起的任务」能触发它。
  - **删除内容**：`_on_event()` / `_subscribe_events()` / `_unsubscribe_events()`、
    `SignalProviderManager.from_event()`、`ProactiveChatAgent.__init__` 的 `event_bus` 参数
    （`bootstrap/parts/adapters.py` 接线同步），以及 `result_persister.py` 两处 `TASK_COMPLETED` 负载里
    专为它准备的 `"event_type": "task_completed"`（`session_manager.py` / `result_persister.py`
    的相关注释一并去掉）。`async def start()`/`stop()` 不再订阅/退订。
  - **保留的触发语义**：`conversation_follow`（静默 ≥ `min_interval_minutes`）与 `schedule_reminder`
    仍由评估循环里的两个 Provider 负责；「想在某件事完成后说一句」改由定时任务表达。
  - **测试**：`tests/test_proactive.py` 删掉 `from_event` 的 2 个用例、3 处「订阅数」断言改为循环状态
    断言、`_make_toggleable_agent` 不再构造 `EventBus`，全部构造点去掉 `event_bus=`。
  - 文档：`docs/设计文档/主动聊天系统.md`（§2.2 改写为「已下线」+ 原因、信号类型表）、
    `docs/设计文档/项目概览.md`（目录树）、`docs/实现细节/定时任务与主动聊天机制详解.md`
    （§5 事件订阅表 / §6 落差表 / [未实现项重构方案](docs/审查与方案/未实现项重构方案.md) G.1 备注）、`docs/审查与方案/未实现项重构方案.md`，
    `docs/日志打印点清单.md` 用 `scripts/log_inventory.py` 重跑同步（`_on_event` 条目消失、
    行号与消息模板全量对齐）。

- **定时任务触发对齐主动聊天链路（去掉多余的「任务已提交」推送）**：`SchedulerAgent._on_trigger()`
  触发后曾调用 `NotificationManager.notify(result, source=target, ...)`，推送的是
  `process_input()` 返回的 `ProcessResult`——异步任务此刻只是「已提交」，于是 IM 端会先收到一条
  「任务已提交，开始执行」，任务真正跑完再由 `ChannelService._on_task_completed` 回投结果，两者重复。
  触发消息本身早已是「系统给 agent 的指令」（`message_type="scheduled_trigger"` →
  `TRIGGER_TYPE_BY_MESSAGE_TYPE` 的 `schedule` → 上下文层以 `role="system"` 注入 → agent_loop 用人设
  生成消息），故删除该调用及 `_notify_trigger_result()`：
  - **依赖清理**：`SchedulerAgent.__init__` 去掉 `notification_manager` 参数（`bootstrap/parts/adapters.py`
    同步），模块/类 docstring 改为「指令 → agent_loop → 任务回投」。
  - **保住「指定渠道直推」语义**：目标解析抽出 `_is_pinned_target()`（`target_channel` 非 `auto`/空），
    并在触发消息 `metadata["pinned_channel"]` 里带上；`ChannelService._on_task_completed()` 回投时
    `force_configured=pinned and source_channel != "web"`，避免「任务指定 qq，结果却被当前活跃的
    wechat 抢走」（`push_resolver` 的 `force_configured` 分支同时会把 `channel_user_ids[qq]` 作为
    `platform_sender_id` 注入回投 metadata）。
  - **事件依赖整体下线**：`ProactiveChatAgent` 取消订阅定时任务触发事件，
    `SignalProviderManager.from_event()` 删除 `schedule_triggered` 分支（保留 `task_completed`→0.75，
    用于用户任务完成的主动跟进），`_on_event()` 改为忽略**所有**带 `trigger_type` 的系统触发任务完成
    事件（原先只过滤 `== "proactive"`）；随后连发布侧一起删干净——`EventType.SCHEDULE_TRIGGERED`
    枚举、`SchedulerAgent._publish_triggered()`、`SchedulerAgent` 的 `event_bus` 依赖（及 Bootstrap
    接线、`tests/test_scheduler.py::test_trigger_publishes_event`）全部移除，触发观测改用
    `_on_trigger` 里的 `logger.info("Triggered scheduled task: ...")`。
  - **清掉已死的 `PURPOSE_PROACTIVE`**：`proactive` 用途的 LLM 路由随「指令构造器不再调用 LLM」一起
    退役，故删除 `core/llm_engine.py` 的 `PURPOSE_PROACTIVE` 常量、配置页用途列表
    （`web/routers/config.py` 的 `_ROUTING_PURPOSE_LABELS`）与前端兜底列表
    （`web/static/js/settings.js` 的 `ROUTING_PURPOSES_FALLBACK`），并从 `config/global_config.yaml`
    与 `config/global_config.example.yaml` 的 `llm_routing` 中删掉 `proactive:` 键。
  - **测试**：`tests/test_scheduler_push.py` 整文件改为触发契约（`channel_type`/`message_type`/
    `pinned_channel`、不再断言 `notify`），新增 `tests/test_channel_result_routing.py`（pinned 回投仍
    投来源渠道 / 普通任务跟活跃端 / 无 Presence 回落来源 / web 跳过 / 空结果忽略）。
  - 文档：`docs/实现细节/定时任务与主动聊天机制详解.md`（§1.3 触发链路、§5 事件订阅表）、
    `docs/设计文档/主动聊天系统.md`（§2.2 事件驱动、信号类型表）。

- **主动/定时触发统一为「system 指令 + agent_loop」（修复 AI 回复自己说的话）**：主动消息此前
  自己调一次 LLM 生成最终文案，再把文案以 `message_type="proactive_message"` 送进
  `SessionManager.process_input()`；主链路的系统事件分支会 `_submit_to_task_queue(message,
  message.content)`，把这段**已是成品的话**当成**用户发言**交给 agent_loop 回答——实测日志里
  AI 主动搭话「今天上班还顺利吗？…」后立刻又回自己一句「我其实没有上班和下班这回事呢…」，
  模型 reasoning 都写着 `The user's message is odd — it seems the user is asking me questions
  that I might have asked them.`；且这条自答会与主动消息凑成一个「有 task_result 的轮次」被回灌进后续
  上下文（`_collect_task_turns`），白烧一轮 agent_loop（8898 tokens）。现把两条系统触发路径统一为
  「系统给 agent 下指令，agent 用人设/记忆/工具生成用户可见的话」：
  - **指令与文案分离**：`ProactiveGenerator` 改为 `build_instruction()` + `_INSTRUCTION_TEMPLATES`
    （纯模板、不再调用 LLM、不再有 `_SYSTEM_PROMPT`/`_SCENE_PROMPTS`/`_format_recent_messages`），
    `content` 送的是「请顺着最近话题开口」这类指令；`purpose=proactive` 的独立 LLM 调用退役。
  - **system 角色注入**：`crescent/models/message.py` 新增
    `TRIGGER_TYPE_BY_MESSAGE_TYPE = {"proactive_message": "proactive", "scheduled_trigger": "schedule"}`，
    `SessionManager._create_user_task()` 据此写入 `metadata["trigger_type"]`；
    `ContextManager._build_user_input_message()` 对这类任务返回 `role="system"` 的
    「【系统触发·主动聊天/定时任务】」消息，`_build_prev_task_messages()` 的历史回灌同样按系统触发行
    渲染（新增 `_render_system_trigger_message`/`_is_system_trigger_row`）。
  - **落盘 role 不变**：会话行仍写 `role="user"` + `message_type`，只在 prompt 侧以 system 注入——
    压缩游标按 `task_id` 反查 User 行、`_collect_task_turns` 按 `role=="user"` 找锚点，改 role 会失锚。
  - **投递交给任务回投**：`ProactiveChatAgent._send_proactive_message()` 不再调用
    `NotificationManager.notify()`（那会多推一条「任务已提交，开始执行」，且对 IM 渠道是可见的杂音），
    改由 `ChannelService._on_task_completed`（订阅 `TASK_COMPLETED`）按任务来源渠道回投，Web 走 WS；
    同时移除 `SYSTEM_NOTIFICATION(ws_event="proactive_message")` 发布（无任何订阅者）与
    `ProactiveChatAgent` 的 `llm_engine`/`notification_manager` 两个已无用依赖。
  - **掐掉自触发回环**：`_on_event()` 忽略 `metadata["trigger_type"]=="proactive"` 的
    `TASK_COMPLETED`（此前靠 60 分钟最小间隔兜住）。
  - `state.record_message()/record_follow_sent()` 仍按「已触发」计数（消息真正发出由任务回投决定）。

- **主动聊天「对话延续」改为顺着最近对话续聊（不再匹配未完成话题关键词）**：
  `ConversationFollowProvider` 原先只在最近 20 条里扫描 `_FOLLOW_UP_KEYWORDS`
  （回头/待会/明天/帮我查…），命中才发信号——正常聊天聊到一半、一句话没踩中关键词就完全不会
  被跟进，与「主动接着聊」的设计意图不符（当时甚至没有任何待跟进内容也会凭空续聊）。现改为
  **取最近 6 条可用对话消息**（`_RECENT_WINDOW`，约 3 轮）作为素材，双方发言一起交给 LLM
  顺着聊下去：
  - **素材按「可用行」计数**：`scheduled_trigger` 系统消息、`task_submitted`（「任务已提交」
    占位）与空内容不占窗口配额；`proactive_message` 落盘时 `role=user`，素材中按助手渲染
    （口径同 `ProactiveAgent._refresh_follow_backoff`）；
  - **新增静默门槛**：最后一条消息距今 ≥ `min_interval_minutes`（默认 60 分钟）才续聊，
    避免刚聊完就插话；时间戳缺失或不可解析判为不够静默（放弃本轮，宁可少说也不插话）；
  - 无回复指数后退门控（连续 3 次无回复停止）、优先级 0.60、每日上限、同类冷却均不变；
  - `ProactiveAgent._get_recent_messages()` 取数 10 → 20 条：落盘行含占位行，需多取原始行
    才够 6 条可用行；`ProactiveGenerator` 的「用户最近对话」同样剔除系统消息与任务占位，
    场景提示改为「顺着最近的对话继续聊下去」。

- **折叠触发判定改用上一轮真实 prompt_tokens（不再依赖估算）**：前端上下文指示器显示的是
  最后一轮的真实 `prompt_tokens`（usage 口径），而后端 `SyncCompressor.check_and_compress`
  此前按内部字符估算（`estimate_tokens`：CJK 1 token/字、其余 4 字符/token）判定是否折叠——
  实测同一请求估算 145,360 vs 真实 178,506（**低估 ~19%**，来源：代码/JSON 密集负载下真实
  分词 ≈ 2.3–3 字符/token；native 方言 assistant 消息的 `tool_calls.arguments` 完全未被
  `text_content` 计入），导致真实 prompt 已超 0.85 阈值、前端显示「已超折叠阈值」而后端
  从不触发折叠，且按此外推**估算永远先撞 200K 真实窗口**（估算到 170K 时真实已 ≈208K）。
  现 `ContextManager.build()` 产出 `last_real_prompt_tokens`（当前任务最后一轮内存
  `AgentLoop.prompt_tokens`，每轮随 usage 回填；新任务首轮回退会话前序任务最后一轮，
  `agent_loop_to_dict` 补带 `prompt_tokens`），压缩器判定改为 `last_real_prompt_tokens
  （为 0 时回退估算）> token_budget × compress_trigger_ratio` 即折叠——0.85 比例本就是为
  本轮新增内容预留的余量，无需再预估本轮；**「折叠多少」（decide_fold 选 unit 压到
  target）仍按估算执行**。S0 折叠重建后的二次兜底检查清零真实值回落估算口径（重建后
  上下文尚未经过 LLM，无新真实值可比）。
- **配置文件 JSON → YAML（global_config.json → global_config.yaml）**：生效配置与模板
  改为 YAML，**可直接在配置文件上写注释**（字段逐项中文注释即配置文档，见
  `config/global_config.yaml` / `global_config.example.yaml`）。解析按扩展名分流：
  `.yaml/.yml` 走 ruamel round-trip（新增依赖 `ruamel.yaml`，**load/save 均保留注释与
  引号风格**——Web 设置页、渠道开关等触发 `save()` 重写时注释不丢），`.json` 保留存量
  兼容（含 JSONC 剥离路径）；模板按配置文件自身后缀推导（`global_config.yaml ↔
  global_config.example.yaml`），首次初始化时 YAML 模板**原样复制**（注释保留）。配套：
  `logging_setup` 优先读 yaml 兼容 json；`app.py` 默认路径、`install.py`、`updater` /
  `update_worker` 保护清单（yaml + json 双保护）、`.gitignore`、README 同步；example
  模板补齐此前缺失的 7 个 compression 键（值取代码默认）；存量测试按新后缀更新，新增
  round-trip 注释保留回归测试。
- **子 Agent 系统角色固定化：slim 路径不再加载人设**：子 Agent 的最终输出仅被父 Agent
  作为数据消费（summary 进 tool_result / delegation_summary），不直接面向用户——人设中的
  表达类规则（语气、称呼、emoji）是死重，而「遇到不确定问题时主动询问澄清」类规则与子任务
  自主完成契约直接冲突（子 Agent 无用户通道，反问的结局是烧完 max_loops 被批量超时收割）。
  现 `_build_stable_context(slim=True)` 不再调用 `_load_workspace_persona`，系统角色改用
  固定的「子 Agent 执行规范」（`_SUB_AGENT_ROLE_PROMPT`：不问候/不反问、不确定即基于假设
  执行并说明、诚实汇报失败与部分完成、结果按「结论/依据/遗留问题」结构化且跟随任务语言）。
  工作区特有执行规则的载体不变——`prompt_overlay` 在 slim 路径仍保留；主任务/父任务人设
  加载路径不受影响。
- **工具协议提示词单份化 + ANSWER `finish` 标注**：原提示词分「简单直答（无需工具）」与
  「需要工具」两套格式表，现合并为单份——同一份示范同时列出最终回复与工具调用两种形态，
  由模型按本轮是否给出工具调用自行选择（尾部文本更稳定，利于 KV cache，见 `[上下文压缩目标形态](docs/审查与方案/上下文压缩目标形态.md)`）。
  新增 `[[ANSWER finish=Y|N]]` 可选属性声明该回复段是否为最终交付：**finish 是标注而非
  终止判据**，循环是否继续仍只看本轮有无工具调用；`_finalize_task` 改为倒序扫全量
  `agent_loops` 取最后一条 `finish=Y` 的正文，整个任务都没有标注时回退旧行为
  （最后一轮 result → 工具结果 → 「任务完成」），保证存量会话与模型忘标注时不丢结果。
  无协议标记的响应一律整体视为本轮回复（native 路径原先「把 content 折进 thinking」的
  防护已推翻，其防误交付职责由 finish 标注承担）。
  配套：`AgentLoop.thinking["result_finish"]` 随 thinking 一同序列化/还原；工具轮次也保留
  `result`/`result_finish`（否则全量扫描会漏轮次）；`finish` 随流式 `segment_open` 事件
  透出（`StreamEvent.extra`）与 `agent_loop_to_dict` 的 `result_finish` 字段，让事件与 API
  自描述（日志/调试/将来任何需要区分交付物的消费方都不必重解析原始文本）。finish 值语义的
  唯一定义点是 `tool_dialects.base.parse_finish_flag`（生成侧 / 完整解析 / 流式解析共用，
  识别不了的值一律按未标注处理、不做推断）。
- **前端执行卡片改为线性展示，移除「最终结果」分割线**：原先卡片分「执行过程区」与
  「最终结果区」，靠 `.result-divider` 分界、所有过程元素插到它之前；协议统一后 ANSWER
  每轮都可能出现，若继续分区就要引入「暂定交付 → 出现显式 finish=Y 时降级」的状态机。
  现改为**全部段按事件到达顺序 `appendChild`**：思考块 / 答复气泡 / 工具chip / 子 Agent
  批次依次追加，得到 `think₁ → answer₁ → tool₁ → think₂ → answer₂ → tool₂ …` 的自然顺序
  （后端在本轮响应流完之后才执行工具，到达顺序天然正确）。「任务是否完成」由独立的
  `done` 事件判定，前端不再需要知道哪一条是交付物。涉及实时 SSE、事件回放
  （`rebuildStreamCardFromEvents`）、子 Agent live 区、`renderFullFromBuffer` /
  `renderPausedBubble` 五条渲染路径；已完成任务卡片（`app.js::_buildStreamCardInner`）
  同步改为线性渲染每轮答复，并对 `result` 参数做去重兜底（`_finalize_task` 的取值链可能
  回退到工具结果等非答复来源，那时需补一条，否则整个任务看不到结果）。  相应清理
  `getProcessAnchor` / `ensureResultDivider` / `demoteProvisionalDeliveries` 与
  `.result-divider`、`.result-bubble-process`、`.sub-live-interim` 样式。
- **回灌渲染透传 `finish` 标注**（协议统一时的收口遗漏）：上下文回灌的三处
  `dialect.render_result(...)`（`_build_detail_loop_messages` 的 text 路径与
  native 路径、`_build_prev_task_messages` 的前序任务收尾结论）此前都不传 `finish`，
  历史里的答复一律渲染成裸 `[[ANSWER]]`——与实时生成形态不一致，模型看到自己
  「从未标注过 finish」，该段前缀缓存也白白失效。现 `_split_loop_for_render`
  多解出一项 `result_finish`（dict 路径取 `agent_loop_to_dict` 的顶层字段、对象路径取
  `thinking["result_finish"]`）并一路透传到 `render_result`；前序任务收尾结论本就是
  该任务的交付物（`_finalize_task` 取值链的产物），直接标 `finish=True`。
  注意「带工具轮的过程说明」仍不回灌（`_render_loop_assistant_message` 在
  `executions` 非空时不渲染 `result_text`），这是既有设计、与本次修复无关。
- **内置工具数 32 → 35**：新增 `knowledge_collection` / `file_move` / `file_restore` 三个缺口工具，
  `register_builtin_tools` 清单与 `[能力层_技能工具与插件](docs/设计文档/能力层_技能工具与插件.md)` §2.3 同步更新；详见
  `docs/其他文档/工具层盘点与精简建议.md` §7.2。
- **写类分类联动**：`response_parser.SIDE_EFFECT_TOOLS` 补入上述三个写类新工具（17 → 20 个），
  loop_guard 写类硬上限据此计数——否则新工具循环调用不受写上限保护。
- **知识库工具分类统一**：`knowledge_search`（原 info）/ `knowledge_ingest`（原 data）/
  `knowledge_collection` 统一为 `category="knowledge"`（盘点 §5.8）；`[能力层_技能工具与插件](docs/设计文档/能力层_技能工具与插件.md)` §2.3
  的 `info` 分类行取消。
- **IM 提问设计定案（盘点 §5.2）**：IM 渠道不做交互等待，`customer_input` 保持
  Web 专属并在 description 中明确降级引导——「其他渠道请直接在最终回复中向用户提问并结束任务」。
- **清理 calendar 遗留（盘点 §5.6）**：删除 `skills/builtin/calendar-helper` 技能
  （唯一引用已删 `calendar_manager` 的残留）；`skills/builtin/file-helper` 的
  `required_tools`（引用已删 `file_search`/`file_info`）改为现存工具集并加入新文件工具。
- **NOTE（关键结论）改为会话级内存池**：NOTE 不再回灌历史消息（此前每个 loop 的
  assistant 消息内会带 `[[NOTE]]`，导致跨任务重建时前缀缓存从历史中段断裂，
  实测缓存命中率由 ~90% 跌至 58%）；现在只渲染在上下文尾部的「关键结论」池
  （`ContextManager._note_pools`），池随 Task 建立（同 session 内 `task_id` 变化即
  清空）、上限 10 条、超出 FIFO 淘汰最旧、`pin_replace="N"` 原位替换；池满时
  尾部注入提示引导模型合并。
- **折叠时 NOTE 作为「关键结论时间线」原文**：被折叠任务的 NOTE 不再作为 LLM
  概括素材（`_unit_text` 去掉「进展:」行），改由 `_fold_timeline_lines` 直接取原文，
  避免关键结论在压缩后被有损改写；配套修复 `get_task_with_loops` 未还原
  `AgentLoop.summary` 导致重载后结论丢失的问题。
- NOTE 指令文案更新：语义由「本轮进展一句话总结/时间线」改为「需跨轮长期保留的
  关键结论」（`ToolDialect.render_instruction` / `summary_attr_rule`）。
- **压缩配置默认值统一为单一真源**：`get_compression_config()` 对所有未配置字段的
  fallback 改为取 `CompressionConfig` 的 dataclass 默认值，删除方法体内的硬编码
  默认（此前两套默认并存）。修复由此产生的漂移：`blob_threshold` 实际生效
  2000 → 10000、`blob_preview_chars` 200 → 500、`task_results_budget` 150 → 500、
  `async_session_threshold` fallback 200 → 500。今后改默认值只需改
  `models/context.py` 一处。
- **修复配置字段名不匹配**：`context.project_memory_budget` 运行时被忽略（代码读的是
  `workspace_memory_budget`），导致工作区记忆注入预算实际用 500 而非配置的 1500。
  现兼容读取旧字段名，配置模板改用规范名 `workspace_memory_budget`。
- 修复 blob 化日志与提示误报长度：`original_len` 此前打印的是预览替换**之后**的
  长度（如 294），现改为覆盖前的原始长度。
- `python -m crescent` 现在可用（新增 `src/crescent/__main__.py`）；此前该命令会直接报
  `ModuleNotFoundError`，而更新 worker 与文档都依赖它。
- **工具调用审批弹窗对齐全局弹窗规范**：此前动态创建的弹窗未进入 `.modal-scroll`（无内边距、
  内容贴边），内层参数卡片底色与弹窗同为 `--bg-secondary` 而不可见，参数以截断的原始 JSON 展示。
  现改用 `modal modal-md` + `modal-scroll`，标题带盾牌图标，工具名配「需确认」徽章，参数按 key
  展开为结构化键值行（对象/数组格式化、长值自动换行），任务 ID 以 code 呈现，拒绝改为 danger
  幽灵按钮；同时补充 Esc 关闭、请求期间按钮禁用与失败提示（不再静默关闭）。
- SIGTERM / Ctrl+C 改为优雅停机：此前 uvicorn 会重抛信号，进程直接终止、`stop()` 的清理
  （监听器停止、任务队列收尾）不会执行。现在收到信号后完成清理再退出（退出码 0），
  连续两次信号仍为强制退出。
- 首次部署的管理员口令改为**随机生成并仅在启动日志打印一次**（可用环境变量
  `CRESCENT_ADMIN_PASSWORD` 指定），不再自动生成固定的 `admin/admin123`。
- **默认工作区叠加提示词按提示词编写说明重写**：编程专家与学习空间去掉
  "说话风格: 严谨专业"一类空泛表述，改为可执行的场景行为约定（先给结论再给例子、
  聚焦单个知识点等）；渠道助手补上此前缺失的 IM 默认约定——纯文本输出
  （QQ / 微信不渲染 Markdown）与"每次回复 1～3 句话"的长度约定。仅影响首次
  启动新建的工作区，存量数据不回填。

### 移除

- **`compression.thinking_max_chars` 配置键**【2026-10-26】：thinking 自 2026-10 起由 provider 的
  `reasoning_content` 承载、**不回灌上下文**（`context_manager.py::ContextManager._render_loop_assistant_message()`
  明确不回灌历史区，仅落盘供展示/审计），该键自 S2 管线重构后已成零消费键，注释「单轮思考回灌字符预算」
  反而误导。现从 `src/crescent/models/context.py::CompressionConfig`、`ConfigManager.get_compression_config()`
  的 `pick()` 链与 `config/global_config{,.example}.yaml` 四处一并删除（旧配置里残留该键不会报错，
  只是不再被读取）。

- **NOTE 的 `persist="true"` 属性**：NOTE 一律进入池，不再需要手动标记持久化；
  `pin_replace` 保留为合并/替换手段。`session_pinned`（`sessions/<sid>/pinned.json`）
  存储能力保留，但应用层已不再读写（`read_session_pinned` / `write_session_pinned`
  无调用方）。
- **TTS 语音合成**：删除内置工具 `tts_player`（`capability/tool/builtins/media_tools.py`）
  及其合成引擎依赖 `edge-tts`。内置工具由 39 个减为 38 个；`send_file` 等其余
  媒体类工具不受影响。
- **`media` 可选依赖整体移除**：仅剩的 `Pillow` 从未被任何代码 import（全历史无
  `import PIL`），图片链路只用标准库——上下文图片处理走 base64 data URL
  （`context/image_processor.py`），入站媒体按扩展名映射 MIME
  （`storage/image_storage.py`），微信登录二维码刻意用 SVG 输出以避开 Pillow
  （`channels/wechat/qr_login.py`）。同步移除 `updater.py` / `update_worker.py` 的
  extras 检测标记与 `install.py` 的 `KNOWN_EXTRAS` 条目；已部署实例下次一键更新时
  `uv sync` 会自动卸载 Pillow。
- **感知监听器 / 事件监听器**：删除仅有接口骨架、从未实例化的 `PerceptionListener`、
  `EventListener` 与 `io/perception_manager.py`，以及系统页「监听器」标签页与
  `GET/PUT /api/system/listeners` 接口。渠道消息所依赖的 `ChannelListener` /
  `ListenerManager` 骨架保留。
- **主动感知的其余残留**（该能力从未上线，无存量数据需兼容）：
  - 技能触发方式 `perception` 从 `VALID_TRIGGER_TYPES` 移除，同步清理设置页/技能页的
    「感知触发」筛选项与勾选项、AI 生成技能的提示词、内置技能 `SKILL.md` 的
    `trigger_types`（6 个）以及 `tool_assembler` 的自动激活分支。
  - `IntentType.PERCEPTION_EVENT` 与 `perception_event` 消息类型从 `SessionManager`
    系统事件短路、`ProactiveChatAgent` 系统消息集合、渠道/消息类型 schema 描述中移除。
  - 一并删除只服务于上述监听器的死代码：`ListenerManager.discover()`
    （entry_points `crescent.listeners` 发现路径，`pyproject.toml` 中该空声明同步移除）
    与 `EventType.LISTENER_STATUS_CHANGE`。

### 修复

- **收尾轮标注 `finish=N` 却没调工具，整轮实验成果交付成一句「现在开始整理呀」**【2026-11-02】：
  `[[ANSWER finish=N]]` 的语义是「这轮只是过程说明、后续仍会继续」，但 native/结构化模式下
  「继续」只能靠工具调用表达——模型既标了 N、又零工具调用，等于自己堵死了路。此时循环仍按
  「本轮无工具调用」停止（`execution/agent_parts/loop_guard.py::LoopGuardMixin._should_continue()`），
  而整个任务没有一条 `finish=Y`，`_finalize_task()` 的回退取值就把这条过程说明当成交付物投递。
  实测（task `2026110216482168559395`，九轮 HashMap 反射实验，41.3 万 token）：用户拿到的最终结果
  是「实验都跑完了，我把每一步的实测数据都取出来了，现在开始整理呀。」
  现 `TaskAgent._should_continue_after_finish_n()` 对这一**自相矛盾组合**做一次受限续写：
  判据为「本轮**显式** `finish=N`（`result_finish is False`；`None` 即存量格式/忘标注不触发）
  + 零工具调用 + `max_loops` 未触顶 + 本任务 `finish_n_continuations` 未用尽
  （`_MAX_FINISH_N_CONTINUATIONS = 1`，与 `finish=length` 续写同构、各自独立计数、续写轮照常
  计入 `max_loops`）」，命中时注入 `_build_finish_n_continuation_prompt()` 强制再来一轮，文案给
  三条出路（信息已足够 → 补齐并标 `finish=Y`；还需执行 → 本轮调工具；在征询用户意见 →
  把问题当最终回复标 `finish=Y`），标记形态随当轮方言渲染（`result_example()`，不硬编码
  `[[ANSWER]]`）。与截断续写天然互斥（截断分支已把 `should_continue` 置真）。
  另两处收口：`_resolve_final_result()` 的回退路径**跳过显式 `finish=N` 的正文**（未标注仍算候选，
  存量会话取值不变；全任务只有过程说明时退到最后一轮工具结果，再退「任务完成」）；
  `_record_integrity_metadata()` 在「全任务无 `finish=Y` 且收尾轮显式 `finish=N`」时记
  `incomplete_reason=finish_n_only` 并告警。**没有**把 finish 改成终止判据——模型忘标 `finish=Y`
  时那样会永不终止、只能靠 `max_loops`（默认 30 轮）兜底。

- **「任务执行中」提示条把整段用户发言铺开，输入区被顶高**【2026-10-26】：
  `updateTaskStatusBar()` 把运行中任务的 `description`（即用户原始发言，可能是一整段代码或日志）
  整段写进 `#hint-task-name`，提示条随之上百字符换行四五层，把输入框挤到屏幕外。
  现提示条固定单行：`chat.html` 把两侧固定文案拆成 `.intervention-hint-label`
  （「任务执行中…向」/「发送指令」），`style.css` 让 `.intervention-hint-text` 成为
  `nowrap` 的内层 flex、两侧文案 `flex: 0 0 auto` 不参与收缩，中间任务名
  `flex: 0 1 auto; min-width: 0; max-width: 28em; text-overflow: ellipsis`——被压缩的永远是任务名，
  超出部分省略号收尾；`chat.js` 同时把全文挂到 `title`，悬停即可看完整发言。静态资源版本号
  `style.css?v=40`、`chat.js?v=43`。

- **任务条「任务执行中」的加载图标是静态的，从不转动**【2026-10-26】：`icon-running`（八辐条 burst）
  在 `biz-icons.svg` 里注释成 “Running (spinning loader)”，但全仓没有任何 `animation` 规则命中它——
  `svgIcon()` 只输出裸 `<svg>`，`.td-status-icon` 只管尺寸与圆形底，`.inline-task-status` 靠
  `.status-pulse` 做透明度呼吸，于是「任务执行中」（流式气泡）、「运行中」（内联任务卡）、「任务详情」
  模态框三处的加载图标全是冻住的，只有 `.sub-agent-status.status-running::before` 的小圆环真在转，
  观感割裂。现 `svgIcon(iconId, size, className)` 新增第三个可选参数（不传时输出与旧版逐字节一致，
  老调用点无需改动），`style.css` 新增通用类 `.icon-spin { animation: spin 0.8s linear infinite }`
  并附 `prefers-reduced-motion: reduce` 下静止的降级；`icon-running` 的 6 处调用统一挂上该类
  （`chat.js`：流式气泡两处、恢复暂停一处、任务卡装配 `renderTaskCard()` 一处、状态回填
  `updateInlineTaskStatus()` 一处；`app.js::showTaskDetail()` 一处）。静态资源版本号同步
  （`style.css?v=39`、`app.js?v=19`、`chat.js?v=42`）。

- **Windows 专属规则不再在 POSIX 上误拦**【2026-10-18】：`platforms` 字段落地前，Windows 规则在
  Linux / macOS 上照样评估——`rmdir /s`、`del /s` 这些在 POSIX 侧纯属噪音，`reg add`、`sc delete`
  这类正则还可能误伤普通命令文本。现由 `platforms` 字段分流：默认规则里只有 Windows 专属语法标
  `platforms: ["windows"]`，两侧各拦各的；POSIX 语义规则保持全平台生效（Windows 上经 WSL / Git Bash
  仍可能执行，不做平台收窄，避免保护缺口）。默认规则在两平台上的可达性有测试矩阵守住
  （`tests/test_permission_levels.py::TestDangerRulesMergeAndDefaults`，含「Windows 专属规则不跨平台
  命中」与「POSIX 语义规则在 Windows 上仍命中」两组用例）。

- **TLS 校验改用系统信任库，修复 `certificate verify failed: unable to get local issuer certificate`**【2026-10-18】：
  报错机 `ssl` 模块的 `STORE` 只有 20 余个根证书，而 CPython 在 Windows 上只**被动枚举** `ROOT` / `CA`
  证书存储、不会触发系统的按需根证书拉取（Schannel/curl、浏览器会）。`bots.qq.com` 灰度切到
  GlobalSign Atlas 新链后，同一台机器上 `curl.exe` 握手正常、Python 侧却报
  `[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate
  (_ssl.c:1006)`，QQ 渠道连接失败并在重连 10 次后放弃。现于 `src/crescent/bootstrap/app.py::main()`
  启动最早处调用 `src/crescent/bootstrap/app.py::_enable_system_trust_store()`（内部 `truststore.inject_into_ssl()`，
  新增依赖 `truststore>=0.10.4`），把 TLS 校验委托给操作系统原生实现，Python 与 curl/浏览器行为一致，
  并能随系统补根自愈；未安装该依赖时仅告警降级，不阻断启动。残余风险：该机根证书库仍偏薄，若系统
  自动根更新长期不触发仍可能复现，可用 `certutil -generateSSTFromWU roots.sst` +
  `certutil -addstore -f root roots.sst` 补根。

- **IM 任务运行期间会话上下文长度显示 0、会话列表预览被占位文本顶替**【2026-10-15】：
  `conversation.get_session_context_info` 倒序扫描「最近一条带 `task_id` 的消息」取 `workspace_id`，
  而 `task_submitted` 占位行不含该字段 → `last_workspace_id=None` → 跳过
  `get_task_last_loop_tokens`，上下文长度一律显示 0；会话列表 `preview` 取最后一条的 `content`，
  任务运行中会显示「任务已提交，开始执行」而非用户发言。占位行不再落盘后两处均恢复正常
  （扫描命中 User 行；任务仍在运行时也能显示真实占用）。

- **抽取侧习惯证据数从未落库**等一批记忆链路缺陷**【2026-10-15】：逐行复核提交 `404c63a` 时发现问题，
  逐条改动见 `docs/审查与方案/记忆类型定义与生命周期改造方案.md` §11.2 与文末「2026-10-15 第二批」：
  ① `evidence_count` 算了却没写库 → 「本批重复出现」这条 habit 证据在合并阶段永远看不到（现由
  `_habit_evidence` 返回证据条数并落库）；② 合并产物 `append` 后行内仍留着**旧 embedding**（新值配旧
  向量，检索与 τ 标定都被污染）→ 写完清空、交定时补算；③ `archive_keys` 可能包含刚写的合并产物 →
  把产物自己归档掉（现记录 `product_keys` 并剔除）；④ 结算后没失效 `MemoryStore` 缓存，同一进程内
  归档条目还会被渲染；⑤ 归档判据的「距 `last_hit_at` > 90 天」实际算的是「距最近一次曝光」
  （`bump_memory_rounds` 每轮都刷新）→ 结算时只对**本轮有命中**的条目刷新；⑥ `platform_tools` 的
  「导出记忆」用裸 `active` 过滤 → 归档条目照样导出（改用 `memory_is_active`）。
- **`archived` / 过期的记忆会从冻结快照回到上下文；`slim` 路径重复加载记忆**【2026-10-15】：
  ① 历史记忆是上下文折叠时算好的快照，渲染时不再查库 → v2 之后没有任何状态过滤，用户删掉 / 归档的
  条目会从快照回来（现 `render_history_memory` 渲染前过 `memory_is_active` + `not is_expired`）；
  ② `base.py` 的重建路径把 `build_context()` 跑两次、两次都渲染并记账记忆 → 每 task 曝光翻倍（现新增
  `MemoryFormatterMixin.suppress_memory_round`，重建路径第二次关掉记账）；③ `slim`（预压缩）路径也
  渲染一整套记忆随后丢弃（现 `load_memory=not merged_recall and not slim`）。
- **Web 记忆编辑残留 `fact_kind`；列表不返回 v2 语义字段**【2026-10-15】：`PUT /api/memory/memories/{key}`
  改 `type` 时不清理 `fact_kind`，残留的 `fact_kind=event` 会让「事件型」判据继续生效；改 `value` /
  `tags` / `type` 也不清 `embedding`（旧向量被新值复用）。现 `_build_update_patch` 一并处理，
  `/api/memory/list` 顺带返回 `fact_kind` / `evidence_count`。
- **chat 模式记忆记账翻倍（假曝光）**【2026-10-15】：`ContextManager._build_stable_context` 在
  `related_memory_n > 0` 时先各加载一次单 scope 记忆（命中 `_record_memory_round` 记账），随后又被合并
  召回的结果整体覆盖——第一次渲染的文本模型根本没看见，却已经记过一轮曝光。同一批记忆每 task 记
  2 轮，会让 `exposure_strength` 翻倍：既压低 `compute_freq`，又提前满足归档的 `R ≥ 20` 闸门，两头
  都把记忆推向过早归档，同时还污染相似度标定日志（同一批条目出现两组 label）。现改为
  `related_memory_n > 0` 时跳过那两次单 scope 加载；工作区 overlay / Skill / Tool 绑定解析不受影响
  （`_resolve_workspace_context` 新增 `load_memory` 开关，只跳过记忆那一段）。
- **chat「历史记忆」的归档过滤是空操作，已删记忆会重新出现在上下文里**【2026-10-15】：
  `ChatContextStrategy._collect_history_memory` 过滤的是 `e.get("active", True) is not False`，而
  `active` 字段在 `MemoryEntry` v2 与 `memory` 表里都已不存在（改由 `status` 表达）→ 断言恒为真，
  过滤从未生效。后果是最近 N 条历史记忆会混进 `archived` 甚至 `deleted` 的条目（用户刚删掉的记忆
  `ts` 还很新，必然入选）。现改用 `models.memory.memory_is_active`（`status` 优先、兼容迁移前的旧
  `active`），并补回归用例覆盖 `active` / `archived` / `deleted` / 无 `status` 旧数据四种情况，
  同时保证工作区池走同一判据。
- **`MemoryPolicy.from_config` 的兜底分支必然抛 `AttributeError`**【2026-10-15】：配置项取到 `None`
  时会 `getattr(cls, name)`，而传入的是**配置名**（`memory_must_include_cap_user`）而非 dataclass 的
  **字段名**（`cap_user`），两者只有少数几个恰好同名。当前因 `CompressionConfig` 恒有默认值而不可达，
  属埋雷；现改为走「配置名 → 字段名」映射表，并补一条「全 `None` 配置回落到类默认值」的用例。

- **`tests/test_system_api.py::TestConfigExtended::test_llm_connection_test` 过期断言修正**：
  该用例仍断言 `POST /api/config/test-llm` 在无可用 provider 时返回 502，但接口实际契约
  （`web/routers/config.py::test_llm`，docstring 已写明）是失败一律 `200 + success=false + error`，
  便于前端直接展示原因。现改为断言 200 + `success=false` + `error` 非空，并补一条「指定不存在的
  模型名同样返回 success=false」的用例。
- **测试套件存量异常清理（失效用例重写 + 告警归零）**：全量跑测时有 3 个失败用例与若干
  `RuntimeWarning`/弃用告警，逐条定位后确认都与功能代码无关，属测试自身失修：
  - **`tests/test_llm_request_dump.py` 断言未随日志格式同步**：`cb80344 优化日志打印` 把消息行
    统一成 `_format_message_for_log`（`core/llm_engine.py:79`）的方括号形态
    `[msg{index} {role} len={n} ...]`，但该文件的期望值没跟着改，于是自那次提交起一直失败。
    现按新格式修正断言，并同步 `docs/实现细节/工具调用裁剪机制详解.md` 里的示例与本函数引用行号；
  - **`tests/test_web_new.py` 整体重写（并与 `tests/test_websocket.py` 去重）**：旧文件 3 条
    WSEventBridge 用例在 import 已重构掉的 `WSEventBridge` 类（现为模块级
    `setup_ws_event_bridge(event_bus, ws_manager)`）时抛 ImportError → **永久 skip**，另有
    「对一个 AsyncMock 调一次再断言它被调过」的 mock 自证用例、在循环里用 `pytest.skip` 掩盖
    路由导入回归的用例、以及带 `@pytest.mark.skip` 的死测试。而其 WebSocket/桥接部分本就与
    `tests/test_websocket.py`（同批对象、已覆盖连接与广播）重复，故该文件收敛为只保留独有职责
    ——8 个 REST 路由模块的 `importlib.import_module` 参数化断言 + `create()` 后 `/ws` 路由注册；
    两处更强的断言补进 `tests/test_websocket.py`：连接上限拒连的 `close(code=4003, reason=...)`
    参数、以及日志监听必须注册在 `logs` 频道（挂 system 会把 LLM dump 灌进聊天页）；
  - **「同步方法被 AsyncMock 化」告警**：`IntentResolver` 的 `is_available()`、`TaskQueue` 的
    `session_busy()`/`get_waiting_for_session()`、`ChannelService.update_channel_config()` 都是同步
    方法，被 AsyncMock 后会返回协程——既产生 `coroutine ... was never awaited`，又让判断永远为真。
    现按这些用例原有的注释范式改用 `MagicMock`；另外 `AsyncMock` 的默认返回值仍是 AsyncMock，
    `SessionManager` 把它当 dict 用时（`session_manager.py:958/990` 的 `ws.get(...)`）会再漏一个协程，
    已在 fixture 里显式给 `storage.get_workspace.return_value = None`；
  - `web/schemas/persona.py` 的 `Field(..., example=...)` 改为 `json_schema_extra={"example": ...}`，
    消除 pydantic v2 弃用告警。全量测试现在无失败、无告警；
  - **`tests/test_capability_new.py::TestSkillMatcher` 恒真断言修正**：4 个用例的断言被 `if skill:`
    包住，而输入用的是中文（「帮我管理文件」/「我需要搜索网页」），匹配器却按 `skill.name` 与
    `skill.tags` 的英文原文做子串/分词重叠、不做中文分词与语义匹配，于是**四个用例的全部断言
    都从未执行过**。现改为契约可满足的输入（`file-manager` 名称子串、`please search web` 命中
    web+search 两个 tag）并断言实际返回值（名称 + confidence），无匹配用例改为断言严格
    `(None, 0.0)`（原 `assert True` 分支同样什么都没测）。
- **用途路由表精简：网页端「AI 生成」合并为 `generation`，`compression` 不再单独配置，删除两个无消费方的 purpose**：
  - **新增 `PURPOSE_GENERATION`（`generation`）**：网页端三处「AI 生成」——人设智能生成
    （`web/routers/personas.py`）、技能生成（`web/routers/skills.py`）、日程草稿
    （`web/routers/schedules.py`）——此前分别走 `persona_generation` 与 `agent_loop`，
    现在统一携带 `purpose="generation"`，在「用途路由」页对应一个「单次生成 (人设/技能/日程)」框；
  - **`compression` 在配置页并进 `agent_loop` 一框**：压缩调用发生在 agent_loop 的上下文里，
    两者模型窗口不一致时折叠结果可能超出 agent_loop 模型窗口。底层 `compression` 键保留
    （`llm_engine.ROUTING_PURPOSE_MIRRORS` 声明跟随关系，`GET /api/config/routing-purposes`
    新增 `mirrors` 字段下发），保存路由时由前端写成与 `agent_loop` 完全相同的降级链；
  - **删除 `workspace` 与 `persona_generation` 两个 purpose 常量**：`workspace` 自
    「优化模型配置」引入起就**没有任何消费方**（全仓只有常量定义与配置页标签），
    `persona_generation` 已被 `generation` 取代。旧配置中的这两个键会被忽略，可直接删除
    （`config/global_config.yaml` 与 `config/global_config.example.yaml` 已同步替换为
    `generation`）。**老用户升级后需在 系统设置 → 用途路由 的「单次生成 (人设/技能/日程)」里
    选一个模型**：模板补齐机制（`config_manager.merge_missing_from_template`）只会补出空的
    `generation: []`，未配置前该用途按严格路由报「请显式配置」；
  - purpose 由 10 个减为 9 个，配置页路由框由 10 个减为 8 个。`llm_routing` 的存储格式、
    `provider_router` 的严格显式路由行为均未改动。文档同步：
    `docs/设计文档/LLM引擎与多模型路由.md` §3.1/§3.2、`docs/设计文档/配置说明.md`
    §1/§2、`docs/实现细节/降级与容错机制详解.md` §4/§6。
- **同一模型挂多个渠道（DeepSeek 官方 + SiliconFlow 等）不再互斥，路由表可分辨渠道**：路由名
  （`models` 段的键，也是 `llm_routing` 唯一能引用的标识）此前在「添加模型」时自动取模型 ID 最后
  一段，于是**同模型 ID 的第二个渠道直接加不进去**（`settings.js` 报「模型名称已存在」），而模型
  ID 不同时虽能共存，路由页下拉与标签**只渲染路由名**，看不出两个条目分别走哪个渠道；路由名建完
  也无法修改。现 `settings.js`：
  - 新增 `suggestModelAlias()`：默认名占用时自动补 `@渠道`（再冲突补 `-2`），「添加模型」冲突提示
    也给出建议名，`settings.html` 弹窗补说明文案；
  - 新增 `modelRoutingLabel()`：路由页下拉项与降级链标签统一渲染为 `路由名 · 渠道`；
  - 模型卡片头部补 `@渠道` 徽标，编辑区新增「路由名称」输入框；`_saveModelEdit` 改名时同步迁移
    `llm_routing` 中所有引用（含字符串旧格式），并先落盘 models 再落盘 routing，避免重载瞬间
    路由指向已不存在的键。
  `config/global_config.yaml` 格式与 `llm_engine` 路由解析**均未改动**，旧配置原样可用。
- **安装脚本不再卸载已装的可选依赖（`install.py` 补 `--inexact` + 自动保留已装 extras）**：
  `scripts/install.py:run_uv_sync` 原先执行裸 `uv sync`——uv 默认**精确同步**，会卸载「不在本次
  目标里」的包；而 `--extras` 缺省为空（尤其是 `uv run scripts/install.py --yes`），于是重跑一次
  安装命令就会把用户已装的 `qq`/`mcp`/`knowledge` 依赖一次性删光，QQ 机器人与 MCP 工具随之失效。
  现改为：
  - `run_uv_sync` 固定带 `--inexact`，与自动更新链路（`crescent.core.updater.build_sync_args`、
    `scripts/update_worker.py:sync_deps`）语义一致，重跑安装脚本不再删包；
  - 新增 `detect_installed_extras()`：优先在项目 `.venv` 解释器里按模块标记
    （`qq_botpy`/`mcp`/`pypdf`/`docx`，与 `updater._detect_extras` 保持一致）反推已装 extras，
    `.venv` 不存在或探测失败时回退当前解释器（避免拿系统 site-packages 误判、误装同名包）；
  - `main()` 用 `merge_extras()` 合并「本次 `--extras` + 已装 extras」后传给 uv，并打印
    「保留已安装的可选依赖: …」，漏写 extra 不再丢能力；`--extras` 语义由此变为**追加**；
  - 副作用：`--inexact` 不替用户移除任何包，要真正卸载某个 extra 需自己跑精确 `uv sync`，
    部署手册已写明做法。
  测试：`tests/test_install_script.py` 新增 `TestExtrasSync`。
  文档：`docs/开发与部署/非开发者部署手册.md` §9。
- **Blob 存储改为工作区级（修复换任务后 read_blob 找不到）+ 回读结果带文件名/行范围/是否读完**：
  blob 原先落在 `workspaces/{ws}/tasks/{task_id}/blobs/`，**归属产生它的那个任务**，于是同一
  工作区的下一个任务拿同一个 `ref_id` 来读只会得到「Blob 不存在：ref_id 可能不正确，或该内容
  已超过保留期被系统清理」（logs/tool_call.log 实测：task `2026101121590686319906` 读 task
  `2026101121563203572490` 产生的 blob 即报此错）。现改为：
  - **路径**：`workspaces/{ws}/blobs/{tool_name}-{blob_id}.txt`——工作区级，不再含 task 段；
    `BlobStore.save` 去掉 `task_id` 参数（`tool_manager._maybe_blobify`、`delegation_watcher`
    同步收口），`TaskBlobStore` 更名 `BlobStore`。ref_id 带**来源工具名前缀**（如
    `web_search-2026101121563488465553`），磁盘文件名即 `{ref_id}.txt`，一眼看出内容来源；
  - **兼容回读**：`_resolve_path` 先在 `blobs/` 找，找不到再兜底搜各任务的旧目录，升级前写入的
    旧 blob 仍能按 ref_id 读回；`cleanup_expired` 与 `list_blobs` 同时覆盖新旧两处布局；
  - **行号语义对齐 `file_read`**：`read_blob` 的 `start_line/end_line` 由 0-based / exclusive
    改为 **1-based、`end_line` 含**，缺省读全文；`BlobStore.read` 返回 `BlobSlice`（正文 +
    文件名 + 总行数/字符数 + 实际行范围 + `has_more`）；
  - **给 LLM 的上下文带元信息头**：`[文件: …]` / `[行范围: a-b / 总计 N 行（M 字符）]` /
    `[状态: 已读完 | 未读完，还有 N 行未返回；续读 read_blob(...)]`；单次 10000 字符上限改为
    **按整行**截止（返回的行范围与正文严格对应），起始行越界报「起始行 N 超出 blob 总行数
    (M 行)」并给出从头重读的指引；ref_id 含路径分隔符时直接判为不存在（不越界读文件）。
  文档：`docs/设计文档/存储层设计.md` §4.1、`docs/实现细节/存储机制详解.md` §5、
  `docs/日志打印点清单.md`。
- **`system_info` 内存采集跨平台化（修复 Windows 缺内存字段）**：内存原先只处理
  Linux（`/proc/meminfo`）与 macOS（`sysctl -n hw.memsize`），**没有 Windows 分支**，
  导致 Windows 上 `system_info` 完全不输出内存字段。现优先统一走
  `psutil.virtual_memory()`（total/used/available/percent，三平台一致），仅在 psutil
  缺失时降级到原平台分支。
- **`process_manager` 的 CPU% 恒为 0.0（补 psutil 采样预热）**：`process_iter` 每次都
  新建 `Process` 对象，而 `cpu_percent()` 首轮调用没有采样基线、恒返回 `0.0`，于是列表
  里整列 CPU% 始终为 0（`info` 动作取单进程 `cpu_percent` 同理）。现对候选进程先触发
  首轮采样建立基线，间隔 `_CPU_SAMPLE_INTERVAL`（0.1s）后再读一次真实值；`info` 动作
  亦加预热。
- **流式草稿保存失败不再拖垮整个任务（Windows 文件占用）**：`_save_draft` 经
  `FileStateStore.write` 的 `os.replace` 落盘，Windows 下目标 `.json` 被并发读取
  （SSE 重连回放、草稿列表扫描、状态轮询）时会抛 `PermissionError [WinError 5]`，
  异常经 `_publish_stream_event` 冒泡到 `_run_stream` 的 `except Exception`，使
  **一次周期快照写失败就把整个任务判为失败**（logs/crescent.log 2026-10-02 13:25:09
  事故）。现 `_save_draft` 对瞬时失败做 3 次短退避重试后仅告警放弃，绝不向上抛异常；
  `full_text` 为累计全文，本次未写入的内容会在下一次周期/终态快照中一并落盘
  （「累加到下一次保存」）。`_park_request` 的等待态草稿写入原先直连
  `_storage.save_stream_draft`、绕开了兜底，一并收口到 `_save_draft`。
- **存储层原子替换对 Windows 文件占用加重试**：`FileStateStore`/`FileAppendStore` 的
  四处 `os.replace`（`write`/`rewrite`/`update_by_key`/`rewrite_with_backup`）统一改走
  `_replace_with_retry`——仅对 `PermissionError` 做 5 次线性退避重试（总计 ≤0.5s），
  其它异常照常抛出（真实错误不被吞）；重试在 `asyncio.to_thread` 工作线程内进行，
  `time.sleep` 不阻塞事件循环。受益面不限于流式草稿：`session.json`、
  `memory_cursor/*.json`、`task.json` 等所有 state 写入同样消除该瞬时失败。
- **`save_stream_draft` 改为锁内 RMW**：原 `exists→read→write` 三步未加锁，并发写
  （runner 周期快照 / `mark_interrupted_drafts` / waiting 态落盘）会丢 `created_at`；
  改用 `write_with_lock` 覆盖 read→merge→write 全区间，并修正 `segments` 未传时会
  清空已有值的隐患（现未传即保留原值）。
- `ensure_config_from_example` 现在真正剥离 JSONC 注释：此前只做校验不剥离，模板一旦包含
  `//` 注释就会静默跳过配置初始化并降级为空配置。
- QQ 渠道文件发送（C2C/群）此前必然失败：`upload_prepare` 缺 `md5`/`sha1`/`md5_10m`
  三个必填校验值，平台返回 `40093006 请求参数错误`；分片上传另有三处协议偏差——
  分片序号 `index` 实测从 1 开始却按 `index * block_size` 计算切片起点（首片被切成空数据）、
  `upload_part_finish` 误传 `part_number`/`crc64`（正确字段为 `part_index`/`block_size`/分片 `md5`，
  否则返回 `850012`）、`block_size` 兜底值错误。现按官方字段全流程修正，`file_type=4`
  任意文件已实测可发。
- **native 工具轮把 thinking 复制成 result，前端重复展示同一段文本**：
  `response_parser._segment_parse_result` 在「有 THINK 无 ANSWER」时把 thinking 兜底为
  result（为纯文本轮保留内容）。native 轮的工具调用由 API tools 承担、正文里没有
  `[[TOOL]]` 标记，parser 在那一刻并不知道本轮有工具，于是**每个工具轮都被兜底**，
  `loop.thinking["result"]` 恒等于 `thinking`——前端「思考过程」块与「答复气泡」把同一段
  文本显示两遍（流式期间看不出来：无 `[[ANSWER]]` 标记就不发 result 段事件；拉完整详情
  或看已完成任务卡片时才暴露）。`TaskAgent._merge_native_parsed` 在补齐结构化
  `tool_calls` 后反向修正：`result == thinking` 即判定为伪造、清空并置
  `result_finish=None`（判据用「相等」而非「非空」，模型真写了过程说明时内容与之不同，
  不会被误清）。前端 `app.js::_buildStreamCardInner` 另加一道防御——与思考文本完全相同的
  答复不渲染——以覆盖改造前已落盘的历史任务。
  影响面为零：伪造 result 的 `finish` 恒为 `None`，不参与 `_finalize_task`
  「最后一条 finish=Y」的扫描；上下文回灌也不受影响（带工具轮的 `executions` 非空，
  `_render_loop_assistant_message` 本就不渲染 `result_text`）。

## [0.1.0] - 2026-09-03

首个公开版本：多模型路由、长期记忆、技能/工具编排、主动聊天、可插拔 IM 渠道（QQ/微信）、
原生 Web 管理界面，数据以本地 JSON/JSONL 存储，自带基于 git 的自动更新。
