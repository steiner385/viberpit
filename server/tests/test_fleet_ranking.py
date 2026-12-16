"""Pure host ranking — no DB, no network, no live hosts.

Locality is deliberately NOT an input (2026-08-21 decision: ignore locality
entirely). ensure_clone is lazy and idempotent, so a cold host clones on demand;
filtering on locality would strand nearly every session on dobby.
"""
from __future__ import annotations

import pytest

from server.sessions.fleet import HostCandidate, rank_hosts, score_host


def _c(name, **kw):
    base = dict(name=name, enabled=True, healthy=True, weight=100,
                active_sessions=0, max_sessions=None, load_avg=0.0,
                mem_available_mb=8192)
    base.update(kw)
    return HostCandidate(**base)


def test_unknown_health_is_not_dispatchable():
    """healthy=None means 'never probed', which must not be read as 'up'."""
    assert rank_hosts([_c("rocky", healthy=None)]) == []


def test_unhealthy_and_disabled_hosts_are_excluded():
    assert rank_hosts([_c("a", healthy=False), _c("b", enabled=False)]) == []


def test_host_at_capacity_is_excluded():
    assert rank_hosts([_c("full", max_sessions=2, active_sessions=2)]) == []
    assert rank_hosts([_c("room", max_sessions=2, active_sessions=1)]) == ["room"]


def test_ignore_capacity_admits_a_full_host():
    """#2184: the assistant consumes no capacity slot anywhere else — the daemon's
    global-cap gate and `_consumes_capacity_slot` both exempt it — so refusing its
    launch *for lack of a slot* made the drawer unopenable whenever the primary was
    full (dobby's maxSessions is 4 and it sits at 3-4 routinely)."""
    full = [_c("full", max_sessions=2, active_sessions=2)]
    assert rank_hosts(full) == []
    assert rank_hosts(full, ignore_capacity=True) == ["full"]


def test_ignore_capacity_relaxes_only_the_capacity_leg():
    """A down, disabled or never-probed host must still be refused — an assistant
    launch onto a dead daemon is not a launch, it is a 500 later. Only the slot
    count is exempt."""
    assert rank_hosts([_c("down", healthy=False, max_sessions=2, active_sessions=2),
                       _c("off", enabled=False, max_sessions=2, active_sessions=2),
                       _c("unprobed", healthy=None, max_sessions=2, active_sessions=2)],
                      ignore_capacity=True) == []


def test_more_free_memory_ranks_higher():
    assert rank_hosts([_c("small", mem_available_mb=1024),
                       _c("big", mem_available_mb=16384)])[0] == "big"


def test_lower_load_ranks_higher():
    assert rank_hosts([_c("busy", load_avg=8.0), _c("idle", load_avg=0.1)])[0] == "idle"


def test_weight_overrides_marginal_differences():
    """An operator pinning weight must outrank a small metric edge."""
    assert rank_hosts([_c("preferred", weight=500, load_avg=1.0),
                       _c("default", weight=100, load_avg=0.9)])[0] == "preferred"


def test_ties_break_by_name_for_determinism():
    assert rank_hosts([_c("zeta"), _c("alpha")]) == ["alpha", "zeta"]


def test_empty_fleet_returns_empty():
    assert rank_hosts([]) == []


@pytest.mark.parametrize("missing", ["load_avg", "mem_available_mb"])
def test_missing_metrics_do_not_crash(missing):
    """A probed-but-partial host still ranks; it just scores conservatively."""
    assert rank_hosts([_c("partial", **{missing: None})]) == ["partial"]


# ---------------------------------------------------------------------------
# Load is per core, headroom is a slot count (2026-12-16 placement-skew report).
# Fleet that day: thready load 148 on 128 cores (GHA runners), 1/12 active;
# rocky load 2.5 on 8 cores, 1/6 active. Raw load scored thready as saturated and
# the slot FRACTION rated its 11 free slots equal to rocky's 5, so the 128-core
# host lost every close call.
# ---------------------------------------------------------------------------

def test_load_is_judged_per_core():
    """150 runnable tasks on 128 cores is a busy box, not a dead one: it must beat
    an 8-core host carrying 12 (1.5 per core)."""
    assert rank_hosts([_c("big", load_avg=150.0, cpu_count=128),
                       _c("small", load_avg=12.0, cpu_count=8)])[0] == "big"


def test_unknown_core_count_keeps_raw_load():
    """A daemon that predates /info.cpuCount ranks exactly as it did before."""
    assert score_host(_c("old", load_avg=3.0, cpu_count=None)) == pytest.approx(
        score_host(_c("old", load_avg=3.0, cpu_count=1)))


def test_more_free_slots_rank_higher_than_a_larger_free_fraction():
    """9 free of 12 (75%) is more room than 4 free of 4 (100%): headroom counts
    slots, saturating at _HEADROOM_SATURATION_SLOTS, so a big host is not penalised
    for having a big cap."""
    assert rank_hosts([_c("wide", max_sessions=12, active_sessions=3),
                       _c("narrow", max_sessions=4, active_sessions=0)])[0] == "wide"


def test_headroom_saturates():
    """Past the saturation point more slots do not score higher (like memory)."""
    assert score_host(_c("a", max_sessions=40, active_sessions=0)) == pytest.approx(
        score_host(_c("b", max_sessions=12, active_sessions=0)))


def test_unlimited_host_has_full_headroom():
    assert score_host(_c("u", max_sessions=None)) == pytest.approx(
        score_host(_c("b", max_sessions=12, active_sessions=0)))


def test_2026_12_16_fleet_snapshot_prefers_thready():
    fleet = [
        _c("dobby", weight=90, max_sessions=5, active_sessions=4, load_avg=4.9,
           cpu_count=16, mem_available_mb=10_752),
        _c("rocky", max_sessions=6, active_sessions=1, load_avg=2.5, cpu_count=8,
           mem_available_mb=21_197),
        _c("thready", max_sessions=12, active_sessions=1, load_avg=148.0,
           cpu_count=128, mem_available_mb=145_408),
    ]
    assert rank_hosts(fleet) == ["thready", "rocky", "dobby"]
