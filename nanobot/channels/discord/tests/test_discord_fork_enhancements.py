"""Behavior tests for PR-5 Discord enhancements (B4, B6, C2, C3)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from nanobot.bus.queue import MessageBus
from nanobot.channels.discord.runtime import (
    DiscordBotClient,
    DiscordChannel,
    DiscordConfig,
    _sanitize_skill_command_name,
)


def _make_message(
    *,
    content: str = "hi",
    author_id: int = 100,
    author_bot: bool = False,
    guild_id: int | None = 999,
    mentions: list | None = None,
    raw_mentions: list | None = None,
    reference: object | None = None,
    attachments: list | None = None,
) -> SimpleNamespace:
    async def add_reaction(_emoji):
        return None

    class _Typing:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    channel = SimpleNamespace(id=555, typing=lambda: _Typing())
    return SimpleNamespace(
        id=777,
        type=discord.MessageType.default,
        content=content,
        author=SimpleNamespace(id=author_id, bot=author_bot, display_name="User", name="user"),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        channel=channel,
        mentions=mentions or [],
        raw_mentions=raw_mentions or [],
        reference=reference,
        attachments=attachments or [],
        add_reaction=add_reaction,
    )


def test_open_group_policy_ignores_human_mentioning_other_bot_even_when_replying_to_us():
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"], group_policy="open"), MessageBus())
    ch._bot_user_id = "111"

    other_bot = SimpleNamespace(id=222, bot=True)
    ref_to_us = SimpleNamespace(
        message_id=50,
        resolved=SimpleNamespace(author=SimpleNamespace(id=111, display_name="Nano"), content="old msg"),
    )
    # Human replies to old nanobot message while explicitly @mentioning sibling bot -> ignore!
    msg = _make_message(content="<@222> take over", mentions=[other_bot], reference=ref_to_us)
    assert ch._should_respond_in_group(msg, msg.content) is False  # type: ignore[arg-type]

    # Bot-authored message mentioning another bot stays eligible for multi-agent handoff.
    bot_msg = _make_message(content="<@222> ping", author_id=333, author_bot=True, mentions=[other_bot])
    assert ch._should_respond_in_group(bot_msg, bot_msg.content) is True  # type: ignore[arg-type]

    # Human mentioning both bots -> respond.
    us = SimpleNamespace(id=111, bot=True)
    both_msg = _make_message(content="<@222> <@111> sync", mentions=[other_bot, us])
    assert ch._should_respond_in_group(both_msg, both_msg.content) is True  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unauthorized_dm_skips_attachment_download_before_pairing():
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["999"]), MessageBus())
    ch._bot_user_id = "111"
    saved = False

    async def fake_save(_path):
        nonlocal saved
        saved = True

    att = SimpleNamespace(id=1, filename="voice.ogg", content_type="audio/ogg", size=128, save=fake_save)
    msg = _make_message(content="hi", author_id=100, guild_id=None, attachments=[att])
    ch._handle_message = AsyncMock()  # type: ignore[method-assign]

    await ch._handle_discord_message(msg)  # type: ignore[arg-type]

    assert saved is False
    ch._handle_message.assert_awaited_once()
    assert ch._handle_message.await_args.kwargs["media"] == []


@pytest.mark.asyncio
async def test_quoted_message_body_and_voice_transcription_flow(tmp_path, monkeypatch):
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"], group_policy="open"), MessageBus())
    ch._bot_user_id = "111"
    ch.transcribe_audio = AsyncMock(return_value="今天天气不错")  # type: ignore[method-assign]
    monkeypatch.setattr("nanobot.channels.discord.runtime.get_media_dir", lambda _name: tmp_path)

    async def fake_save(dest: Path):
        dest.write_bytes(b"ogg")

    att = SimpleNamespace(id=9, filename="note.ogg", content_type="audio/ogg", size=10, save=fake_save)
    long_text = "A" * 300
    ref = SimpleNamespace(
        message_id=42,
        resolved=SimpleNamespace(
            author=SimpleNamespace(id=111, display_name="Alice", name="alice"),
            content=long_text,
        ),
    )
    msg = _make_message(content="所以呢", reference=ref, attachments=[att])
    handled: list[dict] = []

    async def fake_handle(**kwargs):
        handled.append(kwargs)

    ch._handle_message = fake_handle  # type: ignore[method-assign]
    await ch._handle_discord_message(msg)  # type: ignore[arg-type]

    assert len(handled) == 1
    body = handled[0]["content"]
    assert body.startswith(f"[replying to Alice: {'A' * 280}...]\n所以呢\n[transcription: 今天天气不错]")
    ch.transcribe_audio.assert_awaited_once()


@pytest.mark.asyncio
async def test_voice_transcription_failure_falls_back_to_attachment_marker(tmp_path):
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"]), MessageBus())
    ch.transcribe_audio = AsyncMock(side_effect=RuntimeError("stt down"))  # type: ignore[method-assign]
    att = SimpleNamespace(id=1, filename="voice.opus", content_type=None)
    marker = await ch._describe_attachment(att, tmp_path / "1_voice.opus")  # type: ignore[arg-type]
    assert marker == "[attachment: 1_voice.opus]"


@pytest.mark.asyncio
async def test_slash_commands_toggle_disabled_skips_registration_and_sync():
    ch = DiscordChannel(DiscordConfig(enabled=True, allow_from=["*"], slash_commands=False), MessageBus())
    client = DiscordBotClient(ch, intents=discord.Intents.none())
    assert client.tree.get_commands() == []
    client.tree.sync = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await client.on_ready()
    client.tree.sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_dream_model_autocomplete_dynamic_skills_and_error_followup(tmp_path):
    # Create workspace skills including a disabled skill and a builtin-colliding skill.
    for name, desc in [
        ("alpha_tool", "Run alpha"),
        ("disabled-skill", "Should be hidden"),
        ("dream-restore", "Collides with router builtin"),
        ("bad name!!!", "Invalid chars"),
    ]:
        d = tmp_path / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8")

    ch = DiscordChannel(
        DiscordConfig(enabled=True, allow_from=["*"]),
        MessageBus(),
        workspace=tmp_path,
        disabled_skills={"disabled-skill"},
    )
    ch._model_preset_names = lambda: ["default", "claude-opus-5-5-high", "codex-gpt-6-sol"]  # type: ignore[method-assign]
    client = DiscordBotClient(ch, intents=discord.Intents.none())

    names = {c.name for c in client.tree.get_commands()}
    assert "dream" in names
    assert "dream-log" in names
    assert "dream-restore" not in names
    assert "alpha-tool" in names
    assert "disabled-skill" not in names
    assert _sanitize_skill_command_name("bad name!!!") is None

    # Verify /model preset autocomplete filters choices.
    model_cmd = client.tree.get_command("model")
    assert isinstance(model_cmd, discord.app_commands.Command)
    ac = model_cmd._params["preset"].autocomplete
    assert ac is not None
    choices = await ac(SimpleNamespace(), "codex")
    assert [c.value for c in choices] == ["codex-gpt-6-sol"]

    # Verify failed slash command sends ephemeral followup instead of hanging silently.
    followups: list[tuple[str, bool]] = []

    async def fake_send_message(_text, ephemeral=True):
        return None

    async def fake_followup(text, ephemeral=True):
        followups.append((text, ephemeral))

    interaction = SimpleNamespace(
        id=99,
        user=SimpleNamespace(id=123),
        channel_id=555,
        guild_id=None,
        channel=SimpleNamespace(id=555),
        locale=SimpleNamespace(value="en-US"),
        response=SimpleNamespace(send_message=fake_send_message),
        followup=SimpleNamespace(send=fake_followup),
    )
    ch._handle_message = AsyncMock(side_effect=RuntimeError("bus closed"))  # type: ignore[method-assign]
    await client._forward_slash_command(interaction, "/dream")  # type: ignore[arg-type]
    assert len(followups) == 1
    assert "Command /dream failed: bus closed" in followups[0][0]
    assert followups[0][1] is True
