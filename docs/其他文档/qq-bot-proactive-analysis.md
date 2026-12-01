# QQ Bot 消息机制对比分析 — 主动推送实现

> 状态：活参考（qq_channel.py `_ReplyBudgetTracker` 注释引用本文 §7.2/§7.5）；文中『当前实现不区分被动/主动』为历史现状——被动配额已落地，主动频控链路未落地

> **实施状态（2026-10-17 核对）**：部分实施。
> 已落地：被动/主动已区分——`src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_response()` 统一以 `msg_id or None` 传给 `_do_send_one_text()`，主动推送（无 msg_id）不再传空串；被动回复限额与 `msg_seq` 递增已落地（同文件 `_ReplyBudgetTracker`，`MAX_REPLIES = 4` / `WINDOW_SECONDS = 3600`，文本分段与 `_next_media_seq()` 媒体发送共用）；§6/§8 的富媒体分片上传全流程已落地（`QQChannelListener._upload_qq_media()` / `_send_qq_media_message()`、`file_capabilities()` 四类型、模块级 `_QQ_FILE_TYPE_MAP`）。
> 未落地：§3.3 的 `msgid_cache.py`（全库无此文件，msgId 只随单条入站 metadata 传递，无跨消息缓存）；§7.3/§7.6 的接收方 20 qpm 限速器与 `40034100` / `40054004` / `40054013` 退避降级（源码无相关错误码处理）；§7.4 的 `is_wakeup` 召回；§3.5 的 QQ 专属推送 HTTP 服务（TS 项目端口 3721 那套 `/send` `/users` `/broadcast` 在项目内不存在；现有 `src/crescent/web/routers/proactive.py` 只触发本项目主动聊天评估，投递走 `src/crescent/routing/push_resolver.py::resolve_push_target()` → `src/crescent/channels/service.py::ChannelService._deliver()`）。
> 偏差：§3.2 的 `known_users.py` 未建，QQ 用户（openid）改由渠道无关 Presence 承载——`src/crescent/routing/parts/presence.py::PresenceMixin._update_presence()` 写入 `channel_user_ids[message.channel_type]`，经 `src/crescent/storage/stores/common.py::GenericMixin.update_presence()` 落盘；§3.4 的「配额耗尽自动降级为主动」未做——`_do_send_response()` 在配额不足时只合并分段、仍带原 `msg_id`（源码注释标注「主动频控链路尚未落地」）。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。

## 1. 核心发现

参考 TS 项目（openclaw-qqbot）使用 `@tencent-connect/qqbot-nodejs` SDK，当前项目使用
`qq-botpy` Python SDK。两者在消息收发架构上有本质差异，尤其在**主动推送**能力上。

### 1.1 消息发送的被动/主动区分

**TS 项目的核心机制：msgId 的有无决定消息类型**

```
target = { scope: "c2c", targetId: "用户openid", msgId?: "消息id" }

bot.sendText(target, text)
  → target.msgId 有值 → 被动回复（回复指定消息）
  → target.msgId 无值 → 主动推送（无需用户先发消息）
```

在 `outbound-service.ts` 中，`resolveMsgId()` 函数实现了被动→主动的自动降级：
- 有 `replyToId` 且未超限 → 使用 msgId（被动回复）
- `replyToId` 超限或过期 → 返回 undefined（降级为主动消息）

```typescript
// outbound-service.ts: resolveMsgId()
function resolveMsgId(replyToId, accountId): string | undefined {
  if (!replyToId) return undefined;        // 无 replyToId → 主动
  const result = limiter.checkLimit(replyToId);
  if (!result.allowed) return undefined;   // 超限 → 降级为主动
  return replyToId;                         // 未超限 → 被动
}
```

**当前 Python 项目的问题（历史现状；2026-10-17 核对：此口径已过时）**

`_do_send_message()` 始终传递 `msg_id` 参数（从 metadata 取出），即使是定时任务或
主动推送场景，`msg_id` 也可能为空字符串。botpy SDK 对空 msg_id 的处理不确定，
且没有区分"被动回复"与"主动推送"的代码路径。

> 现状修正（2026-10-17）：以上结论已过时。发送入口现为
> `src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_response()`，其调用
> `_do_send_one_text()` 时统一传 `msg_id or None`——被动回复带 `msg_id`（v2 场景另带递增 `msg_seq`），
> 定时/主动推送传 `None`（`_resolve_scene()` 在缺 `qq_msg_type` 时按 `platform_sender_id` 回退 c2c）。

```python
# 当前实现 — 不区分被动/主动
await self._client.api.post_c2c_message(
    openid=openid,
    msg_type=0,
    msg_id=msg_id,      # 始终传递，空值行为不确定
    content=response.content,
)
```

---

## 2. TS 项目主动推送的完整实现链路

### 2.1 已知用户记录（KnownUserStore）

每次收到用户消息时，`event-handlers.ts` 调用 `recordKnownUser()`：

