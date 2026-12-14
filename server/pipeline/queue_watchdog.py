"""Pure merge-queue stall classification (#3778).

No I/O: callers feed the head entry's queue snapshot plus a few PR facts and
get back a verdict that separates a *slow* head from a *wedged* one and from a
genuinely *unmergeable* one. ``mergeable=UNKNOWN`` while queued is normal
(GitHub computes it lazily inside a merge group) and must never read as a
conflict.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Sequence

from server.github.merge_queue import QueueEntry

Verdict = Literal["healthy", "slow", "wedged", "unmergeable", "failing"]

# No check movement for this long => wedged; this long in the queue yet moving => slow.
DEFAULT_STALL_SECONDS = 30 * 60
DEFAULT_SLOW_SECONDS = 45 * 60


@dataclass(frozen=True)
class HeadFacts:
    """What the poller knows about the head entry beyond its QueueEntry."""
    merge_state_status: str | None = None  # GitHub mergeStateStatus
    mergeable: str | None = None           # MERGEABLE | CONFLICTING | UNKNOWN
    seconds_since_check_progress: int | None = None
    seconds_in_queue: int | None = None


@dataclass(frozen=True)
class StallVerdict:
    verdict: Verdict
    reason: str
    pr_number: int | None = None


def head_entry(entries: Sequence[QueueEntry]) -> QueueEntry | None:
    positioned = [e for e in entries if e.position is not None]
    return min(positioned, key=lambda e: e.position or 0) if positioned else None


def is_genuinely_unmergeable(facts: HeadFacts) -> bool:
    """Only an explicit conflict signal counts; UNKNOWN is a queued PR mid-run."""
    return facts.merge_state_status == "DIRTY" or facts.mergeable == "CONFLICTING"


def classify_head(
    entry: QueueEntry,
    facts: HeadFacts,
    *,
    stall_seconds: int = DEFAULT_STALL_SECONDS,
    slow_seconds: int = DEFAULT_SLOW_SECONDS,
) -> StallVerdict:
    n = entry.pr_number
    if is_genuinely_unmergeable(facts):
        return StallVerdict("unmergeable", "conflicts with the base branch — needs a rebase", n)
    if entry.group_checks == "failing":
        return StallVerdict("failing", "merge-group checks are failing", n)
    idle = facts.seconds_since_check_progress
    if idle is not None and idle >= stall_seconds:
        return StallVerdict(
            "wedged", f"no check movement for {idle // 60} min (threshold {stall_seconds // 60})", n)
    waited = facts.seconds_in_queue
    if waited is not None and waited >= slow_seconds:
        return StallVerdict("slow", f"{waited // 60} min in queue but checks are still moving", n)
    return StallVerdict("healthy", "testing in queue", n)


def priority_inversion(
    entries: Sequence[QueueEntry], main_red_fixes: set[int],
) -> int | None:
    """PR number of a main-red fix queued behind ordinary work, else None."""
    ordered = sorted((e for e in entries if e.position is not None), key=lambda e: e.position or 0)
    for i, e in enumerate(ordered):
        if e.pr_number in main_red_fixes and i > 0:
            return e.pr_number
    return None
