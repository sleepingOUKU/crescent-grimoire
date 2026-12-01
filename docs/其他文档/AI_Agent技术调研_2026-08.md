# AI Agent 核心技术调研报告（2026-08）

> 状态：外部技术调研，参考资料（与代码无直接绑定）
> 调研日期：2026-08-03
> 覆盖范围：① AI Search 与网页抓取通用方案　② Harness 与最新 MCP 调用框架　③ 主流 Skill 嵌入自研 Python Agent 方案与规范
> 信息来源：MCP 官方规范博客（2026-07-28 版）、Apify / AlterLab / ScrapingBee / Parallel 技术博客、TrueFoundry / Harness / Dev.to 关于 Agent Harness 的资料、Anthropic Agent Skills 规范与社区实现。

> **实施状态（2026-10-17 核对）**：部分实施。
> 已落地（Skill / MCP）：§3 的「SKILL.md + 渐进式披露」范式已在仓内实现——`src/crescent/capability/skill/skill_manager.py::SkillManager.discover()` 扫描目录并解析 YAML Front Matter，`src/crescent/capability/tool/builtins/skill_tool.py::SkillTool` 只把 name/description 注入工具描述、正文按需激活，配套 `src/crescent/capability/tool/builtins/skill_helpers.py::SkillReadTool` / `SkillRunTool` 支撑 references/ 读取与 scripts/ 执行（含路径白名单）；§2 的 MCP 客户端接入也已落地，见 `src/crescent/capability/extension/mcp_client.py::MCPClient`（stdio + streamable-http，依赖 `mcp>=2.0.0`）与 `src/crescent/capability/tool/builtins/mcp_tools.py::MCPServersTool` / `MCPToolsTool` / `MCPCallTool` 元工具三元组。
> 已落地（检索 / RAG / Harness）：§1.2 的 RAG 增强路径有 `src/crescent/capability/tool/builtins/search/engine.py::SearchEngine`（降级链 + 熔断）、`src/crescent/capability/tool/builtins/web_tools.py::WebFetchTool`（正文抽取 + Markdown）与 `src/crescent/capability/knowledge/knowledge_manager.py::KnowledgeManager` + `src/crescent/storage/vector_store.py::VectorStore`；§2.1 的 Harness 五层同样各有对应实现——工具编排 `src/crescent/capability/tool/tool_manager.py::ToolManager`、上下文与记忆 `src/crescent/capability/context/pipeline.py::ContextPipeline.assemble()` 与 `src/crescent/capability/memory/maintainer.py::MemoryMaintainer`、护栏 `src/crescent/capability/tool/permission_guard.py::is_tool_allowed()` / `src/crescent/execution/approval_manager.py::ApprovalManager`、可观测性 `src/crescent/core/observability_log.py::setup_observability()`。
> 未落地 / 偏差：§1.3 抓取流水线中的轮换代理、无头浏览器与托管抓取 API（Apify / ScrapingBee）在本仓无实现（全仓无 playwright / proxy 相关代码），`src/crescent/capability/tool/builtins/web_tools.py::HttpRequestTool` 仅为 httpx 直连加本地抽取；§2.3 的 MCP 2026-07-28 无状态特性（Mcp-Method / Mcp-Name 头路由、MRTR `input_required`、`ttlMs` / `cacheScope` 列表缓存、Apps / Tasks / EMA 扩展）亦未落地，`MCPClient` 仍按经典 ClientSession + `tools/list` 工作；§3.4 的示例实现未照搬——本仓由 `src/crescent/bootstrap/parts/capability.py::CapabilityStepsMixin._init_capability_layer()` 固定扫描仓库根 `skills/` 与 `src/crescent/core/paths.py::skills_dir()` 用户技能目录（非 `SKILLS_PATH` 环境变量），`skill_tool.py::_build_available_skills_xml()` 注入的 XML 也只含 name/description、无 location 绝对路径。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

---

## 一、AI Search 与网页抓取：通用处理方案

### 1.1 核心共识：LLM 是「编排者」，不是「抓取者」

生产实践反复验证一个结论：**模型擅长在已知工具之间做编排与决策，但不擅长从零写出稳定的抓取脚本、处理复杂反爬或调试选择器断裂**。

