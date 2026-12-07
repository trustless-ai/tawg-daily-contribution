"""One entry decision per real new message, isolated from business preparation."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from tawg_bot.ai_router import AiRouteRejected, ContextualAiRouter, RouteDecision
from tawg_bot.bot_router import BotRouter, fallback_route
from tawg_bot.claude_cli import ClaudeCliError
from tawg_bot.conversation_context import (
    ConversationContextBuilder,
    ConversationContextRejected,
)
from tawg_bot.feature_flags import ENTRY_ROUTER_VERSION
from tawg_bot.models import (
    BotRoute,
    JobStatus,
    PendingBotJob,
    RouteContextScope,
    SourceRecord,
    TriggerKind,
)
from tawg_bot.privacy import PrivacyFilter
from tawg_bot.query import SourceQuery
from tawg_bot.unit_of_work import RepositoryUnitOfWork

_LOG_FACT_CHARS = 240

# Gratitude / congratulations cues that open a social thanks message. Includes
# the short typo/abbreviation forms seen in group chat (ty, thx, thnx, tyvm).
_THANKS_CUE = re.compile(
    r"\b(?:thank(?:s| you| you all| y'all)|thx|thnx|tyvm|ty|"
    r"congrat(?:ulations|s)|kudos|appreciat(?:e|ed|es|ion|ing)|"
    r"well done|great work|nice work|good work|shout[\s-]?out|well played|"
    r"hats off|bravo|nice one)\b",
    re.IGNORECASE,
)

# "Trusty" is an unambiguous whole-word bot alias (it does not match
# "trustless"). "Echo" is also an ordinary English word and a possible member
# name, so it is NOT scanned as a bare word: it counts as the bot only when it
# sits in a vocative slot next to a thanks/greeting cue, or trails a cue.
_BOT_TRUSTY = re.compile(r"\btrusty\b", re.IGNORECASE)
_BOT_ECHO_VOCATIVE = re.compile(
    r"(?:thank(?:s| you)?|thx|thnx|ty|tyvm|hey|hi|hello|@[A-Za-z0-9_]{1,64})"
    r"[^\n.!?]{0,16}\becho\b"
    r"|\becho\b[^\n.!?]{0,16}(?:thank|appreciat|help|fix)",
    re.IGNORECASE,
)

# Human thankee markers are kept only as documentation of what the prose may
# contain; the gate no longer requires one to match. The thankee can be a
# named person, an @handle, or a role noun such as "the reviewers", "the
# author", "PR submitter", and the gate stays silent for all of them.
#
# An ask directed at the bot must be an explicit request, not a second-person
# tail. Bare "you/your/ur" does NOT count: "thanks Fede, your analysis was
# spot on!" and "thanks Jimmy, you saved the review" are congratulations to a
# human, not a bot request. Bare wh-words and a bare question mark do not count
# either: "thanks, what a great release!" and "thanks folks?" stay silent.
#
# Explicit request forms covered:
#   - a modal/auxiliary + "you": can/could/would/will/may/might/do/does/did/
#     should/are/is you
#   - "help me/us/you"
#   - "please" followed (within 0-3 words) by a request verb, so a warm
#     "please keep it up" does not lift the gate.
_PLEASE_REQUEST_VERBS = (
    r"check|verify|recheck|audit|summarize|summarise|fix|help|explain|show|"
    r"tell|add|update|record|confirm|look|review|draft|write|run|test|send|"
    r"post|cite|compare|translate|clarify|build|double[- ]?check|open|close"
)
_PLEASE_REQUEST = re.compile(
    rf"\bplease\s+(?:[a-z0-9'-]+\s+){{0,3}}(?:{_PLEASE_REQUEST_VERBS})\b",
    re.IGNORECASE,
)
_BOT_DIRECTED_ASK = re.compile(
    r"\b(?:can|could|would|will|may|might|do|does|did|should|are|is)\s+you\b"
    r"|\bhelp\s+(?:me|us|you)\b",
    re.IGNORECASE,
)


def _bot_referent_present(folded: str, bot_handle: str) -> bool:
    """Return True when the folded text names the bot by handle or display alias.

    The handle match permits a leading "@" mention marker: the boundary lookbehind
    rejects only word characters, so ``@trustless_ai_bot`` still matches the
    configured ``trustless_ai_bot`` handle.
    """
    if bot_handle and re.search(
        rf"(?<![A-Za-z0-9_]){re.escape(bot_handle)}(?![A-Za-z0-9_])", folded
    ):
        return True
    if _BOT_TRUSTY.search(folded):
        return True
    return bool(_BOT_ECHO_VOCATIVE.search(folded))


def thanks_to_human_other_without_bot_request(
    text: str,
    *,
    bot_username: str,
) -> bool:
    """Pure deterministic guard: is this a thanks/congrats that asks nothing of
    the bot, even when it targets another member?

    Why this gate lives in the controller and is not left to the prompt:
    prompts only give the model a soft instruction. Commit 8a5ade6794 (PR #27,
    2026-12-02) already recorded "thanks to others -> ignore, addressed_to_bot=false"
    in ``route_entry-system.md``, yet the bot still misreplied in production: the
    model mislabels ``addressed_to_bot=true`` or routes the message to
    ``knowledge_question`` even for human-to-human thanks. A soft constraint can
    be contradicted by the model at call time, so the controller applies this
    pure, side-effect-free check as the non-negotiable backstop. The prompt stays
    a UX hint to keep the model's classification honest; this function is the
    actual safety boundary.

    Criteria (all required): a gratitude/congrats cue is present, the bot is not
    named by handle or alias, and no bot-directed question or request cue is
    present. The gate deliberately does NOT require the thankee to be an @handle
    or a role noun: "congrats Fede", "thanks Jimmy", "well done everyone", and
    "thanks folks" are all covered without maintaining a name table. It returns
    False (do not gate) when the bot is named or an ask cue appears, so genuine
    bot-directed thanks or mixed messages are never over-suppressed. It reads no
    files and calls no AI; it can be unit-tested directly.

    Args:
        text: The original trigger text (normalization aside, unchanged).
        bot_username: The configured bot handle, with or without a leading "@".

    Returns:
        True only when the message is a bot-free thanks/congrats carrying no
        detectable question or request to the bot.
    """
    folded = text.casefold()
    if not _THANKS_CUE.search(folded):
        return False
    bot_handle = bot_username.casefold().lstrip("@")
    if _bot_referent_present(folded, bot_handle):
        return False
    return not (
        _BOT_DIRECTED_ASK.search(folded) or _PLEASE_REQUEST.search(folded)
    )


def _log_fact(value: str, *, limit: int = _LOG_FACT_CHARS) -> str:
    """Collapse a failure message into one bounded, single-line log fact."""
    return " ".join(value.split())[:limit].rstrip()


class EntryAi(Protocol):
    async def run(
        self,
        *,
        job_type: Literal["route", "route_entry"],
        context_pack: str,
        operation_id: str,
        max_budget_usd: str,
        timeout_seconds: float,
    ) -> dict[str, Any]: ...

ENTRY_CANDIDATE_KINDS = frozenset(
    {
        TriggerKind.MENTION,
        TriggerKind.REPLY_TO_BOT,
        TriggerKind.GREETING_CANDIDATE,
        TriggerKind.MESSAGE_CANDIDATE,
        TriggerKind.MEMBER_WELCOME,
        TriggerKind.MEMBER_INTRODUCTION,
    }
)


@dataclass(frozen=True, slots=True)
class EntryReport:
    candidates: int
    decided: int
    ai_calls: int
    ignored: int
    failed: int
    privacy_rejected: int


class EntryDecider:
    """Classify each real new message exactly once, before business preparation.

    ``decide`` is only called from the two intake paths. It never runs from a
    maintenance phase, which is what guarantees zero entry AI calls on an empty tick.
    There is deliberately no batch cap and no TTL: every eligible message is processed.
    """

    _BUDGET_USD = "0.30"
    _TIMEOUT_SECONDS = 60.0
    _CONTEXT_MAX_CHARS = 24_000
    _CONTEXT_MAX_PRIOR_RECORDS = 100

    def __init__(
        self,
        root: Path,
        *,
        ai: EntryAi,
        bot_username: str,
        now: datetime,
    ) -> None:
        self.root = root.resolve()
        self.ai = ai
        self.bot_username = bot_username
        self.now = now
        self.privacy = PrivacyFilter.from_yaml(self.root / "config/privacy.yml")

    async def decide(self, job_ids: Sequence[str]) -> EntryReport:
        jobs = self._load_jobs()
        selected = [
            jobs[job_id]
            for job_id in job_ids
            if job_id in jobs and jobs[job_id].trigger_kind in ENTRY_CANDIDATE_KINDS
        ]
        groups: dict[str, list[PendingBotJob]] = defaultdict(list)
        for job in selected:
            if job.classified_route is not None and job.routed_at is not None:
                continue
            groups[job.trigger_record_id].append(job)

        records = {record.record_id: record for record in SourceQuery(self.root).records()}
        updates: dict[str, PendingBotJob] = {}
        ai_calls = 0
        ignored = 0
        failed = 0
        privacy_rejected = 0

        for trigger_record_id in sorted(groups):
            group = groups[trigger_record_id]
            representative = _representative(group)
            trigger = records.get(trigger_record_id)
            if trigger is None:
                for job in group:
                    updates[job.job_id] = _cancelled(job, "entry_trigger_missing")
                failed += 1
                continue
            try:
                context = ConversationContextBuilder(self.privacy).build(
                    trigger=trigger,
                    records=records.values(),
                    message_thread_id=representative.message_thread_id,
                    max_chars=self._CONTEXT_MAX_CHARS,
                    max_prior_records=self._CONTEXT_MAX_PRIOR_RECORDS,
                    trigger_kind=representative.trigger_kind,
                )
            except ConversationContextRejected:
                for job in group:
                    updates[job.job_id] = _rejected(job, trigger, self.now)
                privacy_rejected += 1
                continue

            safe_code: str | None = None
            try:
                decision = await ContextualAiRouter(
                    self.ai, entry_mode=True
                ).classify(
                    context,
                    operation_id=f"{representative.job_id}:entry",
                    max_budget_usd=self._BUDGET_USD,
                    timeout_seconds=self._TIMEOUT_SECONDS,
                )
                ai_calls += 1
                scope = decision.context_scope
                context_sha256 = decision.context_sha256
                artifact = decision.artifact
                route = self._authorize(representative, decision, trigger)
            except (AiRouteRejected, ClaudeCliError) as error:
                safe_code = "entry_model_failed"
                print(
                    "tawg_event=entry_failed "
                    f"code={safe_code} "
                    f"reason={_log_fact(str(error))} "
                    f"kind={error.kind if isinstance(error, ClaudeCliError) else 'none'}",
                    flush=True,
                )
                route, scope = fallback_route(
                    trigger_kind=representative.trigger_kind,
                    trigger_text=trigger.text_original,
                    bot_username=self.bot_username,
                )
                context_sha256 = context.sha256
                artifact = None
                failed += 1

            for job in group:
                job_status = _status_for(job.trigger_kind, route)
                if job_status is JobStatus.IGNORED:
                    ignored += 1
                payload = {
                    "classified_route": route,
                    "router_context_scope": scope,
                    "router_context_sha256": context_sha256,
                    "router_version": ENTRY_ROUTER_VERSION,
                    "routed_at": self.now,
                    "verification_artifact": (
                        None if route is BotRoute.IGNORE else artifact
                    ),
                    "safe_error_code": safe_code,
                }
                if job_status is not None:
                    payload["status"] = job_status
                updates[job.job_id] = job.model_copy(update=payload)

        if updates:
            self._publish(updates)
        report = EntryReport(
            candidates=len(selected),
            decided=len(groups),
            ai_calls=ai_calls,
            ignored=ignored,
            failed=failed,
            privacy_rejected=privacy_rejected,
        )
        print(
            "tawg_event=entry_decisions "
            f"candidates={report.candidates} decided={report.decided} "
            f"ai_calls={report.ai_calls} ignored={report.ignored} "
            f"failed={report.failed} privacy_rejected={report.privacy_rejected}",
            flush=True,
        )
        return report

    async def migrate_legacy(self) -> EntryReport:
        """One-time operator migration; never called from a scheduled tick."""
        jobs = self._load_jobs()
        job_ids = [
            job_id
            for job_id, job in jobs.items()
            if job.trigger_kind in ENTRY_CANDIDATE_KINDS
            and job.classified_route is None
            and job.routed_at is None
            and job.status in {JobStatus.PENDING, JobStatus.PROCESSING, JobStatus.READY}
        ]
        return await self.decide(job_ids)

    def _authorize(
        self,
        job: PendingBotJob,
        decision: RouteDecision,
        trigger: SourceRecord,
    ) -> BotRoute:
        if job.trigger_kind in {
            TriggerKind.MEMBER_WELCOME,
            TriggerKind.MEMBER_INTRODUCTION,
        }:
            return decision.route
        if job.trigger_kind in {
            TriggerKind.GREETING_CANDIDATE,
            TriggerKind.MESSAGE_CANDIDATE,
        }:
            # Human-to-human thanks/congratulations are silent even when the
            # model lies about addressing the bot or labels it a knowledge
            # question; this deterministic guard sits ahead of every soft path.
            if thanks_to_human_other_without_bot_request(
                trigger.text_original, bot_username=self.bot_username
            ):
                return BotRoute.IGNORE
            # Ordinary group messages have a silent IGNORE exit. A reply is allowed
            # only for a needs-reply category or an AI-structured direct-to-bot claim.
            if decision.decision == "ignore":
                return BotRoute.IGNORE
            if decision.route is BotRoute.KNOWLEDGE_QUESTION:
                return BotRoute.KNOWLEDGE_QUESTION
            if decision.addressed_to_bot and decision.route in {
                BotRoute.COORDINATION,
                BotRoute.REFUSE,
            }:
                return decision.route
            return BotRoute.IGNORE
        route = decision.route if decision.decision == "reply" else BotRoute.IGNORE
        return BotRouter(self.bot_username).authorize_ai_route(
            route,
            job.trigger_kind,
            trigger.text_original,
        )

    def _load_jobs(self) -> dict[str, PendingBotJob]:
        path = self.root / "data/state/pending-bot-jobs.json"
        if not path.exists():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        jobs = [PendingBotJob.model_validate(item) for item in raw]
        return {job.job_id: job for job in jobs}

    def _publish(self, updates: dict[str, PendingBotJob]) -> None:
        # Re-read immediately before writing: the file is the whole job set, so replacing
        # it with only this batch would delete unrelated jobs.
        jobs = self._load_jobs()
        jobs.update(updates)
        uow = RepositoryUnitOfWork(self.root, operation_id=f"entry-decisions-{uuid4()}")
        uow.register_external_evidence(())
        uow.stage_json(
            "data/state/pending-bot-jobs.json",
            [jobs[job_id].persistence_payload() for job_id in sorted(jobs)],
        )
        uow.publish()


def _representative(jobs: list[PendingBotJob]) -> PendingBotJob:
    preferred = {
        TriggerKind.MESSAGE_CANDIDATE,
        TriggerKind.MENTION,
        TriggerKind.REPLY_TO_BOT,
        TriggerKind.GREETING_CANDIDATE,
    }
    for job in sorted(jobs, key=lambda item: item.job_id):
        if job.trigger_kind in preferred:
            return job
    for job in sorted(jobs, key=lambda item: item.job_id):
        if job.trigger_kind is TriggerKind.MEMBER_WELCOME:
            return job
    return sorted(jobs, key=lambda item: item.job_id)[0]


def _status_for(trigger_kind: TriggerKind, route: BotRoute) -> JobStatus | None:
    if trigger_kind in {
        TriggerKind.MEMBER_WELCOME,
        TriggerKind.MEMBER_INTRODUCTION,
    }:
        return None
    if route is BotRoute.IGNORE:
        return JobStatus.IGNORED
    return None


def _rejected(job: PendingBotJob, trigger: SourceRecord, now: datetime) -> PendingBotJob:
    if job.trigger_kind in {
        TriggerKind.MESSAGE_CANDIDATE,
        TriggerKind.GREETING_CANDIDATE,
    }:
        return job.model_copy(
            update={
                "status": JobStatus.IGNORED,
                "safe_error_code": "privacy_rejected",
                "classified_route": BotRoute.IGNORE,
                "router_context_scope": RouteContextScope.CONVERSATION,
                "router_context_sha256": trigger.content_sha256,
                "router_version": ENTRY_ROUTER_VERSION,
                "routed_at": now,
            }
        )
    return job.model_copy(
        update={
            "status": JobStatus.CANCELLED,
            "safe_error_code": "privacy_rejected",
            "classified_route": None,
            "router_context_scope": None,
            "router_context_sha256": None,
            "router_version": None,
            "routed_at": None,
        }
    )


def _cancelled(job: PendingBotJob, code: str) -> PendingBotJob:
    return job.model_copy(
        update={
            "status": JobStatus.CANCELLED,
            "safe_error_code": code,
        }
    )
