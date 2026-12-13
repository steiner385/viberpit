"""A product's "last action": the newest automation event that did something to it.

Events carry no product column; the ones that act on a product's work name it by
``target`` — ``owner/repo#N`` (issues, PRs) or the bare ``owner/repo``. So a product's
events are those whose target is one of its active repos, or an item in one.
"""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import AutomationEvent
from server.pm import product_repos
from server.time_iso import iso_utc

# The design call (#3766): an "action" is an event where a job changed the product's
# work — started a session, handed a PR on, merged, or settled a triage item. Noise
# (picked/claimed/waits/refusals/ticks) and anything warn/error stays out: the
# line says what the jobs did, and problems have their own inbox.
ACTION_KINDS = ("spawned", "merged", "handoff", "auto_accepted", "auto_dismissed", "auto_linked")


async def product_last_action(db: AsyncSession, project_id: str) -> dict | None:
    repos = [r.casefold() for r in await product_repos.active_repos(db, project_id)]
    if not repos:
        return None
    target = func.lower(AutomationEvent.target)
    in_repo = or_(*[or_(target == r, target.startswith(f"{r}#", autoescape=True))
                    for r in repos])
    event = (await db.execute(
        select(AutomationEvent)
        .where(AutomationEvent.kind.in_(ACTION_KINDS),
               AutomationEvent.level == "info", in_repo)
        .order_by(AutomationEvent.ts.desc(), AutomationEvent.id.desc())
        .limit(1))).scalar_one_or_none()
    if event is None:
        return None
    return {"text": event.summary, "at": iso_utc(event.ts),
            "automationId": event.automation_id}
