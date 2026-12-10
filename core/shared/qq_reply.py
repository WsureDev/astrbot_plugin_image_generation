"""QQ Official replies bound to the triggering event, with no cross-platform hooks."""
from __future__ import annotations

import asyncio
import copy
import time

_OFFICIAL = {"qq_official", "qq_official_webhook"}
_STATE = "_qq_official_passive_reply_v1"


class ReplyUnavailable(RuntimeError):
    pass


class QQReply:
    def __init__(self, event, limit: int):
        self.event = event
        self.message_id = str(event.message_obj.message_id or "")
        self.expires_at = float(getattr(event, "created_at", time.time())) + 3600
        self.limit = limit
        self.used = int(bool(getattr(event, "_has_send_oper", False)))
        # AstrBot 4.28's previous sends use random sequence numbers 1..10000.
        self.next_sequence = 10001
        self.lock = asyncio.Lock()
        event._send_with_markdown_fallback = self._guard(0)
        setattr(event, _STATE, self)

    @property
    def remaining(self) -> int:
        if not self.message_id or time.time() >= self.expires_at:
            return 0
        return max(0, self.limit - self.used)

    def _guard(self, reserve: int):
        async def reply(send_func, payload, **kwargs):
            async with self.lock:
                if not self.message_id or time.time() >= self.expires_at:
                    raise ReplyUnavailable("原 QQ 消息的回复凭证已失效，请用任务结果命令领取已有成品")
                if self.remaining <= reserve:
                    raise ReplyUnavailable("原 QQ 消息的回复次数已用完，请用任务结果命令领取已有成品")
                prepared = dict(payload)
                prepared["msg_id"] = self.message_id
                prepared["msg_seq"] = self.next_sequence
                prepared.pop("event_id", None)
                prepared.pop("is_wakeup", None)
                self.next_sequence += 1
                # A timeout may already have reached QQ. Consume this attempt before I/O.
                self.used += 1
                try:
                    result = await send_func(prepared)
                except Exception as error:
                    if "不允许发送原生 markdown" not in str(error) or "markdown" not in prepared:
                        raise
                    fallback = dict(prepared)
                    fallback.pop("markdown", None)
                    fallback["content"] = kwargs.get("plain_text", "")
                    fallback["msg_type"] = 0
                    result = await send_func(fallback)
                if result is None:
                    raise RuntimeError("QQ 接口未确认发送结果，请查询已有任务，避免重复生成")
                return result
        return reply

    async def send(self, chain, *, progress: bool = False):
        if progress and self.remaining <= 1:
            return
        if not self.remaining:
            raise ReplyUnavailable("原 QQ 消息的回复凭证或次数已用尽，请用任务结果命令领取已有成品")
        # Each concurrent background send owns its buffer; all copies share this quota.
        sender = copy.copy(self.event)
        sender.send_buffer = None
        sender._send_with_markdown_fallback = self._guard(int(progress))
        try:
            return await sender.send(chain)
        except ReplyUnavailable:
            if not progress:
                raise


def capture_reply(event) -> QQReply | None:
    if event is None:
        return None
    platform_name = getattr(event, "get_platform_name", lambda: "")()
    if platform_name not in _OFFICIAL:
        return None
    existing = getattr(event, _STATE, None)
    if existing is not None:
        return existing
    source = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if getattr(source, "group_openid", None):
        return QQReply(event, 5)
    if getattr(getattr(source, "author", None), "user_openid", None):
        return QQReply(event, 4)
    return None


async def send_reply(event, chain):
    reply = capture_reply(event)
    if reply is not None:
        return await reply.send(chain)
    return await event.send(chain)

class ReplyContext:
    """Route this result-agent turn's own-session sends through its original event."""
    def __init__(self, context, reply: QQReply):
        self.base_context = context
        self.reply = reply

    def __getattr__(self, name):
        return getattr(self.base_context, name)

    async def send_message(self, session, chain):
        if str(session) == self.reply.event.unified_msg_origin:
            await self.reply.send(chain)
            return True
        return await self.base_context.send_message(session, chain)