因此当前主流架构是「LLM + 预构建抓取工具 + 可选向量库」：

```
┌─────────┐   选择工具/参数   ┌──────────────────┐   数据集   ┌──────────────┐
│  LLM    │ ───────────────▶ │ 抓取工具(Actors) │ ────────▶ │ 向量库(可选) │ ──▶ 分析/报告
│(Claude/ │ ◀─────────────── │ Search/Crawl/    │ ◀──────── │              │
│  GPT)   │   结果/是否需要补参│ Scrape/Extract   │           │              │
└─────────┘                  └──────────────────┘           └──────────────┘
```

### 1.2 三种抓取模式

| 模式 | 做法 | 适用场景 | 风险 |
|------|------|----------|------|
| **静态工具调用**（推荐） | 把一组固定抓取工具暴露给 LLM，由它选择并填参（如 Google Search Scraper、Website Crawler、Product Scraper） | 生产环境、成本可控、行为可预测 | 仅覆盖已有工具对应站点 |
| **动态抓取脚本生成** | LLM 直接写 Python + Playwright 脚本，在沙箱中执行 | 一次性探索、无现成工具的站点 | 代码易出错/不安全、token 成本高，**不建议上生产** |
| **RAG 增强抓取** | 抓取→分块→向量化→入库，后续按检索取 chunk 而非塞原始 HTML | 需要「就语料提问」、长上下文复用 | 需维护向量库与管线 |

### 1.3 生产级抓取流水线（RAG 场景，4 阶段）

1. **Fetch（可靠取页）**：现代站点大量使用 JS 渲染、CAPTCHA、指纹识别。需要三件套——**轮换代理、无头浏览器、自动反爬绕过**（`min_tier` 参数可强制走渲染浏览器而非基础 HTTP）。
2. **Extract（干净抽取）**：直接请求 Markdown 输出去除导航/页脚/广告等噪声；用 `exclude_selectors` 剔除无关区块；同时抽取结构化元数据（来源章节、section、快照 ID）以支撑溯源。
3. **Transform（切片去重）**：为 embedding 做分块与去重，metadata 标注 `provenance` 与 `section type`。
4. **Store（入库）**：写入向量库，配合定时调度与变更监控。

### 1.4 如何确保查到「有效数据」（质量保障清单）

- **研究-行动-校验循环（research-act-verify loop）**：每个工具调用后做数据质量检查（非空、符合预期 schema），失败则回到规划节点换工具/改参数，最多 N 次迭代防失控。
- **Schema 校验 + 输入清洗**：AI 抽取必须带 schema 约束与干净输入，否则会「静默填入看似合理实则是错的数据」。
- **重试与退避**：指数退避重试（如 `2**attempt` 秒），记录 URL/状态码/错误类型，识别哪些站点需要更高 tier。
- **混合策略（hybrid）**：稳定模板页面（同一 CSS 选择器长期有效）用 `requests + soup.select()`，比 LLM 调用**便宜约 10 倍、快几个数量级、零 token**；仅对结构多变/多站异构的 20% 走 AI 兜底。
- **AI-first 抓取范式**：从「页面为中心」转向「片段为中心（fragment-centric）」——抽取 summary/faq/table/code 等结构化片段并标注来源，让答案引擎（AEO）能引用，成为 LLM 的「可信信源」。
- **来源归因与置信度**：生产级 Agent 应返回引用来源、置信分数，而非黑盒答案。
- **反爬应对**：托管 API 负责代理轮换与浏览器环境；自建脚本必须自带限速、并发上限、真实 UA、robots.txt 遵守。

### 1.5 MCP 在抓取中的角色

MCP 让 Agent 在对话中把抓取器当工具直接调用，无需手写 API 胶水代码。例：ScrapingBee 的 MCP Server（`https://mcp.scrapingbee.com/mcp`）暴露 `get_page_html`、`get_screenshot`、`get_file` 及 Amazon/Google Search 等专用抓取工具，客户端配置形如：

```json
{
  "mcpServers": {
    "scrapingbee": {
      "url": "https://mcp.scrapingbee.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_SCRAPINGBEE_API_KEY" }
    }
  }
}
```

