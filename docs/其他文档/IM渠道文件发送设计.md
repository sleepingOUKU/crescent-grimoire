# IM 渠道文件发送设计（send_file 工具 + 渠道多态实现）

> 日期：2026-08-21
> 状态：部分实施（models/media.py 错误码与 FileSpec/FileTarget/SendFileResult/FileCapabilities、send_file_tool.py、channels/service.py 均已落地；QQ 公网网关路线未采用，详见文首「实施状态」）
> 前置：入站图片支持已完成（inbound_media / cdn_media）；本文覆盖**出站**文件发送。

> **实施状态（2026-10-17 核对）**：部分实施。
> 核心三层链路全量落地：契约在 `src/crescent/models/media.py`（`FileSpec` / `FileTarget` / `SendFileResult` / `FileCapabilities` / `SendFileErrorCode` / `file_spec_from_path()`，实现用 `StrEnum` 且 `FileSpec` 多出 `caption` 字段），基类默认实现在 `src/crescent/capability/extension/channel_listener.py::ChannelListener.send_file()` / `file_capabilities()`（非抽象，存量渠道不受影响），路由在 `src/crescent/channels/service.py::ChannelService.send_file()` / `ChannelService.file_capabilities()`，工具在 `src/crescent/capability/tool/builtins/send_file_tool.py::SendFileTool.execute()`（注册于 `src/crescent/capability/tool/tool_manager.py::ToolManager.register_builtin_tools()`，渠道服务经 `src/crescent/bootstrap/parts/adapters.py::AdapterStepsMixin._init_io_layer()` 后置注入 `ctx.extras["channel_service"]`）。
> 微信侧按方案落地：`src/crescent/channels/wechat/wechat_client.py::WeChatAPIClient.get_upload_url()` / `WeChatAPIClient.upload_to_cdn()` 与 `src/crescent/channels/wechat/wechat_channel.py::WechatChannelListener.send_file()` → `_build_media_item()` / `_send_file_messages()`，aes_key 按 base64(hex 文本) 编码与 §6.2 一致；偏差是能力上限实际取 100MB（§6.2 的「暂定 20MB」未同步）。
> QQ 侧落地但与 §7.3 路线不同：频道/私信仍走 `src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_file()` 的 `post_message` / `post_dms` 本地直传（仅 png/jpg），C2C/群**未采用公网 URL 两段式**，改为官方 v2 分片上传（`_upload_qq_media()` + `_send_qq_media_message()`，`msg_type=7`），因此任意文件（`file_type=4`）已开放，`audio/*` 仅接受 silk、`gif` 仍拒绝，被动回复窗口为 60 分钟 / 4 次（`_ReplyBudgetTracker`），而非文中的 5 分钟。
> 方案中的公网设施未实施且已不需要：`src/crescent/channels/file_gateway.py::PublicFileGateway`、FastAPI `GET /api/channel-files/{token}`、`ChannelContext.file_gateway`、全局配置 `server.public_base_url` 全库均不存在（`config/global_config.yaml` 无该键），§6.2/§7.3/§8/§11 中依赖它的口径随之失效。
> 测试按 §10 落地：`tests/test_send_file.py`（契约 / 基类兼容 / 工具 / 微信 CDN / QQ 场景路由）与 `tests/test_reply_split.py` 的 QQ 媒体分段用例；文件网关用例因设施未做而缺失。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

## 1. 背景与目标

### 现状

- QQ / 微信渠道出站均为纯文本（QQ 全 `msg_type=0`；微信仅 TEXT MessageItem）。
- Agent 已能产出文件：TTS 工具（`data/audio/*.mp3`）、工作区文件（`data/workspaces/{ws}/`）等，但工具结果只回传文本路径，文件无法触达 IM 用户。

### 目标

Agent 通过统一的 `send_file` 工具，把本地文件发送到**当前对话来源渠道**，渠道协议差异对工具完全透明。

### 非目标（本期不做）

