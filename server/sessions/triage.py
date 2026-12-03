"""The needs-you triage rule, server side: one rule for the web Sessions badge and the
Android home-screen widget (Android plan 4, Task 1A).

A pure port of the web's triage read — ``sessionTriage`` / ``needsYouCount``
(``web/src/session/triageTier.ts``), ``statusPresentation``
(``web/src/session/statusTier.ts``), ``isBackgroundSession``
(``web/src/session/backgroundSessions.ts``) and ``anyChecksFailing`` / ``deliveredPr``
(``web/src/session/prStatus.ts``) — reduced to the tier: labels, icons and the
client-only prompt-flight overlay stay on the web (``triageTier`` never passes a prompt
stage, so the tier never depended on it).

It reads the camelCase dict ``_record_to_dict`` (``server/api/sessions.py``) emits for
``GET /api/sessions``, so it sees exactly the status, PR, liveness and snooze data the
badge used to count from. The web keeps its copy for per-card display; the shared
fixture ``web/src/session/triage-parity.json`` locks the two together
(``server/tests/test_triage_parity.py`` and ``web/src/session/triageTier.parity.test.ts``).
Change both copies and the fixture together.

No I/O: callers hand in the dicts.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from server.automations.completion_bar import PrFact, PrFacts

Tier = Literal["needs-you", "busy", "waiting", "your-turn", "complete", "error", "unreachable"]

# statusTier.ts PRESENTATION, tiers only. 'working' is the tolerated legacy alias.
_STATUS_TIER: dict[str, Tier] = {
    "in_progress": "busy",
    "working": "busy",
    "retrying": "busy",
    "condensing": "busy",
    "ready_review": "needs-you",
    "waiting_input": "needs-you",
    "waiting_question": "needs-you",
    "handed_back": "needs-you",
    "pending_approval": "needs-you",
    "done": "your-turn",
    "idle": "your-turn",
    "complete": "complete",
    "ended": "complete",
    "waiting_external": "waiting",
    "queued": "waiting",
    "needs_attention": "error",
    "limited": "error",
}
# statusTier.ts FALLBACK: an unrecognised status reads as a neutral "Unknown".
_FALLBACK: Tier = "waiting"

# api/types.ts TERMINAL_STATUSES: truthfully finished without a live daemon, so never
# demoted by liveness. 'archived' has no table row and falls back like any unknown.
_TERMINAL_STATUSES = frozenset({"complete", "ended", "archived"})
# statusTier.ts RESTART_STRANDABLE / USAGE_STALLED_STATUSES.
_RESTART_STRANDABLE = frozenset({"idle", "needs_attention"})
_USAGE_STALLED_STATUSES = frozenset({"needs_attention", "limited"})
# statusTier.ts OWNERSHIP_STALE_REASON (#3459).
_OWNERSHIP_STALE_REASON = "automation_ownership_stale"
# triageTier.ts AT_REST: nothing is watching the PR, so a failing one lifts to error.
_AT_REST: frozenset[Tier] = frozenset({"your-turn", "complete"})
# backgroundSessions.ts QUIET_TIERS: a closed allowlist, so a new tier lifts by default.
_QUIET_TIERS: frozenset[Tier] = frozenset({"busy", "waiting", "complete"})


def _prs(session: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list(session.get("prs") or [])


def _is_actionable_pr_state(state: Any) -> bool:
    """prStatus.ts ``isActionablePrState``: only an open or draft PR still matters."""
    return state in ("open", "draft")


def any_checks_failing(prs: Iterable[Mapping[str, Any]]) -> bool:
    """prStatus.ts ``anyChecksFailing``: a still-actionable PR with a red rollup."""
    return any(p.get("checks") == "failing" and _is_actionable_pr_state(p.get("state"))
               for p in prs)


def has_delivered_pr(prs: Iterable[Mapping[str, Any]]) -> bool:
    """prStatus.ts ``deliveredPr``: merged, or open non-draft with auto-merge armed or in
    the merge queue. Routed through the server's own ``PrFacts.delivered_pr``
    (``server/automations/completion_bar.py``) so the armed rule has one server home."""
    facts = PrFacts(has_repo=True, prs=tuple(
        PrFact(number=int(p.get("number") or 0), state=str(p.get("state") or ""),
               is_draft=bool(p.get("is_draft")),
               auto_merge_enabled=bool(p.get("auto_merge_enabled")),
               in_merge_queue=bool(p.get("in_merge_queue")),
               url=str(p.get("url") or ""))
        for p in prs))
    return facts.delivered_pr is not None


def _status_tier(session: Mapping[str, Any]) -> Tier:
    """statusTier.ts ``statusPresentation`` (no prompt stage), reduced to the tier."""
    status = session.get("status")
    liveness = session.get("liveness")
    # Liveness demotion first: a non-fresh host cannot honour any promise, including the
    # restart relabel. 'unknown' gets a gentler label on the web but the same tier.
    if liveness and liveness != "fresh" and status not in _TERMINAL_STATUSES:
        return "unreachable"
    if session.get("interruptedByRestart") and status in _RESTART_STRANDABLE:
        return "needs-you"
    if session.get("usageStalled") and status in _USAGE_STALLED_STATUSES:
        return "waiting"
    return _STATUS_TIER.get(status, _FALLBACK) if isinstance(status, str) else _FALLBACK


def tier(session: Mapping[str, Any]) -> Tier:
    """triageTier.ts ``sessionTriage(session).tier`` for one ``_record_to_dict`` dict."""
    base = _status_tier(session)
    prs = _prs(session)
    detached = session.get("pausedReason") == _OWNERSHIP_STALE_REASON
    # Detached with a merged or armed PR: the work left the session, whatever status.
    if detached and has_delivered_pr(prs):
        return "complete"
    # (The web also checks TIER_RANK.error < TIER_RANK[base]; true for both at-rest tiers.)
    if base in _AT_REST and any_checks_failing(prs):
        return "error"
    # Detached at a finished turn with nothing delivered rests calm as "your turn".
    if detached and base in _AT_REST:
        return "your-turn"
    return base


def is_snoozed(session: Mapping[str, Any]) -> bool:
    """api/types.ts ``isSnoozed``: any non-null snooze overlay."""
    return session.get("snooze") is not None


def is_background(session: Mapping[str, Any]) -> bool:
    """backgroundSessions.ts ``isBackgroundSession``: a maintenance session at a quiet
    tier. No ``workClass`` at all is foreground (nothing hidden on a guess)."""
    return _background_at(session, tier(session))


def _background_at(session: Mapping[str, Any], t: Tier) -> bool:
    return session.get("workClass") == "maintenance" and t in _QUIET_TIERS


@dataclass(frozen=True)
class AttentionCounts:
    """``GET /api/sessions/attention``: what the badge and the widget show."""
    needs_you: int
    working: int
    waiting: int
    only_needs_you_session_id: str | None

    def to_wire(self) -> dict[str, Any]:
        return {"needsYou": self.needs_you, "working": self.working,
                "waiting": self.waiting,
                "onlyNeedsYouSessionId": self.only_needs_you_session_id}


def counts(sessions: Iterable[Mapping[str, Any]]) -> AttentionCounts:
    """Counts over the FOREGROUND sessions — useNavBadges.ts'
    ``needsYouCount(sessions.filter(s => !isBackgroundSession(s)))`` for ``needs_you``;
    ``working``/``waiting`` are the busy and waiting tiers over the same set."""
    needs_you: list[Mapping[str, Any]] = []
    working = waiting = 0
    for s in sessions:
        t = tier(s)
        if _background_at(s, t):
            continue
        if t == "needs-you" and not is_snoozed(s):
            needs_you.append(s)
        elif t == "busy":
            working += 1
        elif t == "waiting":
            waiting += 1
    only = needs_you[0].get("id") if len(needs_you) == 1 else None
    return AttentionCounts(needs_you=len(needs_you), working=working, waiting=waiting,
                           only_needs_you_session_id=only)