> ⚠️ 安全：不要把裸 API Key 写进多用户共享的 Agent 配置；用环境变量 + 密钥管理器。

### 1.6 成本与合规

- 成本 = LLM token + 抓取算力 + 代理费用，按 run 监控。大批量先 cheap 发现 URL，再只对过滤后的子集跑 AI 抽取。
- 合规：遵守 robots.txt、设置限速、避免将个人信息/敏感数据发给第三方模型。

---

## 二、Harness 与最新 MCP 调用框架流程

### 2.1 什么是 Agent Harness

**Agent Harness = 包裹 LLM 的运行时层**，把「只会生成文本」的模型变成「可靠、长运行」的 Agent。它接管完整执行循环：规划 → 工具调用 → 上下文管理 → 人工审批 → 状态 → 可观测性。

主流生产级 Harness 通常包含 5 层：
1. **工具编排（Tool Orchestration）**：何时调哪个工具、参数是否正确、结果如何回传模型。MCP 是连接工具的标准。
2. **校验循环（Verification Loops）**：Inner（循环内自检）/ Middle（merge/deploy 前的 gate）/ Outer（长期指标校准）三级。
3. **上下文与记忆（Context & Memory）**：上下文窗口、短期/长期记忆、状态管理（如 Ralph Loop 模式应对长任务上下文溢出）。
4. **护栏（Guardrails）**：安全策略、内容过滤、权限控制、预算上限（如单 session $50）。
5. **可观测性（Observability）**：记录每次工具调用、参数、结果、token、耗时，便于调试与优化。

> 典型实现对比（2026）：LangGraph（图状态机、持久化执行，~55K★，最适合复杂生产流）、CrewAI（角色化多智能体，~40K★）、AutoGen（对话驱动原型，~38K★）、Claude Agent SDK（Anthropic 官方、MCP 原生）、Microsoft Agent Framework（.NET+Python 企业级）。Harness 厂商如 TrueFoundry、Harness.io 则在此基础上叠加沙箱、审批、治理、MCP Gateway 与企业级鉴权。

### 2.2 MCP 2026-07-28：史上最大更新（转向「无状态核心」）

2026-07-28 规范是 MCP 自诞生以来最大修订，核心从**有状态**彻底转向**无状态**：

- 移除 `initialize`/`initialized` 握手与 `Mcp-Session-Id` 头（SEP-2575 / SEP-2567）。
- 每个请求自描述：协议版本、客户端身份、客户端能力都放在 `_meta` 中。
- 任意请求可落于普通轮询（round-robin）负载均衡后的**任意实例**，无需共享存储 → 水平扩展成本大幅下降。
- 若服务端需跨调用保持状态，由工具显式返回一个 handle，模型作为参数传回（模型「看得见」handle，比隐藏在传输层会话更清晰）。

### 2.3 新的调用框架流程（关键变化）

**(1) 请求走 HTTP 头路由（SEP-2243）**

```http
POST /mcp HTTP/1.1
MCP-Protocol-Version: 2026-07-28
Mcp-Method: tools/call
Mcp-Name: search

{"jsonrpc":"2.0","id":1,"method":"tools/call",
 "params":{"name":"search","arguments":{"q":"otters"},
 "_meta":{"io.modelcontextprotocol/clientInfo":{"name":"my-app","version":"1.0"}}}}
```

- `Mcp-Method` / `Mcp-Name` 让网关、WAF、限流器**无需解析 JSON body 即可路由与鉴权**。
- 可选 `server/discover` RPC：客户端若想提前拿能力清单可调用，但**非必须**。

**(2) 多轮往返请求 MRTR（SEP-2322）—— 取代旧的双向流**

旧版 `elicitation/create`、`sampling/createMessage`、`roots/list` 需要保持常开双向流；无状态下改为：

```
工具执行中需要用户确认/补参
   → 服务端返回 resultType: "input_required" + 待回答问题列表
   → 客户端把答案填入 inputResponses，重试原始调用
   → 服务端继续完成
```

这使「删数据前确认」「建项当前确认费用」等交互式流程在无状态架构下可行。

