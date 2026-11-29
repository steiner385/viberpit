import asyncio
import os
import sys
import tempfile
import pytest
from server.ipc.client import DaemonClient, DaemonUnavailable


@pytest.mark.asyncio
@pytest.mark.slow
async def test_entrypoint_serves_ping_over_uds():
    tmpdir = tempfile.mkdtemp(prefix="ccsd-ep-")
    sock = os.path.join(tmpdir, "d.sock")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "server.ipc", sock,
        env={**os.environ, "PYTHONPATH": "src:server"},
    )
    try:
        # Readiness = a ping succeeds, NOT "the socket file exists": uvicorn creates the
        # file at bind() but only accepts after listen(), so a connect in that gap is
        # ECONNREFUSED (flake #3573). Retry the connect until the daemon is listening.
        pong = None
        for _ in range(200):                      # ~10 s budget for a cold daemon boot
            if proc.returncode is not None:
                pytest.fail(f"daemon exited early with rc={proc.returncode}")
            client = DaemonClient(sock)
            try:
                pong = await client.call("ping")
            except DaemonUnavailable:
                await asyncio.sleep(0.05)
                continue
            finally:
                await client.aclose()
            break
        assert pong == {"pong": True}
    finally:
        proc.terminate()
        await proc.wait()
        for p in (sock, tmpdir):
            try:
                os.remove(p) if os.path.isfile(p) else os.rmdir(p)
            except OSError:
                pass
