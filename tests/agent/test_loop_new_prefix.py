"""Behavior tests for `/new` prefix remainder handling and session model preset reset."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import ModelPresetConfig
from nanobot.providers.base import GenerationSettings, LLMResponse
from nanobot.session.model_selection import SessionModelPreset
from tests.agent.session_helpers import make_agent_loop


def _make_loop(tmp_path):
    provider = MagicMock()
    provider.get_default_model.return_value = "default-model"
    provider.generation = GenerationSettings()
    provider.chat_with_retry = AsyncMock(return_value=LLMResponse(content="fresh reply"))
    provider.aclose = AsyncMock()
    presets = {
        "default": ModelPresetConfig(provider="openai", model="default-model"),
        "fast": ModelPresetConfig(provider="openai", model="fast-model"),
    }
    return make_agent_loop(
        workspace=tmp_path,
        bus=MessageBus(),
        provider=provider,
        model="default-model",
        model_presets=presets,
        model_preset="default",
    )


def _ledger_records(loop) -> list[dict]:
    if not loop.raw_ledger.path.exists():
        return []
    return [
        json.loads(line)
        for line in loop.raw_ledger.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.asyncio
async def test_new_command_clears_session_model_preset_in_sqlite(tmp_path):
    loop = _make_loop(tmp_path)
    key = "discord:c1"
    await loop.sessions.state.update_metadata(
        key,
        {
            **SessionModelPreset(base_preset="fast").metadata_update(),
            "custom_keep": "yes",
        },
        create_if_missing=True,
    )
    meta_before = await loop.sessions.state.read_metadata(key)
    assert meta_before is not None
    assert SessionModelPreset.from_metadata(meta_before["metadata"]).base_preset == "fast"

    await loop.sessions.state.reset(key)

    meta_after = await loop.sessions.state.read_metadata(key)
    assert meta_after is not None
    assert SessionModelPreset.from_metadata(meta_after["metadata"]).base_preset is None
    assert meta_after["metadata"].get("custom_keep") == "yes"
    await loop.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_text", "expected_remainder"),
    [
        ("/new 帮我查一下", "帮我查一下"),
        ("/NEW\n第二行问题", "第二行问题"),
        ("/new 同行\n第二行", "同行\n第二行"),
    ],
)
async def test_new_prefix_resets_session_clears_preset_and_enqueues_remainder_without_double_ledger(
    tmp_path, raw_text, expected_remainder
):
    loop = _make_loop(tmp_path)
    key = "discord:c1"
    await loop.sessions.state.update_metadata(
        key, SessionModelPreset(base_preset="fast").metadata_update(), create_if_missing=True
    )
    enqueued: list[InboundMessage] = []

    async def capture_enqueue(msg: InboundMessage) -> None:
        enqueued.append(msg)

    loop._enqueue_session_message = capture_enqueue  # type: ignore[method-assign]
    msg = InboundMessage(channel="discord", sender_id="u1", chat_id="c1", content=raw_text)

    await loop._dispatch_inbound(msg)

    # 1. Session reset confirmation published and model preset cleared.
    outbound = await asyncio.wait_for(loop.bus.consume_outbound(), timeout=1.0)
    assert outbound.channel == "discord"
    meta_after = await loop.sessions.state.read_metadata(key)
    assert meta_after is not None
    assert SessionModelPreset.from_metadata(meta_after["metadata"]).base_preset is None

    # 2. Remainder enqueued cleanly with recorded flag preserved.
    assert len(enqueued) == 1
    assert enqueued[0].content == expected_remainder
    assert enqueued[0].raw_ledger_recorded is True

    # 3. Raw ledger has only ONE entry containing the original message.
    records = _ledger_records(loop)
    assert [r["content"] for r in records] == [raw_text]
    await loop.aclose()


@pytest.mark.asyncio
async def test_newsletter_word_does_not_trigger_new_prefix(tmp_path):
    loop = _make_loop(tmp_path)
    enqueued: list[InboundMessage] = []

    async def capture_enqueue(msg: InboundMessage) -> None:
        enqueued.append(msg)

    loop._enqueue_session_message = capture_enqueue  # type: ignore[method-assign]
    msg = InboundMessage(channel="discord", sender_id="u1", chat_id="c1", content="/newsletter daily")

    await loop._dispatch_inbound(msg)

    assert len(enqueued) == 1
    assert enqueued[0].content == "/newsletter daily"
    assert loop.bus.outbound_size == 0
    await loop.aclose()
