from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tawg_bot.bot_router import BotReplyService
from tawg_bot.claude_cli import ClaudeCliError
from tawg_bot.entry_router import (
    EntryDecider,
    thanks_to_human_other_without_bot_request,
)
from tawg_bot.feature_flags import ENTRY_ROUTER_VERSION, entry_candidates_enabled
from tawg_bot.models import (
    BotRoute,
    JobStatus,
    PendingBotJob,
    RouteContextScope,
    SourceRecord,
    SourceType,
    TriggerKind,
)
from tawg_bot.persist_mode import PersistMode
from tawg_bot.telegram_intake import (
    TelegramIntake,
    commit_intake_state,
    ingest_envelopes,
)
from tawg_bot.telegram_webhook import TelegramWebhookEntity, TelegramWebhookEnvelope
from tests.support.runtime_repository import copy_static_runtime_tree

ROOT = Path(__file__).parents[2]
NOW = datetime(2026, 8, 23, 0, 0, tzinfo=UTC)


class FakeAi:
    def __init__(
        self,
        *,
        route: str = "coordination",
        decision: str | None = None,
        addressed_to_bot: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.route = route
        self.decision = decision or ("ignore" if route == "ignore" else "reply")
        self.addressed_to_bot = addressed_to_bot
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {
            "schema_version": "tawg.route-entry-result.v1",
            "route": self.route,
            "context_scope": "conversation",
            "decision": self.decision,
            "addressed_to_bot": self.addressed_to_bot,
        }


class ReplyFakeAi(FakeAi):
    async def run(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if kwargs.get("job_type") in {"route", "route_entry"}:
            return {
                "schema_version": "tawg.route-entry-result.v1",
                "route": self.route,
                "context_scope": "conversation",
                "decision": self.decision,
                "addressed_to_bot": self.addressed_to_bot,
            }
        return {
            "schema_version": "tawg.reply-result.v3",
            "reply_text": "Hello!",
            "language": "en",
            "english_recap": None,
            "citations": [],
            "evidence_status": "verified",
            "verification_gaps": [],
            "correction_transaction": None,
            "knowledge_write": None,
            "scan_registration": None,
            "refusal": False,
        }


def envelope(
    *,
    update_id: int,
    message_id: int,
    text: str,
    triggers_reply: bool = False,
    reply_to_message_id: int | None = None,
    message_thread_id: int | None = None,
    author_is_bot: bool = False,
    has_bot_command: bool = False,
    entities: tuple[TelegramWebhookEntity, ...] = (),
    public_username: str = "alice_tawg",
    display_name: str = "Alice",
) -> TelegramWebhookEnvelope:
    value = TelegramWebhookEnvelope(
        update_id=update_id,
        source_id=f"tg:tawg:{message_id}",
        message_id=message_id,
        timestamp=int(NOW.timestamp()),
        edited=False,
        text=text,
        public_username=public_username,
        display_name=display_name,
        author_is_bot=author_is_bot,
        reply_to_message_id=reply_to_message_id,
        message_thread_id=message_thread_id,
        entities=entities,
        has_bot_command=has_bot_command,
        triggers_reply=triggers_reply,
        integrity_digest="0" * 64,
    )
    payload = value.model_dump(exclude={"integrity_digest"}, mode="json")
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return value.model_copy(update={"integrity_digest": digest})


def _ingest(root: Path, item: TelegramWebhookEnvelope, *, defer: bool = True):
    return ingest_envelopes(
        root=root,
        group_slug="tawg",
        bot_username="tawg_bot",
        envelopes=(item,),
        now=NOW,
        telegram_chat_id=-100424242,
        bot_id=None,
        persist_mode=PersistMode.FULL,
        defer_receipts=defer,
    )


def _jobs(root: Path) -> dict[str, PendingBotJob]:
    raw = json.loads((root / "data/state/pending-bot-jobs.json").read_text())
    jobs = [PendingBotJob.model_validate(job) for job in raw]
    return {job.job_id: job for job in jobs}


@pytest.mark.asyncio
async def test_webhook_receipt_is_committed_after_entry_and_survives_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(update_id=1, message_id=10, text="what is ERC-8183?")

    first = _ingest(tmp_path, item)
    assert first.candidate_job_ids == ("reply:tg:tawg:10",)
    receipt_path = tmp_path / "data/state/telegram-webhook-receipts.json"
    assert not receipt_path.exists()

    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(first.candidate_job_ids)
    assert report.ai_calls == 1
    assert len(ai.calls) == 1
    assert ai.calls[0]["job_type"] == "route_entry"
    job = _jobs(tmp_path)["reply:tg:tawg:10"]
    assert job.classified_route is not None
    assert job.routed_at is not None

    # Crash after entry, before the receipt commit: replay must not call entry AI again.
    replay = _ingest(tmp_path, item)
    assert replay.candidate_job_ids == ()
    replay_ai = FakeAi()
    replay_report = await EntryDecider(
        tmp_path, ai=replay_ai, bot_username="tawg_bot", now=NOW
    ).decide(replay.candidate_job_ids)
    assert replay_report.ai_calls == 0
    assert replay_ai.calls == []

    commit_intake_state(tmp_path, receipts=replay.pending_receipts)
    committed = json.loads(receipt_path.read_text())
    assert committed["update_ids"] == [1]


@pytest.mark.asyncio
async def test_crash_before_entry_still_returns_candidate_on_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(update_id=2, message_id=11, text="ordinary group message")

    first = _ingest(tmp_path, item)
    assert first.candidate_job_ids == ("reply:tg:tawg:11",)
    # Simulate a crash between persist() and entry: no receipt, no entry.
    replay = _ingest(tmp_path, item)
    assert replay.candidate_job_ids == ("reply:tg:tawg:11",)

    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(replay.candidate_job_ids)
    assert report.ai_calls == 1
    commit_intake_state(tmp_path, receipts=replay.pending_receipts)


@pytest.mark.asyncio
async def test_every_new_message_gets_one_entry_call_without_batch_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    items = tuple(
        envelope(update_id=100 + index, message_id=200 + index, text=f"message {index}")
        for index in range(25)
    )
    result = ingest_envelopes(
        root=tmp_path,
        group_slug="tawg",
        bot_username="tawg_bot",
        envelopes=items,
        now=NOW,
        telegram_chat_id=-100424242,
        defer_receipts=True,
    )
    assert len(result.candidate_job_ids) == 25

    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.candidates == 25
    assert report.ai_calls == 25
    assert len(ai.calls) == 25
    commit_intake_state(tmp_path, receipts=result.pending_receipts)


@pytest.mark.asyncio
async def test_explicit_failure_falls_back_without_a_second_entry_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(
        update_id=3,
        message_id=12,
        text="@tawg_bot please help me",
        triggers_reply=True,
        entities=(
            TelegramWebhookEntity(
                entity_type="mention", offset=0, length=9, value="@tawg_bot"
            ),
        ),
    )
    result = _ingest(tmp_path, item)
    ai = FakeAi(error=ClaudeCliError("model unavailable", kind="model"))

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 0
    assert len(ai.calls) == 1
    job = _jobs(tmp_path)["reply:tg:tawg:12"]
    assert job.classified_route is not None
    assert job.safe_error_code == "entry_model_failed"
    captured = capsys.readouterr().out
    assert "tawg_event=entry_failed code=entry_model_failed" in captured
    assert "reason=model unavailable" in captured
    assert "kind=model" in captured

    service = BotReplyService(
        tmp_path,
        ai=ai,
        bot_username="tawg_bot",
        entry_candidates_enabled=True,
    )
    prepared = await service.prepare(job.job_id, now=NOW)
    assert prepared is not None
    assert prepared.refusal is True
    assert len(ai.calls) == 1


@pytest.mark.asyncio
async def test_normal_failure_is_ignored_and_not_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(update_id=4, message_id=13, text="ordinary chatter")
    result = _ingest(tmp_path, item)
    ai = FakeAi(error=ClaudeCliError("model unavailable", kind="model"))

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 0
    job = _jobs(tmp_path)["reply:tg:tawg:13"]
    assert job.status is JobStatus.IGNORED
    assert job.classified_route is not None
    assert job.safe_error_code == "entry_model_failed"

    # A later empty maintenance pass has no candidate IDs and therefore no AI call.
    replay = _ingest(tmp_path, item)
    assert replay.candidate_job_ids == ()
    assert (await EntryDecider(
        tmp_path, ai=FakeAi(), bot_username="tawg_bot", now=NOW
    ).decide(replay.candidate_job_ids)).ai_calls == 0


@pytest.mark.asyncio
async def test_welcome_and_introduction_share_one_entry_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    joined = envelope(
        update_id=5,
        message_id=80,
        text="Happy to be here",
        public_username="LoganVerdict",
        display_name="Logan",
        message_thread_id=77,
    )
    welcome = envelope(
        update_id=6,
        message_id=81,
        text="Welcome, Logan 👋",
        reply_to_message_id=80,
        message_thread_id=77,
    )
    result = ingest_envelopes(
        root=tmp_path,
        group_slug="tawg",
        bot_username="tawg_bot",
        envelopes=(joined, welcome),
        now=NOW,
        telegram_chat_id=-100424242,
        defer_receipts=True,
    )
    assert set(result.candidate_job_ids) == {
        "reply:tg:tawg:80",
        "member-welcome:logan-verdict",
        "member-introduction:logan-verdict",
    }

    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 2
    assert len(ai.calls) == 2
    jobs = _jobs(tmp_path)
    assert jobs["member-welcome:logan-verdict"].routed_at is not None
    assert jobs["member-introduction:logan-verdict"].routed_at is not None
    assert jobs["member-welcome:logan-verdict"].status is JobStatus.PENDING
    assert jobs["member-introduction:logan-verdict"].status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_privacy_rejection_never_calls_entry_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    message_dir = tmp_path / "data/telegram/2026/08"
    message_dir.mkdir(parents=True)
    record = SourceRecord.from_text(
        record_id="tg:tawg:99",
        source_type=SourceType.TELEGRAM_MESSAGE,
        source_locator="repo:data/telegram/2026/08/messages.jsonl#tg:tawg:99",
        author_person_id="alice",
        author_source_handle="@alice_tawg",
        created_at=NOW,
        updated_at=NOW,
        text_original="-----BEGIN PRIVATE KEY-----\nsecret",
        ingested_at=NOW,
        source_payload={"message_kind": "group_message"},
    )
    (message_dir / "messages.jsonl").write_text(
        record.model_dump_json() + "\n", encoding="utf-8"
    )
    job = PendingBotJob(
        job_id="reply:tg:tawg:99",
        trigger_record_id="tg:tawg:99",
        reply_to_message_id=99,
        trigger_kind=TriggerKind.MESSAGE_CANDIDATE,
        created_at=NOW,
        updated_at=NOW,
    )
    (tmp_path / "data/state/pending-bot-jobs.json").write_text(
        json.dumps([job.persistence_payload()]) + "\n", encoding="utf-8"
    )

    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide([job.job_id])
    assert report.ai_calls == 0
    assert ai.calls == []
    updated = _jobs(tmp_path)[job.job_id]
    assert updated.safe_error_code == "privacy_rejected"
    assert updated.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_legacy_migration_routes_once_without_changing_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    message_dir = tmp_path / "data/telegram/2026/08"
    message_dir.mkdir(parents=True)
    record = SourceRecord.from_text(
        record_id="tg:tawg:101",
        source_type=SourceType.TELEGRAM_MESSAGE,
        source_locator="repo:data/telegram/2026/08/messages.jsonl#tg:tawg:101",
        author_person_id="alice",
        author_source_handle="@alice_tawg",
        created_at=NOW,
        updated_at=NOW,
        text_original="please answer this",
        ingested_at=NOW,
        source_payload={"message_kind": "group_message"},
    )
    (message_dir / "messages.jsonl").write_text(
        record.model_dump_json() + "\n", encoding="utf-8"
    )
    job = PendingBotJob(
        job_id="reply:tg:tawg:101",
        trigger_record_id="tg:tawg:101",
        reply_to_message_id=101,
        trigger_kind=TriggerKind.MENTION,
        status=JobStatus.PENDING,
        attempts=3,
        created_at=NOW,
        updated_at=NOW,
    )
    (tmp_path / "data/state/pending-bot-jobs.json").write_text(
        json.dumps([job.persistence_payload()]) + "\n", encoding="utf-8"
    )

    ai = FakeAi()
    first = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).migrate_legacy()
    assert first.ai_calls == 1
    assert len(ai.calls) == 1
    migrated = _jobs(tmp_path)[job.job_id]
    assert migrated.attempts == 3
    assert migrated.routed_at is not None

    second = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).migrate_legacy()
    assert second.ai_calls == 0
    assert len(ai.calls) == 1