```typescript
// event-handlers.ts: handleMessage()
recordKnownUser({
  type: scope === 'group' ? 'group' : 'c2c',
  openid: scope === 'group' ? msg.replyTarget.targetId : msg.senderId,
  accountId: account.accountId,
  nickname: msg.senderName,
  lastInteractionAt: Date.now(),
});
```

- 持久化到 `data/known-users.json`
- 内存缓存 + 文件 mtime 检测
- 支持查询、过滤、统计

### 2.2 msgId 缓存（msgid-cache.ts）

每次收到消息时缓存 msgId，供后续被动回复使用：

```typescript
// event-handlers.ts
cacheMsgId(scope, msg.replyTarget.targetId, msg.messageId);
```

- TTL: group = 5 分钟, c2c = 30 分钟
- LRU 驱逐，每 target 最多 10 条
- 发送时若无显式 msgId，自动从缓存取

### 2.3 被动回复限额（reply-limiter.ts）

每个 msgId 最多回复 4 次，TTL 1 小时：

```typescript
const result = limiter.checkLimit(replyToId);
if (!result.allowed) {
  // 超限 → 降级为主动消息（不传 msgId）
  return undefined;
}
```

### 2.4 主动发送 API（proactive.ts）

```typescript
// 核心：不传 msgId = 主动消息
export async function sendProactive(options, cfg) {
  const bot = getBotForAccount(account.accountId);
  const target = { scope: type, targetId: to };
  // 注意：target 没有 msgId 字段 → SDK 走主动消息 API
  const result = await bot.sendText(target, text);
  return { success: true, messageId: result.id };
}
```

### 2.5 HTTP API Server（proactive-api-server.ts）

独立的 HTTP 服务，端口 3721：

| 端点 | 方法 | 功能 |
|------|------|------|
| `/send` | POST | 发送主动消息 |
| `/users` | GET | 列出已知用户 |
| `/users/stats` | GET | 用户统计 |
| `/broadcast` | POST | 广播消息 |

---

## 3. 当前项目需要修改的部分

### 3.1 [必须] _do_send_message 区分被动/主动

**文件**: `src/crescent/channels/qq/qq_channel.py`
**位置**: `QQChannelListener._do_send_one_text()`（原 `_do_send_message()`；调用方为 `QQChannelListener._do_send_response()`）

当前问题（历史）：始终传 `msg_id`，无区分逻辑。**现状（2026-10-17 核对）**：已落地——调用方 `_do_send_response()` / `_do_send_file()` 统一以 `msg_id or None` 传参，主动推送传 `None`。

修改方案：
```python
async def _do_send_message(self, response: ChannelResponse) -> None:
    qq_msg_type = response.metadata.get("qq_msg_type", "")
    msg_id = response.metadata.get("qq_msg_id", "")

    # 判断是被动回复还是主动推送
    is_proactive = response.response_type in ("task_result", "notification")
    # 主动推送时不传 msg_id（botpy 传 None 而非空串）
    effective_msg_id = msg_id if (msg_id and not is_proactive) else None

    if qq_msg_type == "c2c":
        openid = response.metadata.get("platform_sender_id") or response.user_id
        await self._client.api.post_c2c_message(
            openid=openid,
            msg_type=0,
            msg_id=effective_msg_id,  # None = 主动推送
            content=response.content,
        )
    # ... 其他类型同理
```

### 3.2 [必须] 实现已知用户存储

**新文件**: `src/crescent/channels/qq/known_users.py`

参考 TS 项目的 `proactive.ts`，实现：
- `record_known_user()` — 在 `_handle_message()` 中调用
- `get_known_user()` / `list_known_users()` — 查询接口
- JSON 持久化到 `data/qq/known_users.json`

### 3.3 [推荐] 实现 msgId 缓存

**新文件**: `src/crescent/channels/qq/msgid_cache.py`

参考 TS 项目的 `msgid-cache.ts`：
- 在 `_handle_message()` 中缓存 msgId
- 发送时若无 msg_id，从缓存取
- TTL: group 5min, c2c 30min

### 3.4 [推荐] 实现被动回复限额

**新文件**: `src/crescent/channels/qq/reply_limiter.py`

参考 TS 项目的 `reply-limiter.ts`：
- 每个 msgId 最多回复 4 次
- 超限时自动降级为主动消息（msg_id=None）

### 3.5 [可选] 暴露主动推送 HTTP API

在 `src/crescent/web/routers/` 下新增主动推送路由，或在现有 channels router 中扩展。

### 3.6 [需验证] botpy SDK 的 msg_id=None 行为

需要确认 `qq-botpy` 的 `post_c2c_message(msg_id=None)` 是否等同于"主动消息"。
如果不支持，可能需要：
1. 直接调用 QQ 开放平台 HTTP API（绕过 botpy）
2. 或升级到支持主动消息的 botpy 版本

