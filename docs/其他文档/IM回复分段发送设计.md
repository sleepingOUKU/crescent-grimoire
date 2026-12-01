# IM 回复分段发送设计

> **实施状态（2026-10-17 核对）**：已实施。
> 核心分段投递链路全量落地：`src/crescent/channels/reply_split.py::split_reply()` 与 `send_reply_segmented()`（实现比方案多出 `budget` 配额参数与 `_balance_segments()` 均长重排），两个渠道在各自 `send_message` 内接入（`src/crescent/channels/wechat/wechat_channel.py::WechatChannelListener.send_message()` → `_send_one_text()`；`src/crescent/channels/qq/qq_channel.py::QQChannelListener._do_send_response()` → `_do_send_one_text()`）。
> 配置链路与方案一致：`config/global_config.yaml` 顶层 `reply_splitting` 段 + `src/crescent/core/config_manager.py::ConfigManager.get_reply_splitting_config()` 三级字段级合并；扁平渠道覆盖键已在 `src/crescent/channels/wechat/config_schema.json` 与 `src/crescent/channels/qq/config_schema.json` 暴露（QQ 另有 `reply_splitting_split_active` 与 `max_segments: 3` 示例）。
> QQ 配额侧的前置依赖也已补齐：`src/crescent/channels/qq/qq_channel.py::_ReplyBudgetTracker`（`MAX_REPLIES = 4`、`WINDOW_SECONDS = 3600`）由文本分段与媒体共用（`_next_media_seq()`），存量媒体 `msg_seq=1` 硬编码与 `fallback_hint` 的「5 分钟」口径均已修正为 60 分钟。
> 与当年方案的三处偏差：§3.3 的「配置热更新当场 `re.compile` 校验」未做，改为发送时由 `reply_split._compile_pattern()` 惰性回退内置正则；§6 的 persona 写作风格约束未添加（`data/personas/persona-default.md` 无相应条目）；Web 端按 §5 保持不分段（`src/crescent/web/static/js/chat.js` 未见切分逻辑）。
> 测试按 §8 补齐：`tests/test_reply_split.py`（切分 / 门控 / 降级 / 三级合并 / 两渠道 listener）与 `tests/test_config_api.py::test_update_config_reply_splitting`。
> 遗留项统一登记在 [遗留问题清单](../审查与方案/遗留问题清单.md)。
> 关联文档：`docs/其他文档/qq-bot-proactive-analysis.md`（QQ 官方频控约束）、`docs/其他文档/IM渠道文件发送设计.md`（send_file 三层分工）

## 0. 背景与目标

微信/QQ 的聊天节奏是"一条条冒出来"。机器人把回复整篇甩出在手机上极像复制粘贴，
出戏感强。本方案将助手回复按**句末标点**切成多条消息依次投递，模拟"边想边敲字"的拟人节奏。

分段触发符号（官方正则默认）：`。` `？` `！` `~` `…` 共 5 类；
逗号、顿号**不触发**分段。

**核心原则：分段是纯投递层行为。**

- 消息持久化（`session_messages.jsonl`）始终保存**完整的一条** assistant 消息；
- LLM 上下文组装、Web 端渲染、历史回放全部不受影响；
- 分段只发生在"渠道 `send_message` 调用平台 API"这一环。

## 1. 现状链路（已核实）

所有 IM 出站最终汇聚到 `ChannelListener.send_message(ChannelResponse)`：

```
同步回复:  ChannelService._on_inbound → SessionManager.process_input
           → _save_response（完整回复落盘）→ _deliver → listener.send_message
异步回投:  TASK_COMPLETED → ChannelService._on_task_completed → _deliver
           NotificationManager.notify → send_to_channel（定时/主动推送）
Web:       HTTP 直接返回 + WS 广播 process_result（不走 send_message）
```

关键事实：

1. `_save_response`（`routing/parts/message_store.py`）在 `process_input` 返回前落盘，
   分段放在投递层 → 存储天然保持完整；
