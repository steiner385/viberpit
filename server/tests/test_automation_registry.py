"""Registry registration + idempotent startup upsert."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select


class _Fake:
    id = "fake"
    name = "Fake"
    description = "d"
    modes = ("off", "on")
    config_schema: list = []

    def status(self, ctx):
        from server.automations.base import AutomationStatus
        return AutomationStatus(text="idle")

    async def on_state_change(self, **kw): ...


def test_register_and_get():
    from server.automations.registry import AutomationRegistry
    r = AutomationRegistry()
    r.register(_Fake())
    assert r.get("fake").name == "Fake"
    assert [a.id for a in r.all()] == ["fake"]


def test_duplicate_id_rejected():
    from server.automations.registry import AutomationRegistry
    r = AutomationRegistry()
    r.register(_Fake())
    with pytest.raises(ValueError, match="already registered"):
        r.register(_Fake())


def test_gh_reconcile_registered():
    """The reconciler must be in the shared registry (003 §6) with its three modes,
    or ensure_rows() never creates its row and the automations UI cannot enable it."""
    from server.automations.registry import registry
    a = registry.get("gh-reconcile")
    assert a.modes == ("off", "dry_run", "apply")


def test_ensure_rows_upserts_then_preserves_state(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'x.db'}"

    async def run():
        from server.db import init_db, db_session
        from server.automations.registry import AutomationRegistry
        from server.db.models import Automation

        await init_db(db_url=db_url)

        r = AutomationRegistry()
        r.register(_Fake())

        # First ensure_rows: creates absent row with enabled=False
        await r.ensure_rows()
        async with db_session() as db:
            row = (await db.execute(
                select(Automation).where(Automation.id == "fake")
            )).scalar_one()
            assert row.enabled is False  # default

            # Simulate a user toggle
            row.enabled = True

        # Second ensure_rows: must NOT reset enabled back to False
        await r.ensure_rows()
        async with db_session() as db:
            row = (await db.execute(
                select(Automation).where(Automation.id == "fake")
            )).scalar_one()
            assert row.enabled is True

    asyncio.run(run())


# --- Fresh-install defaults (automation-jobs spec §8) -----------------------------
#
# "Fresh" is the `automation` table being empty at startup. Only then does a row start
# enabled at its engine's recommended mode; an existing install is never overwritten,
# and an engine added later starts disabled there like it always has.

async def _rows() -> dict:
    from server.db import db_session
    from server.db.models import Automation
    async with db_session() as db:
        return {r.id: (r.enabled, r.mode, r.config, r.schedule)
                for r in (await db.execute(select(Automation))).scalars().all()}


def test_fresh_install_rows_at_recommended(tmp_path, monkeypatch):
    from server.automations.base import operator_triggered
    from server.automations.jobs import LADDERS
    from server.automations.registry import registry
    from server.db import init_db

    # conftest runs every test as an existing install; this one is the fresh install.
    monkeypatch.setattr(registry, "seed_recommended_on_fresh_install", True)

    async def run():
        await init_db(db_url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
        await registry.ensure_rows()
        return await _rows()

    rows = asyncio.run(run())
    assert set(rows) == {a.id for a in registry.all()}
    for a in registry.all():
        enabled, mode, _, _ = rows[a.id]
        if operator_triggered(a):
            assert (enabled, mode) == (False, None), a.id
        else:
            assert (enabled, mode) == (True, LADDERS[a.id].recommended), a.id


def test_existing_rows_untouched(tmp_path, monkeypatch):
    from server.automations.registry import registry
    from server.db import db_session, init_db
    from server.db.models import Automation

    async def run():
        await init_db(db_url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
        monkeypatch.setattr(registry, "seed_recommended_on_fresh_install", True)
        async with db_session() as db:
            for i, a in enumerate(registry.all()):
                db.add(Automation(id=a.id, enabled=bool(i % 2),
                                  mode=a.modes[0] if a.modes else None,
                                  config={"n": i}, schedule={"cron": "0 9 * * *"}))
        before = await _rows()
        await registry.ensure_rows()
        return before, await _rows()

    before, after = asyncio.run(run())
    assert after == before


def test_new_row_on_existing_install_stays_disabled(tmp_path, monkeypatch):
    from server.automations.registry import registry
    from server.db import db_session, init_db
    from server.db.models import Automation

    async def run():
        await init_db(db_url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
        monkeypatch.setattr(registry, "seed_recommended_on_fresh_install", True)
        async with db_session() as db:
            db.add(Automation(id="pr-doctor", enabled=True, mode="propose"))
        await registry.ensure_rows()
        return await _rows()

    rows = asyncio.run(run())
    assert rows["pr-doctor"][:2] == (True, "propose")
    for a in registry.all():
        if a.id != "pr-doctor":
            assert rows[a.id][:2] == (False, None), a.id


def test_in_memory_database_is_never_a_fresh_install(monkeypatch):
    """The edge's DB-less fallback (``sqlite+aiosqlite:///:memory:``, server/app.py) is
    empty on every boot; seeding it would start every engine at Act on a dev run or a
    branch screenshot server with the shell's real GitHub credentials."""
    from server.automations.registry import registry
    from server.db import init_db

    async def run():
        await init_db(db_url="sqlite+aiosqlite:///:memory:")
        monkeypatch.setattr(registry, "seed_recommended_on_fresh_install", True)
        await registry.ensure_rows()
        return await _rows()

    rows = asyncio.run(run())
    assert set(rows) == {a.id for a in registry.all()}
    assert {v[:2] for v in rows.values()} == {(False, None)}


@pytest.mark.parametrize("url, in_memory", [
    ("sqlite+aiosqlite:///:memory:", True),
    ("sqlite+aiosqlite://", True),
    ("sqlite+aiosqlite:///file:x?mode=memory&cache=shared&uri=true", True),
    ("sqlite+aiosqlite:////tmp/viberpit.db", False),
    ("postgresql+asyncpg://u@h/viberpit", False),
])
def test_is_in_memory_db_reads_the_requested_url(monkeypatch, url, in_memory):
    import server.db as db
    monkeypatch.setattr(db, "_requested_db_url", url)
    assert db.is_in_memory_db() is in_memory