> 现状（2026-10-17 核对）：两条备选均未采用——现实现直接以 `msg_id=None` 调用 botpy 的
> `post_c2c_message` / `post_group_message`（主动/被动以 msg_id 有无区分，见
> `src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_one_text()`）；直连 HTTP 仅用于
> botpy 未封装的分片上传接口（同文件 `_upload_qq_media()`）。

---

## 4. 主动推送的数据流对比

### TS 项目（完整主动推送链路）

```
入站消息 → recordKnownUser() → 存储 openid
                                 ↓
定时任务/外部触发 → sendProactive({ to: openid, text })
                   → bot.sendText({ scope, targetId }, text)  // 无 msgId
                   → SDK 调用 POST /v2/users/{openid}/messages（主动消息 API）
```

### 当前项目（当前状态）

```
入站消息 → metadata 存储 openid（仅在本次请求有效）
                                 ↓
定时任务 → _on_task_completed() → _deliver() → send_message()
         → _do_send_message(msg_id="")  // 空 msg_id
         → botpy API（行为不确定）
```

> 现状修正（2026-10-17）：该「当前状态」图已过时——发送侧现为 `_do_send_response()` → `_do_send_one_text()`，
> 主动推送传 `msg_id=None`（不再传空串，见文首实施状态）；openid 由
> `src/crescent/routing/parts/presence.py::PresenceMixin._update_presence()` 写入 Presence 的
> `channel_user_ids` 持久化，而非「仅在本次请求有效」。下方「修改后目标状态」中的 `msg_id=None` 已达成，
> `record_known_user()` / `cache_msg_id()` 两个新模块未实现。

### 当前项目（修改后目标状态）

```
入站消息 → record_known_user() → known_users.json 持久化
         → cache_msg_id()     → 内存缓存 msgId
                                 ↓
定时任务 → _on_task_completed() → _deliver() → send_message()
         → _do_send_message(msg_id=None)  // None = 主动
         → botpy API 或直接 HTTP API
```

---

## 5. 总结：需要修改的优先级

| 优先级 | 修改项 | 影响 | 复杂度 |
|--------|--------|------|--------|
| P0 | _do_send_message 区分 msg_id=None | 修复主动推送 | 低 |
| P0 | 已知用户存储 | 主动推送前提 | 中 |
| P1 | msgId 缓存 | 延迟回复仍可用被动 | 中 |
| P1 | 被动回复限额 | 自动降级 | 中 |
| P2 | HTTP API 暴露 | 外部触发推送 | 中 |
| P2 | botpy msg_id=None 验证 | 确认 SDK 行为 | 低 |

---

---

## 7. 主动推送官方定义与频控约束（已验证官方文档）

来源：`POST /v2/users/{user_openid}/messages` 官方 API 文档（用户指定）。

### 7.1 被动 vs 主动的官方边界定义

官方文档**明确以 msg_id / event_id 的存在与否区分被动与主动消息**：

- **被动消息**：在请求体中携带 `msg_id`（来自事件 `d.id`，5 分钟内有效）或 `event_id`，
  对应官方错误码 `40034028 被动回复时间或次数超限`。
- **主动消息**：请求体**不携带 msg_id 也不携带 event_id**，直接向用户推送。

> 这与第 1 节 TS 参考项目的实现完全一致：`target.msgId` 有无 = 被动/主动的分界。
> 当前 Python 项目 `_do_send_message` 始终传 `msg_id`（空串）正是卡在这一点。

### 7.2 被动消息限额（官方）

| 维度 | 限制 |
|------|------|
| 有效时间 | **60 分钟**（文档原文"被动消息有效时间 60 分钟"） |
| 单消息回复次数 | **最多 4 次** |
| msg_seq | 与 msg_id 联合，相同 msg_id+msg_seq 重复发送会失败（需递增） |

> 对照 TS 项目：`reply-limiter.ts` 用 limit=4 / ttl=1h 对齐了官方 4 次/60min；
> `msgid-cache.ts` 的 c2c TTL=30min 比官方 60min 更保守（安全余量）。

### 7.3 主动消息频控（官方）— 当前项目完全缺失

> 项目范围限定：**仅考虑已认证 Bot**（企业认证 / 个人身份证认证）。
> 未认证 Bot 的 5 qps + 30 qpm 限制不在评估范围内。

**已认证 Bot 主动消息频控**：

| 维度 | 限制 |
|------|------|
| Bot 维度（已认证） | **10 qps** |
| 单关系维度（接收方） | **20 qpm**，每个好友 **1 天最多 1000 条** |
| 接口总频控 | 100 QPS（含主动+被动所有类型） |

对应错误码：
- `40034100` 主动消息发送超过频控限制
- `40034105` 主动消息发送失败，无权限

**结论**：已认证 Bot 频控较宽松（10 qps），但**单接收方 20 qpm / 1000 条每天**仍需保护——
批量广播同一用户、或对长好友列表广播时仍可能触发 `40034100`。建议新增轻量级限速器
（按接收方维度 20 qpm 滑动窗口），被动回复因有 4 次/60min 上限，通常无需额外限速。