2. Web 不走 `send_message` → 分段逻辑放渠道层天然不波及 Web；
3. 微信已有"一次回复发两条"先例（send_file 的 caption 补发复用同一 `context_token`）。

## 2. 分段算法

### 2.1 新增文件 `src/crescent/channels/reply_split.py`

渠道无关纯函数模块，两个渠道共用：

```python
DEFAULT_PATTERN = r".*?[。？！~…]+|.+$"

def split_reply(text: str, cfg: ReplySplitConfig, budget: int | None = None) -> list[str]: ...
```

实现要点：

| 步骤 | 规则 |
|------|------|
| 1. 正则切分 | `re.findall(pattern, text, re.DOTALL)`，pattern 编译结果按字符串缓存（`lru_cache`） |
| 2. 清理 | 每段 `strip()`，丢弃空段 |
| 3. 段数上限 | `len > cfg.max_segments` 时，按**字符长度均匀重排**到 ≤cap 段（`_balance_segments`），避免"最后一段超长" |
| 4. 短段保留 | **不做**最小长度合并 —— 「嗯……」「那个~」单独成段是产品需求（呼吸感） |
| 5. 不分段条件 | 全文过短（< `cfg.min_split_chars`）、全文过长（≥ `cfg.max_split_chars`，见 §2.4）、切出 ≤ 1 段、含代码块围栏（见下） |

### 2.2 边界保护（LLM 输出含 Markdown）

官方正则假设纯聊天文本，对 LLM 输出需防御：

| 场景 | 策略 |
|------|------|
| 代码块 ``` 围栏内出现中文标点 | **一期：内容含 ``` 时整条不分段**；二期可选"围栏区间外切分" |
| 系统类短文本 | 仅 `response_type ∈ {"chat", "task_result"}` 参与分段；`notification` / `intervention_ack` / `error` 跳过 |
| 半角 `?` `!` `.` | 官方正则不触发，保持默认；正则可配置，用户可自行扩展 |

### 2.3 长度窗口：太短太长都不切

分段只发生在 `min_split_chars ≤ len(text) < max_split_chars` 的窗口内：

| 配置 | 默认 | 语义 |
|------|------|------|
| `min_split_chars` | 30 | 全文低于该字符数 → 整条发出（短回复整条更自然） |
| `max_split_chars` | 200 | 全文**达到**该字符数 → 整条发出；`0` = 不设上限 |

上限的理由：超过 200 字的回复通常是**解释性长文**（方案说明、步骤讲解、代码讲解），
原文自带分点/分段结构，切成 4 条 IM 消息反而割裂阅读顺序，也会挤占 QQ 被动回复配额。
判断只看全文长度，不看内容结构——保持纯函数、零额外 LLM 调用；需要"长文也切"时把
`max_split_chars` 设为 `0` 即可关闭上限。

### 2.4 降级铁律
分段失败永远降级为"不分段"，不丢内容：

- 正则非法 / 切分抛异常 → 记 warning，整条发送；
- 分段发送中途某段失败 → 剩余所有段合并为一条补发。

## 3. 配置设计：全局默认 + 渠道覆盖

### 3.1 配置结构

**全局段**（`global_config.yaml` 新增顶层键，存共享语义）：

```json
"reply_splitting": {
    "enabled": true,
    "pattern": ".*?[。？！~…]+|.+$",
    "max_segments": 4,
    "min_split_chars": 30,
    "max_split_chars": 200,
    "interval_per_char_ms": 40,
    "interval_max_ms": 2000
}
```

**渠道段**（`listeners.{channel}.config` 下的扁平覆盖键，只写要覆盖的字段）：

> 实施说明：前端配置表单（`web/static/js/channels.js` `renderSchemaForm`）
> 仅支持扁平 boolean/integer/string 字段，不支持嵌套对象，因此渠道覆盖采用
> `reply_splitting_` 前缀的扁平键而非嵌套字典。

```json
"listeners": {
    "qq": {
        "config": {
            "reply_splitting_max_segments": 3
        }
    }
}
```

