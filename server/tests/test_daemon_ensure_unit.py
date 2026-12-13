# server/tests/test_daemon_ensure_unit.py
"""Regression coverage for #765: the daemon stayed dead for 45 minutes after a
cancelled start job.

``viberpit-daemon.service`` has ``Requires=viberpit-mounts.service``. When that mount
unit is not ready at boot, systemd CANCELS the daemon's start job outright and the unit
sits inactive forever — ``Restart=always`` never engages, because it only restarts a
process that actually ran and exited. On 2026-08-25 the sshfs mount recovered on its own
minutes after boot, but nothing ever retried the daemon.

``viberpit-daemon-ensure.timer`` closes that gap ON the daemon host, so recovery needs
neither the network nor SSH (both were unavailable during the incident).

The load-bearing assertion here is the MOUNT GUARD. Starting the daemon into a dead
sshfs mount is what killed it in the first place (``OSError: [Errno 5] Input/output
error: '/home/tony/.claude-accounts'``), so the daemon is started only once the mount unit
is active; with the mounts down the ensure unit starts THEM first (2026-12-12, below). An
ensure-unit without that guard would turn a self-limiting outage into a crash loop.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "deploy" / "viberpit-daemon-ensure.service"
TIMER = ROOT / "deploy" / "viberpit-daemon-ensure.timer"


def test_ensure_unit_exists_and_is_oneshot():
    unit = UNIT.read_text()
    assert "Type=oneshot" in unit


def test_ensure_unit_no_ops_when_daemon_already_active():
    """It must not restart a healthy daemon — that is Restart='s job, not this one."""
    unit = UNIT.read_text()
    assert "is-active --quiet viberpit-daemon.service" in unit
    assert "exit 0" in unit


def test_ensure_unit_refuses_to_start_the_daemon_without_healthy_mounts():
    """THE safety property. The daemon is never started while the mount unit is down.

    Without this guard the unit would start the daemon straight into the broken sshfs
    mount that killed it, once a minute, forever.
    """
    unit = UNIT.read_text()
    assert "is-active --quiet viberpit-mounts.service" in unit, (
        "the ensure unit must gate on the mount unit, not merely on the daemon being down"
    )
    exec_start = unit.split("ExecStart=", 1)[1]
    guard = exec_start.index("viberpit-mounts.service")
    start = exec_start.index("systemctl start viberpit-daemon.service")
    assert guard < start, "the mount check must precede the start, or it guards nothing"


def test_ensure_unit_runs_as_root():
    """`systemctl start` on a system unit needs root; a User= line would break it."""
    unit = UNIT.read_text()
    assert not any(line.startswith("User=") for line in unit.splitlines()), (
        "ExecStart calls systemctl start on a system unit, which requires root"
    )


def test_timer_fires_soon_after_boot_and_then_periodically():
    """The race this fixes happens seconds after boot, so OnBootSec must be short."""
    timer = TIMER.read_text()
    boot = next(line for line in timer.splitlines() if line.startswith("OnBootSec="))
    assert int(boot.split("=", 1)[1]) <= 60, "a long OnBootSec is outage time"
    assert "OnUnitActiveSec=" in timer
    assert "Unit=viberpit-daemon-ensure.service" in timer
    assert "WantedBy=timers.target" in timer


def test_health_check_no_longer_claims_restart_always_covers_this():
    """The health watchdog declined to act on a premise this incident disproved.

    It logged "not our job (systemd Restart=always owns this)" every 60s for the whole
    outage. Leaving that reasoning documented as true is how the gap reappears.
    """
    script = (ROOT / "scripts" / "viberpit-health-check.sh").read_text()
    assert "Restart=always already owns recovery" not in script, (
        "the false premise from #765 must not be restated as fact"
    )
    assert "viberpit-daemon-ensure.timer" in script, (
        "the script should name what actually covers the cancelled-start-job case"
    )


# --- Behavioural coverage: run the unit's real ExecStart against a fake systemctl ---
#
# 2026-12-12: rocky rebooted with viberpit-mounts.service and viberpit-daemon.service both
# DISABLED (left that way by the 2026-12-03 primary migration). Nothing started the mounts,
# and the ensure unit — which "left it to viberpit-mounts.service" — logged that once a minute
# for ten hours while the primary adopted and stranded rocky's sessions. Deferring to a unit
# that nothing will ever start is a deadlock, so the ensure unit now starts the mounts itself.
# The mount guard above still holds: the daemon is started only once the mounts are active.

import os
import stat
import subprocess

_FAKE_SYSTEMCTL = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/calls"
case "$1" in
  is-active) [ -e "$FAKE_DIR/active-$3" ]; exit $? ;;
  start)
    if [ "$2" = viberpit-mounts.service ] && [ -n "$FAKE_MOUNTS_FAIL" ]; then exit 1; fi
    touch "$FAKE_DIR/active-$2"; exit 0 ;;
esac
exit 2
"""


def _exec_start_script() -> str:
    """The shell body of ExecStart, with systemd's line continuations joined."""
    body = UNIT.read_text().split("ExecStart=/bin/sh -c '", 1)[1]
    body = body.replace("\\\n", " ")
    return body[: body.index("'\n")]


def _run(tmp_path, *, active=(), mounts_fail=False):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "systemctl"
    fake.write_text(_FAKE_SYSTEMCTL)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    for unit in active:
        (tmp_path / f"active-{unit}").touch()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path)}
    if mounts_fail:
        env["FAKE_MOUNTS_FAIL"] = "1"
    proc = subprocess.run(["/bin/sh", "-c", _exec_start_script()], env=env,
                          capture_output=True, text=True, timeout=10)
    calls = (tmp_path / "calls").read_text().splitlines()
    starts = [c.split()[1] for c in calls if c.startswith("start ")]
    return proc, starts


def test_healthy_daemon_is_left_alone(tmp_path):
    proc, starts = _run(tmp_path, active=("viberpit-daemon.service", "viberpit-mounts.service"))
    assert proc.returncode == 0
    assert starts == []


def test_down_daemon_with_healthy_mounts_is_started(tmp_path):
    proc, starts = _run(tmp_path, active=("viberpit-mounts.service",))
    assert proc.returncode == 0
    assert starts == ["viberpit-daemon.service"]


def test_down_mounts_are_started_before_the_daemon(tmp_path):
    """The 2026-12-12 rocky deadlock: nothing else will ever start a disabled mount unit."""
    proc, starts = _run(tmp_path)
    assert proc.returncode == 0
    assert starts == ["viberpit-mounts.service", "viberpit-daemon.service"]


def test_daemon_is_not_started_when_the_mounts_fail_to_come_up(tmp_path):
    """The #765 safety property survives: never start the daemon into a dead mount."""
    proc, starts = _run(tmp_path, mounts_fail=True)
    assert proc.returncode == 0, "a failed mount attempt is retried next tick, not a unit failure"
    assert starts == ["viberpit-mounts.service"]


def test_ensure_unit_no_longer_defers_to_a_unit_nothing_starts():
    assert "leaving it to viberpit-mounts.service" not in UNIT.read_text()