### 7.4 互动召回消息（is_wakeup）— 主动推送的子能力

官方定义：用户主动与机器人对话后，机器人在未来 **30 天内**可下发互动召回消息，
消息类型权限与机器人一致，每周期 1 条，共 4 个周期：

| 周期 | 时间窗 |
|------|--------|
| 1 | 当天 |
| 2 | 1-3 天 |
| 3 | 3-7 天 |
| 4 | 7-30 天 |

发送时在请求体用 `is_wakeup: true` 声明（与 msg_id/event_id 互斥）。
错误码 `40034122 召回消息已达区间上限`、`40034123 不支持召回消息`。

> 这是"主动推送"合规化的关键路径：先让用户对话（记录 openid），
> 后续通过 is_wakeup 在合规周期内召回，避免被频控告警。

### 7.5 主动推送的关键约束（当前项目需补）

1. **必须先有好友关系**：错误码 `40054004 无好友关系` — C2C 主动推送前用户必须是机器人好友。
2. **用户可拒收**：`40054013 用户拒收消息` — 需做失败降级。
3. **频控是硬约束**：未认证 30/qpm，批量推送必须限速 + 退避。
4. **被动回复时间/次数**：`40034028` 被动超限 → 自动降级为主动（TI 项目 reply-limiter 已覆盖）。
5. **msg_seq 必须递增**：同一 msg_id 二次回复需 msg_seq=2,3...（原结论「当前项目未处理，潜在 bug」已过时：现由 `qq_channel.py::QQChannelListener._ReplyBudgetTracker.next_seq()` 分配，见 `_do_send_response()` / `_next_media_seq()`）。

### 7.6 对修改方案的影响（已认证 Bot 视角）

在原分析报告（第 3、6 节）的基础上，**主动推送落地还需补**：

| 优先级 | 新增项 | 说明 |
|--------|--------|------|
| P0 | 接收方维度限速器 | 单接收方 20 qpm / 1000 条每天，触发 40034100 时退避 |
| P0 | 好友关系/拒收降级 | 40054004 无好友关系 / 40054013 用户拒收，优雅处理 |
| P1 | is_wakeup 召回能力 | 合规主动推送路径（30 天内 4 周期各 1 条） |
| P1 | msg_seq 递增管理 | 被动多回复 + 主动去重（40054005 消息被去重） |
| P2 | Bot 维度 10 qps 全局限速 | 轻量令牌桶（已认证 Bot 通常不瓶颈，可后置） |

> 现状（2026-10-17 核对）：本表 P1 的 msg_seq 递增管理已落地
> （`src/crescent/channels/qq/qq_channel.py::QQChannelListener._ReplyBudgetTracker`，由 `_do_send_response()` 与 `_next_media_seq()` 共用）；
> P0 的接收方限速器与好友关系/拒收降级、P1 的 `is_wakeup` 召回、P2 的 Bot 维度全局限速均未落地。

---

## 6. 文件/富媒体发送实现对比

### 6.1 官方 API v2 富媒体上传机制（平台层）

QQ 开放平台富媒体发送采用**两步走**模式：

```
步骤 1: 上传媒体 → 获取 file_info
  POST /v2/users/{openid}/files          (C2C 单聊)
  POST /v2/groups/{group_openid}/files   (群聊)

  请求体（两种上传方式，二选一）:
  方式 A — URL 上传（平台下载转存）:
  {
    "file_type": 1,          // 1 图片(png/jpg) 2 视频(mp4) 3 语音(silk) 4 文件
    "url": "https://...",    // 公网可访问 URL，平台自动下载转存
    "srv_send_msg": false    // false=仅上传返回 file_info; true=直接发送(占主动消息频次)
  }

  方式 B — 分片上传合并（本地文件推荐，无需公网 URL）:
   ① 调 upload_prepare → 返回 upload_id、block_size、各分片预签名 URL
   ② 按 block_size 切片，逐片 HTTP PUT 到对应预签名 URL
   ③ 每片 PUT 成功后调 upload_part_finish 通知服务端
   ④ 全部分片完成，携带 upload_id 调本接口（files）完成合并 → 返回 file_info
  {
    "file_type": 2,
    "upload_id": "upload_xxx", // 来自 upload_prepare
    "file_name": "video.mp4",
    "srv_send_msg": false
  }

  返回: { file_uuid, file_info, ttl }
  （file_info 为不透明字符串，原样透传给消息接口的 media.file_info）

步骤 2: 发送富媒体消息
  POST /v2/users/{openid}/messages
  { "msg_type": 7, "media": { "file_info": "<步骤1返回>" }, "msg_id": "..." }
```

关键点（已按官方文档核实，纠正此前 base64 假设）:
- 官方上传接口**不支持 `file_data` base64 直传**；本地文件唯一路径是**分片上传**（方式 B）。
- `url` 方式要求资源有**公网可访问 URL**——本地文件若无公网地址不可用此方式。
- `srv_send_msg=true` 可跳过步骤 2 直接发送，但**占用主动消息频次**且无法携带 msg_id（不能作为被动回复），故被动回复仍应走两步。
- file_info 有 TTL（到期失效，0 表示长期有效），上传后应立即发送，勿缓存复用。
- 单聊/群聊的上传接口**相互隔离**，file_info 不能跨场景使用。