- 入站文件接收（用户发文件给 bot；入站图片已另案完成）
- Web 端文件推送
- QQ 任意文件类型（官方 `file_type=4` 标注"暂不开放"）
- QQ 语音 silk 发送（mp3→silk 转码需 ffmpeg，单独评估）
- 视频缩略图生成（微信视频消息需要）

## 2. 渠道能力矩阵（已核实）

| 渠道场景 | 可发类型 | 传输方式 | 关键限制 |
|---|---|---|---|
| 微信 iLink | **任意文件** + 图片 | 本地文件 AES 加密上传 CDN，不要求公网 | 需 contextToken（入站时已落 context_token_store） |
| QQ C2C / 群 | 图片(png/jpg)、视频(mp4)、语音(silk)、任意文件 | **官方 v2 分片上传**（本地分片直传，不要求公网 URL）；两段式：先 `upload_prepare`/分片 PUT/`files` 合并得 file_info，再 `msg_type=7` 引用发送 | 格式受限（图片 png/jpg、视频 mp4、语音仅 silk）；被动回复按 msg_id 计 60 分钟内最多 4 次（`_ReplyBudgetTracker`） |
| QQ 频道 / 频道私信 | 仅图片 | `post_message`/`post_dms` 的 `file_image` 本地字节直传，**无公网要求** | 不支持其他类型 |
| Web / 定时任务 | — | — | 无渠道上下文，走降级 |

## 3. 总体架构

三层分工，渠道差异全部下沉到渠道层：

```
send_file 工具（核心层，渠道无关）
    │  参数只有 file_path / caption；目标上下文自动注入
    ▼
ChannelService.send_file()（统一路由）
    │  按 channel_type 找 listener（复用 _deliver 的查找模式）
    ▼
ChannelListener.send_file()（基类契约，各渠道多态实现）
    ├── WeChatChannel：CDN 加密上传 → IMAGE/VIDEO/FILE MessageItem
    └── QQChannel：按 qq_msg_type 分场景，频道系本地直传 / C2C群走官方 v2 分片上传
```

**核心设计决策：工具的渠道上下文零参数化。** 不新增 `channel`/`user` 参数，因为：

1. `ToolManager.execute` 每次调用已注入 `ctx.extras["task_metadata"]`（`src/crescent/capability/tool/tool_manager.py::ToolManager._run_tool()`），其中含渠道来源与路由信息（键名见下，已核实 `src/crescent/routing/session_manager.py::SessionManager._create_user_task()`）：
   - `source`：来源渠道类型（**注意键名是 `source` 不是 `channel_type`**；Web 消息该值为 `"web"`，定时触发另有 `source_type="scheduler"`）。`src/crescent/channels/service.py::ChannelService._on_task_completed()` 现有回投逻辑即按 `task_metadata.get("source", "web")` 读取，工具与其保持一致
   - `channel_metadata`：入站 `ChannelMessage.metadata` 原样挂入（QQ 含 `qq_msg_type`/`qq_msg_id`/`qq_group_openid`/`platform_sender_id` 等，微信含 `platform_sender_id`/`context_token`/`account_id`）
2. 任务天然绑定来源渠道，agent 显式指定反而可能说错；
3. 无 IM 渠道上下文的任务（`source` 为 `"web"`、缺失、或 `source_type="scheduler"`）返回清晰错误，由 agent 降级表达。

**不改动 `ChannelResponse`**：工具在执行期直接经 ChannelService 发送，不走向下投递管线，YAGNI。

## 4. 核心层契约

### 4.1 数据模型（新增 `src/crescent/models/media.py`）