**(3) 可缓存的列表结果（SEP-2549）**

`tools/list`、`prompts/list`、`resources/list`、`resources/read` 的响应新增 `ttlMs` 与 `cacheScope`：

- 客户端可缓存工具目录，减少重复拉取；
- 确定性列表顺序有助于重连后保持 prompt 缓存稳定，直接降低 token 成本。

**(4) 正式扩展框架 + 鉴权加固**

- 扩展机制锁定：MCP Apps（对话内渲染交互式 UI：表单/仪表盘/可视化）、Tasks（SEP-2663，长耗时异步任务，返回 durable task handle，可断连后 `tasks/get`、`tasks/update` 轮询）、企业级鉴权 EMA。
- 鉴权对齐 OAuth 2.1 / OIDC 生产标准：RFC 9207 `iss` 校验；DCR（动态客户端注册）弃用，转向 CIMD（client metadata documents）；标准错误码调整（缺失资源返回 `-32602` 而非 `-32002`）。
- **废弃项（均有 ≥12 个月缓冲期）**：Roots、Sampling、Logging；旧版 HTTP+SSE 传输。注意 Sampling 废弃影响最大——它改变了「服务器经客户端回调模型」的信任边界，团队需审查自身对第三方 MCP Server 的 Sampling 依赖。

### 2.4 Python SDK v2 变化

- `FastMCP` 重命名为 `MCPServer`，装饰器 API 保留：`@mcp.tool()`、`@mcp.resource()`。
- 示例：

```python
from mcp.server import MCPServer

mcp = MCPServer("Demo")

@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b

@mcp.resource("greeting://{name}")
def greeting(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}!"
```

- v2 采用 client-server 拆分（有厂商称包体积减少约 83%、提速 25%）。TypeScript/Python 同步发布 v1.x 安全补丁至少 6 个月；新客户端可回退到 `initialize` 握手与旧服务器互通，过渡平滑。

---

## 三、主流 Skill 嵌入自研 Agent（Python）与规范

### 3.1 什么是 Agent Skill（开放标准）

Agent Skill 是「可复用的能力增强包」：一个文件夹里放一个 `SKILL.md`（YAML frontmatter + Markdown 正文）。核心价值是**渐进式披露（progressive disclosure）**——

- Agent 启动只读各 Skill 的 `name` + `description`（每 skill 约 50–100 token）；
- 只有当模型判断某任务匹配时，才把该 Skill 的完整指令加载进上下文；
- 指令中可引用 `references/` 下的详细文档、打包 `scripts/` 脚本供直接执行，均按需加载，最大限度省 token。

> Anthropic 于 2025-12 将 Skill 规范开放，已被 33+ 产品采纳：Claude Code、OpenAI Codex、GitHub Copilot、VS Code、Cursor、Gemini CLI、Kiro 等。

### 3.2 SKILL.md 规范

**结构**：YAML frontmatter（必含 `---` 分隔符）+ Markdown 正文。

**必填字段**：

```yaml
---
name: skill-name-in-kebab-case
description: What it does and when to use it. Include specific trigger phrases.
---
```

**字段约束**：

| 字段 | 必填 | 约束 |
|------|------|------|
| `name` | 是 | 1–64 字符；仅小写字母(a-z)、数字、连字符；不能以 `-` 开头/结尾；不能有连续 `--`；**必须与父文件夹名一致** |
| `description` | 是 | 1–1024 字符；写清「做什么 + 何时用」，含触发关键词 |
| `license` | 否 | 许可证名或引用 |
| `allowed-tools` | 否 | 空格分隔的预授权工具列表（实验性） |
| `metadata` | 否 | 自定义键值对（author/version/mcp-server/category/tags 等） |

**命名示例**：
- ✅ `pdf-processing`、`data-analysis`、`code-review`
- ❌ `PDF-Processing`（大写）、`-pdf`（连字符开头）、`pdf--processing`（连续连字符）

**正文约束**：禁 XML 尖括号；指令要清晰可执行、含错误处理与示例；引用文件保持一级深度，避免 `SKILL.md → A.md → B.md` 链式嵌套；建议正文 ≤ 500 行。

