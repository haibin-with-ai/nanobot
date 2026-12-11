"""Behavior tests for toolHintAllow whitelist, live settings reload, and Discord subtext."""

from __future__ import annotations

import discord
import pytest

from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import ProgressEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.discord.runtime import (
    DiscordBotClient,
    DiscordChannel,
    DiscordConfig,
    _tool_hint_as_subtext,
)
from nanobot.config.live_settings import SettingsStore
from nanobot.config.schema import AgentDefaults, Config
from nanobot.providers.base import ToolCallRequest
from nanobot.utils.tool_hints import (
    build_tool_hint_allow,
    format_tool_event_hints,
    format_tool_hints,
    tool_hint_allowed,
)


def test_tool_hint_allow_matching_and_prefix_aliasing():
    allow = build_tool_hint_allow(["read", "web-search", "apply_patch"])
    assert tool_hint_allowed("read_file", allow) is True
    assert tool_hint_allowed("web_search", allow) is True
    assert tool_hint_allowed("apply_patch", allow) is True
    assert tool_hint_allowed("exec", allow) is False
    assert tool_hint_allowed("read_file", frozenset()) is True


def test_format_tool_hints_filters_disallowed_tools():
    calls = [
        ToolCallRequest(id="1", name="read_file", arguments={"path": "src/app.py"}),
        ToolCallRequest(id="2", name="exec", arguments={"command": "ls"}),
        ToolCallRequest(id="3", name="web_search", arguments={"query": "nanobot"}),
    ]
    assert format_tool_hints(calls, allow=["read", "web-search"]) == 'read src/app.py, search "nanobot"'
    assert format_tool_hints(calls, allow=["spawn"]) == ""

    events = [
        {"phase": "start", "call_id": "1", "name": "exec", "arguments": {"command": "ls"}},
        {"phase": "start", "call_id": "2", "name": "read_file", "arguments": {"path": "a.py"}},
    ]
    assert format_tool_event_hints(events, allow=["read"]) == "read a.py"


def test_base_channel_prepare_tool_events_respects_live_settings():
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"]), MessageBus())
    store = SettingsStore.from_defaults(AgentDefaults(tool_hint_allow=["read"]))
    ch.bind_settings(store)

    msg = OutboundMessage(
        channel="discord",
        chat_id="123",
        content="",
        event=ProgressEvent(
            tool_hint=True,
            tool_events=[
                {"phase": "start", "call_id": "1", "name": "exec", "arguments": {"command": "pwd"}},
            ],
        ),
    )
    assert ch.prepare_tool_events(msg).content == ""

    cfg = Config.model_validate({"agents": {"defaults": {"toolHintAllow": ["exec"]}}})
    store.apply_config(cfg, frozenset({"agents.defaults.tool_hint_allow"}))
    assert ch.prepare_tool_events(msg).content == "$ pwd"


class _FakeChannel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent_payloads: list[dict] = []

    async def send(self, **kwargs):
        self.sent_payloads.append(kwargs)
        return object()


def test_tool_hint_as_subtext_prefixes_non_empty_lines():
    assert _tool_hint_as_subtext("read a.py") == "-# read a.py"
    assert _tool_hint_as_subtext("read a.py\n\n$ ls") == "-# read a.py\n\n-# $ ls"


@pytest.mark.asyncio
async def test_discord_send_outbound_subtext_and_empty_tool_hint_suppression():
    owner = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"]), MessageBus())
    client = DiscordBotClient(owner, intents=discord.Intents.none())
    target = _FakeChannel(123)
    client.get_channel = lambda cid: target if cid == 123 else None  # type: ignore[method-assign]

    await client.send_outbound(
        OutboundMessage(
            channel="discord",
            chat_id="123",
            content="read src/main.py",
            event=ProgressEvent(content="read src/main.py", tool_hint=True),
        )
    )
    await client.send_outbound(
        OutboundMessage(
            channel="discord",
            chat_id="123",
            content="",
            event=ProgressEvent(content="", tool_hint=True),
        )
    )
    await client.send_outbound(
        OutboundMessage(
            channel="discord",
            chat_id="123",
            content="normal progress thought",
            event=ProgressEvent(content="normal progress thought", tool_hint=False),
        )
    )

    assert target.sent_payloads == [
        {"content": "-# read src/main.py"},
        {"content": "normal progress thought"},
    ]
