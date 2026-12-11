"""Dream extensions: stale line ages, memory/kb tool access, sync_and_push, consolidator override."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.dream import run_dream
from nanobot.agent.memory import MemoryArchiver, MemoryStore
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import GenerationSettings, LLMResponse
from nanobot.utils.gitstore import GitStoreError, LineAge
from nanobot.utils.workspace_prompts import WORKSPACE_PROMPT_MAX_CHARS
from tests.agent.session_helpers import make_agent_loop


def _write_pending_history(store: MemoryStore) -> None:
    store.append_history("[durable] keep rationale")


def test_build_dream_prompt_appends_only_lines_older_than_14_days(tmp_path):
    store = MemoryStore(tmp_path)
    _write_pending_history(store)
    store.memory_file.write_text("fresh line\n\nstale fact\nboundary line\n", encoding="utf-8")
    store.git.line_ages = MagicMock(  # type: ignore[method-assign]
        return_value=[
            LineAge(line_number=1, timestamp=1, age_days=3),
            LineAge(line_number=2, timestamp=1, age_days=40),
            LineAge(line_number=3, timestamp=1, age_days=25),
            LineAge(line_number=4, timestamp=1, age_days=14),
        ]
    )

    built = store.build_dream_prompt()
    assert built is not None
    prompt, _ = built
    assert "Stale memory lines (>14d unchanged in memory/MEMORY.md)" in prompt
    assert "L3 (25d): stale fact" in prompt
    assert "fresh line" not in prompt
    assert "boundary line" not in prompt


def test_build_dream_prompt_skips_stale_section_on_mismatch_or_git_error(tmp_path):
    store = MemoryStore(tmp_path)
    _write_pending_history(store)
    store.memory_file.write_text("line1\nline2\n", encoding="utf-8")

    store.git.line_ages = MagicMock(return_value=[LineAge(1, 1, 30)])  # type: ignore[method-assign]
    built = store.build_dream_prompt()
    assert built is not None
    assert "Stale memory lines" not in built[0]

    store.git.line_ages = MagicMock(side_effect=GitStoreError("boom"))  # type: ignore[method-assign]
    built = store.build_dream_prompt()
    assert built is not None
    assert "Stale memory lines" not in built[0]


@pytest.mark.asyncio
async def test_dream_tools_allow_writing_memory_kb_and_diff_tracks_it(tmp_path):
    store = MemoryStore(tmp_path)
    store.git.init()
    tools = store.build_dream_tools()

    write_tool = tools.get("write_file")
    assert write_tool is not None
    result = await write_tool.execute(path="memory/kb/health.md", content="(2026-12-11) run 5k\n")
    assert "error" not in str(result).lower()
    assert (tmp_path / "memory" / "kb" / "health.md").exists()
    assert "memory/kb/health.md" in store.dream_content_diff()


@pytest.mark.asyncio
async def test_run_dream_calls_sync_and_push_after_commit(tmp_path):
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    provider.chat_with_retry = AsyncMock(return_value=LLMResponse(content="done"))
    provider.aclose = AsyncMock()
    loop = make_agent_loop(workspace=tmp_path, bus=MessageBus(), provider=provider)
    store = loop.context.memory
    store.git.init()
    store.git.auto_commit = MagicMock(return_value="abc12345")  # type: ignore[method-assign]
    store.git.sync_and_push = MagicMock(return_value=True)  # type: ignore[method-assign]
    store.build_dream_prompt = MagicMock(return_value=("prompt", 1))  # type: ignore[method-assign]
    store.dream_content_diff = MagicMock(return_value="M memory/MEMORY.md")  # type: ignore[method-assign]
    store.compact_history = MagicMock()  # type: ignore[method-assign]
    loop.process_direct = AsyncMock(return_value=None)  # type: ignore[method-assign]

    res = await run_dream(loop, commit_prefix="dream")
    assert res.commit_sha == "abc12345"
    store.git.sync_and_push.assert_called_once_with()
    await loop.aclose()


def test_consolidator_archive_prompt_uses_workspace_override_and_falls_back(tmp_path):
    store = MemoryStore(tmp_path)
    archiver = MemoryArchiver(store=store, build_messages=MagicMock(), get_tool_definitions=MagicMock())

    default_text = archiver._archive_template(3)
    assert len(default_text) > 20

    override_file = tmp_path / "prompts" / "consolidator_archive.md"
    override_file.parent.mkdir(parents=True, exist_ok=True)
    override_file.write_text("Custom rationale prompt", encoding="utf-8")
    assert archiver._archive_template(3) == "Custom rationale prompt"

    override_file.write_text("x" * (WORKSPACE_PROMPT_MAX_CHARS + 50), encoding="utf-8")
    truncated = archiver._archive_template(3)
    assert truncated.endswith("... (truncated)") and len(truncated) < WORKSPACE_PROMPT_MAX_CHARS + 50
    assert archiver._archive_prompt_oversize_logged is True
