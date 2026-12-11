"""入口闸行为测试：真人消息先落账再分发，写失败即阻断本轮。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.dream import run_dream
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMResponse
from tests.agent.session_helpers import make_agent_loop


def _make_loop(tmp_path):
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_with_retry = AsyncMock(return_value=LLMResponse(content="ok"))
    provider.aclose = AsyncMock()
    return make_agent_loop(workspace=tmp_path, bus=MessageBus(), provider=provider)


def _human_msg(content: str = "hello", **overrides) -> InboundMessage:
    fields = dict(
        channel="discord",
        sender_id="u1",
        chat_id="c1",
        content=content,
        metadata={"message_id": "m1", "reply_to": None},
    )
    fields.update(overrides)
    return InboundMessage(**fields)


def _ledger_records(loop) -> list[dict]:
    if not loop.raw_ledger.path.exists():
        return []
    text = loop.raw_ledger.path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_dispatch_records_human_message_before_enqueue(tmp_path):
    loop = _make_loop(tmp_path)
    enqueued: list[InboundMessage] = []

    async def fake_enqueue(msg: InboundMessage) -> None:
        # Ledger must already contain the record when enqueue runs.
        assert len(_ledger_records(loop)) == 1
        enqueued.append(msg)

    loop._enqueue_session_message = fake_enqueue  # type: ignore[method-assign]
    msg = _human_msg("记一笔")
    await loop._dispatch_inbound(msg)

    assert len(enqueued) == 1
    records = _ledger_records(loop)
    assert len(records) == 1
    assert records[0]["content"] == "记一笔"
    # Re-dispatching the same delivery object must not duplicate.
    await loop._dispatch_inbound(msg)
    assert len(_ledger_records(loop)) == 1
    await loop.aclose()


@pytest.mark.asyncio
async def test_dispatch_blocks_turn_and_notifies_user_on_ledger_failure(tmp_path):
    loop = _make_loop(tmp_path)
    loop._enqueue_session_message = AsyncMock()  # type: ignore[method-assign]
    loop.raw_ledger.append = MagicMock(side_effect=OSError("readonly fs"))  # type: ignore[method-assign]

    await loop._dispatch_inbound(_human_msg("不能丢"))

    loop._enqueue_session_message.assert_not_awaited()
    outbound = await asyncio.wait_for(loop.bus.consume_outbound(), timeout=1.0)
    assert "原始消息未归档" in outbound.content
    assert outbound.channel == "discord"
    assert outbound.chat_id == "c1"
    await loop.aclose()


@pytest.mark.asyncio
async def test_process_direct_records_human_and_respects_opt_out(tmp_path):
    loop = _make_loop(tmp_path)
    loop._process_message = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await loop.process_direct("direct hello", channel="cli", chat_id="direct", sender_id="haibin")
    assert [r["content"] for r in _ledger_records(loop)] == ["direct hello"]

    await loop.process_direct(
        "internal dream",
        channel="cli",
        chat_id="direct",
        record_raw_message=False,
    )
    assert len(_ledger_records(loop)) == 1
    await loop.aclose()


@pytest.mark.asyncio
async def test_process_direct_returns_error_without_processing_when_ledger_fails(tmp_path):
    loop = _make_loop(tmp_path)
    loop._process_message = AsyncMock(return_value=None)  # type: ignore[method-assign]
    loop.raw_ledger.append = MagicMock(side_effect=OSError("io error"))  # type: ignore[method-assign]

    resp = await loop.process_direct("should block")

    assert resp is not None
    assert "原始消息未归档" in resp.content
    loop._process_message.assert_not_awaited()
    await loop.aclose()


@pytest.mark.asyncio
async def test_run_dream_passes_record_raw_message_false(tmp_path):
    loop = _make_loop(tmp_path)
    loop.context.memory.build_dream_prompt = MagicMock(return_value=("prompt", 1))  # type: ignore[method-assign]
    loop.context.memory.build_dream_tools = MagicMock(return_value=loop.tools)  # type: ignore[method-assign]
    loop.context.memory.dream_content_diff = MagicMock(return_value="")  # type: ignore[method-assign]
    loop.context.memory.compact_history = MagicMock()  # type: ignore[method-assign]
    loop.process_direct = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await run_dream(loop, commit_prefix="dream")

    assert loop.process_direct.await_count == 1
    assert loop.process_direct.await_args.kwargs["record_raw_message"] is False
    await loop.aclose()
