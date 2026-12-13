"""A product's last-action line reads automation events by the repo their target names (#3766)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from server.automations.product_last_action import product_last_action
from server.db import db_session, init_db
from server.db.models import Automation, AutomationEvent, Project, ProjectRepo

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


async def _seed(tmp_path) -> str:
    await init_db(db_url=f"sqlite+aiosqlite:///{tmp_path / 'la.db'}")
    async with db_session() as db:
        db.add(Automation(id="backlog-runner", enabled=True))
        p = Project(slug="a", name="a")
        db.add(p)
        await db.flush()
        db.add(ProjectRepo(project_id=p.id, repo="Own/my_repo", is_primary=True))
        await db.flush()
        return p.id


def _ev(minutes: int, kind: str, target: str | None, level: str = "info", text: str = "x"):
    return AutomationEvent(automation_id="backlog-runner", ts=T0 + timedelta(minutes=minutes),
                           kind=kind, target=target, level=level, summary=text)


@pytest.mark.asyncio
async def test_newest_action_for_the_products_repos_only(tmp_path):
    pid = await _seed(tmp_path)
    async with db_session() as db:
        db.add_all([
            _ev(1, "merged", "own/my_repo#4", text="old merge"),
            _ev(2, "spawned", "own/my_repo#9", text="spawned 9"),
            _ev(3, "claimed", "own/my_repo#9", text="noise: not an action"),
            _ev(4, "merged", "own/my_repoX#1", text="other repo sharing a prefix"),
            _ev(5, "merged", "other/repo#1", text="another product"),
            _ev(6, "spawned", "own/my_repo#10", level="error", text="error is not an action"),
        ])
    async with db_session() as db:
        got = await product_last_action(db, pid)
    assert got and got["text"] == "spawned 9"
    assert got["automationId"] == "backlog-runner"


@pytest.mark.asyncio
async def test_none_when_the_product_has_no_action(tmp_path):
    pid = await _seed(tmp_path)
    async with db_session() as db:
        db.add(_ev(1, "claimed", "own/my_repo#1"))
    async with db_session() as db:
        assert await product_last_action(db, pid) is None
