"""A network DB engine must test pooled connections before handing them out.

Long-lived processes (the deploy controller, the edge's fleet orchestrator)
keep asyncpg connections pooled for hours between uses. When Postgres restarts
or the tailnet drops an idle socket, the first query on that stale connection
raised ``InterfaceError: connection is closed`` — failing (and rolling back) a
deploy at the runners phase on 2026-12-08, and the edge's queue-drain tick
(#3704) the same morning. ``pool_pre_ping`` makes SQLAlchemy detect the dead
connection at checkout and transparently reconnect.
"""
import pytest


@pytest.mark.asyncio
async def test_postgres_engine_pre_pings_pooled_connections():
    from server.db import _make_engine
    # create_async_engine never connects at construction, so no server is needed.
    engine = _make_engine("postgresql+asyncpg://u:p@127.0.0.1:1/db")
    try:
        assert engine.sync_engine.pool._pre_ping is True
    finally:
        await engine.dispose()