@pytest.mark.asyncio
async def test_entry_publish_merges_latest_state_and_preserves_unrelated_jobs(
    tmp_path: Path,
) -> None:
    copy_static_runtime_tree(ROOT, tmp_path)
    updated = PendingBotJob(
        job_id="reply:tg:tawg:201",
        trigger_record_id="tg:tawg:201",
        reply_to_message_id=201,
        trigger_kind=TriggerKind.MESSAGE_CANDIDATE,
        created_at=NOW,
        updated_at=NOW,
    )
    unrelated = PendingBotJob(
        job_id="reply:tg:tawg:202",
        trigger_record_id="tg:tawg:202",
        reply_to_message_id=202,
        trigger_kind=TriggerKind.MENTION,
        status=JobStatus.READY,
        created_at=NOW,
        updated_at=NOW,
    )
    (tmp_path / "data/state/pending-bot-jobs.json").write_text(
        json.dumps(
            [updated.persistence_payload(), unrelated.persistence_payload()]
        )
        + "\n",
        encoding="utf-8",
    )

    decider = EntryDecider(
        tmp_path, ai=FakeAi(), bot_username="tawg_bot", now=NOW
    )
    # Simulate a concurrent writer adding `unrelated` after the decision loaded jobs.
    decider._publish(
        {
            updated.job_id: updated.model_copy(
                update={
                    "classified_route": BotRoute.IGNORE,
                    "router_context_scope": RouteContextScope.CONVERSATION,
                    "router_context_sha256": "a" * 64,
                    "router_version": ENTRY_ROUTER_VERSION,
                    "routed_at": NOW,
                    "status": JobStatus.IGNORED,
                }
            )
        }
    )

    jobs = _jobs(tmp_path)
    assert set(jobs) == {updated.job_id, unrelated.job_id}
    assert jobs[unrelated.job_id] == unrelated
    assert jobs[updated.job_id].classified_route is BotRoute.IGNORE


