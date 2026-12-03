from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tawg_bot.delivery import DeliveryService
from tawg_bot.models import (
    BotRoute,
    DeliveryAttempt,
    DeliveryStatus,
    JobStatus,
    PendingBotJob,
    RouteContextScope,
    TriggerKind,
)
from tawg_bot.telegram_api import SentMessage

PROJECT = Path(__file__).parents[2]
NOW = datetime(2026, 12, 2, 23, 37, tzinfo=UTC)
DELIVERED_AT = datetime(2026, 12, 2, 16, 55, 50, tzinfo=UTC)


class Api:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
    ) -> SentMessage:
        del reply_to_message_id, message_thread_id
        self.calls.append(text)
        return SentMessage(message_id=6959, chat_id=chat_id)


class Checkpoint:
    async def publish(self, operation_id: str, root: Path) -> None:
        del operation_id, root


def seed(root: Path) -> None:
    (root / "config").mkdir()
    (root / "config/privacy.yml").write_bytes((PROJECT / "config/privacy.yml").read_bytes())
    state = root / "data/state"
    state.mkdir(parents=True)
    (state / "delivery-state.json").write_text("[]\n", encoding="utf-8")
    (state / "pending-bot-jobs.json").write_text("[]\n", encoding="utf-8")


def delivered_attempt(job_id: str, text: str) -> DeliveryAttempt:
    return DeliveryAttempt(
        delivery_id=job_id,
        job_id=job_id,
        status=DeliveryStatus.DELIVERED,
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        reply_text=text,
        message_count=1,
        delivery_format="rich_markdown_v1",
        telegram_chat_id=-10077,
        telegram_message_ids=[6959],
        sent_at=DELIVERED_AT,
        prepared_at=DELIVERED_AT,
        updated_at=DELIVERED_AT,
    )


def write_jobs(root: Path, jobs: list[PendingBotJob]) -> None:
    (root / "data/state/pending-bot-jobs.json").write_text(
        json.dumps([job.persistence_payload() for job in jobs], indent=2) + "\n",
        encoding="utf-8",
    )


def read_jobs(root: Path) -> list[dict[str, object]]:
    return json.loads(
        (root / "data/state/pending-bot-jobs.json").read_text(encoding="utf-8")
    )


def write_attempt(root: Path, attempt: DeliveryAttempt) -> None:
    (root / "data/state/delivery-state.json").write_text(
        json.dumps([attempt.model_dump(mode="json")]) + "\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_delivery_reasserts_a_job_a_stale_checkpoint_reverted(
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    text = "Thanks! Recorded."
    job = PendingBotJob(
        job_id="reply:tg:tawg:12",
        trigger_record_id="tg:tawg:12",
        reply_to_message_id=12,
        status=JobStatus.READY,
        attempts=81,
        prepared_reply_text=text,
        created_at=DELIVERED_AT,
        updated_at=NOW,
    )
    write_jobs(tmp_path, [job])
    write_attempt(tmp_path, delivered_attempt(job.job_id, text))
    api = Api()

    result = await DeliveryService(
        tmp_path, api=api, chat_id=-10077, checkpoint=Checkpoint()
    ).deliver(job_id=job.job_id, text=text, reply_to_message_id=12, now=NOW)

    assert api.calls == []
    assert result.telegram_message_ids == [6959]
    jobs = read_jobs(tmp_path)
    assert jobs[0]["status"] == JobStatus.DELIVERED
    assert jobs[0]["updated_at"] == "2026-12-02T16:55:50Z"
    assert jobs[0]["attempts"] == 81


@pytest.mark.asyncio
async def test_delivery_reconcile_restores_the_member_mutation_receipt(
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    trigger_text = "Welcome @CryptoGeekPT"
    trigger_sha = hashlib.sha256(trigger_text.encode("utf-8")).hexdigest()
    (tmp_path / "knowledge/acknowledgements").mkdir(parents=True)
    (tmp_path / "knowledge/acknowledgements/cryptogeekpt.md").write_text(
        "---\ntitle: CryptoGeekPT\ntype: person\n---\n", encoding="utf-8"
    )
    archive = tmp_path / "data/telegram/2026/12"
    archive.mkdir(parents=True)
    (archive / "messages.jsonl").write_text(
        json.dumps(
            {
                "schema_version": "tawg.source-record.v1",
                "record_id": "tg:tawg:6958",
                "source_type": "telegram_message",
                "source_locator": "repo:data/telegram/2026/12/messages.jsonl#tg:tawg:6958",
                "author_person_id": "merlini",
                "author_source_handle": "@GobRoss",
                "created_at": "2026-12-02T16:55:45Z",
                "updated_at": "2026-12-02T16:55:45Z",
                "text_original": trigger_text,
                "content_sha256": trigger_sha,
                "ingested_at": "2026-12-02T16:56:00Z",
                "source_payload": {},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    text = "@CryptoGeekPT Welcome to Trustless AI! \U0001f44b"
    job = PendingBotJob(
        job_id="member-welcome:cryptogeekpt",
        trigger_record_id="tg:tawg:6958",
        reply_to_message_id=None,
        status=JobStatus.READY,
        attempts=81,
        trigger_kind=TriggerKind.MEMBER_WELCOME,
        welcome_target_person_id="cryptogeekpt",
        welcome_target_record_id="tg:tawg:6957",
        classified_route=BotRoute.COORDINATION,
        router_context_scope=RouteContextScope.CONVERSATION,
        router_context_sha256="c" * 64,
        router_version="contextual-ai-v5",
        routed_at=DELIVERED_AT,
        prepared_reply_text=text,
        created_at=DELIVERED_AT,
        updated_at=NOW,
    )
    write_jobs(tmp_path, [job])
    write_attempt(tmp_path, delivered_attempt(job.job_id, text))

    await DeliveryService(
        tmp_path, api=Api(), chat_id=-10077, checkpoint=Checkpoint()
    ).deliver(job_id=job.job_id, text=text, reply_to_message_id=None, now=NOW)

    jobs = read_jobs(tmp_path)
    assert jobs[0]["status"] == JobStatus.DELIVERED
    assert jobs[0]["knowledge_mutation_paths"] == [
        "knowledge/acknowledgements/cryptogeekpt.md",
        "knowledge/index.md",
    ]
    assert jobs[0]["knowledge_mutation_trigger_sha256"] == trigger_sha


@pytest.mark.asyncio
async def test_delivery_reconcile_leaves_a_cancelled_job_alone(tmp_path: Path) -> None:
    seed(tmp_path)
    text = "Thanks! Recorded."
    job = PendingBotJob(
        job_id="reply:tg:tawg:12",
        trigger_record_id="tg:tawg:12",
        reply_to_message_id=12,
        status=JobStatus.CANCELLED,
        safe_error_code="operator_discarded",
        created_at=DELIVERED_AT,
        updated_at=DELIVERED_AT,
    )
    write_jobs(tmp_path, [job])
    write_attempt(tmp_path, delivered_attempt(job.job_id, text))

    await DeliveryService(
        tmp_path, api=Api(), chat_id=-10077, checkpoint=Checkpoint()
    ).deliver(job_id=job.job_id, text=text, reply_to_message_id=12, now=NOW)

    jobs = read_jobs(tmp_path)
    assert jobs[0]["status"] == JobStatus.CANCELLED