```python
class OutboundMediaType(str, Enum):
    IMAGE = "image"; VIDEO = "video"; AUDIO = "audio"; FILE = "file"

@dataclass
class FileSpec:
    """待发送文件描述。media_type 由 mime 推导：image/*→IMAGE，
    video/*→VIDEO，audio/*→AUDIO，其余→FILE。"""
    path: Path
    filename: str          # 默认 path.name
    mime: str              # mimetypes.guess_type，未知为 application/octet-stream
    media_type: OutboundMediaType
    size: int

@dataclass
class FileTarget:
    """发送目标。metadata 原样透传渠道 channel_metadata，渠道自取所需键。"""
    channel_type: str
    user_id: str
    account_id: str | None
    metadata: dict

@dataclass
class SendFileResult:
    success: bool
    message_id: str = ""
    error: str = ""
    error_code: str = ""       # 见 4.3
    fallback_hint: str = ""    # 给 agent 的降级建议

@dataclass
class FileCapabilities:
    supported_media_types: set[OutboundMediaType]
    max_bytes: int
    note: str = ""             # 如 "仅 png/jpg"
```

共享工厂函数 `file_spec_from_path(path) -> FileSpec` 同置于 `models/media.py`：mime 推导（`mimetypes.guess_type`）、media_type 归类、大小读取集中一处——工具入参校验与未来新渠道的预检**复用同一实现**，不在工具内私有化。

### 4.2 渠道基类扩展（`channel_listener.py`）

```python
async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
    """默认实现：返回 UNSUPPORTED_CHANNEL。"""
def file_capabilities(self) -> FileCapabilities:
    """默认空集 + 0。"""
```

### 4.3 错误码约定

| error_code | 含义 | 典型 fallback_hint |
|---|---|---|
| `NO_CHANNEL_CONTEXT` | 任务无渠道来源（Web/定时任务） | 告知用户到 Web 端查看 |
| `UNSUPPORTED_CHANNEL` | 渠道不支持发文件 / 未满足前置（如 QQ 未配 server.public_base_url） | 降级为文本说明 |
| `UNSUPPORTED_TYPE` | 渠道不支持该媒体类型（如 QQ 发 zip） | 告知用户文件路径或转 Web |
| `VALIDATION_FAILED` | 路径越权/不存在/超尺寸 | 修正后重试 |
| `UPLOAD_FAILED` | CDN/URL 上传失败（含 4xx、超时） | 稍后重试 |
| `SEND_FAILED` | 上传成功但消息发送失败（如 msg_id 过期） | 重试或降级 |

### 4.4 ChannelService 新增公共方法

```python
async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
    """按 target.channel_type 找到 listener 并调用其 send_file；
    未找到返回 UNSUPPORTED_CHANNEL；listener 异常捕获为 SEND_FAILED。"""

def file_capabilities(self, channel_type: str) -> FileCapabilities:
    """供工具预检。"""
```

## 5. send_file 工具（`src/crescent/capability/tool/builtins/send_file_tool.py`）

继承 `BaseTool`，独立 class（遵循工具系统既有规范）。

- **name**：`send_file`；**参数**：`file_path`（必填）、`caption`（可选，随附文本）
- **注册**：`src/crescent/capability/tool/tool_manager.py::ToolManager.register_builtin_tools()` 内置工具清单新增 `SendFileTool()`
- **执行流程**：
  1. `ctx.resolve_safe_path(file_path)` 沙盒校验（已有机制，防路径穿越）
  2. 读 `ctx.extras["task_metadata"]`：`source` 缺失 / 为 `"web"` / `source_type=="scheduler"` → 返回 `NO_CHANNEL_CONTEXT`；否则构造 `FileTarget(channel_type=source, user_id=channel_metadata.get("platform_sender_id", ""), account_id=channel_metadata.get("account_id"), metadata=channel_metadata)`（两端 normalize 均已落 `platform_sender_id`，微信另落 `account_id`）
  3. `file_spec_from_path` 构造 FileSpec；`channel_service.file_capabilities(channel_type)` 预检类型/尺寸 → 不满足返回 `UNSUPPORTED_TYPE`/`VALIDATION_FAILED`
  4. `channel_service.send_file(spec, target)`；caption 非空且文件发送成功后，由渠道决定是否补发一条文本（见各渠道实现）
  5. SendFileResult → ToolCallResult：失败时 `error` 含 `fallback_hint`，**让 agent 拿到可读原因自主降级**（如"QQ 暂不支持直接发文件，文件已生成于 xxx"）