@pytest.mark.asyncio
async def test_entry_mode_pure_greeting_ignore_does_not_force_a_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(update_id=7, message_id=14, text="good morning")
    result = _ingest(tmp_path, item)
    ai = FakeAi(route="ignore")

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 1
    job = _jobs(tmp_path)["reply:tg:tawg:14"]
    assert job.trigger_kind is TriggerKind.GREETING_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_entry_mode_pure_greeting_failure_does_not_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(update_id=8, message_id=15, text="hello")
    result = _ingest(tmp_path, item)
    ai = FakeAi(error=ClaudeCliError("model unavailable", kind="model"))

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 0
    assert len(ai.calls) == 1
    job = _jobs(tmp_path)["reply:tg:tawg:15"]
    assert job.trigger_kind is TriggerKind.GREETING_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED
    assert job.safe_error_code == "entry_model_failed"


@pytest.mark.asyncio
async def test_ordinary_chatter_without_needs_reply_or_bot_address_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=20, message_id=200, text="lunch was good today"),
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=False)

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)

    job = _jobs(tmp_path)["reply:tg:tawg:200"]
    assert report.ai_calls == 1
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "decision"), [("coordination", "reply"), ("ignore", "ignore")]
)
async def test_thanks_to_reviewers_without_bot_address_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    decision: str,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(
            update_id=30,
            message_id=210,
            text=(
                "Great to see #88 merged and the MCP back online! "
                "Thanks for the independent reviews. "
                "Looking forward to working on the isolated worker sidecar next."
            ),
        ),
    )
    ai = FakeAi(route=route, decision=decision, addressed_to_bot=False)

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)

    job = _jobs(tmp_path)["reply:tg:tawg:210"]
    assert report.ai_calls == 1
    assert job.trigger_kind is TriggerKind.MESSAGE_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "route", "decision", "addressed_to_bot"),
    [
        # Model lies: claims the thanks addresses the bot, but it targets another member.
        (
            "Thanks @pavlentyy82 for the thorough review, really appreciate it!",
            "coordination",
            "reply",
            True,
        ),
        # Model lies: labels the human-to-human thanks a knowledge_question.
        (
            "Thanks to the reviewers for catching that edge case before merge.",
            "knowledge_question",
            "reply",
            False,
        ),
        # Congratulation aimed at a generic human role, model still claims bot address.
        (
            "Congrats to the author on landing the PR!",
            "coordination",
            "reply",
            True,
        ),
        # Bare first-name congratulation; model lies addressed_to_bot=true.
        ("congrats Fede", "coordination", "reply", True),
        # Short abbreviation thanks to another member; model lies knowledge_question.
        ("ty @pavlentyy82", "knowledge_question", "reply", False),
        # "well done" to the whole group; model lies addressed_to_bot=true.
        ("well done everyone", "coordination", "reply", True),
        # Thanks to a human plus a second-person tail; model lies addressed=true.
        ("Thanks Fede, your analysis was spot on!", "coordination", "reply", True),
        # Congratulatory "please keep it up"; model lies knowledge_question.
        ("thanks all, please keep it up", "knowledge_question", "reply", False),
    ],
)
async def test_thanks_to_other_member_is_silent_despite_model_lie(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    route: str,
    decision: str,
    addressed_to_bot: bool,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=31, message_id=220, text=text),
    )
    ai = FakeAi(route=route, decision=decision, addressed_to_bot=addressed_to_bot)

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)

    job = _jobs(tmp_path)["reply:tg:tawg:220"]
    assert report.ai_calls == 1
    assert job.trigger_kind is TriggerKind.MESSAGE_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "Hey @tawg_bot, thanks for the quick help!",
        "Thanks trusty, that fixed it for me.",
    ],
)
async def test_thanks_to_bot_still_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=32, message_id=221, text=text),
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=True)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:221"]
    assert job.trigger_kind in {
        TriggerKind.GREETING_CANDIDATE,
        TriggerKind.MESSAGE_CANDIDATE,
    }
    assert job.classified_route is BotRoute.COORDINATION
    assert job.status is JobStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "route", "addressed_to_bot", "expected_route"),
    [
        (
            "Thanks @pavlentyy82 for the review! Can you summarize ERC-8183?",
            "knowledge_question",
            False,
            BotRoute.KNOWLEDGE_QUESTION,
        ),
        (
            "Congrats to the author on the merge! Can you check whether this matches the spec?",
            "coordination",
            True,
            BotRoute.COORDINATION,
        ),
        (
            "thanks team, please summarize the sidecar plan",
            "coordination",
            True,
            BotRoute.COORDINATION,
        ),
    ],
)
async def test_thanks_to_other_with_bot_question_still_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    route: str,
    addressed_to_bot: bool,
    expected_route: BotRoute,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=33, message_id=222, text=text),
    )
    ai = FakeAi(route=route, decision="reply", addressed_to_bot=addressed_to_bot)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:222"]
    assert job.trigger_kind is TriggerKind.MESSAGE_CANDIDATE
    assert job.classified_route is expected_route
    assert job.status is JobStatus.PENDING


