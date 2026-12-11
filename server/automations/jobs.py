"""The six jobs and the Off/Watch/Suggest/Act ladder that classify every automation mode.

Display/classification only: no authority decisions, no persisted state. Each engine's
rung map is a classification of its *existing* modes by their strongest effect today.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, IntEnum
from types import MappingProxyType


class Rung(IntEnum):
    OFF = 0
    WATCH = 1
    SUGGEST = 2
    ACT = 3

    @property
    def label(self) -> str:
        return self.name.capitalize()


class Job(Enum):
    KEEP_WORK_MOVING = (
        'work', 'Keep work moving',
        'pick up ready issues and start sessions within your capacity.')
    LAND_PRS = (
        'prs', 'Land PRs',
        'keep PRs green and mergeable; watch CI and deploys.')
    LOOK_AFTER_SESSIONS = (
        'sessions', 'Look after sessions',
        'answer routine questions, nudge stalls, archive finished work, '
        'and flag any that look archived too early.')
    BOARD_IN_SYNC = (
        'board', 'Keep the board in sync',
        'mirror GitHub, tidy stale cards, refresh milestones.')
    PLAN_AHEAD = (
        'plan', 'Plan ahead',
        'turn metric alerts and ideas into specs and plans for your approval.')
    REPORT_PROBLEMS = (
        'problems', 'Report problems',
        "file ViberPit's own errors and session reports as issues.")

    @property
    def id(self) -> str:
        return self.value[0]

    @property
    def label(self) -> str:
        return self.value[1]

    @property
    def promise(self) -> str:
        return self.value[2]

    @property
    def order(self) -> int:
        return list(Job).index(self)


@dataclass(frozen=True)
class Ladder:
    job: Job
    rungs: Mapping[str, Rung]  # ordered; mode -> rung, includes "off"
    recommended: str
    held_back: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'rungs', MappingProxyType(dict(self.rungs)))


_O, _W, _S, _A = Rung.OFF, Rung.WATCH, Rung.SUGGEST, Rung.ACT
_J = Job

# Spec §5.1. Key order of each `rungs` map must equal the engine's `modes` order.
LADDERS: Mapping[str, Ladder] = MappingProxyType({
    'backlog-runner': Ladder(_J.KEEP_WORK_MOVING, {'off': _O, 'on': _A}, 'on'),
    'capacity-governor': Ladder(
        _J.KEEP_WORK_MOVING, {'off': _O, 'monitor': _W, 'act': _A}, 'act'),
    'decision-escalation': Ladder(
        _J.KEEP_WORK_MOVING, {'off': _O, 'notify': _W}, 'notify',
        held_back='escalation only notifies'),
    'pr-doctor': Ladder(_J.LAND_PRS, {'off': _O, 'auto': _A, 'propose': _S}, 'auto'),
    'cicd-doctor': Ladder(
        _J.LAND_PRS, {'off': _O, 'propose': _W, 'correct': _A}, 'propose',
        held_back='CI auto-repair waits for you'),
    'deploy-monitor': Ladder(_J.LAND_PRS, {'off': _O, 'watch': _W, 'file': _W}, 'file'),
    'autopilot': Ladder(
        _J.LOOK_AFTER_SESSIONS, {'off': _O, 'propose': _S, 'auto': _A}, 'auto'),
    'archive-audit': Ladder(
        _J.LOOK_AFTER_SESSIONS, {'off': _O, 'propose': _S, 'auto_reopen': _A}, 'propose',
        held_back='reopening archived work waits for you'),
    'pm-sync': Ladder(_J.BOARD_IN_SYNC, {'off': _O, 'on': _W}, 'on'),
    'gh-reconcile': Ladder(
        _J.BOARD_IN_SYNC, {'off': _O, 'dry_run': _W, 'apply': _A}, 'apply'),
    'needs-you-hygiene': Ladder(
        _J.BOARD_IN_SYNC, {'off': _O, 'dry_run': _W, 'on': _A}, 'on'),
    'milestones-refresh': Ladder(
        _J.BOARD_IN_SYNC, {'off': _O, 'dry_run': _W, 'on': _W}, 'on'),
    'pm-triage': Ladder(
        _J.BOARD_IN_SYNC, {'off': _O, 'propose': _S}, 'propose',
        held_back='classifications wait for you'),
    'sdlc-intake': Ladder(
        _J.PLAN_AHEAD, {'off': _O, 'propose': _S, 'auto': _A}, 'propose',
        held_back='new initiatives wait for you'),
    'sdlc-synthesizer': Ladder(_J.PLAN_AHEAD, {'off': _O, 'on': _A}, 'on'),
    'control-band-monitor': Ladder(
        _J.PLAN_AHEAD, {'off': _O, 'monitor': _W, 'propose': _S}, 'monitor',
        held_back='metric alerts only watch'),
    'error-triage': Ladder(_J.REPORT_PROBLEMS, {'off': _O, 'file': _W}, 'file'),
    'session-feedback': Ladder(_J.REPORT_PROBLEMS, {'off': _O, 'file': _W}, 'file'),
})


def jobs_in_order() -> list[Job]:
    return sorted(Job, key=lambda job: job.order)


def engines_of(job: Job) -> list[str]:
    """Automation ids that serve *job*, in registry order (includes invoked-only engines)."""
    from .registry import registry  # lazy: registry -> oversight -> jobs

    return [
        automation.id for automation in registry.all()
        if (meta := registry.oversight_for(automation.id)) is not None and meta.job is job
    ]