- **注入**：`src/crescent/bootstrap/parts/adapters.py::AdapterStepsMixin._init_io_layer()` 在 ChannelService 建好后 `tool_manager._ctx.extras["channel_service"] = channel_service`（与 scheduler_agent 既有注入模式一致，注意初始化顺序在 channel_service 创建之后）
- **审批**：走已有 approval 管线，无需特判
- **工具描述明确写**：仅当用户明确索要文件或任务天然产文件（如 TTS）时使用；当前渠道不支持时会返回降级建议

## 6. 微信实现（完整可做）

### 6.1 `wechat_client.py` 新增两个方法

**`get_upload_url(...)`** — 对齐官方 `api.ts`：
- POST `{base_url}/ilink/bot/getuploadurl`，headers/token 复用现有 `_build_headers`
- body：`filekey`(16 随机字节 hex)、`media_type`（`UploadMediaType.FILE=3`，图片用 `IMAGE=1`）、`to_user_id`、`rawsize`（明文大小）、`rawfilemd5`（明文 md5 hex）、`filesize`（**密文大小** = `ceil((rawsize+1)/16)*16`，PKCS7 补齐规则）、`no_need_thumb: true`、`aeskey`（16 随机字节 hex）、`base_info`（复用 `_build_base_info`）
- 响应取 `upload_full_url`（优先）或 `upload_param`（兜底拼接）

**`upload_to_cdn(...)`** — 对齐官方 `cdn-upload.ts`：
- AES-128-ECB 加密（复用 `cdn_media.py` 已有加密函数）
- POST 密文到 `upload_full_url`，或 `{cdn_base_url}/upload?encrypted_query_param={upload_param}&filekey={filekey}`
- `Content-Type: application/octet-stream`；**重试 3 次，4xx 立即失败**（从响应头 `x-error-message` 取错误详情）
- 成功取响应头 `x-encrypted-param` 作为下载凭证

### 6.2 `WeChatChannel.send_file`

1. to_user_id = `target.metadata["platform_sender_id"]`；contextToken 从 `context_token_store` 按 (account_id, to_user_id) 取（缺失仅告警，仍发送，与官方行为一致）
2. 调 client 完成上传 → 构造 MessageItem：
   - 图片（`image/*`）：`type=IMAGE`，ImageItem.media = CDNMedia
   - 视频（`video/*`）：`type=VIDEO`，VideoItem.media = CDNMedia（实际实现如此）
   - 音频与其余：`type=FILE`，`file_item = FileItem(media=..., file_name=spec.filename, len=str(明文大小))`
   - `CDNMedia(encrypt_query_param=下载凭证, aes_key=base64(aeskey的hex字符串的utf-8字节), encrypt_type=1)`
   - **注意 aes_key 编码**：官方 TS 是 `Buffer.from(hex字符串).toString("base64")`，即对 hex 文本做 base64，不是对原始 16 字节——与入站解密侧的 parse 逻辑互为镜像，实现后两端必须用真实收发互验
3. 复用现有 `client.send_message(WeixinMessage)` 发送
4. caption：文件消息发出后再发一条 TEXT 消息
5. capabilities：实际实现为 `{IMAGE, VIDEO, AUDIO, FILE}`，max_bytes 100MB（`WechatChannelListener.file_capabilities()`；原方案「暂定 20MB、仅 IMAGE/FILE」未同步）

## 7. QQ 实现（分场景，能力受限）

### 7.1 场景路由（读 `target.metadata`）