### 3.3 与 MCP 的对比与选型

| 维度 | Agent Skill | MCP Server |
|------|-------------|------------|
| 搭建复杂度 | 写 `SKILL.md` + 脚本 | 实现 SDK、处理 JSON-RPC |
| 执行模型 | 脚本在客户端上下文中运行 | 独立进程（stdio/HTTP 传输） |
| 安全隔离 | 共享客户端环境 | 进程隔离、凭证隔离 |
| 分发 | 复制目录 | npm 包 / 服务二进制 |
| 发现 | 文件系统扫描 | 注册表 + 配置文件 |
| 适用 | 快速原型、个人工作流、可信脚本、动态扩能 | 生产部署、第三方集成、需凭证隔离、策略要求沙箱 |

### 3.4 在 Python 自研 Agent 中嵌入 Skill（完整实现，~100 行）

以下实现与 Anthropic 公开规范兼容，核心三件事：**发现 → 注入系统提示 → 按需激活**。

**(1) Skill 数据类（解析 SKILL.md）**

```python
from dataclasses import dataclass
from pathlib import Path
import frontmatter

@dataclass
class Skill:
    name: str
    description: str
    location: str = None

    @classmethod
    def from_directory(cls, directory):
        location = str((Path(directory) / 'SKILL.md').resolve())
        post = frontmatter.load(location)
        return cls(name=post['name'], description=post['description'], location=location)

    def instructions(self):
        post = frontmatter.load(self.location)
        return post.content
```

**(2) 技能发现（扫描 `SKILLS_PATH`）**

```python
import os
from typing import List

def load_skills() -> List[Skill]:
    return [
        Skill.from_directory(full_path)
        for skills_root in os.environ.get('SKILLS_PATH', '').split(':')
        for directory in Path(skills_root).iterdir()
        if (full_path := Path(skills_root) / directory).is_dir()
    ]
```

**(3) 把可用技能注入系统提示（filesystem 代理需带 location 绝对路径）**

```python
import xml.etree.ElementTree as ET

def available_skills() -> str:
    skills = load_skills()
    root = ET.Element('available_skills')
    for s in skills:
        skill_el = ET.SubElement(root, 'skill')
        ET.SubElement(skill_el, 'name').text = s.name
        ET.SubElement(skill_el, 'description').text = s.description
        ET.SubElement(skill_el, 'location').text = s.location
    ET.indent(root)
    return ET.tostring(root, encoding='unicode')
```

**(4) `skill` 工具：模型按需「激活」技能（just-in-time 加载正文）**

```python
def skill(name: str) -> str:
    for skills_root in os.environ.get('SKILLS_PATH', '').split(":"):
        skill_path = Path(skills_root) / name
        if skill_path.exists():
            return Skill.from_directory(skill_path).instructions()

skill.__doc__ = f"""
Execute a skill within the main conversation.
When users ask you to perform tasks, check if any of the available skills below
can help complete the task more effectively.
- Invoke using this tool with the skill name only.
- Only use skills listed in <available_skills> below.
- Do not invoke a skill that is already running.

{available_skills()}
"""
```

**(5) 配套 `read` / `run` 工具（支撑渐进式披露）**

```python
def is_valid_absolute_path(path: str) -> bool:
    p = Path(path)
    if not p.is_absolute():
        return False
    roots = [Path(r) for r in os.environ.get('SKILLS_PATH', '').split(":")]
    return any(p.is_relative_to(r) for r in roots)

def read(absolute_path: str) -> str:
    if not is_valid_absolute_path(absolute_path):
        raise ValueError("Path not absolute or not authorized")
    return open(absolute_path, 'r').read()

import subprocess, sys
from dataclasses import dataclass

@dataclass
class RunResult:
    stdout: str
    stderr: str
    return_code: int

def run(absolute_path: str, arguments: List[str] = []) -> RunResult:
    if not is_valid_absolute_path(absolute_path):
        raise ValueError("Path not absolute or not authorized")
    r = subprocess.run([sys.executable, absolute_path, *arguments],
                       capture_output=True, text=True,
                       env={**os.environ, 'PYTHONPATH': str(Path(absolute_path).parent)})
    return RunResult(r.stdout, r.stderr, r.return_code)
```