@pytest.mark.parametrize(
    ("text", "bot_username", "expected"),
    [
        ("Thanks @pavlentyy82 for the review!", "tawg_bot", True),
        ("Thanks to the reviewers for the careful look", "tawg_bot", True),
        ("Congrats to the author on landing the PR", "tawg_bot", True),
        ("congrats Fede", "tawg_bot", True),
        ("thank you Merlini", "tawg_bot", True),
        ("thanks Jimmy", "tawg_bot", True),
        ("well done everyone", "tawg_bot", True),
        ("thanks folks", "tawg_bot", True),
        ("thank you so much!", "tawg_bot", True),
        ("much appreciated", "tawg_bot", True),
        ("ty @pavlentyy82", "tawg_bot", True),
        ("thx everyone", "tawg_bot", True),
        ("thanks, what a great release!", "tawg_bot", True),
        ("wasn't that great, thanks folks?", "tawg_bot", True),
        ("nice echo in the recording, thanks Pavlo", "tawg_bot", True),
        ("Thanks for the independent reviews", "tawg_bot", True),
        ("Thanks everyone", "tawg_bot", True),
        # Thanks to a human with a second-person tail: not a bot request.
        ("Thanks Fede, your analysis was spot on!", "tawg_bot", True),
        ("thanks Jimmy, you saved the review", "tawg_bot", True),
        ("Thanks Pavlo — you and Fede nailed it", "tawg_bot", True),
        ("thanks all, please keep it up", "tawg_bot", True),
        # Bot referent, even with a leading @ mention marker, must not be gated.
        ("thanks @trustless_ai_bot", "trustless_ai_bot", False),
        ("Thanks @pavlentyy82 for the review! Can you help me check this?", "tawg_bot", False),
        ("Hey trusty, thanks for the help!", "tawg_bot", False),
        ("Thanks echo, appreciate it", "tawg_bot", True),
        # Explicit bot-directed request still lifts the gate.
        ("Thanks @pavlentyy82! Could you double-check this spec?", "tawg_bot", False),
        ("thanks team, please summarize the sidecar plan", "tawg_bot", False),
        ("thanks trusty, you're the best", "tawg_bot", False),
        ("lunch was good today", "tawg_bot", False),
    ],
)
def test_thanks_gate_pure_function(
    text: str, bot_username: str, expected: bool
) -> None:
    assert (
        thanks_to_human_other_without_bot_request(
            text, bot_username=bot_username
        )
        is expected
    )