可用覆盖键：`reply_splitting_enabled` / `reply_splitting_pattern` /
`reply_splitting_max_segments` / `reply_splitting_min_split_chars` /
`reply_splitting_max_split_chars` /
`reply_splitting_interval_per_char_ms` / `reply_splitting_interval_max_ms` /
`reply_splitting_split_active`（仅 QQ）。
值为 `null`/空串视为未覆盖，继承全局段。

合并语义：**字段级合并**，`渠道覆盖键 > 全局段字段 > 代码内置默认值`。
渠道只想改一个参数时不必把正则抄一遍。

### 3.2 ConfigManager 专用 getter

按项目配置规范（专用 getter + 三级回退），在 `ConfigManager` 新增：

```python
def get_reply_splitting_config(self, channel_type: str) -> dict:
    """三级合并：内置默认 → reply_splitting 全局段 → listeners.{channel}.config 扁平覆盖键"""
```

两个渠道只调用这一行，不各自解析配置。新渠道接入零成本复用。

### 3.3 正则热更新校验

配置走 `PUT /api/config` → `update_channel_config` 热更新链路时，当场 `re.compile`
校验；非法正则记 warning 并回退内置官方正则，绝不让配置错误阻断消息发送。

### 3.4 前端表单

将覆盖项扁平字段加入 `src/crescent/channels/wechat/config_schema.json` 与 `src/crescent/channels/qq/config_schema.json`
（前端按 schema 自动渲染）；全局默认正则改配置文件/通用设置页即可，不在渠道表单重复。

## 4. 渠道适配

### 4.1 微信（无平台配额约束）

改动 `channels/wechat/wechat_channel.py`：

1. 将现有 `send_message` 中的单条发送逻辑抽为
   `_send_one_text(content: str, target_user_id: str, context_token: str | None)`；
2. `send_message` 主体改为：读配置 → `split_reply` → 逐段 `_send_one_text`，
   段间 `asyncio.sleep(_segment_interval_seconds(segment, cfg))` 模拟打字节奏；
3. 每段复用同一 `context_token`（caption 补发已验证可行）；
4. 每段 `client_id` 独立生成（沿用 `crescent-{secrets.token_hex(8)}`）。

> **段间停顿**：间隔与已发送段字数成正比（字数 × `interval_per_char_ms`），
> 并乘 [0.75, 1.25] 随机抖动；基准达到 `interval_max_ms`（默认 2000=2s）时
> 回退为 `[1s, interval_max_ms]` 内随机，避免长段间停顿过久出戏。

### 4.2 QQ（受官方被动配额硬约束）

约束来源：`docs/其他文档/qq-bot-proactive-analysis.md` §7.2 / §7.5。

| 约束 | 内容 | 影响 |
|------|------|------|
| 被动次数 | 单 `msg_id` 最多回复 **4 次**（60 分钟有效，40034028） | 分段 N 条消耗 N 次配额 |
| `msg_seq` 递增 | 相同 `msg_id + msg_seq` 重复发送被拒 | **分段前置依赖**：当前文本路径未传 `msg_seq`（botpy 默认 1），第 2 段必失败 |
| 主动频控 | 单接收方 20 qpm / 1000 条每天（40034100），限速器未实现 | 配额不足时**不降级为主动**，只合并段 |

**关键耦合**：媒体消息（send_file 的 `msg_type=7`）与文本分段**共享同一份
`msg_id` 配额与 `msg_seq` 序列**。`_send_qq_media_message` 当前硬编码
`msg_seq=1`，必须一并改造。

改动 `channels/qq/qq_channel.py`：

#### (a) 统一出站序号分配器（前置依赖）

```python
class _ReplyBudgetTracker:
    """按 msg_id 跟踪被动回复次数并分配 msg_seq。

    - next_seq(msg_id) -> int | None  返回下一序号；配额耗尽返回 None
    - 惰性清理：条目附带首次使用时间戳，超过 60 分钟（官方窗口）自动淘汰
    """
    MAX_REPLIES = 4           # 实际常量名（方案稿原写 _MAX_REPLIES_PER_MSG_ID）
    WINDOW_SECONDS = 60 * 60  # 官方被动消息有效窗口 60 分钟
```