**(6) 工具调用循环（把 `skill, read, run` 注册为模型工具，跑 plan-act-observe 循环）**

```python
# 伪代码：以任意支持 tool loop 的 SDK 为例
chat = Chat(model="claude-sonnet-4-5", tools=[skill, read, run])
for out in chat.toolloop("用 weather-forecast 技能查一下旧金山的天气"):
    if out.stop_reason == 'tool_use':
        # 框架执行 skill/read/run，结果回传模型，循环继续
        ...
```

> 工程要点：`SKILLS_PATH` 用 `:` 分隔多个根目录（如 `~/.skills:/project/.skills`）；`read`/`run` 必须通过 `is_valid_absolute_path` 做路径白名单，防止技能脚本越权读系统文件。

### 3.5 编写高质量 Skill 的最佳实践

1. **激活条件要具体**：`description` 同时写清「做什么 + 何时用」，含触发短语，避免过宽/过窄触发。
2. **错误处理要优雅**：脚本返回结构化错误（如 `{"error": "..."}`），而非抛栈。
3. **渐进式披露**：把 API 文档、领域指南、大段示例放进 `references/`，不要全塞进 SKILL.md。
4. **脚本自包含**：带 `if __name__ == "__main__"` CLI 便于单独测试；声明依赖（`requirements.txt`）。
5. **先测后写**：用真实任务验证模型表现，找到能力缺口再针对性补 Skill 内容。
6. **含反馈循环**：关键操作加入「运行验证 → 修复 → 重新验证」机制。
7. **保持精简**：正文建议 ≤ 500 行，只写模型不知道的内容。

---

## 四、总结与落地建议

| 主题 | 关键结论 |
|------|----------|
| **AI Search/抓取** | LLM 做编排、预构建工具做抓取；用 research-act-verify 循环 + schema 校验 + 混合策略（选择器 80% / AI 20%）保证有效数据；优先用托管抓取 API 或 MCP 抓取 Server 规避反爬。 |
| **Harness + MCP** | Harness = LLM 运行时层（5 层：工具编排/校验/记忆/护栏/可观测）。MCP 2026-07-28 转向无状态核心：去握手、HTTP 头路由（Mcp-Method/Mcp-Name）、MRTR 多轮往返、可缓存列表、扩展框架（Apps/Tasks/EMA）、鉴权对齐 OAuth2.1，Sampling 等进入 12 个月弃用期。 |
| **Skill 嵌入** | Skill 是开放标准（SKILL.md + 渐进式披露），已被 33+ 产品支持。Python 自研 Agent 用「SKILLS_PATH 发现 → 系统提示注入 name/description → `skill` 工具按需激活正文」约 100 行即可落地；与 MCP 按「可信/快速 vs 生产/隔离」选型。 |

### 参考链接

- MCP 官方规范（2026-07-28）：https://blog.modelcontextprotocol.io/posts/2026-07-28/
- MCP SDK Beta 说明：https://blog.modelcontextprotocol.io/posts/sdk-betas-2026-07-28
- AI 抓取与 Agent（Apify）：https://use-apify.com/blog/web-scraping-ai-agents-autonomous
- 生产级 RAG 抓取流水线（AlterLab）：https://alterlab.io/blog/build-a-production-web-scraping-pipeline-for-rag-in-2026
- Python AI 网页抓取（ScrapingBee）：https://www.scrapingbee.com/blog/ai-web-scraping-with-python/
- Agent Harness 概念（TrueFoundry）：https://www.truefoundry.com/docs/agent-platform/agent-harness/overview
- 如何构建好 Harness（Dev.to）：https://dev.to/sarantoon/what-is-an-agent-harness-how-to-build-a-great-one-1eo2
- Anthropic Agent Skills 完整指南（PDF）：https://resources.anthropic.com/hubfs/The-Complete-Guide-to-Building-Skill-for-Claude.pdf
- 100 行 Python 实现 Agent Skills：https://www.jairtrejo.com/blog/2026/01/agent-skills
- Agent Skills 构建教程：https://friedrichs-it.de/blog/building-agent-skills-tutorial