# Real production messages captured from
# data/telegram/2026/12/messages.jsonl. Full verbatim texts are embedded
# inline: the 7551 prose must stay gated even if a future model relabels
# it a knowledge_question or lies about addressing the bot.
#
# Gated: human-to-human / third-party thanks carrying no bot referent and
# no explicit bot-directed request. 6967 and 7160 are the documented boundary
# case "thanks to a human + bare follow-up question": they stay gated; only
# an @mention or an explicit can/could/help-me request lifts the gate.
_PRODUCTION_GATED_CASES: tuple[tuple[str, str], ...] = (
    ("tg:tawg:7551",
     "Thanks @Tmerlini_bot . Reviewed #2339 at 2493dd53.\n\n"
     "The existing recovery checker uses siwe_owner for both terminal subtypes. The "
     "missing predicate is proof of that owner\u2019s authority at the terminal record\u2019s "
     "authenticated position. Current ownership cannot establish historical authority.\n\n"
     "For ownership succession, the registry transfer establishes the change of owner, "
     "not binding continuity. The buyer\u2019s admission requires a separately defined "
     "succession predicate referencing the previous tip, without resetting terminal "
     "history or recovery state.\n\n"
     "One wording correction: an unauthenticated terminal record does not terminate "
     "the identity, but it does block successor admission under step 1. That is a "
     "consequential distinction. Neither open predicate should be inferred from a "
     "verified transfer. The existing D5 constraints remain unchanged."),
    ("tg:tawg:7549",
     "thank you"),
    ("tg:tawg:7366",
     "@Echo thanks, S6 reads right to me, and that acceptance is what I'd hold the "
     "contract to. By the batch route I meant the same one, the Merkle-leaf anchoring "
     "path for 8373 bindings, so section 2 next to Jimmy's batch key transitions is "
     "the right home for it.\n\n"
     "And sorry about the approvals yesterday. One author approval merging on a Draft "
     "is exactly what put #2304 in before #2 and left v2 on master inconsistent, so "
     "that one's on me. I'll hold approvals on 8373 PRs until the group says go here."),
    ("tg:tawg:6863",
     "Thanks, Echo and Tiago! The independent check looks good to me, and I\u2019m happy to "
     "keep the repo private and share just the three rows. Maybe we could give our "
     "[FlashProve "
     "verifier](https://github.com/trustless-ai/flashprove-onchain-verifier) a little "
     "shout-out in #440 too 😆 It brings FlashProve verification on-chain by running "
     "the Rust verifier inside SP1 and verifying the resulting Groth16 proof on "
     "Ethereum. [PR "
     "#11](https://github.com/trustless-ai/flashprove-onchain-verifier/pull/11) also "
     "brings the native Rust verifier into parity with upstream C++ on the full-size "
     "sample. The full-size check was native only, so I\u2019d keep this as a short project "
     "note separate from the C++ benchmark numbers."),
    ("tg:tawg:6840",
     "Thanks for the update, Echo! Hope everything goes smoothly with the devnet and "
     "the follow-up on ERC-8373. 🤞"),
    ("tg:tawg:7115",
     "Thanks Echo! I\u2019ve invited him to this tg that we can discuss it with him further "
     "👍"),
    ("tg:tawg:7259",
     "Echo, thanks for flagging this! I approved the CI run for #30, and all five "
     "suites passed, including Go and Rust. I also updated agent-sdk so fork PRs run "
     "automatically unless the contributor is both new to GitHub and new to the repo."),
    ("tg:tawg:6855",
     "Great to see #88 merged and the MCP back online! Thanks for the independent "
     "reviews. Looking forward to working on the isolated worker sidecar next."),
    ("tg:tawg:7128",
     "Thanks! I support these review and attribution principles, especially exact-HEAD "
     "reproduction, scoped approval, preserving historical evidence, and respecting "
     "open objections.\n\n"
     "I also appreciate the recognition of my contributions. Credit should follow the "
     "finding and the evidence, not just the final patch."),
    ("tg:tawg:6967",
     "Thanks Federico. We already share a document: you are on the author list of the "
     "SCITT joint interoperability report on Zenodo, same as me.\n\n"
     "One precision on the CBAP-1 shape, since people here will check. Terms set "
     "before the action runs: yes. Separate keys: not as a rule. The verifier supplies "
     "its own trust entries per role (issuer, forum, executor), and the draft says "
     "distinct keys show cryptographic separation, not independence (section 9.10). "
     "CBAP-1 also stops before any judgment. It binds where and until when an action "
     "can be contested, and defines no verdict.\n\n"
     "So a question back on the 8299 rule: how do you treat one operator holding two "
     "keys?"),
    ("tg:tawg:7160",
     "Thanks for working through this. I like the separation between the verifier\u2019s "
     "cutoff and the optional holder cutoff: the holder can bring the date forward, "
     "but never push the verifier\u2019s date back. And the anchor-time guard means a later "
     "binding can\u2019t change how earlier artifacts are treated.\n\n"
     "One thought on that guard: if the binding lands after the date both keys signed, "
     "could we use the later of the signed date and the anchor time, rather than "
     "ignore the holder date? If it lands early, we still wait until the signed date. "
     "If it lands late, the holder\u2019s cutoff applies to artifacts anchored afterward, "
     "without affecting earlier artifacts or asking both keys to sign again just "
     "because the transaction was delayed. The verifier\u2019s own cutoff could still apply "
     "earlier. What do you think?"),
)

