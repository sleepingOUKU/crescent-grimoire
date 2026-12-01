"""IM 回复分段投递测试（纯函数 + 配置合并 + 微信/QQ 渠道层）。

覆盖（对应设计文档 docs/其他文档/IM回复分段发送设计.md §8）:
    - reply_split: split_reply 切分规则、门控条件、降级兜底；
      send_reply_segmented 分段发送、失败合并补发
    - ConfigManager.get_reply_splitting_config: 三级字段级合并（扁平渠道覆盖键）
    - 微信: send_message 分段调用、每段独立 client_id、中段失败合并补发
    - QQ: _ReplyBudgetTracker 配额/序号分配；_do_send_response 预算感知分段、
      msg_seq 严格递增、媒体与文本共享配额序号连续、主动消息默认不分段

参考:
    - 官方约束: docs/qq-bot-proactive-analysis.md §7.2/§7.5
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from crescent.channels.reply_split import (
    DEFAULT_PATTERN,
    ReplySplitConfig,
    _segment_interval_seconds,
    send_reply_segmented,
    split_reply,
)

# 足够长（≥30 字符）且含多个句末标点的测试文本 → 3 段
LONG_TEXT = "今天天气真不错，适合出去走走。晚上的安排我想好了。到时候再告诉你吧！"


def _cfg(**overrides) -> ReplySplitConfig:
    """零间隔分段配置（测试不等待段间停顿）。"""
    base = {"interval_per_char_ms": 0}
    base.update(overrides)
    return ReplySplitConfig.from_dict(base)


# ---------------------------------------------------------------------------
# split_reply 纯函数切分规则
# ---------------------------------------------------------------------------


class TestSplitReply:
    def test_splits_on_sentence_punctuation(self):
        """五类句末标点（。？！~…）触发切分；逗号/顿号不触发。"""
        segments = split_reply(LONG_TEXT, _cfg())
        assert segments == [
            "今天天气真不错，适合出去走走。",
            "晚上的安排我想好了。",
            "到时候再告诉你吧！",
        ]

    def test_all_five_punctuation_types(self):
        """五类标点均触发切分（放宽段数上限避免尾部合并）。"""
        text = (
            "第一句完整的话在这里哦。这是要问的第二个问题吗？"
            "然后大声地感叹一下！轻声收尾呀~最后用省略号慢慢地收尾……"
        )
        segments = split_reply(text, _cfg(max_segments=6))
        assert segments == [
            "第一句完整的话在这里哦。",
            "这是要问的第二个问题吗？",
            "然后大声地感叹一下！",
            "轻声收尾呀~",
            "最后用省略号慢慢地收尾……",
        ]

    def test_consecutive_ellipsis_one_segment(self):
        """`……` 连写视为一个分隔点（标点串整体匹配，不拆成两个 `…`）。"""
        text = "前面这一段的内容比较长比较长……后面这一段的内容也不短呀这样就应该分成了两段哦"
        segments = split_reply(text, _cfg())
        assert segments == [
            "前面这一段的内容比较长比较长……",
            "后面这一段的内容也不短呀这样就应该分成了两段哦",
        ]

    def test_comma_does_not_split(self):
        text = "虽然这句话已经很长了，逗号也很多、顿号也不少，但是完全没有句末标点哦"
        assert split_reply(text, _cfg()) == [text]

    def test_trailing_text_without_punctuation_kept(self):
        """`.+$` 兜底：末尾无标点的剩余文本归入收尾段（不丢内容）。"""
        text = "第一段比较长的话说完了。后面这一整段没有任何标点符号来收尾哦"
        segments = split_reply(text, _cfg())
        assert segments == ["第一段比较长的话说完了。", "后面这一整段没有任何标点符号来收尾哦"]
        # 收尾残段较长时随 `.+$` 独立成段；较短时并入前一短段（见五类标点用例）

    def test_empty_text(self):
        assert split_reply("", _cfg()) == []
        assert split_reply("   \n  ", _cfg()) == []

    def test_disabled_returns_whole(self):
        assert split_reply(LONG_TEXT, _cfg(enabled=False)) == [LONG_TEXT]

    def test_short_text_not_split(self):
        """全文 < 30 字符整条发送。"""
        text = "好的。没问题。收到啦。"
        assert len(text) < 30
        assert split_reply(text, _cfg()) == [text]

    def test_long_text_not_split(self):
        """全文 ≥ max_split_chars（默认 200）整条发送：长解释性文本切条割裂阅读。"""
        text = "这是一句足够长的话。" * 20  # 200 字符
        assert len(text) == 200
        assert split_reply(text, _cfg()) == [text]
        # 199 字符（差一个字符未达阈值）仍正常分段
        shorter = text[:198] + "。"
        assert len(shorter) == 199
        assert len(split_reply(shorter, _cfg())) > 1

    def test_max_split_chars_configurable(self):
        """max_split_chars 可配置：调小后长文本整条发出。"""
        text = "第一句话就写在这里哦。第二句话就写在这里哦。第三句话就写在这里哦。"
        assert len(text) >= 30
        assert len(split_reply(text, _cfg())) == 3
        assert split_reply(text, _cfg(max_split_chars=10)) == [text]
        # 0 = 不设上限：任意长文本都参与分段（受段数上限约束）
        long_text = "这是一句足够长的话。" * 20
        assert len(split_reply(long_text, _cfg(max_split_chars=0))) == 4

    def test_code_fence_not_split(self):
        text = "看这段代码哦。```python。print('hi')。```。后面还有话要说的呀。"
        assert split_reply(text, _cfg()) == [text]

    def test_max_segments_balanced(self):
        """超出上限时按字符长度均匀合并，而非把全部塞进最后一段。"""
        text = "第一句话哦。第二句话哦。第三句话哦。第四句话哦。第五句话哦。"
        segments = split_reply(text, _cfg(max_segments=3))
        assert len(segments) == 3
        assert segments == [
            "第一句话哦。第二句话哦。",
            "第三句话哦。",
            "第四句话哦。第五句话哦。",
        ]

    def test_budget_limits_segments(self):
        """budget（QQ 剩余配额）与 max_segments 取小；超出按长度均匀合并。"""
        segments = split_reply(LONG_TEXT, _cfg(max_segments=4), budget=2)
        assert len(segments) == 2
        assert segments[1] == "晚上的安排我想好了。到时候再告诉你吧！"

    def test_budget_below_two_no_split(self):
        """配额 < 2 时保留唯一机会整条发送。"""
        assert split_reply(LONG_TEXT, _cfg(), budget=1) == [LONG_TEXT]
        assert split_reply(LONG_TEXT, _cfg(), budget=0) == [LONG_TEXT]

    def test_invalid_pattern_falls_back_to_default(self):
        """非法正则回退内置官方正则，不抛异常。"""
        segments = split_reply(LONG_TEXT, _cfg(pattern="["))
        assert len(segments) == 3

    def test_custom_pattern(self):
        """可配置正则生效（如按换行切：无换行时兜底整条）。"""
        text = "第一行的内容在这里已经比较长了。第二行的内容在这里也已经不短了！没有换行符存在"
        segments = split_reply(text, _cfg(pattern=r".*?\n|.+$"))
        # 无换行 → `.+$` 兜底一段 → 返回原文整条
        assert segments == [text]

    def test_single_segment_result_returns_whole(self):
        """切出 ≤1 段时返回原文（保留原文格式而非正则匹配片段）。"""
        text = "这一整段话没有句末标点但是长度已经超过三十个字符了哦"
        assert split_reply(text, _cfg()) == [text]


class TestReplySplitConfigFromDict:
    def test_defaults_on_none(self):
        cfg = ReplySplitConfig.from_dict(None)
        assert cfg.enabled is True
        assert cfg.pattern == DEFAULT_PATTERN
        assert cfg.max_segments == 4
        assert cfg.min_split_chars == 30
        assert cfg.max_split_chars == 200
        assert cfg.interval_per_char_ms == 40
        assert cfg.interval_max_ms == 2000
        assert cfg.split_active_messages is False

    def test_invalid_values_fallback(self):
        cfg = ReplySplitConfig.from_dict(
            {
                "max_segments": "abc",
                "min_split_chars": -5,
                "max_split_chars": -5,
                "interval_per_char_ms": [],
                "pattern": "",
            }
        )
        assert cfg.max_segments == 4
        assert cfg.min_split_chars == 1  # 负数钳制到下限 1
        assert cfg.max_split_chars == 0  # 负数钳制到下限 0（= 不设上限）
        assert cfg.interval_per_char_ms == 40
        assert cfg.interval_max_ms == 2000
        assert cfg.pattern == DEFAULT_PATTERN

    def test_min_split_chars_configurable(self):
        """min_split_chars 可配置：短文本也能在阈值下调后参与分段。"""
        text = "好的。没问题。收到啦。"
        assert len(text) < 30
        # 默认阈值 30 → 不分段
        assert split_reply(text, _cfg()) == [text]
        # 阈值下调后 → 3 段
        assert split_reply(text, _cfg(min_split_chars=5)) == [
            "好的。",
            "没问题。",
            "收到啦。",
        ]

    def test_interval_ms_validated_positive(self):
        assert ReplySplitConfig.from_dict({"max_segments": 0}).max_segments == 1
        assert ReplySplitConfig.from_dict({"interval_max_ms": 0}).interval_max_ms == 1
        assert ReplySplitConfig.from_dict({"interval_per_char_ms": -10}).interval_per_char_ms == 0

    def test_interval_proportional_below_cap(self):
        """基准间隔 = 字数 × per_char；未达封顶时按基准（乘抖动）返回。"""
        cfg = ReplySplitConfig.from_dict({"interval_per_char_ms": 100, "interval_max_ms": 2000})
        seg = "八个字的段哦。"  # 7 字
        base = len(seg) * 0.1  # 0.7s
        # 抖动区间 [0.75, 1.25]
        assert base * 0.75 <= _segment_interval_seconds(seg, cfg) <= base * 1.25

    def test_interval_zero_when_disabled(self):
        """interval_per_char_ms=0（测试）→ 不等待。"""
        assert _segment_interval_seconds("这是一段文字。", _cfg()) == 0.0

    def test_interval_capped_random(self):
        """基准超过封顶值 → 回退到 [1s, max] 随机。"""
        cfg = ReplySplitConfig.from_dict({"interval_per_char_ms": 500, "interval_max_ms": 2000})
        # 100 字 × 0.5s = 50s 基准 → 强制回退 1~2s
        secs = _segment_interval_seconds("长" * 100, cfg)
        assert 1.0 <= secs <= 2.0


# ---------------------------------------------------------------------------
# send_reply_segmented 投递编排
# ---------------------------------------------------------------------------


class TestSendReplySegmented:
    async def test_sends_each_segment_in_order(self):
        sent: list[str] = []
        await send_reply_segmented(LONG_TEXT, "chat", _cfg(), send_one=_recorder(sent))
        assert sent == split_reply(LONG_TEXT, _cfg())

    async def test_non_chat_response_not_split(self):
        """非对话类响应（通知/干预应答/错误）整条发送。"""
        for rtype in ("notification", "intervention_ack", "error"):
            sent: list[str] = []
            await send_reply_segmented(LONG_TEXT, rtype, _cfg(), send_one=_recorder(sent))
            assert sent == [LONG_TEXT]

    async def test_task_result_splittable(self):
        sent: list[str] = []
        await send_reply_segmented(LONG_TEXT, "task_result", _cfg(), send_one=_recorder(sent))
        assert len(sent) == 3

    async def test_split_disallowed_sends_whole(self):
        sent: list[str] = []
        await send_reply_segmented(
            LONG_TEXT, "chat", _cfg(), send_one=_recorder(sent), split_allowed=False
        )
        assert sent == [LONG_TEXT]

    async def test_mid_failure_merges_remaining(self):
        """第 2 段失败 → 剩余段（含失败段）合并补发，宁重复不丢失。"""
        sent: list[str] = []
        calls = 0

        async def send_one(seg: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:  # 仅第 2 次调用（第 2 段）失败；合并补发调用应成功
                raise RuntimeError("网络抖动")
            sent.append(seg)

        await send_reply_segmented(LONG_TEXT, "chat", _cfg(), send_one=send_one)
        segments = split_reply(LONG_TEXT, _cfg())
        assert sent == [segments[0], "\n".join(segments[1:])]

    async def test_merge_retry_failure_swallowed(self):
        """合并补发也失败时仅记日志，不抛出（投递层不阻断主流程）。"""

        async def send_one(seg: str) -> None:
            raise RuntimeError("彻底断连")

        await send_reply_segmented(LONG_TEXT, "chat", _cfg(), send_one=send_one)  # 不抛异常


def _recorder(sent: list[str]):
    async def send_one(seg: str) -> None:
        sent.append(seg)

    return send_one


# ---------------------------------------------------------------------------
# ConfigManager.get_reply_splitting_config 三级合并
# ---------------------------------------------------------------------------


class TestReplySplittingConfigMerge:
    @staticmethod
    def _make_manager(data: dict):
        from crescent.core.config_manager import ConfigManager

        cm = ConfigManager("unused.json")
        cm._data = data
        return cm

    def test_builtin_defaults_only(self):
        cm = self._make_manager({})
        cfg = cm.get_reply_splitting_config("wechat")
        assert cfg["enabled"] is True
        assert cfg["pattern"] == DEFAULT_PATTERN
        assert cfg["max_segments"] == 4
        assert cfg["min_split_chars"] == 30
        assert cfg["max_split_chars"] == 200

    def test_global_section_overrides_defaults(self):
        cm = self._make_manager({"reply_splitting": {"max_segments": 2, "enabled": False}})
        cfg = cm.get_reply_splitting_config("wechat")
        assert cfg["max_segments"] == 2
        assert cfg["enabled"] is False
        assert cfg["pattern"] == DEFAULT_PATTERN  # 未覆盖项继承默认

    def test_flat_channel_override_wins(self):
        """扁平渠道覆盖键 > 全局段 > 默认值。"""
        cm = self._make_manager(
            {
                "reply_splitting": {"max_segments": 2},
                "listeners": {
                    "qq": {"config": {"reply_splitting_max_segments": 3, "other_key": 1}}
                },
            }
        )
        assert cm.get_reply_splitting_config("qq")["max_segments"] == 3
        assert cm.get_reply_splitting_config("wechat")["max_segments"] == 2  # 未配置渠道不受影响

    def test_new_flat_keys_override(self):
        """新增覆盖键（min_split_chars / max_split_chars / interval_*）按字段级合并生效。"""
        cm = self._make_manager(
            {
                "reply_splitting": {
                    "min_split_chars": 30,
                    "max_split_chars": 200,
                    "interval_per_char_ms": 40,
                },
                "listeners": {
                    "qq": {
                        "config": {
                            "reply_splitting_min_split_chars": 12,
                            "reply_splitting_max_split_chars": 150,
                            "reply_splitting_interval_per_char_ms": 80,
                            "reply_splitting_interval_max_ms": 1500,
                        }
                    }
                },
            }
        )
        cfg = cm.get_reply_splitting_config("qq")
        assert cfg["min_split_chars"] == 12
        assert cfg["max_split_chars"] == 150
        assert cfg["interval_per_char_ms"] == 80
        assert cfg["interval_max_ms"] == 1500
        # 未覆盖字段继承全局段
        assert cm.get_reply_splitting_config("wechat")["min_split_chars"] == 30
        assert cm.get_reply_splitting_config("wechat")["max_split_chars"] == 200

    def test_empty_override_inherits(self):
        """None/空串视为未覆盖。"""
        cm = self._make_manager(
            {
                "reply_splitting": {"max_segments": 2},
                "listeners": {
                    "qq": {
                        "config": {
                            "reply_splitting_max_segments": "",
                            "reply_splitting_enabled": None,
                        }
                    }
                },
            }
        )
        cfg = cm.get_reply_splitting_config("qq")
        assert cfg["max_segments"] == 2
        assert cfg["enabled"] is True


# ---------------------------------------------------------------------------
# 微信渠道：分段调用 + 独立 client_id + 失败合并
# ---------------------------------------------------------------------------


def _make_wechat_split_listener():
    from crescent.channels.wechat.session_guard import SessionGuard
    from crescent.channels.wechat.wechat_channel import WeChatChannelListener

    listener = WeChatChannelListener(config={})
    listener._api_client = AsyncMock()
    listener._account_id = "acc-1"
    listener._session_guard = SessionGuard()
    listener._context_token_store = MagicMock()
    listener._context_token_store.get.return_value = "ctx-token-1"
    # context 为 None → 内置默认配置；替换为零间隔避免测试等待
    listener._reply_split_config = lambda: _cfg()
    return listener


def _wechat_response(content: str, response_type: str = "chat"):
    from crescent.models.message import ChannelResponse

    return ChannelResponse(
        channel_type="wechat",
        user_id="wx-u1",
        session_id="s-1",
        content=content,
        response_type=response_type,
        metadata={"platform_sender_id": "wx-u1"},
    )


class TestWeChatSplitSend:
    async def test_split_into_multiple_calls(self):
        listener = _make_wechat_split_listener()
        await listener.send_message(_wechat_response(LONG_TEXT))

        assert listener._api_client.send_message.await_count == 3
        texts, client_ids = [], []
        for call in listener._api_client.send_message.await_args_list:
            msg = call.args[0]
            texts.append(msg.item_list[0].text_item.text)
            client_ids.append(msg.client_id)
        assert texts == split_reply(LONG_TEXT, _cfg())
        assert len(set(client_ids)) == 3  # 每段独立 client_id
        # 各段复用同一 context_token
        assert all(
            call.args[0].context_token == "ctx-token-1"
            for call in listener._api_client.send_message.await_args_list
        )

    async def test_short_reply_single_call(self):
        listener = _make_wechat_split_listener()
        await listener.send_message(_wechat_response("好的。"))
        listener._api_client.send_message.assert_awaited_once()

    async def test_notification_not_split(self):
        listener = _make_wechat_split_listener()
        await listener.send_message(_wechat_response(LONG_TEXT, response_type="notification"))
        listener._api_client.send_message.assert_awaited_once()
        msg = listener._api_client.send_message.await_args.args[0]
        assert msg.item_list[0].text_item.text == LONG_TEXT

    async def test_mid_failure_merge_retry(self):
        listener = _make_wechat_split_listener()
        listener._api_client.send_message = AsyncMock(
            side_effect=[None, RuntimeError("发送失败"), None]
        )
        await listener.send_message(_wechat_response(LONG_TEXT))

        segments = split_reply(LONG_TEXT, _cfg())
        assert listener._api_client.send_message.await_count == 3  # 段1 + 段2失败 + 合并补发
        texts = [
            c.args[0].item_list[0].text_item.text
            for c in listener._api_client.send_message.await_args_list
        ]
        assert texts == [segments[0], segments[1], "\n".join(segments[1:])]


# ---------------------------------------------------------------------------
# QQ: _ReplyBudgetTracker 配额与序号
# ---------------------------------------------------------------------------


class TestReplyBudgetTracker:
    @staticmethod
    def _tracker():
        from crescent.channels.qq.qq_channel import _ReplyBudgetTracker

        return _ReplyBudgetTracker()

    def test_next_seq_increments_then_exhausts(self):
        t = self._tracker()
        assert [t.next_seq("m-1") for _ in range(4)] == [1, 2, 3, 4]
        assert t.next_seq("m-1") is None  # 单 msg_id 最多 4 次被动回复

    def test_remaining_counts_down(self):
        t = self._tracker()
        assert t.remaining("m-1") == 4
        t.next_seq("m-1")
        assert t.remaining("m-1") == 3
        for _ in range(3):
            t.next_seq("m-1")
        assert t.remaining("m-1") == 0

    def test_empty_msg_id(self):
        t = self._tracker()
        assert t.next_seq("") is None
        assert t.remaining("") == 0

    def test_msg_ids_isolated(self):
        t = self._tracker()
        t.next_seq("m-1")
        assert t.next_seq("m-2") == 1  # 不同 msg_id 序号独立
        assert t.remaining("m-1") == 3

    def test_expired_entry_recycled(self):
        """超出 60 分钟窗口的条目被惰性清理，配额恢复。"""
        t = self._tracker()
        for _ in range(4):
            t.next_seq("m-1")
        assert t.remaining("m-1") == 0
        t._entries["m-1"][1] -= t.WINDOW_SECONDS + 1  # 回拨首次使用时间
        assert t.remaining("m-1") == 4
        assert t.next_seq("m-1") == 1


# ---------------------------------------------------------------------------
# QQ 渠道：预算感知分段 + msg_seq 递增 + 媒体共享配额
# ---------------------------------------------------------------------------


def _make_qq_split_listener():
    from crescent.channels.qq.qq_channel import QQChannelListener

    listener = QQChannelListener(config={})
    listener._client = MagicMock()
    listener._client.api = AsyncMock()
    # context 为 None → 内置默认配置；替换为零间隔避免测试等待
    listener._reply_split_config = lambda: _cfg()
    return listener


def _qq_response(content: str, **md):
    from crescent.models.message import ChannelResponse

    metadata = {
        "qq_msg_type": "c2c",
        "qq_msg_id": "m-1",
        "platform_sender_id": "qq-u1",
    }
    metadata.update(md)
    return ChannelResponse(
        channel_type="qq",
        user_id="qq-u1",
        session_id="s-1",
        content=content,
        response_type="chat",
        metadata=metadata,
    )


class TestQQSplitSend:
    async def test_c2c_split_with_increasing_seq(self):
        """c2c 分段：调用次数=段数，同一 msg_id，msg_seq 严格递增。"""
        listener = _make_qq_split_listener()
        await listener._do_send_response(_qq_response(LONG_TEXT))

        api = listener._client.api.post_c2c_message
        assert api.await_count == 3
        contents, seqs = [], []
        for call in api.await_args_list:
            kw = call.kwargs
            assert kw["msg_id"] == "m-1"
            assert kw["openid"] == "qq-u1"
            contents.append(kw["content"])
            seqs.append(kw["msg_seq"])
        assert contents == split_reply(LONG_TEXT, _cfg())
        assert seqs == [1, 2, 3]

    async def test_segments_capped_by_remaining_budget(self):
        """已消耗 2 次配额 → 剩余 2 → 3 段压缩为 2 段（按长度均匀合并）。"""
        listener = _make_qq_split_listener()
        listener._reply_budget.next_seq("m-1")
        listener._reply_budget.next_seq("m-1")
        await listener._do_send_response(_qq_response(LONG_TEXT))

        api = listener._client.api.post_c2c_message
        assert api.await_count == 2
        seqs = [c.kwargs["msg_seq"] for c in api.await_args_list]
        assert seqs == [3, 4]  # 序号承接已用配额继续递增
        segments = split_reply(LONG_TEXT, _cfg())
        assert api.await_args_list[1].kwargs["content"] == "".join(segments[1:])

    async def test_budget_one_sends_whole(self):
        """剩余配额仅 1 → 不分段，整条发送保留唯一机会。"""
        listener = _make_qq_split_listener()
        for _ in range(3):
            listener._reply_budget.next_seq("m-1")
        await listener._do_send_response(_qq_response(LONG_TEXT))

        api = listener._client.api.post_c2c_message
        api.assert_awaited_once()
        assert api.await_args.kwargs["content"] == LONG_TEXT
        assert api.await_args.kwargs["msg_seq"] == 4

    async def test_media_then_text_seq_continuous(self, tmp_path):
        """关键回归：同 msg_id 先发媒体再发文本，序号共享且连续。"""
        from crescent.models.media import file_spec_from_path

        listener = _make_qq_split_listener()
        listener._upload_qq_media = AsyncMock(return_value="file_info_abc")
        listener._send_qq_media_message = AsyncMock(return_value="sent-1")

        p = tmp_path / "图.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
        target_md = {
            "qq_msg_type": "c2c",
            "qq_msg_id": "m-1",
            "platform_sender_id": "qq-u1",
        }
        from crescent.models.media import FileTarget

        target = FileTarget(channel_type="qq", user_id="qq-u1", account_id=None, metadata=target_md)
        await listener._do_send_file(file_spec_from_path(p), target)
        # 媒体消息消耗 seq=1
        assert listener._send_qq_media_message.await_args.kwargs["msg_seq"] == 1

        # 随后文本分段从 seq=2 起
        await listener._do_send_response(_qq_response(LONG_TEXT))
        api = listener._client.api.post_c2c_message
        assert api.await_count == 3  # 剩余配额 3 → 3 段
        seqs = [c.kwargs["msg_seq"] for c in api.await_args_list]
        assert seqs == [2, 3, 4]

    async def test_proactive_not_split_by_default(self):
        """主动推送（无 msg_id）默认不分段；msg_id=None 且不带 msg_seq。"""
        listener = _make_qq_split_listener()
        await listener._do_send_response(_qq_response(LONG_TEXT, qq_msg_type="", qq_msg_id=""))

        api = listener._client.api.post_c2c_message  # platform_sender_id → c2c 回退
        api.assert_awaited_once()
        kw = api.await_args.kwargs
        assert kw["content"] == LONG_TEXT
        assert kw["msg_id"] is None
        assert "msg_seq" not in kw

    async def test_proactive_split_when_enabled(self):
        """split_active_messages=True 时主动消息参与分段（仍无 msg_id/seq）。"""
        listener = _make_qq_split_listener()
        listener._reply_split_config = lambda: _cfg(split_active_messages=True)
        await listener._do_send_response(_qq_response(LONG_TEXT, qq_msg_type="", qq_msg_id=""))

        api = listener._client.api.post_c2c_message
        assert api.await_count == 3
        for call in api.await_args_list:
            assert call.kwargs["msg_id"] is None
            assert "msg_seq" not in call.kwargs

    async def test_guild_split_without_seq(self):
        """频道场景无配额约束、无 msg_seq 参数。"""
        listener = _make_qq_split_listener()
        await listener._do_send_response(
            _qq_response(LONG_TEXT, qq_msg_type="guild", qq_channel_id="ch-1")
        )
        api = listener._client.api.post_message
        assert api.await_count == 3
        for call in api.await_args_list:
            assert call.kwargs["msg_id"] == "m-1"
            assert "msg_seq" not in call.kwargs

    async def test_group_split_with_seq(self):
        listener = _make_qq_split_listener()
        await listener._do_send_response(
            _qq_response(LONG_TEXT, qq_msg_type="group", qq_group_openid="grp-1")
        )
        api = listener._client.api.post_group_message
        assert api.await_count == 3
        seqs = [c.kwargs["msg_seq"] for c in api.await_args_list]
        assert seqs == [1, 2, 3]
        assert all(c.kwargs["group_openid"] == "grp-1" for c in api.await_args_list)

    async def test_notification_not_split(self):
        listener = _make_qq_split_listener()
        resp = _qq_response(LONG_TEXT)
        resp.response_type = "notification"
        await listener._do_send_response(resp)

        api = listener._client.api.post_c2c_message
        api.assert_awaited_once()
        assert api.await_args.kwargs["content"] == LONG_TEXT
        assert api.await_args.kwargs["msg_seq"] == 1

    async def test_mid_failure_merge_retry(self):
        """第 2 段失败 → 剩余段合并补发；补发段同样分配递增序号。"""
        listener = _make_qq_split_listener()
        api = listener._client.api.post_c2c_message
        api.side_effect = [None, RuntimeError("40034028"), None]
        await listener._do_send_response(_qq_response(LONG_TEXT))

        assert api.await_count == 3
        seqs = [c.kwargs["msg_seq"] for c in api.await_args_list]
        assert seqs == [1, 2, 3]
        segments = split_reply(LONG_TEXT, _cfg())
        assert api.await_args_list[2].kwargs["content"] == "\n".join(segments[1:])
