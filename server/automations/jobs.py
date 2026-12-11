"""The six jobs and the Off/Watch/Suggest/Act ladder that classify every automation mode.

Display/classification only: no authority decisions, no persisted state. Each engine's
rung map is a classification of its *existing* modes by their strongest effect today.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, IntEnum
from types import MappingProxyType

from .base import retired_modes_of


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


# --- Derived job state (spec §5.2): pure reads and write plans over automation rows ---

@dataclass(frozen=True)
class EngineRow:
    """The two persisted columns a dial reads from one ``automation`` row."""
    id: str
    enabled: bool
    mode: str | None


@dataclass(frozen=True)
class EngineState:
    id: str
    name: str
    mode: str
    rung: Rung
    recommended_mode: str
    recommended_rung: Rung
    custom: bool


@dataclass(frozen=True)
class JobState:
    job: Job
    rung: Rung
    available: list[Rung]
    engines: list[EngineState]
    custom: list[str]
    held_back: list[str]


@dataclass(frozen=True)
class EngineChange:
    id: str
    before_mode: str
    after_mode: str
    after_enabled: bool


def _laddered_engines(job: Job) -> list[str]:
    """The engines with a dial position: invoked-only engines have no modes, no ladder."""
    return [i for i in engines_of(job) if i in LADDERS]


def _row_for(automation_id: str, rows: Mapping[str, EngineRow]) -> EngineRow:
    # A missing row is what ``ensure_rows`` would create: disabled.
    return rows.get(automation_id) or EngineRow(automation_id, False, None)


def stored_mode(automation_id: str, row: EngineRow) -> str:
    """The mode *row* effectively runs in, as a key of the engine's rung map.

    Disabled reads as ``off``. A retired mode string reads as the mode it now means
    (before any rung lookup, so a stale ``act`` never claims its old authority). A
    NULL mode on an engine whose only non-off mode is unambiguous reads as that mode;
    anything else unknown reads as ``off``.
    """
    if not row.enabled:
        return 'off'
    from .registry import registry  # lazy: registry -> oversight -> jobs

    ladder = LADDERS[automation_id]
    mode = row.mode
    if mode is not None:
        mode = retired_modes_of(registry.get(automation_id)).get(mode, mode)
    if mode is None:
        active = [m for m in ladder.rungs if m != 'off']
        return active[0] if len(active) == 1 else 'off'
    return mode if mode in ladder.rungs else 'off'


def target_mode(automation_id: str, target: Rung) -> str:
    """The mode a dial at *target* writes: the highest-rung mode at or below
    ``min(target, rung of the recommended mode)``; a later mode in ladder order wins a tie.

    Selects by rung, not list position (pr-doctor's modes are ``off, auto, propose``).
    """
    ladder = LADDERS[automation_id]
    cap = min(target, ladder.rungs[ladder.recommended])
    best = 'off'
    for mode, rung in ladder.rungs.items():
        if rung <= cap and rung >= ladder.rungs[best]:
            best = mode
    return best


def _job_state(job: Job, rows: Mapping[str, EngineRow], names: Mapping[str, str]) -> JobState:
    ids = _laddered_engines(job)
    modes = {i: stored_mode(i, _row_for(i, rows)) for i in ids}
    rungs = {i: LADDERS[i].rungs[modes[i]] for i in ids}
    job_rung = max(rungs.values(), default=Rung.OFF)
    engines = []
    for i in ids:
        ladder = LADDERS[i]
        engines.append(EngineState(
            id=i, name=names[i], mode=modes[i], rung=rungs[i],
            recommended_mode=ladder.recommended,
            recommended_rung=ladder.rungs[ladder.recommended],
            custom=modes[i] != target_mode(i, job_rung)))
    held_back = [
        held for i in ids
        if job_rung > Rung.OFF and rungs[i] < job_rung
        and (held := LADDERS[i].held_back) is not None
    ]
    return JobState(
        job=job, rung=job_rung,
        available=sorted({Rung.OFF} | {r for i in ids for r in LADDERS[i].rungs.values()}),
        engines=engines,
        custom=[e.id for e in engines if e.custom],
        held_back=held_back)


def job_states(rows: Mapping[str, EngineRow]) -> list[JobState]:
    """Every job's derived dial, in job order. Nothing here is persisted."""
    from .registry import registry  # lazy: registry -> oversight -> jobs

    names = {i: registry.get(i).name for i in LADDERS}
    return [_job_state(job, rows, names) for job in jobs_in_order()]


def _change(automation_id: str, after_mode: str,
            rows: Mapping[str, EngineRow]) -> EngineChange | None:
    row = _row_for(automation_id, rows)
    before = stored_mode(automation_id, row)
    after_enabled = LADDERS[automation_id].rungs[after_mode] > Rung.OFF
    if before == after_mode and row.enabled == after_enabled:
        return None
    return EngineChange(automation_id, before, after_mode, after_enabled)


def plan_job(job: Job, target: Rung, rows: Mapping[str, EngineRow]) -> list[EngineChange]:
    """The engine writes that move *job*'s dial to *target* — only engines that change."""
    changes = (_change(i, target_mode(i, target), rows) for i in _laddered_engines(job))
    return [c for c in changes if c is not None]


def plan_recommended(rows: Mapping[str, EngineRow]) -> list[EngineChange]:
    """The writes that put every engine at its recommended mode, enabled."""
    changes = (_change(i, ladder.recommended, rows) for i, ladder in LADDERS.items())
    return [c for c in changes if c is not None]