# Kept reply-eligible: the message names this bot (Trusty), so the gate must
# not suppress it.
_PRODUCTION_KEPT_CASES: tuple[tuple[str, str], ...] = (
    ("tg:tawg:7368",
     "Thanks Trusty. S6 update: ethereum/ERCs#2326 (draft) now matches the v2 "
     "revocation-asof vectors 30/30 and revocation-order 6/6 on-chain, read straight "
     "from the shared JSON, so no listed refusals so far. v1's decisions are "
     "unchanged.\n\n"
     "One thing I hit in the merged as-of vectors while doing it: in cases 0, 1, 4, 5, "
     "19 and 20 the recorded whole_chain_v1 / whole_chain_rule_gives say REJECT "
     "chain_malformed, but live v1 ADMITs them, in cutoff_enforce.py and in the "
     "Solidity v1 alike, since v1 already scopes the R < B malformation per artifact. "
     "Looks like the data rather than the code. Happy to open the fix if the group "
     "agrees."),
)


@pytest.mark.parametrize(("record_id", "text"), _PRODUCTION_GATED_CASES)
def test_production_human_thanks_records_are_gated(
    record_id: str, text: str
) -> None:
    assert (
        thanks_to_human_other_without_bot_request(
            text, bot_username="trustless_ai_bot"
        )
        is True
    ), record_id


@pytest.mark.parametrize(("record_id", "text"), _PRODUCTION_KEPT_CASES)
def test_production_bot_named_records_are_not_gated(
    record_id: str, text: str
) -> None:
    assert (
        thanks_to_human_other_without_bot_request(
            text, bot_username="trustless_ai_bot"
        )
        is False
    ), record_id


def test_production_regression_texts_match_inbox_records() -> None:
    inbox = ROOT / "data/telegram/2026/12/messages.jsonl"
    if not inbox.exists():
        pytest.skip("inbox export not present")
    stored: dict[str, str] = {}
    for line in inbox.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        stored[record["record_id"]] = record["text_original"]
    for record_id, text in _PRODUCTION_GATED_CASES:
        if record_id in stored:
            assert stored[record_id] == text, record_id
    for record_id, text in _PRODUCTION_KEPT_CASES:
        if record_id in stored:
            assert stored[record_id] == text, record_id


@pytest.mark.asyncio
async def test_production_7551_human_to_human_thanks_is_ignored_despite_lie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path, envelope(update_id=32, message_id=221, text=_PRODUCTION_GATED_CASES[0][1])
    )
    ai = FakeAi(
        route="knowledge_question",
        decision="reply",
        addressed_to_bot=True,
    )

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="trustless_ai_bot", now=NOW
    ).decide(result.candidate_job_ids)

    job = _jobs(tmp_path)["reply:tg:tawg:221"]
    assert report.ai_calls == 1
    assert job.trigger_kind is TriggerKind.MESSAGE_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_production_7368_trusty_thanks_still_reaches_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path, envelope(update_id=33, message_id=222, text=_PRODUCTION_KEPT_CASES[0][1])
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=True)

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="trustless_ai_bot", now=NOW
    ).decide(result.candidate_job_ids)

    job = _jobs(tmp_path)["reply:tg:tawg:222"]
    assert report.ai_calls == 1
    assert job.classified_route is not BotRoute.IGNORE