- 监听器实例级（`self._reply_budget = _ReplyBudgetTracker()`）；
- `_do_send_one_text`（文本）与 `_send_qq_media_message`（媒体）两条路径都从它取序号；
- 顺带修复存量问题：媒体 `msg_seq=1` 硬编码、同一用户消息二次回复失败。

#### (b) 预算感知分段

```
剩余配额 = 4 − 该 msg_id 已发送总数（文本段 + 媒体条）
实际段数 = min(cfg.max_segments, 剩余配额)
```

- 剩余配额 ≤ 1 → 不分段，整条发送；
- 无 `msg_id`（主动/定时推送）→ **一期默认不分段**（主动频控链路未落地，
  预留配置项 `split_active_messages`，默认 false）；
- 配额不足只"合并"，不"转主动"。

#### (c) 文本路径改造

- `_do_send_one_text`（分段入口 `_do_send_response`）改为接受单段内容 + `msg_seq` 参数；
- 分段发送循环整体打包为一个协程，经 `run_coroutine_threadsafe` 一次性调度到
  bot 线程（避免每段跨线程往返，节奏控制内聚）；
- 顺带对齐 `qq-bot-proactive-analysis.md` §3.1：被动带 `msg_id`，主动传 `None`
  而非空串（媒体路径已是 `msg_id or None`，文本路径补齐）。

#### (d) 小修正

- `_do_send_file` 的 `fallback_hint` 文案"5 分钟有效期"改为官方口径"60 分钟"。

### 4.3 QQ 与微信的配置差异示例

```
全局默认:  max_segments = 4, interval_per_char_ms = 40, interval_max_ms = 2000,
           pattern = 官方正则, min_split_chars = 30, max_split_chars = 200
QQ 覆盖:   max_segments = 3   （配额 4 次 − 预留 1 次给中间通知/追问）
微信覆盖:  无（无平台约束，直接用全局默认）
```

## 5. Web 前端：不分段，零改动

- Web 渲染介质是 Markdown + 流式卡片，长文本在桌面端整块呈现即可；
- 后端落盘为完整一条 → `/sessions/{id}/messages` 历史回放与 IM 实际多条投递
  不必一一对应，跨端一致性以存储为准；
- WS 广播（`process_result`）继续发完整内容。

> 备选（二期产品决策，不阻塞本方案）：若 Web 也要模拟分段节奏，可在
> `chat.js` 用同一正则切分 `process_result` 内容，按间隔依次追加气泡。
> 前后端正则语义一致（均为 `。？！~…` 字面字符，无 Unicode 类歧义）。

## 6. Prompt 侧配合（正交增益项）

分段机制成立的前提是模型输出确实用句末标点收尾。建议在
`data/personas/persona-default.md` 或系统提示中补一条写作风格约束：

> 多用短句，每句以 。？！~… 收尾；避免长段落；逗号不分段，想分段就多写短句。

零代码风险，与投递层分段同步落地效果最佳。

## 7. 落地顺序

| 步骤 | 内容 | 依赖 |
|------|------|------|
| 1 | `channels/reply_split.py`：`split_reply` 纯函数 + 配置解析 + 降级兜底 | 无 |
| 2 | `ConfigManager.get_reply_splitting_config` + `config/global_config*.yaml` 增段 | 1 |
| 3 | 微信：抽 `_send_one_text`，`send_message` 接入分段（无平台约束，先验证链路） | 1, 2 |
| 4 | QQ：`_ReplyBudgetTracker`（文本 + 媒体两路径接入，修存量 `msg_seq` bug） | 无 |
| 5 | QQ：`send_message` 接入预算感知分段 + 被动/主动 `msg_id` 区分 | 4 |
| 6 | 两个渠道 `config_schema.json` 补覆盖项字段 | 2 |
| 7 | 测试（见 §8） | 3, 4, 5 |
| 8 | （可选）persona 写作风格补充 | 无 |