| qq_msg_type | 目标键 | 路径 |
|---|---|---|
| `guild` | `qq_channel_id` | `post_message(file_image=bytes)` 本地直传，仅图片 |
| `dm` | `qq_guild_id` | `post_dms(file_image=bytes)` 同上 |
| `group` | `qq_group_openid` | 官方 v2 分片上传 + `msg_type=7` 引用发送 |
| `c2c` | `platform_sender_id` | 官方 v2 分片上传 + `msg_type=7` 引用发送 |

跨线程约束：与 `_do_send_message` 同模式，经 `run_coroutine_threadsafe` 调度到 bot 线程事件循环执行。

### 7.2 mime → file_type 映射

- `image/jpeg`、`image/png` → 1（官方仅标注 png/jpg；**gif 不支持**，返回 `UNSUPPORTED_TYPE`）
- `video/mp4` → 2
- `audio/*` → 3 需 silk 格式，mp3 未转码，本期返回 `UNSUPPORTED_TYPE`（hint 说明）
- 其余 → 4（file），**任意文件已开放**（走官方 v2 分片上传）

### 7.3 C2C/群两段式与 URL 方案

> **2026-10-17 修订结论**：本节的公网 URL 网关路线**未采用也未实施**（`src/crescent/channels/file_gateway.py::PublicFileGateway`、`GET /api/channel-files/{token}`、`server.public_base_url` 均不存在）；实际实现改为官方 v2 分片上传（`src/crescent/channels/qq/qq_channel.py::QQChannelListener._upload_qq_media()` + `_send_qq_media_message()`），本地直传不依赖公网地址。下方选型论证保留为历史记录。

流程：`_upload_qq_media(scene, target, file_type, data, filename)`（`upload_prepare` → 分片 PUT → `upload_part_finish` → `files` 合并）得 `file_info` → `_send_qq_media_message(msg_type=7, media=..., msg_id=qq_msg_id)`。

**URL 方案选型（推荐 A，且做成通用设施）**：

- **方案 A：通用临时文件网关 + 全局公网 base 配置（推荐）**
  - 新建核心设施 `PublicFileGateway`（`src/crescent/channels/file_gateway.py`）：`issue(path) -> url | None`，内存维护 `token → (path, 过期时间)` 映射，token 为一次性随机 uuid、10 分钟有效、用过即焚、只映射经沙盒校验的文件
  - FastAPI 新增 `GET /api/channel-files/{token}` 静态路由，从 gateway 取文件回应
  - 公网地址为**全局配置** `server.public_base_url`（部署属性，非 QQ 私有）：未来钉钉/飞书等需公网 URL 的渠道直接复用 gateway，不必各自造轮子
  - gateway 经 `ChannelContext.file_gateway` 注入（与 image_storage 同模式）
  - **`server.public_base_url` 未配置 → gateway 返回 None → QQ 返回 `UNSUPPORTED_CHANNEL`**，hint "部署环境需公网可达并配置 server.public_base_url"；频道系场景不受影响（本地直传）
- 方案 B（对象存储）：引入外部依赖与密钥管理，复杂度不匹配当前单人助手定位，否决
- 被动窗口风险：msg_id 超 60 分钟发送会失败（`_ReplyBudgetTracker` 口径），错误以 `SEND_FAILED` 回流 agent；不做主动消息额度兜底（频控不可控）

caption：富媒体消息 `content` 字段顺带携带；为空时用默认值。

## 8. 降级语义总表

| 场景 | 行为 |
|---|---|
| Web/定时任务调 send_file | `NO_CHANNEL_CONTEXT`，agent 告知"请到 Web 端下载" |
| QQ 发 zip/docx | `UNSUPPORTED_TYPE`，agent 说明并给路径 |
| QQ C2C/群 分片上传失败 | `UPLOAD_FAILED`，agent 可稍后重试；频道图片不受影响 |
| 微信 CDN 上传 4xx | `UPLOAD_FAILED`，agent 可重试 |
| 任意发送异常 | 渠道内捕获，不抛穿工具层，统一走 SendFileResult |