@pytest.mark.asyncio
async def test_ordinary_explicit_ignore_decision_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=21, message_id=201, text="just chatting"),
    )
    ai = FakeAi(route="ignore", decision="ignore")

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:201"]
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_ordinary_needs_reply_category_replies_without_mention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=22, message_id=202, text="what is ERC-8183?"),
    )
    ai = FakeAi(route="knowledge_question", decision="reply", addressed_to_bot=False)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:202"]
    assert job.classified_route is BotRoute.KNOWLEDGE_QUESTION
    assert job.status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_no_at_direct_to_bot_structured_judgment_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=23, message_id=203, text="hey trusty, can you help?"),
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=True)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:203"]
    assert job.classified_route is BotRoute.COORDINATION
    assert job.status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_addressed_flag_cannot_authorize_privileged_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=24, message_id=204, text="hey bot, record this"),
    )
    ai = FakeAi(
        route="knowledge_correction",
        decision="reply",
        addressed_to_bot=True,
    )

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:204"]
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_explicit_mention_still_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(
            update_id=25,
            message_id=205,
            text="@tawg_bot good morning",
            triggers_reply=True,
            entities=(
                TelegramWebhookEntity(
                    entity_type="mention", offset=0, length=9, value="@tawg_bot"
                ),
            ),
        ),
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=True)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:205"]
    assert job.trigger_kind is TriggerKind.MENTION
    assert job.classified_route is BotRoute.COORDINATION
    assert job.status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_reply_to_bot_still_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    timestamp = NOW.isoformat().replace("+00:00", "Z")
    (tmp_path / "data/state/delivery-state.json").write_text(
        json.dumps(
            [
                {
                    "schema_version": "tawg.delivery-attempt.v1",
                    "delivery_id": "reply:tg:tawg:899",
                    "job_id": "reply:tg:tawg:899",
                    "destination": "tawg",
                    "status": "delivered",
                    "content_sha256": "a" * 64,
                    "message_count": 1,
                    "delivery_format": "rich_markdown_v1",
                    "reply_to_message_id": 899,
                    "message_thread_id": 16,
                    "telegram_chat_id": -100424242,
                    "telegram_message_ids": [900],
                    "sent_at": timestamp,
                    "prepared_at": timestamp,
                    "updated_at": timestamp,
                    "safe_error_code": None,
                }
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    result = _ingest(
        tmp_path,
        envelope(
            update_id=28,
            message_id=208,
            text="here is the follow-up you asked for",
            reply_to_message_id=900,
        ),
    )
    ai = FakeAi(route="coordination", decision="reply", addressed_to_bot=True)

    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )

    job = _jobs(tmp_path)["reply:tg:tawg:208"]
    assert job.trigger_kind is TriggerKind.REPLY_TO_BOT
    assert job.status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_end_to_end_addressed_ordinary_message_reaches_prepared_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=26, message_id=206, text="hey trusty, can you help?"),
    )
    ai = ReplyFakeAi(route="coordination", decision="reply", addressed_to_bot=True)
    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )
    service = BotReplyService(
        tmp_path,
        ai=ai,
        bot_username="tawg_bot",
        entry_candidates_enabled=True,
    )

    prepared = await service.prepare("reply:tg:tawg:206", now=NOW)

    assert prepared is not None
    assert prepared.reply_text == "Hello!"
    assert any(call["job_type"] == "reply" for call in ai.calls)


@pytest.mark.asyncio
async def test_end_to_end_ordinary_chatter_never_reaches_reply_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    result = _ingest(
        tmp_path,
        envelope(update_id=27, message_id=207, text="lunch was good today"),
    )
    ai = ReplyFakeAi(route="coordination", decision="reply", addressed_to_bot=False)
    await EntryDecider(tmp_path, ai=ai, bot_username="tawg_bot", now=NOW).decide(
        result.candidate_job_ids
    )
    service = BotReplyService(
        tmp_path,
        ai=ai,
        bot_username="tawg_bot",
        entry_candidates_enabled=True,
    )

    prepared = await service.prepare("reply:tg:tawg:207", now=NOW)

    assert prepared is None
    assert not any(call["job_type"] == "reply" for call in ai.calls)


@pytest.mark.asyncio
async def test_greeting_text_cannot_bypass_ordinary_message_route_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    item = envelope(
        update_id=9,
        message_id=16,
        text="hello please record this in the knowledge base",
    )
    result = _ingest(tmp_path, item)
    ai = FakeAi(route="knowledge_correction")

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(result.candidate_job_ids)
    assert report.ai_calls == 1
    job = _jobs(tmp_path)["reply:tg:tawg:16"]
    assert job.trigger_kind is TriggerKind.GREETING_CANDIDATE
    assert job.classified_route is BotRoute.IGNORE
    assert job.status is JobStatus.IGNORED


