import ast
import copy
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from pydantic import Field
from pydantic.dataclasses import dataclass as pydantic_dataclass, rebuild_dataclass
from test_qq_reply import QQ, Event, ROOT


class Chain:
    def __init__(self):
        self.parts = []
    def file_image(self, path): self.parts.append(("image",path)); return self
    def message(self, text): self.parts.append(("text",text)); return self


def extract(relative, name, methods, namespace, base="object"):
    file = ROOT / relative
    tree = ast.parse(file.read_text())
    cls = next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name==name)
    cls.body = [n for n in cls.body if not isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) or n.name in methods]
    cls.bases = [ast.Name(id=base,ctx=ast.Load())]
    mod = ast.Module(body=[ast.ImportFrom(module="__future__",names=[ast.alias(name="annotations")],level=0),cls],type_ignores=[])
    exec(compile(ast.fix_missing_locations(mod),str(file),"exec"),namespace)
    return namespace[name]


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_executor_preserves_other_platform_batches_and_selects_qq_reply(self):
        ns = {"MessageChain":Chain,"object":object}
        Executor = extract("core/generation/executor.py","GenerationExecutor",{"_send_message","_send_generated_images"},ns)
        for qq in (False,True):
            with self.subTest(qq=qq):
                sender = SimpleNamespace(send=AsyncMock())
                context = SimpleNamespace(send_message=AsyncMock(return_value=True))
                record = SimpleNamespace(qq_reply=sender if qq else None)
                instance = Executor()
                instance.config_manager = SimpleNamespace(max_images_per_message=2)
                instance.task_manager = SimpleNamespace(get_generation_task=lambda task:record)
                instance.context = context
                batches,errors = await instance._send_generated_images("origin",["1.png","2.png","3.png"],info_message="caption",task_id="task")
                self.assertEqual(errors,[])
                self.assertEqual(batches,3 if qq else 2)
                self.assertEqual(sender.send.await_count,3 if qq else 0)
                self.assertEqual(context.send_message.await_count,0 if qq else 2)

    async def test_result_agent_tool_uses_its_own_reply_context_without_changing_global_context(self):
        received = []
        class Base:
            async def call(self, context, **kwargs):
                received.append(context)
                await context.context.context.send_message("bot:GroupMessage:group",["image"])
                return "sent"

        ns = {"SendMessageToUserTool":Base,"pydantic_dataclass":pydantic_dataclass,"Field":Field,
              "ReplyContext":QQ.ReplyContext,"copy":copy,"json":json,"os":os,
              "logger":logging.getLogger("delivery-test")}
        Tool = extract("core/llm/tools.py","DeliverySendMessageToUserTool",{"call"},ns,"SendMessageToUserTool")
        rebuild_dataclass(Tool,_types_namespace=ns)
        event = Event()
        sender = QQ.capture_reply(event)
        global_context = SimpleNamespace(send_message=AsyncMock(return_value=True))
        context = SimpleNamespace(context=SimpleNamespace(context=global_context,event=event))
        tool = Tool(reply_context=QQ.ReplyContext(global_context,sender))
        response = await tool.call(context,messages=[{"type":"image","path":"one.png"}])
        self.assertEqual(response,"sent")
        self.assertTrue(tool.delivered)
        self.assertEqual(event.sent[0]["msg_id"],"trigger")
        global_context.send_message.assert_not_awaited()
        self.assertIs(context.context.context,global_context)
        self.assertIsNot(received[0],context)
        plain = Tool()
        await plain.call(context,messages=[{"type":"image","path":"two.png"}])
        self.assertIs(received[1],context)
        global_context.send_message.assert_awaited_once()
