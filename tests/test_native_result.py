"""Check the native wakeup/build contract without starting models or platforms."""

import json
from contextlib import nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from types import ModuleType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from test_qq_delivery import extract


class ToolSet:
    def __init__(self):
        self.tools = []

    def add_tool(self, tool):
        self.tools.append(tool)


class Request:
    def __init__(self):
        self.system_prompt = ""
        self.extra_user_content_parts = []


class DeliveryTool:
    delivered = True
    delivered_paths = []
    delivered_texts = []
    reply_context = None


@dataclass
class NativeConfig:
    streaming_response: bool = True
    computer_use_runtime: str = "none"
    add_cron_tools: bool = True
    enable_message_delivery: bool = False

    @classmethod
    def from_config(cls, config):
        return cls()


class NativeResultTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.builds = []
        self.wakeups = []
        self.source = SimpleNamespace(
            role="admin",
            plugins_name=["image"],
            unified_msg_origin="bot:GroupMessage:group",
            get_platform_id=lambda: "bot",
        )
        self.record = SimpleNamespace(
            task_id="task",
            unified_msg_origin=self.source.unified_msg_origin,
            result_paths=[],
            qq_reply=object(),
            delivered=True,
            delivered_paths=[],
            status=SimpleNamespace(value="completed"),
            result_count=0,
            error=None,
        )

        async def step_until_done(limit):
            yield SimpleNamespace(type="message.completed")

        self.runner = SimpleNamespace(
            run_context=SimpleNamespace(context=SimpleNamespace()),
            step_until_done=step_until_done,
            get_final_llm_resp=lambda: None,
        )
        self.conversation = SimpleNamespace(cid="cid", history="[]")
        self.context = SimpleNamespace(
            agent=SimpleNamespace(run_turn=lambda: None),
            get_platform_inst=Mock(
                return_value=SimpleNamespace(meta=lambda: "platform")
            ),
            get_config=lambda **kwargs: {"provider_settings": {}},
            get_using_provider_async=AsyncMock(
                return_value=SimpleNamespace(provider_config={})
            ),
            conversation_manager=SimpleNamespace(
                get_curr_conversation_id=AsyncMock(return_value="cid"),
                get_conversation=AsyncMock(return_value=self.conversation),
            ),
        )

        # These are 4.30's keyword-only APIs. In particular the builder no
        # longer accepts apply_reset and no longer returns reset_coro.
        async def build_main_agent(
            *,
            event,
            plugin_context,
            config,
            provider=None,
            req=None,
            plugin_tools=None,
            plugin_skills=None,
            runtime=None,
            collected_input=None,
            conversation_snapshot=None,
        ):
            self.builds.append(req)
            self.assertTrue(config.enable_message_delivery)
            req.func_tool.add_tool("native-default-tool")
            return SimpleNamespace(agent_runner=self.runner, provider_request=req)

        def wakeup(
            *,
            context,
            session,
            platform_meta,
            prompt,
            source,
            source_id=None,
            role="member",
            source_event=None,
        ):
            event = SimpleNamespace(
                role=role, plugins_name=None, source_event=source_event
            )
            self.wakeups.append(event)
            return event

        self.admit = AsyncMock(
            return_value=SimpleNamespace(
                plugin_tools="allowed", plugin_skills=[], permissions="permissions"
            )
        )
        modules = {}
        for name, values in {
            "astrbot.core.agent_input": {"prepare_agent_input": self.admit},
            "astrbot.core.astr_agent_runtime.main_agent.builder": {
                "build_main_agent": build_main_agent
            },
            "astrbot.core.astr_agent_runtime.main_agent.config": {
                "MainAgentBuildConfig": NativeConfig
            },
            "astrbot.core.platform.agent_wakeup_event": {"AgentWakeupEvent": wakeup},
            "astrbot.core.utils.session_lock": {
                "session_lock_manager": SimpleNamespace(
                    acquire_lock=lambda umo: nullcontext()
                )
            },
        }.items():
            module = ModuleType(name)
            module.__dict__.update(values)
            modules[name] = module
        self.modules = patch.dict("sys.modules", modules)
        self.modules.start()
        namespace = {
            "MessageSession": SimpleNamespace(
                from_str=lambda umo: SimpleNamespace(platform_id="bot")
            ),
            "ProviderRequest": Request,
            "TextPart": SimpleNamespace,
            "ToolSet": ToolSet,
            "DeliverySendMessageToUserTool": DeliveryTool,
            "ReplyContext": lambda context, reply: SimpleNamespace(
                base=context, reply=reply
            ),
            "IMAGE_GENERATION_TASK_WOKE_SYSTEM_PROMPT": "image result",
            "json": json,
            "suppress": suppress,
            "logger": Mock(),
            "replace": replace,
            "deepcopy": deepcopy,
            "log_prefix": lambda *args: "task",
        }
        handler = extract(
            "core/llm/result_handler.py",
            "LLMResultHandler",
            {"_run_generation_result_agent"},
            namespace,
        )
        self.handler = handler()
        self.handler.context = self.context
        self.handler.task_manager = SimpleNamespace(
            mark_generation_task_delivered=Mock()
        )
        self.handler._build_task_result_payload = lambda *args, **kwargs: {}
        self.handler._missing_delivered_images = lambda *args: []
        self.handler._send_closing_note = AsyncMock()
        self.handler._save_task_note_to_history = AsyncMock()

    async def asyncTearDown(self):
        self.modules.stop()

    async def test_native_build_retains_caller_and_qq_reply_and_limits_tools(self):
        await self.handler._run_generation_result_agent(
            self.record, source_event=self.source
        )
        self.assertIs(self.wakeups[0].source_event, self.source)
        self.assertEqual(self.wakeups[0].role, "admin")
        self.assertIsNone(self.builds[0].conversation)
        self.assertEqual(len(self.runner.run_context.tools.tools), 1)
        self.assertEqual(self.runner.run_context.context.permissions, "permissions")
        tool = self.runner.run_context.tools.tools[0]
        self.assertIs(tool.reply_context.reply, self.record.qq_reply)
        self.assertIs(
            self.handler._save_task_note_to_history.call_args.kwargs["conversation"],
            self.conversation,
        )

    async def test_rejected_wakeup_does_not_build_an_agent(self):
        self.admit.return_value = None
        await self.handler._run_generation_result_agent(
            self.record, source_event=self.source
        )
        self.assertEqual(self.builds, [])

    async def test_missing_target_platform_fails_explicitly(self):
        self.context.get_platform_inst.return_value = None
        with self.assertRaisesRegex(RuntimeError, "目标平台"):
            await self.handler._run_generation_result_agent(
                self.record, source_event=self.source
            )