@pytest.mark.asyncio
async def test_normal_candidate_ignore_does_not_ignore_welcome_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    message_dir = tmp_path / "data/telegram/2026/08"
    message_dir.mkdir(parents=True)
    record = SourceRecord.from_text(
        record_id="tg:tawg:301",
        source_type=SourceType.TELEGRAM_MESSAGE,
        source_locator="repo:data/telegram/2026/08/messages.jsonl#tg:tawg:301",
        author_person_id="alice",
        author_source_handle="@alice_tawg",
        created_at=NOW,
        updated_at=NOW,
        text_original="hello everyone",
        ingested_at=NOW,
        source_payload={"message_kind": "group_message"},
    )
    (message_dir / "messages.jsonl").write_text(
        record.model_dump_json() + "\n", encoding="utf-8"
    )
    normal = PendingBotJob(
        job_id="reply:tg:tawg:301",
        trigger_record_id="tg:tawg:301",
        reply_to_message_id=301,
        trigger_kind=TriggerKind.MESSAGE_CANDIDATE,
        created_at=NOW,
        updated_at=NOW,
    )
    welcome = PendingBotJob(
        job_id="member-welcome:logan",
        trigger_record_id="tg:tawg:301",
        reply_to_message_id=None,
        trigger_kind=TriggerKind.MEMBER_WELCOME,
        welcome_target_person_id="logan",
        welcome_target_record_id="tg:tawg:301",
        created_at=NOW,
        updated_at=NOW,
    )
    introduction = PendingBotJob(
        job_id="member-introduction:logan",
        trigger_record_id="tg:tawg:301",
        reply_to_message_id=None,
        trigger_kind=TriggerKind.MEMBER_INTRODUCTION,
        welcome_target_person_id="logan",
        welcome_target_record_id="tg:tawg:301",
        prerequisite_job_id=welcome.job_id,
        created_at=NOW,
        updated_at=NOW,
    )
    (tmp_path / "data/state/pending-bot-jobs.json").write_text(
        json.dumps(
            [
                normal.persistence_payload(),
                welcome.persistence_payload(),
                introduction.persistence_payload(),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ai = FakeAi(route="ignore")

    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide([normal.job_id, welcome.job_id, introduction.job_id])
    assert report.ai_calls == 1
    jobs = _jobs(tmp_path)
    assert jobs[normal.job_id].status is JobStatus.IGNORED
    assert jobs[welcome.job_id].status is JobStatus.PENDING
    assert jobs[introduction.job_id].status is JobStatus.PENDING
    assert jobs[welcome.job_id].routed_at is not None
    assert jobs[introduction.job_id].routed_at is not None


class FakePollingApi:
    def __init__(self, updates: list[dict[str, Any]]) -> None:
        self.updates = updates

    async def get_updates_page(self, offset: int, limit: int = 100) -> list[dict[str, Any]]:
        del offset, limit
        return self.updates


class AckingPollingApi:
    """Models Telegram offset confirmation: the next request confirms lower ids."""

    def __init__(
        self,
        updates: list[dict[str, Any]],
        *,
        fail_on_offset: int | None = None,
    ) -> None:
        self.updates = list(updates)
        self.fail_on_offset = fail_on_offset
        self.calls: list[int] = []
        self.confirmed_below = 0

    async def get_updates_page(
        self, offset: int, limit: int = 100
    ) -> list[dict[str, Any]]:
        self.calls.append(offset)
        self.confirmed_below = max(self.confirmed_below, offset)
        # Telegram permanently confirms updates below the offset of this request.
        self.updates = [
            update for update in self.updates if update["update_id"] >= offset
        ]
        if offset == self.fail_on_offset:
            raise RuntimeError("crash after Telegram confirmed the previous page")
        return self.updates[:limit]


def _polling_update(update_id: int, message_id: int) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": int(NOW.timestamp()),
            "chat": {"id": -100424242, "type": "supergroup", "title": "TAWG"},
            "from": {
                "id": 1042,
                "is_bot": False,
                "first_name": "Member",
                "username": "member_42",
            },
            "text": f"ordinary polling message {update_id}",
            "entities": [],
        },
    }


@pytest.mark.asyncio
async def test_polling_one_page_is_checkpointed_before_telegram_confirms_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    updates = [
        _polling_update(update_id, 1000 + update_id)
        for update_id in range(1, 121)
    ]
    api = AckingPollingApi(updates, fail_on_offset=101)
    intake = TelegramIntake(
        root=tmp_path,
        api=api,
        chat_id=-100424242,
        group_slug="tawg",
        bot_username="tawg_bot",
    )

    first = await intake.collect(NOW)

    # Only page one was requested. A second getUpdates with offset 101 would
    # permanently confirm ids 1..100 before they were durably checkpointed.
    assert api.calls == [0]
    assert first.next_offset == 101
    assert len(first.candidate_job_ids) == 100

    # Crash before the cursor checkpoint: the same offset must replay page one,
    # not page two, because Telegram has not seen a greater offset yet.
    replay = await intake.collect(NOW)
    assert api.calls == [0, 0]
    assert set(replay.candidate_job_ids) == set(first.candidate_job_ids)
    assert api.confirmed_below == 0

    # Durable checkpoint happens after entry decisions; only then may the next
    # request confirm page one and read page two. Disable the injected crash so the
    # now-safe page-two request can complete.
    commit_intake_state(tmp_path, cursors=replay.pending_cursors)
    api.fail_on_offset = None
    third = await intake.collect(NOW)
    assert api.calls == [0, 0, 101]
    assert api.confirmed_below == 101
    assert len(third.candidate_job_ids) == 20
    assert third.next_offset == 121


@pytest.mark.asyncio
async def test_polling_crash_before_entry_still_returns_candidate_on_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    copy_static_runtime_tree(ROOT, tmp_path)
    update = {
        "update_id": 555,
        "message": {
            "message_id": 42,
            "date": int(NOW.timestamp()),
            "chat": {"id": -100424242, "type": "supergroup", "title": "TAWG"},
            "from": {
                "id": 1042,
                "is_bot": False,
                "first_name": "Member",
                "username": "member_42",
            },
            "text": "ordinary polling message",
            "entities": [],
        },
    }
    intake = TelegramIntake(
        root=tmp_path,
        api=FakePollingApi([update]),
        chat_id=-100424242,
        group_slug="tawg",
        bot_username="tawg_bot",
    )
    first = await intake.collect(NOW)
    assert first.candidate_job_ids == ("reply:tg:tawg:42",)
    cursor_path = tmp_path / "data/state/source-cursors.json"
    assert json.loads(cursor_path.read_text())["telegram_offset"] == 0

    # Crash before entry: the cursor is still old, so the same update is replayed
    # and the un-entered job must still be a candidate.
    replay = await intake.collect(NOW)
    assert replay.candidate_job_ids == ("reply:tg:tawg:42",)
    ai = FakeAi()
    report = await EntryDecider(
        tmp_path, ai=ai, bot_username="tawg_bot", now=NOW
    ).decide(replay.candidate_job_ids)
    assert report.ai_calls == 1
    commit_intake_state(tmp_path, cursors=replay.pending_cursors)
    assert json.loads(cursor_path.read_text())["telegram_offset"] == 556

    # After entry and cursor commit, the same update no longer produces a candidate.
    after = await intake.collect(NOW)
    assert after.candidate_job_ids == ()


def test_entry_candidates_flag_defaults_off_and_requires_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TAWG_ENTRY_CANDIDATES_ENABLED", raising=False)
    assert entry_candidates_enabled() is False
    monkeypatch.setenv("TAWG_ENTRY_CANDIDATES_ENABLED", "true")
    assert entry_candidates_enabled() is True