## 8. 测试计划

### 8.1 新增 `tests/test_reply_split.py`（纯函数）

- 五类标点均触发切分（`。？！~…`）；逗号、顿号不触发；
- `……` 连写作为一个标点簇消耗、`~` 收尾单独成段；
- 空文本 / 纯空白 → 返回空或单条原文；
- 段数超 `max_segments` → 按字符长度均匀合并成 ≤cap 段（非尾部单段吞并）；
- 含 ``` 代码块 → 整条不切；
- 非法正则 → 回退默认正则，不抛异常；
- `notification` / `error` 类 response_type → 不切；
- 全文 < 30 字符 → 不切；
- 全文 ≥ `max_split_chars`（默认 200）→ 不切；199 字符仍切；`max_split_chars=0` 关闭上限。

### 8.2 渠道层测试（实际并入 `tests/test_reply_split.py`）

**微信**：

- mock `_api_client.send_message`：3 段回复 → 断言调用 3 次、`client_id` 各不相同、
  `context_token` 一致、内容拼接后等于原文；
- 中段发送失败 → 剩余段合并补发，总内容不丢。

**QQ**：

- `_ReplyBudgetTracker`：`next_seq` 递增 1→2→3→4，第 5 次返回 None；60 分钟过期清理；
- 分段发送 → `post_c2c_message` 调用次数 = 段数，`msg_seq` 严格递增；
- **同一 `msg_id` 先发媒体再发分段文本 → 序号连续递增且总次数 ≤ 4**（关键回归）；
- 剩余配额 = 1 → 只调 1 次 API，整条发送；
- 无 `msg_id` 主动场景 + `split_active_messages=false` → 整条发送；
- 分段降级：切分异常 → 整条发送不报错。

### 8.3 手工验证清单

- 微信实机：长回复分多条到达、节奏有间隔、短句（"嗯……"）单独成段；
- QQ 沙箱：连发 4 段后追问一条 → 第 5 次被动回复正确失败或自动整条合并；
- 配置热更新：改 `max_segments` 后无需重启即生效；写入非法正则 → 日志告警且回复正常发出。

## 9. 风险与已知边界

| 风险 | 说明 | 对策 |
|------|------|------|
| 分段期间新消息插入导致回复交错 | 同会话任务串行已覆盖大多数场景，快速短回复通常不切段 | 一期接受；二期可加"同用户出站串行队列" |
| QQ 媒体发送挤占文本配额 | 任务先 `send_file` 再回长文本时文本段数自动收缩 | 预算感知已覆盖；配额 ≤ 1 退化为单条 |
| 正则配置错误 | 热更新时校验 + 回退默认 | 见 §3.3 |
| 微信连续多条触发平台风控 | 实测上限未知；caption 补发先例证明 ≥ 2 条安全 | `max_segments` 默认保守（4）；可配置收紧 |
| 主动消息链路未落地 | QQ 主动分段依赖 known_users / 限速器（均未实现） | `split_active_messages` 默认 false，二期再开 |

## 10. 改动文件清单

| 类型 | 文件 |
|------|------|
| 新增 | `src/crescent/channels/reply_split.py` |
| 新增 | `tests/test_reply_split.py` |
| 修改 | `src/crescent/core/config_manager.py`（getter） |
| 修改 | `config/global_config.yaml`、`config/global_config.example.yaml`（新增顶层段） |
| 修改 | `src/crescent/channels/wechat/wechat_channel.py` |
| 修改 | `src/crescent/channels/qq/qq_channel.py` |
| 修改 | `src/crescent/channels/wechat/config_schema.json`、`src/crescent/channels/qq/config_schema.json` |
| 说明 | 渠道层 listener 测试实际落在 `tests/test_reply_split.py`（`tests/test_channels.py` / `test_send_file.py` 未扩展） |
| 可选 | `data/personas/persona-default.md`（写作风格） |
