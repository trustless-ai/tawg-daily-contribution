"""Persist a bounded number of model requests for each Daily window."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from tawg_bot.daily import DailyAi
from tawg_bot.delivery import DeliveryCheckpoint
from tawg_bot.unit_of_work import RepositoryUnitOfWork

_STATE_PATH = "data/state/daily-attempt-limit.json"
_MAX_ATTEMPTS = 3
_SCHEMA_V1 = "tawg.daily-attempt-limit.v1"
_SCHEMA = "tawg.daily-attempt-limit.v2"
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# A request still marked in flight after this long is treated as consumed: the process
# died mid-call often enough that resuming has stopped being useful.
_IN_FLIGHT_TTL = timedelta(minutes=20)


class DailyAttemptsExhausted(RuntimeError):
    """The current window's model request limit has been reached."""


@dataclass(frozen=True, slots=True)
class _AttemptState:
    attempts: int
    in_flight_at: datetime | None


def _format_stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime(_STAMP_FORMAT)


class DailyAttemptLimit:
    def __init__(
        self,
        root: Path,
        *,
        window_id: str,
        checkpoint: DeliveryCheckpoint,
        ai: DailyAi,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = root
        self.window_id = window_id
        self.checkpoint = checkpoint
        self.ai = ai
        self._now = now or (lambda: datetime.now(UTC))

    @staticmethod
    def _load(root: Path, window_id: str) -> _AttemptState:
        path = root / _STATE_PATH
        if not path.exists():
            return _AttemptState(0, None)
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError
            schema = state.get("schema_version")
            if schema == _SCHEMA_V1:
                if set(state) != {"schema_version", "window_id", "attempts"}:
                    raise ValueError
                in_flight_at: datetime | None = None
            elif schema == _SCHEMA:
                if set(state) != {"schema_version", "window_id", "attempts", "in_flight_at"}:
                    raise ValueError
                raw_in_flight = state["in_flight_at"]
                if raw_in_flight is None:
                    in_flight_at = None
                elif isinstance(raw_in_flight, str):
                    in_flight_at = datetime.strptime(raw_in_flight, _STAMP_FORMAT).replace(
                        tzinfo=UTC
                    )
                else:
                    raise ValueError
            else:
                raise ValueError
            if (
                not isinstance(state["window_id"], str)
                or type(state["attempts"]) is not int
                or state["attempts"] < 0
            ):
                raise ValueError
        except (OSError, ValueError, TypeError):
            raise ValueError("invalid Daily attempt state") from None
        if state["window_id"] != window_id:
            return _AttemptState(0, None)
        return _AttemptState(state["attempts"], in_flight_at)

    @classmethod
    def exhausted(cls, root: Path, window_id: str) -> bool:
        return cls._load(root, window_id).attempts >= _MAX_ATTEMPTS

    def _write(self, *, attempts: int, in_flight_at: datetime | None, operation_id: str) -> None:
        uow = RepositoryUnitOfWork(self.root, operation_id=operation_id)
        uow.register_external_evidence(())
        uow.stage_json(
            _STATE_PATH,
            {
                "schema_version": _SCHEMA,
                "window_id": self.window_id,
                "attempts": attempts,
                "in_flight_at": None if in_flight_at is None else _format_stamp(in_flight_at),
            },
        )
        uow.publish()

    def _settle(self, attempts: int) -> None:
        try:
            self._write(
                attempts=attempts,
                in_flight_at=None,
                operation_id=f"daily-attempt-settled:{attempts}",
            )
        except Exception:
            # The model outcome already happened; a leftover in-flight marker is bounded by
            # _IN_FLIGHT_TTL, so never mask the real result with this bookkeeping write.
            print(f"tawg_event=daily_attempt_settle_failed attempt={attempts}")

    async def run(
        self,
        *,
        job_type: Literal["daily"],
        context_pack: str,
        operation_id: str,
        max_budget_usd: str,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        state = self._load(self.root, self.window_id)
        now = self._now()
        # A preempted container is restarted with the same input; that restart is the same
        # model request and must not consume another attempt.
        resuming = (
            state.in_flight_at is not None
            and state.attempts >= 1
            and state.in_flight_at <= now
            and now - state.in_flight_at < _IN_FLIGHT_TTL
        )
        if resuming:
            count = state.attempts
            print(f"tawg_event=daily_attempt_resumed attempt={count}")
            self._write(
                attempts=count,
                in_flight_at=now,
                operation_id=f"daily-attempt-resume:{count}",
            )
        else:
            if state.attempts >= _MAX_ATTEMPTS:
                raise DailyAttemptsExhausted("Daily model attempt limit reached")
            count = state.attempts + 1
            checkpoint_id = f"daily-model-attempt:{self.window_id.replace(':', '-')}:{count}"
            self._write(attempts=count, in_flight_at=now, operation_id=checkpoint_id)
            await self.checkpoint.publish(checkpoint_id, self.root)
        try:
            result = await self.ai.run(
                job_type=job_type,
                context_pack=context_pack,
                operation_id=operation_id,
                max_budget_usd=max_budget_usd,
                timeout_seconds=timeout_seconds,
            )
        except BaseException as error:
            # An attempt that ends here consumed one of the three model attempts but used to
            # leave no trace at all, so a window that silently spent an attempt looked
            # identical to one that never started. Name the class only, never the message.
            print(
                f"tawg_event=daily_attempt_interrupted attempt={count} "
                f"exception={type(error).__name__}",
                flush=True,
            )
            self._settle(count)
            raise
        self._settle(count)
        print(f"tawg_event=daily_attempt_completed attempt={count}", flush=True)
        return result