## 9. 新渠道扩展指南（钉钉 / 飞书等）

本设计下接入新渠道的文件发送能力，**核心层零改动**，只需在渠道包内完成：

1. **入站对称性自契约**：`normalize_message` 时把自己回投/发文件所需的路由键写进 `ChannelMessage.metadata`（如钉钉的 conversation_id）——这些键会经 `task_metadata.channel_metadata` 原样回到自己的 `send_file(target.metadata)`，键名由渠道自定义、自消费，核心层不感知
2. **实现两个方法**：重写 `send_file(spec, target)` 与 `file_capabilities()`。不实现则继承基类默认（返回 `UNSUPPORTED_CHANNEL`），**存量/新渠道不实现也不会破坏**——基类方法是非抽象默认实现，区别于 send_message 的 abstractmethod
3. **复用共享设施**：
   - `file_spec_from_path`：mime/media_type/大小推导（models/media.py）
   - 公网 URL 设施：当年设想的 `PublicFileGateway`（经 `ChannelContext.file_gateway` 注入）**未实施**，现无此公共设施；新渠道若平台强制公网 URL 需自行实现
   - `SendFileResult` 错误码：复用 4.3 定义，不新增渠道私有错误语义，agent 降级逻辑对所有渠道一致
4. **能力差异用 FileCapabilities 表达**，不用 if-else 渗入工具层：工具预检逻辑对所有渠道同构
5. **既有插件契约不变**：`plugin.py` 的 `get_channel_class`/`get_config_schema`、`ChannelLoader` 发现机制、`ChannelService` 按 `listener.channel_type` 查找——均无需为文件发送做任何适配

验证方式：新渠道只建 `plugin.py` + 监听器类（含 send_file），不改核心任何文件，send_file 工具即可对其生效。

## 10. 测试计划

- **契约**：FileSpec.mime 推导、错误码完整性
- **工具**：无渠道上下文（source 缺失/web/scheduler 三种）/ 路径越权 / 文件不存在 / 超尺寸 / 渠道不支持 / 成功路径（channel_service mock）
- **基类兼容**：未实现 send_file 的 listener（构造一个最小子类）经 ChannelService.send_file 调用 → 返回 UNSUPPORTED_CHANNEL 而非抛异常
- **微信**：getUploadUrl 请求体字段与官方一致、padded size 计算、aes_key base64(hex) 编码、CDN 上传重试与 4xx 中止、x-encrypted-param 缺失报错、FILE/IMAGE item 构造
- **QQ**：mime→file_type 映射、gif 拒绝 / audio 仅 silk / 任意文件走官方 v2 分片上传、四场景目标键解析
- **文件网关**：当年计划的 token 一次性/过期/沙盒白名单用例**未实施**（`PublicFileGateway` 未落地）
- **回归**：全量 pytest + ruff

## 11. 实施分期

| 期 | 内容 | 依赖 |
|---|---|---|
| P1 | 核心契约 + send_file 工具 + 微信全量 | 无，独立可用 |
| P2 | QQ 频道系图片直传 | 无公网依赖 |
| P3 | QQ C2C/群富媒体（实际改为官方 v2 分片上传，无需 PublicFileGateway / server.public_base_url） | 无（已落地，与当年 URL 网关路线不同） |

P1 落地后即可实测：IM 里让 bot 生成/发送一个文件，微信侧应收到真实文件消息。

## 12. 风险与注意

1. **aes_key 编码**是微信侧最容易踩的坑（hex 文本的 base64 ≠ 原始字节的 base64），测试需断言精确编码
2. QQ 公网文件网关必须短时效 + 一次性 + 沙盒白名单，避免变成任意文件下载口
3. QQ 被动消息 60 分钟窗口（`_ReplyBudgetTracker` 口径，且同一 msg_id 最多 4 次）：长任务产文件后发送可能失败，属平台限制，不做规避
4. 工具描述需引导 agent 不滥用（只在用户索求或任务产物明确时调用）