### 6.2 TS 参考项目的实现（四层架构）

**层 1 — 统一入口 `outbound/media-send.ts`:**
- 路径安全校验（白名单目录 + 符号链接解析 + 路径穿越防护）
- 类型推断三级优先：显式 mediaKind > MIME 提示 > 扩展名
- 路由分发：image / voice / video / file
- 语音发送失败自动 fallback 为文件发送

**层 2 — SDK 调用 `gateway/qqbot-gateway.ts`:**
```typescript
// 三种媒体源全部支持
bot.sendMedia({ target, fileType, url: "https://..." })        // URL 直传
bot.sendMedia({ target, fileType, localPath: "/path/file" })   // 本地路径 → base64
bot.sendMedia({ target, fileType, fileData: "<base64>" })      // base64 直传
```
- MediaFileType: IMAGE / VIDEO / VOICE / FILE
- 超时保护: 文本 30s / 媒体 300s（环境变量可覆盖）
- `urlDirectUpload` 配置: 公网 URL 先直传平台，失败后自动下载本地再 base64 上传

**层 3 — 本地文件路由 `outbound/local-file-router.ts`:**
- 路径规范化: file:// 前缀剥离、~ 展开、URL decode、Windows 盘符
- 扩展名 → MediaKind 映射（image/voice/video/file 各自的扩展名集合）
- 动态白名单: agent workspace + media/outbound 目录 + 临时目录

**层 4 — 远程媒体下载 `adapter/media.ts`:**
- SSRF 防护: DNS 解析后检测私有 IP（10.x / 172.16-31.x / 192.168.x / 127.x / 169.254.x / 组播）
- HTTPS only、大小限制（默认 500MB）、超时（默认 120s）
- 下载到本地缓存目录后再上传

### 6.3 当前 Python 项目的差距

| 能力 | TS 参考项目 | 当前 Python 项目 |
|------|------------|-----------------|
| 频道/频道私信发图 | SDK sendMedia | ✅ file_image 本地直传（png/jpg） |
| C2C/群 发图 | SDK sendMedia | ❌ 返回 UNSUPPORTED_CHANNEL |
| 视频/语音/文件 | 全部支持 + 语音降级 | ❌ 仅图片 |
| 本地文件（C2C/群） | 分片上传（upload_prepare/part_finish） | ❌ 当前返回 UNSUPPORTED_CHANNEL |
| URL 媒体 | 直传 + 下载 fallback | ❌ 不支持 |
| 路径安全 | 白名单 + 符号链接 + SSRF | 无校验 |
| 主动推媒体 | msgId 有无区分 | 不支持 |

> 现状修正（2026-10-17）：上表 QQ 侧「❌」已过时——C2C/群发图与本地文件发送已随 §6.5 分片上传落地
> （`qq_channel.py::QQChannelListener._do_send_file()` → `_upload_qq_media()` / `_send_qq_media_message()`），
> `file_capabilities()` 已声明四类型，主动推媒体亦经 `msg_id=None` 成立；路径安全由
> `src/crescent/capability/tool/builtins/send_file_tool.py::SendFileTool.execute()` 的 `ctx.resolve_safe_path()`
> 沙盒校验覆盖（非 TS 的符号链接/SSRF 白名单）。仍未落地的是主动侧频控限速（§7.3/§7.6）。

**关键误解澄清（已二次核实，修订前版）**: 前版称"官方支持 `file_data` base64 直传、无需公网网关"经核对
**有误**。官方 C2C/群上传接口**只支持 URL 上传或分片上传**，**无 `file_data` 字段**。本地文件（无公网 URL）
必须走**分片上传**（upload_prepare + upload_part_finish）。botpy 的 `post_c2c_file`/`post_group_file`
仅封装了 URL 方式，因此本地文件仍需绕过 SDK 直接调用分片上传 HTTP 接口。这与 WeChat 的
"先上传到平台 CDN、再引用发送"本质同构——只是 QQ 用的是自有分片协议而非 iLink CDN。

### 6.4 botpy SDK 的富媒体能力（已验证源码）

```python
# botpy/api.py — 签名只有 url，无 file_data
async def post_c2c_file(self, openid, file_type, url, srv_send_msg=False) -> Media:
    payload = locals()  # 只收集签名内参数 → 无法携带 file_data/file_name
    payload.pop("self", None)
    route = Route("POST", "/v2/users/{openid}/files", openid=openid)
    return await self._http.request(route, json=payload)

# 消息发送 — 支持 media 参数和 msg_seq
async def post_c2c_message(self, openid, msg_type=0, content=None, media=None,
                           msg_id=None, msg_seq=1, ...) -> Message
# msg_type: 0 文本 / 7 富媒体
# msg_seq: 与 msg_id 联合使用，相同 msg_id+msg_seq 重复发送会失败（即同一消息多次回复需递增 msg_seq）
```

