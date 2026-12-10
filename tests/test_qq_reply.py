import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = ["integration/qq_reply.py","qq_reply.py","core/shared/qq_reply.py"]
FILE = next(ROOT / f for f in CANDIDATES if (ROOT / f).is_file())
SPEC = importlib.util.spec_from_file_location("qq_reply_under_test", FILE)
QQ = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(QQ)


class Event:
    def __init__(self, name="qq_official", private=False):
        self.name = name
        raw = SimpleNamespace(author=SimpleNamespace(user_openid="user")) if private else SimpleNamespace(group_openid="group")
        self.message_obj = SimpleNamespace(message_id="trigger",raw_message=raw)
        self.created_at = time.time()
        self.unified_msg_origin = "bot:GroupMessage:group"
        self._has_send_oper = False
        self.send_buffer = None
        self.sent = []
        self.failure = None
        self.unconfirmed = False
        self.legacy_calls = 0

    def get_platform_name(self):
        return self.name

    async def _send_with_markdown_fallback(self, send_func, payload, **kwargs):
        self.legacy_calls += 1
        return await send_func(payload)

    async def send(self, chain):
        self.send_buffer = chain
        await asyncio.sleep(0)
        for part in self.send_buffer:
            payload = {"msg_id":self.message_obj.message_id,"msg_seq":7,"msg_type":2,"markdown":{"content":part}}
            async def post(body):
                self.sent.append(body)
                if self.failure:
                    error = self.failure
                    self.failure = None
                    raise error
                if self.unconfirmed:
                    return None
                return {"id":"sent"}
            await self._send_with_markdown_fallback(send_func=post,payload=payload,plain_text=part,stream=None)
        self._has_send_oper = True
        self.send_buffer = None


class QQReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_and_private_limits_share_receipts_and_async_results(self):
        for private,limit in [(False,5),(True,4)]:
            with self.subTest(private=private):
                event = Event(private=private)
                sender = QQ.capture_reply(event)
                self.assertIs(QQ.capture_reply(event),sender)
                await event.send(["receipt"])
                for n in range(limit-1):
                    await sender.send(["result-"+str(n)])
                with self.assertRaises(QQ.ReplyUnavailable):
                    await sender.send(["extra"])
                self.assertEqual(len(event.sent),limit)
                self.assertTrue(all(p["msg_id"]=="trigger" for p in event.sent))
                self.assertEqual([p["msg_seq"] for p in event.sent],list(range(10001,10001+limit)))

    async def test_other_platforms_and_guild_events_keep_the_original_path(self):
        for name in ["aiocqhttp","telegram","webchat"]:
            event = Event(name=name)
            self.assertIsNone(QQ.capture_reply(event))
            await QQ.send_reply(event,["unchanged"])
            self.assertEqual(event.legacy_calls,1)
            self.assertEqual(event.sent[0]["msg_seq"],7)
        event = Event()
        event.message_obj.raw_message = SimpleNamespace(channel_id="guild-channel")
        self.assertIsNone(QQ.capture_reply(event))

    async def test_concurrent_deliveries_have_independent_buffers_and_unique_sequences(self):
        event = Event()
        sender = QQ.capture_reply(event)
        await asyncio.gather(*(sender.send([str(n)]) for n in range(5)))
        self.assertEqual({p["markdown"]["content"] for p in event.sent},set(map(str,range(5))))
        self.assertEqual(len({p["msg_seq"] for p in event.sent}),5)
        self.assertIsNone(event.send_buffer)

    async def test_progress_keeps_one_slot_for_the_finished_media(self):
        event = Event()
        sender = QQ.capture_reply(event)
        for n in range(8):
            await sender.send(["progress"],progress=True)
        self.assertEqual(len(event.sent),4)
        await sender.send(["finished"])
        self.assertEqual(len(event.sent),5)
        self.assertEqual(event.sent[-1]["markdown"]["content"],"finished")

    async def test_expired_trigger_and_network_errors_never_drop_reply_identity(self):
        event = Event()
        event.created_at -= 3601
        with self.assertRaises(QQ.ReplyUnavailable):
            await QQ.capture_reply(event).send(["expired"])
        self.assertEqual(event.sent,[])
        event = Event()
        event.failure = TimeoutError("ambiguous")
        with self.assertRaises(TimeoutError):
            await QQ.capture_reply(event).send(["result"])
        self.assertEqual(len(event.sent),1)
        self.assertEqual(event.sent[0]["msg_id"],"trigger")

    async def test_markdown_fallback_reuses_the_same_passive_credential(self):
        event = Event()
        event.failure = RuntimeError("不允许发送原生 markdown")
        await QQ.capture_reply(event).send(["text"])
        self.assertEqual(len(event.sent),2)
        self.assertEqual(event.sent[1]["content"],"text")
        self.assertEqual(event.sent[1]["msg_type"],0)
        self.assertEqual(event.sent[0]["msg_id"],event.sent[1]["msg_id"])
        self.assertEqual(event.sent[0]["msg_seq"],event.sent[1]["msg_seq"])

    async def test_unconfirmed_response_is_reported_without_an_active_resend(self):
        event = Event()
        event.unconfirmed = True
        with self.assertRaises(RuntimeError):
            await QQ.capture_reply(event).send(["result"])
        self.assertEqual(len(event.sent),1)
        self.assertEqual(event.sent[0]["msg_id"],"trigger")

    async def test_later_event_metadata_cannot_replace_the_captured_trigger(self):
        event = Event()
        sender = QQ.capture_reply(event)
        event.message_obj.message_id = "new-message"
        await sender.send(["result"])
        self.assertEqual(event.sent[0]["msg_id"],"trigger")


if __name__ == "__main__":
    unittest.main()
