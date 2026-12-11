"""Decision Escalation (spec 2026-09-30 §5): one digest per product when its
decisions are starving dispatch, ageing, or blocking a lot of work.

Those threshold pushes are urgent alerts. The DAILY owner digest is one push per
product shared with Needs-you Hygiene (automation-jobs spec §9.1,
``server.pm.digest.send_due_owner_digests``): this loop contributes its
``digest_line`` per product and sends the digest itself while it is on, so turning
hygiene off never drops it.

Pure half first — ``decide``/``fingerprint``/``should_send``/``digest_text`` take
the read model (``server/pm/escalation.py``) and answer without I/O. A digest
re-sends only when things got worse (or ``repeat_hours`` passed): the operator's
own progress must not re-page them — then the
automation class, the loop and the action provider, in the ``DeployMonitor``
mould (``server/automations/deploy_monitor.py``).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from server.automations.base import (
    ActionableItem, ActionSpec, AutomationStatus, ConfigField, TriggerResult,
)
from server.automations.context import observation_failed, publish_observation
from server.automations.engine_policy import EnginePolicy
from server.pm import digest as dg
from server.pm.escalation import HeldItem, ProductEscalation, rank_held
from server.sessions.notify_rules import in_quiet_hours, localize_now

log = logging.getLogger(__name__)

AUTOMATION_ID = "decision-escalation"


async def product_digest_scope(db, slug: str) -> tuple[str, str] | None:
    """(automation, repo) a ``decision_needed`` digest for product *slug* carries,
    or None for an unknown slug / one with no primary repo. The one recipe both a
    kind="product" watch (server/assistant/api.py) and the routing preview
    (/api/notifications/test) use, so the preview tests the scopes a watch stores."""
    from server.pm.repo_project import primary_repo_for_slug
    repo = await primary_repo_for_slug(db, slug)
    return None if repo is None else (AUTOMATION_ID, repo)
EVENT_CLASS = "decision_needed"
#: The dedup record: one audit row per digest sent, read back on the next tick.
DIGEST_AUDIT_TYPE = "pm.escalation.digest"
REASONS = ("starving", "aged", "downstream")


@dataclass(frozen=True)
class Thresholds:
    starving_max: int = 1
    hold_age_hours: float = 48.0
    downstream_threshold: int = 3
    repeat_hours: float = 24.0


@dataclass(frozen=True)
class Verdict:
    slug: str
    escalate: bool
    reasons: tuple[str, ...]
    fingerprint: str
    held_refs: tuple[str, ...] = ()
    starving: bool = False
    max_downstream: int = 0


def fingerprint(esc: ProductEscalation) -> str:
    """What "the situation changed" means: the held SET, starvation, and the
    loudest item's reach. Age is deliberately not in it — time passing is what
    ``repeat_hours`` handles, not a new situation."""
    payload = {"slug": esc.slug, "starving": esc.starving,
               "held": sorted(i.ref for i in esc.held),
               "max_downstream": max((i.downstream for i in esc.held), default=0)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def decide(esc: ProductEscalation, t: Thresholds) -> Verdict:
    reasons: list[str] = []
    if esc.held:
        if esc.starving:
            reasons.append("starving")
        if esc.oldest_hold_hours is not None and esc.oldest_hold_hours >= t.hold_age_hours:
            reasons.append("aged")
        if any(i.downstream >= t.downstream_threshold for i in esc.held):
            reasons.append("downstream")
    return Verdict(slug=esc.slug, escalate=bool(reasons), reasons=tuple(reasons),
                   fingerprint=fingerprint(esc),
                   held_refs=tuple(sorted(i.ref for i in esc.held)), starving=esc.starving,
                   max_downstream=max((i.downstream for i in esc.held), default=0))


def should_send(verdict: Verdict, last: tuple[dict, datetime] | None, *, now: datetime,
                t: Thresholds) -> bool:
    """Send when there is a verdict AND (nothing sent before, the last digest is older
    than ``repeat_hours``, or things got WORSE: a new held ref, starvation newly on, or
    a higher downstream reach). A pure shrink never sends: the operator's own progress
    must not re-page them.

    ``now`` and ``last[1]`` are both naive UTC (the audit row's ``at`` is naive)."""
    if not verdict.escalate:
        return False
    if last is None:
        return True
    prior, last_at = last
    if now - last_at >= timedelta(hours=t.repeat_hours):
        return True
    if set(verdict.held_refs) - set(prior.get("heldRefs") or ()):
        return True
    if verdict.starving and not prior.get("starving"):
        return True
    return verdict.max_downstream > int(prior.get("maxDownstream") or 0)


def _age_label(hours: float | None) -> str:
    if hours is None:
        return "?"
    return f"{int(hours // 24)}d" if hours >= 48 else f"{int(hours)}h"


def digest_text(esc: ProductEscalation, verdict: Verdict, *, top: int = 3) -> tuple[str, str]:
    decisions = sum(1 for i in esc.held if i.hold_kind == "decision")
    title = (f"{esc.slug}: {len(esc.held)} held ({decisions} decision"
             f"{'' if decisions == 1 else 's'}), {esc.dispatchable} dispatchable")
    lines: list[str] = []
    for n, item in enumerate(esc.held[:top], start=1):
        rec = f" (recommended: {item.recommended_key})" if item.recommended_key else ""
        lines.append(f"#{n} {item.title} — blocks {item.downstream}{rec}")
    rest = len(esc.held) - min(top, len(esc.held))
    tail = [f"{rest} more"] if rest else []
    tail.append(f"oldest {_age_label(esc.oldest_hold_hours)}")
    tail.append("why: " + ", ".join(verdict.reasons))
    lines.append(" · ".join(tail))
    return title, "\n".join(lines)


def digest_line(esc: ProductEscalation, verdict: Verdict) -> str | None:
    """This engine's line in the product's daily owner digest: what is held and,
    when the thresholds trip, why it escalates. ``None`` when nothing is held."""
    if not esc.held:
        return None
    title = digest_text(esc, verdict)[0].removeprefix(f"{esc.slug}: ")
    return f"{title} — why: {', '.join(verdict.reasons)}" if verdict.reasons else title


class DecisionEscalation:
    id = AUTOMATION_ID
    name = "Decision Escalation"
    work_class = "maintenance"
    description = ("Watches every product's held items. When decisions are starving the "
                   "runner, ageing, or blocking a lot of work, sends one digest per product "
                   "through the notification rules — never a ping per item, never in quiet "
                   "hours. Never resolves a decision itself.")
    modes: tuple[str, ...] = ("off", "notify")
    engine_policy: EnginePolicy = EnginePolicy.CLAUDE_ONLY
    config_schema = [
        ConfigField(key="tick_min", label="Check every (minutes)", type="int", default=30, min=5),
        ConfigField(key="starving_max_dispatchable", label="Starving at or below (dispatchable)",
                    type="int", default=1, min=0,
                    help="A product with this many or fewer dispatchable items while anything "
                         "is held is starving."),
        ConfigField(key="hold_age_hours", essential=True, label="Escalate a hold older than (hours)", type="int",
                    default=48, min=1),
        ConfigField(key="downstream_threshold", label="Escalate when a hold blocks at least",
                    type="int", default=3, min=1),
        ConfigField(key="repeat_hours", label="Repeat an unchanged digest after (hours)",
                    type="int", default=24, min=1),
        ConfigField(key="products", essential=True, label="Products", type="string-list", default=[],
                    help="Limit to these product slugs (empty = every product with dispatch on)."),
    ]

    def status(self, ctx: Any) -> AutomationStatus:
        counts = getattr(ctx, "decision_escalation_counts", None) if ctx is not None else None
        if not counts:
            return AutomationStatus(text="idle", level="idle")
        products = list(getattr(ctx, "decision_escalation_products", None) or [])
        held, starving = int(counts.get("held", 0)), int(counts.get("starving_products", 0))
        n = len(products)
        text = (f"{n} product{'' if n == 1 else 's'} · {held} held · "
                f"{starving} starving")
        level = "warn" if starving else ("active" if held else "idle")
        return AutomationStatus(text=text, level=level, counts=dict(counts), products=products)

    async def on_state_change(self, *, enabled: bool, mode: str | None, config: dict,
                              ctx: Any) -> None:
        ...  # the loop reads mode/config each tick


def thresholds_from(config: dict) -> Thresholds:
    return Thresholds(starving_max=int(config.get("starving_max_dispatchable", 1)),
                      hold_age_hours=float(config.get("hold_age_hours", 48)),
                      downstream_threshold=int(config.get("downstream_threshold", 3)),
                      repeat_hours=float(config.get("repeat_hours", 24)))


def _item_url(item: HeldItem) -> str:
    if item.hold_kind == "decision" and item.proposal_id:
        return f"/roadmap?scope=inbox&proposal={item.proposal_id}"
    return f"/roadmap?scope=inbox&product={item.product}"


def actionable_from(held: list[HeldItem], *, limit: int = 50) -> list[ActionableItem]:
    """The ranked held list as Needs-you rows (decision 7): one tap, by a person."""
    items: list[ActionableItem] = []
    for item in held[:limit]:
        if item.hold_kind == "decision" and item.proposal_id and item.recommended_key:
            actions = [ActionSpec(kind="accept_recommended", label="Accept recommendation")]
        elif item.hold_kind == "owner_action":
            actions = [ActionSpec(kind="retry", label="Retry")]
        else:
            actions = []
        subtitle = (f"{item.hold_kind.replace('_', ' ')} · blocks {item.downstream} · "
                    f"{_age_label(item.age_hours)} · {item.released_by}")
        items.append(ActionableItem(id=item.ref, title=item.title or item.ref, subtitle=subtitle,
                                    url=_item_url(item), actions=actions))
    return items


class DecisionEscalationLoop:
    def __init__(self, ctx: Any, *, read_config, load_escalations, quiet_window, last_digests,
                 record_digest, notify, owner_digest: "dg.OwnerDigestSeams | None" = None,
                 now=None) -> None:
        self._ctx = ctx
        self._read_config = read_config
        self._load_escalations = load_escalations
        self._quiet_window = quiet_window
        self._last_digests = last_digests
        self._record_digest = record_digest
        self._notify = notify
        #: The daily owner digest's shared seams (spec §9.1). ``None``: no digest.
        self._owner_digest = owner_digest
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()
        self._held: list[HeldItem] = []
        #: slug -> this engine's line for the daily owner digest, from the last tick.
        self._digest_lines: dict[str, str] = {}

    def digest_lines(self) -> dict[str, str]:
        """The last tick's owner-digest lines (empty while off): what hygiene's send
        attaches when it, not this loop, sends a product's digest first."""
        return dict(self._digest_lines)

    async def tick(self) -> None:
        async with self._lock:
            try:
                await self._run_once()
            except Exception:
                observation_failed(self._ctx)
                log.warning("decision_escalation.tick_failed", exc_info=True)

    async def _run_once(self) -> None:
        mode, config = await self._read_config()
        if mode == "off":
            self._digest_lines = {}
            return
        now = self._now()
        start, end, tz = await self._quiet_window()
        if in_quiet_hours(start, end, localize_now(now, tz)):
            # Decision 4: defer, don't store — the next tick outside the window
            # re-evaluates from live state, so nothing is lost and nothing leaks.
            return
        t = thresholds_from(config)
        escs = await self._load_escalations(config)
        last_by_slug = await self._last_digests()
        held_all: list[HeldItem] = []
        products: list[dict] = []
        lines: dict[str, str] = {}
        for esc in escs:
            held_all.extend(esc.held)
            products.append({"slug": esc.slug, "dispatchable": esc.dispatchable,
                             "held": len(esc.held), "starving": esc.starving,
                             "oldestHoldHours": esc.oldest_hold_hours})
            verdict = decide(esc, t)
            line = digest_line(esc, verdict)
            if line:
                lines[esc.slug] = line
            last = last_by_slug.get(esc.slug)
            if not should_send(verdict, last, now=now.replace(tzinfo=None), t=t):
                continue
            # One product's failed notify must not abort the tick or skip the counts
            # publish below; no digest row is recorded, so the next tick retries it.
            try:
                title, body = digest_text(esc, verdict)
                await self._notify(title, body, slug=esc.slug,
                                   url=f"/roadmap?scope=inbox&product={esc.slug}")
                await self._record_digest(esc.slug, {
                    "slug": esc.slug, "fingerprint": verdict.fingerprint,
                    "heldRefs": list(verdict.held_refs),
                    "maxDownstream": verdict.max_downstream,
                    "heldCount": len(esc.held), "dispatchable": esc.dispatchable,
                    "starving": esc.starving, "reasons": list(verdict.reasons),
                    "topRefs": [i.ref for i in esc.held[:3]]})
            except Exception:
                log.warning("decision_escalation.product_failed slug=%s", esc.slug,
                            exc_info=True)
        self._held = rank_held(held_all)
        self._digest_lines = lines
        await self._send_owner_digests({esc.slug for esc in escs}, lines, now)
        publish_observation(self._ctx, "decision_escalation_counts", {
            "held": len(held_all),
            "decisions": sum(1 for i in held_all if i.hold_kind == "decision"),
            "starving_products": sum(1 for p in products if p["starving"]),
            "dispatchable": sum(int(p["dispatchable"]) for p in products)})
        setattr(self._ctx, "decision_escalation_products", products)

    async def _send_owner_digests(self, slugs: set[str], lines: dict[str, str],
                                  now: datetime) -> None:
        """The daily owner digest for the products this engine watches, through the
        seams shared with hygiene (one send per product per day, whichever loop is
        first). A failure here never costs the tick's counts."""
        d = self._owner_digest
        if d is None:
            return
        try:
            sent = await dg.send_due_owner_digests(
                now=now, products_on=slugs, escalations=lines, view_loader=d.load,
                notify=d.notify, last_sent=d.last_sent, record_sent=d.record_sent,
                in_quiet_hours=d.in_quiet_hours, lock=d.lock)
        except Exception:
            log.warning("decision_escalation.owner_digest_failed", exc_info=True)
            return
        for slug in sent:
            await self._ctx.emit("info", f"{slug}: sent the owner digest",
                                 kind="owner_digest_sent", target=slug)

    async def actionable_items(self, limit: int = 50) -> list[ActionableItem]:
        return actionable_from(self._held, limit=limit)


async def _pending_proposal(db, work_item_id: str):
    from sqlalchemy import select

    from server.db.models import DecisionProposal
    return (await db.execute(select(DecisionProposal).where(
        DecisionProposal.work_item_id == work_item_id,
        DecisionProposal.status == "pending"))).scalar_one_or_none()


class DecisionEscalationActionProvider:
    """The Needs-you card's taps: ONE tap BY A PERSON through the existing decision
    and hold services, their actor gate intact (spec decision 7)."""
    valid_kinds = frozenset({"accept_recommended", "retry"})

    def __init__(self, orch: Any) -> None:
        self._orch = orch

    @property
    def _loop(self) -> DecisionEscalationLoop:
        return self._orch._decision_escalation_loop

    async def actionable(self) -> list[ActionableItem]:
        return await self._loop.actionable_items()

    async def trigger(self, item_id: str, kind: str, *, identity: str | None = None,
                      **_: Any) -> TriggerResult:
        item = next((i for i in self._loop._held if i.ref == item_id), None)
        if item is None:
            return TriggerResult(status="not_found", level="warn",
                                 message="That item is no longer held")
        if not identity:
            return TriggerResult(status="forbidden", level="warn",
                                 message="Only a person can take a decision")
        from server.db import db_session
        from server.pm import decisions, holds
        now = datetime.now(timezone.utc)
        accepted = False
        try:
            async with db_session() as db:
                wi = await holds.work_item_for_ref(db, item.ref)
                if kind == "accept_recommended":
                    if not decisions.may_resolve(identity):
                        return TriggerResult(status="forbidden", level="warn",
                                             message="Only a person can take a decision")
                    proposal = await _pending_proposal(db, wi.id)
                    if proposal is None or not proposal.recommended_key:
                        return TriggerResult(status="not_found", level="warn",
                                             message="No pending proposal with a recommendation")
                    if (proposal.id != item.proposal_id
                            or proposal.recommended_key != item.recommended_key):
                        # The card came from the last tick's snapshot: never accept a
                        # proposal (or recommendation) the person was not shown.
                        return TriggerResult(
                            status="refused", level="warn",
                            message="The proposal changed — reopen it in the Inbox")
                    key = proposal.recommended_key
                    await decisions.accept(db, proposal, chosen_key=key, actor=identity,
                                           now=now)
                    await decisions.commit_and_announce_accept(db, proposal, ref=item.ref,
                                                               actor=identity)
                    accepted = True
                    result = TriggerResult(status="accepted", level="ok",
                                           message=f"Accepted {key} on {item.ref}")
                else:
                    released = await holds.release_via_api(
                        db, wi, actor=identity, identity=identity, signal="retry",
                        only_kind="owner_action")
                    await db.commit()
                    result = TriggerResult(
                        status="released" if released else "noop", level="ok",
                        message=f"Released the hold on {item.ref}" if released
                        else "Nothing to release")
        except ValueError as e:
            # HoldPermissionError, DecisionHoldError, DecisionError and an unmirrored
            # ref (work_item_for_ref) are all ValueErrors: the service's own words.
            return TriggerResult(status="refused", level="warn", message=str(e))
        if accepted:
            self._loop._held = [i for i in self._loop._held if i.ref != item.ref]
        return result