botpy 直接可用的链路（仅 URL 方式）：
1. `api.post_c2c_file(openid, file_type=1, url="公网URL")` → 返回 Media（file_info）
2. `api.post_c2c_message(openid, msg_type=7, media=media, msg_id=...)` → 发送

> 注意：botpy 仅封装 URL 上传（`post_c2c_file`/`post_group_file` 签名只有 `url`，无 `file_data`、无
> `upload_id`）。本地文件必须绕过这两个封装，直接对分片上传接口走 `upload_prepare → PUT 分片 →
> upload_part_finish → files(合并)`（见 6.5 方案 A）。`_http.request(Route(...), json=...)` 复用
> botpy 已有鉴权头，无需重新实现鉴权。

### 6.5 文件发送修改方案（基于分片上传，已纠正 base64 假设）

**核心思路**: 不依赖 botpy 的 `post_c2c_file`（仅 URL），直接复用 botpy 的
`self._client.api._http.request(Route(...), json=...)`（含鉴权头）走**分片上传**拿到 file_info，
再用 `post_c2c_message`/`post_group_message` 以 `msg_type=7` 引用发送。这与 WeChat "先上传 CDN 再引用"
本质同构，只是 QQ 用自有分片协议。

**新增模块级常量（仿 WeChat 的 `_UPLOAD_MEDIA_TYPE_MAP`）**：
```python
_QQ_FILE_TYPE_MAP = {
    OutboundMediaType.IMAGE: 1,   # png/jpg
    OutboundMediaType.VIDEO: 2,   # mp4
    OutboundMediaType.AUDIO: 3,   # silk
    OutboundMediaType.FILE:  4,   # 任意文件
}
```

**新增私有方法（全部在 qq_channel.py 内部，不改任何上层签名）**：
```python
async def _upload_qq_media(self, scene, target_id, file_type, data, filename):
    """分片上传本地字节到 QQ 平台，返回 file_info（两步走之步骤 1）。"""
    # ① upload_prepare → upload_id, block_size, 各分片预签名 URL（六字段全必填）
    prepare = await self._client.api._http.request(
        Route("POST", "/v2/users/{openid}/upload_prepare", openid=target_id)
        if scene == "c2c" else
        Route("POST", "/v2/groups/{group_openid}/upload_prepare", group_openid=target_id),
        json={
            "file_type": file_type,
            "file_size": str(len(data)),
            "file_name": filename,
            "md5": hashlib.md5(data).hexdigest(),
            "sha1": hashlib.sha1(data).hexdigest(),
            "md5_10m": hashlib.md5(data[:10002432]).hexdigest(),
        },
    )
    # ② 逐片 HTTP PUT 到 presigned_url（用 _http 会话）；按 index 排序后累计偏移取片
    # ③ 每片 PUT 成功后 upload_part_finish（携带 part_index / block_size / 分片 md5）
    # ④ 携带 upload_id 调 files 接口完成合并 → 返回 file_info
    finalize = await self._client.api._http.request(
        Route("POST", "/v2/users/{openid}/files", openid=target_id)
        if scene == "c2c" else
        Route("POST", "/v2/groups/{group_openid}/files", group_openid=target_id),
        json={"file_type": file_type, "upload_id": prepare["upload_id"],
              "file_name": filename, "srv_send_msg": False},
    )
    return finalize["file_info"]

async def _send_qq_media_message(self, scene, target_id, file_info, msg_id, msg_seq=1):
    """两步走之步骤 2：以 msg_type=7 引用 file_info 发送。"""
    media = {"file_info": file_info}
    if scene == "c2c":
        await self._client.api.post_c2c_message(
            openid=target_id, msg_type=7, media=media,
            msg_id=msg_id or None, msg_seq=msg_seq)
    else:  # group
        await self._client.api.post_group_message(
            group_openid=target_id, msg_type=7, media=media,
            msg_id=msg_id or None, msg_seq=msg_seq)
```

> **子接口字段（2026-09-17 已对沙箱实测核实，以此为准）**：
> - `upload_prepare` 六个字段**全部必填**：`file_type`、`file_size`（字符串）、`file_name`、
>   `md5`（整文件）、`sha1`（整文件）、`md5_10m`（前 10002432 字节）。缺任一返回
>   `40093006 请求参数错误`。
> - 响应 `parts[]` 字段为 `index` / `presigned_url` / `block_size`，**`index` 实测从 1 开始**
>   （官方文档写"从 0 开始"，与线上不符）；每片 `block_size` 是该片实际大小，故取片须按
>   index 排序后累计偏移，不能用 `index * block_size` 算起点（会把首片切成空数据）。
> - `upload_part_finish` 字段为 `upload_id` / `part_index` / `block_size` / `md5`（**分片 MD5**，
>   非 COS 响应的 crc64）；传 `part_number` / `crc64` 会返回 `850012` 内部错误。
> - 无 `complete_upload` 步骤，`upload_part_finish` 后直接调 `files` 携带 `upload_id` 合并。
> - `file_type=4`（任意文件）实测可用（botpy docstring 的"暂不开放"已过时）；
>   但其合并响应不含 `raw_url`，仅 `file_info` + `ttl`（实测 86400 秒）。
> - 沙箱环境（`sandbox.api.sgroup.qq.com`）支持分片上传全流程。

