"""真人原始消息账本：只增不删，独立于 Session 生命周期。"""

from __future__ import annotations

import json
import os
from datetime import datetime
from unittest.mock import patch

import pytest

from nanobot.bus.events import (
    INBOUND_META_RESTART_CONTROL,
    INBOUND_META_RUNTIME_CONTROL,
    InboundMessage,
)
from nanobot.cron.session_turns import CRON_TRIGGER_META
from nanobot.session.raw_ledger import RawMessageLedger
from nanobot.session.turn_continuation import INTERNAL_CONTINUATION_META
from nanobot.triggers.local_session_turns import LOCAL_TRIGGER_META


def _msg(**overrides) -> InboundMessage:
    fields = dict(
        channel="discord",
        sender_id="1087972814725853196",
        chat_id="1486282968648519720",
        content="hello",
        metadata={"message_id": "m1", "reply_to": "m0"},
    )
    fields.update(overrides)
    return InboundMessage(**fields)


def _records(ledger: RawMessageLedger) -> list[dict]:
    text = ledger.path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestAppend:
    def test_append_writes_entry_fields(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        ts = datetime(2026, 8, 6, 11, 0, 0)
        ledger.append(_msg(timestamp=ts, media=["/tmp/a.png"]))

        records = _records(ledger)
        assert len(records) == 1
        assert records[0] == {
            "ts": ts.isoformat(),
            "channel": "discord",
            "chat_id": "1486282968648519720",
            "sender_id": "1087972814725853196",
            "content": "hello",
            "media": ["/tmp/a.png"],
            "message_id": "m1",
            "reply_to": "m0",
        }

    def test_missing_channel_ids_keep_stable_shape(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        ledger.append(_msg(metadata={}))

        record = _records(ledger)[0]
        assert record["message_id"] is None
        assert record["reply_to"] is None

    def test_slash_interaction_id_is_used_as_message_id(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        ledger.append(_msg(metadata={"interaction_id": "i1"}))

        assert _records(ledger)[0]["message_id"] == "i1"

    def test_identical_distinct_messages_are_both_recorded(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        ledger.append(_msg(content="same"))
        ledger.append(_msg(content="same"))
        assert len(_records(ledger)) == 2

    def test_failed_write_rolls_back_without_partial_record(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        ledger.append(_msg(content="first"))
        before = ledger.path.read_bytes()

        real_write = os.write
        calls = 0

        def flaky_write(fd: int, data: bytes) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Simulate a partial write followed by failure on retry.
                return real_write(fd, data[:5])
            raise OSError("disk full")

        msg2 = _msg(content="second")
        with patch("os.write", side_effect=flaky_write):
            with pytest.raises(OSError, match="disk full"):
                ledger.append(msg2)

        assert ledger.path.read_bytes() == before
        assert not msg2.raw_ledger_recorded


class TestShouldRecord:
    def test_accepts_human_channel_message(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        msg = _msg()
        assert ledger.should_record(msg) is True

    def test_skips_already_recorded_message_without_mutating_metadata(self, tmp_path):
        ledger = RawMessageLedger(tmp_path)
        msg = _msg(metadata={"message_id": "m1"})
        ledger.append(msg)
        assert ledger.should_record(msg) is False
        assert msg.metadata == {"message_id": "m1"}

    @pytest.mark.parametrize(
        "overrides",
        [
            {"channel": "system"},
            {"channel": "cron"},
            {"sender_id": "subagent"},
            {"sender_id": "cron"},
            {"input_role": "system"},
            {"metadata": {INTERNAL_CONTINUATION_META: True}},
            {"metadata": {CRON_TRIGGER_META: {"job_id": "j1"}}},
            {"metadata": {LOCAL_TRIGGER_META: {"trigger_id": "t1"}}},
            {"metadata": {INBOUND_META_RUNTIME_CONTROL: "pause"}},
            {"metadata": {INBOUND_META_RESTART_CONTROL: True}},
        ],
    )
    def test_excludes_non_human_turns(self, tmp_path, overrides):
        ledger = RawMessageLedger(tmp_path)
        assert ledger.should_record(_msg(**overrides)) is False
