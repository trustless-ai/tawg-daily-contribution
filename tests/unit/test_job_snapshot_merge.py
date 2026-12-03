from __future__ import annotations

from datetime import UTC, datetime

from tawg_bot.models import JobStatus, PendingBotJob
from tawg_bot.runtime import merge_restored_jobs

EARLY = datetime(2026, 12, 2, 16, 55, 50, tzinfo=UTC)
LATE = datetime(2026, 12, 2, 23, 30, 5, tzinfo=UTC)


def job(status: JobStatus, *, updated_at: datetime = EARLY, **overrides: object) -> PendingBotJob:
    payload: dict[str, object] = {
        "job_id": "reply:tg:tawg:6958",
        "trigger_record_id": "tg:tawg:6958",
        "reply_to_message_id": 6958,
        "status": status,
        "created_at": EARLY,
        "updated_at": updated_at,
    }
    payload.update(overrides)
    return PendingBotJob.model_validate(payload)


def test_stale_snapshot_cannot_resurrect_a_delivered_job() -> None:
    delivered = job(JobStatus.DELIVERED, updated_at=EARLY, prepared_reply_text="Thanks!")
    by_id = {delivered.job_id: delivered}

    stale = job(JobStatus.READY, updated_at=EARLY, prepared_reply_text="Thanks!")

    changed = merge_restored_jobs(by_id, (stale.persistence_payload(),))

    assert changed is False
    assert by_id[delivered.job_id].status is JobStatus.DELIVERED


def test_snapshot_still_restores_an_active_job() -> None:
    by_id = {"reply:tg:tawg:6958": job(JobStatus.PENDING)}

    changed = merge_restored_jobs(
        by_id,
        (
            job(
                JobStatus.READY,
                updated_at=LATE,
                prepared_reply_text="Thanks!",
            ).persistence_payload(),
        ),
    )

    assert changed is True
    assert by_id["reply:tg:tawg:6958"].status is JobStatus.READY
    assert by_id["reply:tg:tawg:6958"].prepared_reply_text == "Thanks!"


def test_snapshot_adds_an_unknown_job_and_ignores_an_identical_one() -> None:
    restored = job(JobStatus.READY, prepared_reply_text="Thanks!")
    by_id: dict[str, PendingBotJob] = {}

    assert merge_restored_jobs(by_id, (restored.persistence_payload(),)) is True
    assert by_id[restored.job_id] == restored
    assert merge_restored_jobs(by_id, (restored.persistence_payload(),)) is False