**方案 B（仅 URL 上传，不推荐）**: 仅能发公网 URL 媒体，本地文件无法发送，功能不完整。

### 6.6 文件发送修改优先级

| 优先级 | 修改项 | 说明 |
|--------|--------|------|
| P0 | file_capabilities 扩展为 4 类型 | 对齐微信能力声明，工具预检可用 |
| P0 | _do_send_file 增加 C2C/群分片上传路径 | 绕过 botpy URL 限制，本地文件可发 |
| P1 | msg_seq 递增支持 | 同一 msg_id 多次回复（原「当前未用」已过时：现由 `_ReplyBudgetTracker` 分配） |
| P1 | media_type → file_type 映射 | IMAGE/VIDEO/AUDIO/FILE → 1/2/3/4（`_QQ_FILE_TYPE_MAP`） |
| P1 | 格式约束校验 | 图片 png/jpg、视频 mp4、语音 silk；其余走 file_type=4 |
| P2 | srv_send_msg=true 快捷主动发送 | 纯主动文件推送可一步完成（占主动频次） |
| P2 | URL 媒体直传 + 下载 fallback | 对齐 TS 项目 urlDirectUpload |
| P2 | 路径安全白名单 | 防路径穿越 |
| P3 | 语音 SILK 转码 | QQ 语音要求 silk |

### 6.7 注意事项

1. **srv_send_msg 必须为 false**: 用 true 会占用主动消息频次且无法携带 msg_id（不能作为被动回复），应始终先上传再用消息接口发送。
2. **TTL 管理**: file_info 有有效期，上传后应立即发送，不要缓存复用。
3. **msg_seq**: botpy 默认 msg_seq=1，同一条用户消息回复第二次时必须递增（msg_seq=2,3...），否则报错。原结论「当前项目未处理，是潜在 bug」已过时：现由 `qq_channel.py::QQChannelListener._ReplyBudgetTracker.next_seq()` 统一分配（文本分段与媒体消息共用，见 `_do_send_response()` / `_next_media_seq()`）。
4. **file_type=4（文件）**: 官方文档已列出，是任意二进制文件的逃生通道（图片/视频/语音有格式硬约束时统一降级为 file）。botpy 注释"暂不开放"可能已过时，沙箱验证即可确认。
5. **频道场景不受影响**: 频道/频道私信继续走 file_image 本地直传（API 不同体系）。

---

## 8. QQ 如何对齐微信"任意文件"能力（且不改动上层抽象）

> 问题：项目同时有 QQ 与微信双渠道；微信已支持传任意文件。分析 QQ 该如何实现同样能力，
> **且不要改动上层抽象方法定义**。

> **状态（2026-08-23 已实现）**：已在 `src/crescent/channels/qq/qq_channel.py` 落地——
> `file_capabilities()` 扩为 4 类型；`send_file()` 场景化预检（频道系仅 png/jpg，C2C/群 4 类型+格式约束）；
> `_do_send_file()` 为 C2C/群新增分片上传分支；新增模块级 `_QQ_FILE_TYPE_MAP` 与私有协程
> `_upload_qq_media`（upload_prepare → PUT 分片 → upload_part_finish → files 合并）/ `_send_qq_media_message`
> （msg_type=7 + media.file_info）。上层抽象签名未改动。`tests/test_send_file.py` 已同步更新并全绿。
>
> **2026-10-17 复核**：上述结论仍与源码一致（`_do_send_file()` / `_upload_qq_media()` / `_send_qq_media_message()`
> 均在位，`file_capabilities()` 仍声明四类型）；本文其余方案项（§3.2/§3.3/§3.4/§3.5、§7.3/§7.6）的状态见文首
> 「实施状态（2026-10-17 核对）」。该节原样保留，未作改写。

### 8.1 目标与硬约束

- **目标**：QQ 渠道像微信一样支持传输任意文件（图片/视频/语音/文件），覆盖 **C2C 单聊与群聊**场景。
- **硬约束（用户明确）**：不得改动上层抽象方法定义。即以下契约**全部保持不变**：
  - `ChannelListener.send_message` / `send_file(spec, target)` / `file_capabilities()`
  - `ChannelService.send_file` 的统一路由逻辑
  - 渠道无关模型 `FileSpec` / `FileTarget` / `SendFileResult` / `FileCapabilities` / `OutboundMediaType`

### 8.2 微信现状（参照系）

微信 `wechat_channel.py` 的做法（已读）：
- `file_capabilities()` 返回 4 类型 + `max_bytes=100MB`；
- `send_file()` 读 `spec.path.read_bytes()` → 4 步 iLink CDN 上传 → 按 `spec.media_type` 构造
  `MessageItem`（IMAGE/VIDEO/VOICE/FILE）→ `_api_client.send_message()`；
- 关键映射表 `_UPLOAD_MEDIA_TYPE_MAP`（`OutboundMediaType` → 平台私有 `UploadMediaType`）
  **放在微信频道模块内部**；
- 全程**未触碰任何上层签名**——这正是 QQ 要复刻的模式。

### 8.3 QQ 现状与差距（含纠正）

- **现状（历史；2026-10-17 核对：已过时，见上方 §8 状态块）**：`file_capabilities()` 只声明 `IMAGE`；`_do_send_file()` 仅 guild/DM 走 `file_image` 本地直传，
  C2C/群直接返回 `UNSUPPORTED_CHANNEL`，注释称"需公网网关（未启用）"。
- **纠正（前版误判，第 6 节已修订）**：官方 C2C/群上传**无 `file_data` base64**，本地文件唯一路径是
  **分片上传**（`upload_prepare` → PUT 分片 → `upload_part_finish` → `files` 合并）。
  所以"对齐微信"的落点不是 base64，而是「先上传到平台、拿到 handle、再引用发送」这一**共性结构**。

### 8.4 QQ 实现方案（全部收敛在 qq_channel.py 内部）

1. **`file_capabilities()`**：照搬微信写法，声明 4 类型 + `max_bytes`（QQ 软限：图 20MB /
   视频 30MB / 语音 20MB / 文件 200MB；可统一取最严上限或按类型分别声明）。**模型字段不变**。
2. **`send_file()`**：签名不变。放宽类型/格式预检（移除"仅 IMAGE"与"仅 png/jpg"硬拒），保留
   client/loop 就绪检查，仍经 `run_coroutine_threadsafe` 路由到 `_do_send_file`——与现有结构同构。
3. **`_do_send_file()`**：guild/DM 维持 `file_image` 直传；**C2C/群新增分支**调用
   `_upload_qq_media` + `_send_qq_media_message`（第 6.5 已给伪代码）。
   从 `target.metadata` 读取 `qq_msg_type` / `qq_msg_id` / `platform_sender_id`，与原逻辑一致，**无需新字段**。
4. **新增**：模块级 `_QQ_FILE_TYPE_MAP`（仿微信 `_UPLOAD_MEDIA_TYPE_MAP`）+ 两个私有协程
   `_upload_qq_media` / `_send_qq_media_message`。

### 8.5 为什么不需要改上层抽象（显式对照）

| 上层契约 | 是否改动 | 说明 |
|----------|----------|------|
| `ChannelListener.send_file(spec, target)` | **否** | QQ 内部实现增强，签名/调用方不变 |
| `ChannelListener.file_capabilities()` | **否** | 仅返回值内容扩展（4 类型），签名不变 |
| `ChannelListener.send_message` | **否** | 文本路径不受影响 |
| `ChannelService.send_file` 路由 | **否** | 仍按 `channel_type` 分发到各 listener |
| `FileSpec/FileTarget/SendFileResult/FileCapabilities/OutboundMediaType` | **否** | 渠道无关模型不动 |

所有 QQ 专属知识（分片协议、file_type 映射、场景路由）都收敛在 `qq_channel.py` 内，与微信把
iLink 细节收敛在 `wechat_channel.py` 内完全一致——这正是这两层抽象预留的扩展点。

### 8.6 格式与频控注意

- **格式硬约束**：QQ 图片仅 png/jpg、视频仅 mp4、语音仅 silk；不满足时降级为 `file_type=4`（文件）发送，
  或在 `send_file` 预检阶段返回 `UNSUPPORTED_TYPE` + `fallback_hint`（对齐微信的降级表达）。
- **频控**：文件上传接口 50 QPS；消息发送仍受第 7.3 节"单接收方 20 qpm / 1000 条每天"约束——
  即第 7.6 节的**接收方维度限速器要覆盖"发文件消息"这一步**，否则批量广播文件同样触发 `40034100`。
- **`srv_send_msg=true`**：仅适合纯主动文件推送（占主动频次、不能带 msg_id）；被动回复务必两步法。

### 8.7 落地优先级（相对第 6.6 节）

- 先改 `file_capabilities` + `_do_send_file` 的 C2C/群分支（P0），让"能发"成立；
- 再补 `_QQ_FILE_TYPE_MAP` 与格式校验（P1）；
- 最后接频控限速器与 URL/语音转码（P2/P3）。
- **待确认**：分片子接口确切字段、`file_type=4` 在沙箱可用性、botpy `Route` 占位符命名
  （现有 `post_c2c_file` 用 `{openid}`，官方文档路径写 `{user_openid}`，直接调 `_http.request` 时以
  botpy 实际约定为准）。
