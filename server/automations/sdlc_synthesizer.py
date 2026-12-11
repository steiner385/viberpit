"""SDLC Synthesizer automation (#800): intent→spec→plan artifact PRs.

Carries initiatives through the design and plan stages by proposing spec and
plan artifacts. Enrichment (pr_number/commit_sha fill-in) is handled here for
ALL artifact kinds so there is exactly one writer (constitution VI).

The loop's mode is ``off | on`` (spec 2026-09-14 D8): whether a gate resolves
itself is the product's ``risk_tolerance``, not a global mode. Under
``cautious`` an initiative parks at ``awaiting_human`` after its artifact
session exactly as before. All I/O is injected (fakes in tests, orchestrator
in prod) — the ``BacklogRunnerLoop`` idiom."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from server.sdlc.engine import (
    STAGE_ARTIFACT, Advance, ArtifactView, AwaitApproval, CloseEpic, CloseInitiative,
    InitiativeView, Materialize, MergeArtifact, NeedsHuman, ProgramView, Propose, next_action,
    program_action)
from server.sdlc.gates import FRAMEWORK_EVIDENCE_UNREADABLE, auto_gate_record, effective_tolerance
from server.sdlc.prompts import artifact_path
from server.pm.materialize import MaterializedDirectly

from .base import AutomationStatus, ConfigField, default_mode_of
from .context import observation_failed, publish_observation
from .model_pick import AUTOMATION_MODEL_CHOICES
from .engine_policy import EnginePolicy
from .product_policy import effective_policy

log = logging.getLogger(__name__)

#: How many decompositions one initiative may spend before the loop stops trying
#: (C4-R19c). A decompose session that keeps producing unreadable output now ends
#: as a rejected proposal rather than a blocked initiative, which is what lets the
#: next tick try again — so something has to say when "again" stops. Three attempts
#: is the same shape as the reconciler's park-on-the-second-failure rule: enough to
#: ride out a bad turn, few enough that a plan the model cannot decompose costs
#: three sessions, not a session every tick forever.
MATERIALIZE_MAX_ATTEMPTS = 3

#: How long `_arm_refused` (#2037) suppresses a retry after GitHub declines to
#: auto-merge. The refusal is keyed on an EXTERNAL fact — the repo's auto-merge
#: setting — that an owner can flip at any moment with nothing in this process
#: observing it, unlike `_arm_unwired`/`_advance_unwired`, which latch on
#: whether the deployment wired a seam at all and genuinely cannot change
#: without a restart. An hour bounds the cost (one `gh` call + one
#: `gate_refused` event per slug per hour, not per 60s tick) while keeping a
#: settings fix effective without anyone having to restart the daemon.
ARM_REFUSED_RETRY_S = 3600.0

#: Epic issues the lifecycle sweep (#3108) closes per tick, fleet-wide: each is a
#: comment plus a close on GitHub, and a backlog of finished epics (the first tick
#: after this shipped, or a sync glitch reading every epic as done) must trickle.
EPIC_CLOSES_PER_TICK = 3

#: How long a refused epic close is not retried — the same external-fact reasoning
#: as ``ARM_REFUSED_RETRY_S``: someone can reopen a sub-issue or fix access.
EPIC_CLOSE_REFUSED_RETRY_S = 3600.0


@dataclass(frozen=True)
class MaterializeAttempts:
    """Two counts over one initiative's ``MaterializationProposal`` rows.

    They are different numbers on purpose, and conflating them is the trap #1582
    exists to close.

    ``total`` never decreases. It is the attempt ORDINAL in the decompose
    session's dedupe key (``<slug>:materialize:<n>``), so a value that came round
    twice would hand this tick the PREVIOUS attempt's finished session and
    re-ingest a transcript it did not produce (C4-R15). That is exactly what
    deleting the stale proposal rows — the only way to lower the count before the
    retry disposition existed — would have done.

    ``budget`` is what the exhaustion gate and the unblock refusal read: ``total``
    minus whatever a human's "Decompose again" recorded in
    ``Initiative.materialize_retry_baseline``. A deliberate retry buys real
    attempts back without touching a single historical row.

    THE one place the two are derived, so the loop, ``GET /initiatives/{slug}``
    and the unblock route cannot drift on what "attempts spent" means.
    """

    total: int
    budget: int

    @classmethod
    def of(cls, total: int, baseline: int | None) -> MaterializeAttempts:
        # `max(0, …)` for the one state that should be impossible and is cheap to
        # survive: a baseline above the current total (rows deleted by hand after
        # a retry) would otherwise make `budget` negative and the gate unreachable.
        return cls(total=total, budget=max(0, total - (baseline or 0)))

    @property
    def exhausted(self) -> bool:
        return self.budget >= MATERIALIZE_MAX_ATTEMPTS


#: Modes the row could carry before spec 2026-09-14 D8 folded them into ``on``. Read as
#: ``on`` through ``SdlcSynthesizer.retired_modes`` (the loop and the job dial alike) and
#: rewritten to ``on`` on the first tick (``_sdlc_synth_fold_stored_mode``). A stored
#: ``off`` survives verbatim: it is a human's explicit park.
LEGACY_SYNTH_MODES: tuple[str, ...] = ("propose", "auto")


#: The loop's tick interval; the orchestrator schedules with it and the API
#: reports it as ``tickSeconds`` so no copy hardcodes "a minute" (spec 2026-09-17 D6).
TICK_INTERVAL_S: float = 60.0


async def read_synth_mode() -> tuple[str, dict]:
    """The sdlc-synthesizer row's ``(mode, config)`` merged onto schema defaults, a
    pre-fold ``propose``/``auto`` read as ``on`` (spec 2026-09-14 D8). ``off`` + pure
    defaults on any absent or invalid row so a bad config never spawns. THE reader:
    the orchestrator's loop seam and the SDLC API both call this."""
    from server.automations.config_store import read_automation_config
    return await read_automation_config(
        SdlcSynthesizer, modes=("on",), default_mode=default_mode_of(SdlcSynthesizer),
        log_key="sdlc_synthesizer")


ListInitiatives = Callable[[], Awaitable[list[dict]]]
ListArtifacts = Callable[[str], Awaitable[list[dict]]]
RecordArtifact = Callable[..., Awaitable[None]]
SetStatus = Callable[[str, str], Awaitable[None]]
Spawn = Callable[[dict, str], Awaitable[Any]]
SpawnMaterialize = Callable[[dict], Awaitable[Any]]
HasPendingMaterialization = Callable[[str], Awaitable[bool]]
#: initiative id → the two counts (`MaterializeAttempts`). A pair, not an int:
#: the ordinal in the spawn's dedupe key and the exhaustion budget are different
#: numbers once a human has retried (#1582), and one query answers both.
MaterializationAttempts = Callable[[str], Awaitable[MaterializeAttempts]]
PrLookup = Callable[[dict], Awaitable["dict | None"]]
UpdateArtifact = Callable[..., Awaitable[None]]
ReadConfig = Callable[[], Awaitable["tuple[str, dict]"]]
ReadPolicies = Callable[[], Awaitable["dict[str, dict]"]]
LiveSessions = Callable[[Sequence[str]], Awaitable["set[str]"]]
#: (initiative_id, from_stage, to_stage, last_auto_gate record) → advanced?
#: False means the compare-and-set found a newer human decision (spec §15).
AdvanceStage = Callable[[str, str, str, dict], Awaitable[bool]]
#: (artifact_id, repo, pr_number, initiative_id, gate) → {"armed": bool, "error": str}.
#: Arms GitHub auto-merge on the stage artifact PR, stamps `auto_merge_armed_at`
#: on success (§6), and persists `gate` (an `auto_gate_record` built by the
#: caller) to `Initiative.last_auto_gate` on EITHER outcome (§8).
ArmAutoMerge = Callable[[str, str, int, str, dict], Awaitable[dict]]
#: Every non-done PROGRAM (an initiative with phases) as a plain dict: the
#: initiative keys plus `phases_total`/`phases_done`, with `epic_total`/`epic_done`
#: counting its own epic's direct sub-issues (#3108).
ListPrograms = Callable[[], Awaitable[list[dict]]]
#: (initiative_id, epic ref, last_auto_gate record) → {"closed": bool, "error": str}.
#: Comments on and closes the epic issue, and persists `record` (#3108).
CloseEpicSeam = Callable[[str, str, dict], Awaitable[dict]]
#: (initiative_id, from_stage, last_auto_gate record) → closed? A compare-and-set
#: like `AdvanceStage`: False means a human moved or blocked the row first.
CloseInitiativeSeam = Callable[[str, str, dict], Awaitable[bool]]
#: The process-wide kill switch (spec D9), read per tick.
AutoresolveEnabled = Callable[[], bool]
#: (repo, pr_number) → the framework gate's joined block reasons, or None when
#: required framework evidence does not hold the artifact transition.
ReadFrameworkGate = Callable[[str, int], Awaitable["str | None"]]


def _to_views(ini: dict, artifacts: list[dict]) -> tuple[InitiativeView, list[ArtifactView]]:
    """Adapt the injected dict rows into the engine's frozen views. ``issue`` is
    the origin_ref — the GitHub issue the Build stage hands to backlog_runner;
    ``epic`` folds the epic pointer into the ``owner/repo#N`` ref the engine
    tests for when deciding whether a merged plan still needs materializing."""
    return (
        InitiativeView(slug=str(ini.get("slug") or ""),
                       stage=str(ini.get("stage") or ""),
                       status=str(ini.get("status") or ""),
                       repo=str(ini.get("repo") or ""),
                       issue=ini.get("origin_ref"),
                       epic=_epic_ref(ini),
                       epic_total=int(ini.get("epic_total") or 0),
                       epic_done=int(ini.get("epic_done") or 0),
                       epic_closed=ini.get("epic_state") == "closed"),
        [ArtifactView(kind=str(a.get("kind") or ""),
                      commit_sha=a.get("commit_sha"),
                      pr_number=a.get("pr_number"),
                      pr_url=a.get("pr_url")) for a in artifacts],
    )


def _epic_ref(ini: dict) -> str | None:
    return f"{ini['epic_repo']}#{ini['epic_number']}" if ini.get("epic_number") else None


def _to_program_view(ini: dict) -> ProgramView:
    return ProgramView(slug=str(ini.get("slug") or ""), status=str(ini.get("status") or ""),
                       stage=str(ini.get("stage") or ""), epic=_epic_ref(ini),
                       epic_closed=ini.get("epic_state") == "closed",
                       epic_total=int(ini.get("epic_total") or 0),
                       epic_done=int(ini.get("epic_done") or 0),
                       phases_total=int(ini.get("phases_total") or 0),
                       phases_done=int(ini.get("phases_done") or 0))


def is_producing(stage: str | None, artifacts: list[dict], live: Collection[str]) -> bool:
    """Whether an initiative currently holds a front-chain slot (spec 2026-09-14
    §6, amended after the phase 1 review): its CURRENT stage is ``design`` or
    ``plan``, that stage's artifact row is unmerged (``commit_sha is None``) AND
    that row's session is still live.

    Everything the rule excludes, it excludes on purpose. ``intake`` never counts
    — sdlc-intake's own daily budget governs it, and letting an open intent PR
    hold a slot starves the spec/plan work this cap exists to pace. A session that
    died without opening a PR never leaks a slot: nothing else would ever clear
    its ``commit_sha is None`` row. And an open artifact PR waiting on a human
    merge does not count either: under ``cautious`` the cap bounds concurrent
    machine work, never the human merge queue. (A ``blocked`` initiative is
    excluded by the caller, which is where status lives.)"""
    kind = STAGE_ARTIFACT.get(stage or "")
    if kind is None or stage not in ("design", "plan"):
        return False
    return any(a.get("kind") == kind and a.get("commit_sha") is None
               and a.get("session_id") in live for a in artifacts)


class SdlcSynthesizer:
    id = "sdlc-synthesizer"
    name = "SDLC Synthesizer"
    work_class = "development"
    description = ("Carries initiatives intent→spec→plan as artifact PRs; resolves stage "
                   "gates under each product's risk tolerance.")
    modes: tuple[str, ...] = ("off", "on")
    retired_modes: dict[str, str] = {m: "on" for m in LEGACY_SYNTH_MODES}
    # Audited engine ceiling (Phase 7, Task 7.3; widened by #1266). Same gate and
    # same evidence as sdlc-intake — the offline suite in
    # `server/tests/test_sdlc_codex_acceptance.py` plus the live intent → spec →
    # plan run in `server/tests/test_sdlc_codex_live_artifact.py`.
    #
    # This ceiling is independent of sdlc-intake's on purpose: the handoff between
    # stages is the committed artifact FILE, not the producing session, so an
    # initiative whose intent ran on Claude can have its spec run on Codex and
    # neither stage inherits the other's engine.
    #
    # `codex_allowed` grants the option, not the traffic; see the sdlc_intake
    # comment for the three gates that still ship off.
    engine_policy: EnginePolicy = EnginePolicy.CODEX_ALLOWED
    config_schema = [
        ConfigField(key="default_model", essential=True, label="Model", type="enum",
                    default="default", choices=list(AUTOMATION_MODEL_CHOICES),
                    help="Model for spawned spec/plan/decompose sessions "
                         "('auto' assesses per task)."),
    ]

    def status(self, ctx: Any) -> AutomationStatus:
        counts = getattr(ctx, "sdlc_synthesizer_counts", None)
        if counts is None:
            return AutomationStatus(text="Initiative observations unavailable", level="unknown")
        awaiting = counts["awaiting"]
        proposed = counts["proposed"]
        queued = counts.get("queued", 0)
        auto_resolved = counts.get("auto_resolved", 0)
        text = f"{proposed} proposed this refresh · {awaiting} awaiting human action"
        if auto_resolved:
            text += f" · {auto_resolved} auto-resolved"
        if queued:
            text += f" · {queued} queued behind the cap"
        return AutomationStatus(
            text=text,
            level="active" if proposed else "idle", counts=counts,
            waiting_reason="human" if awaiting else None)

    async def on_state_change(self, *, enabled: bool, mode: str | None,
                              config: dict, ctx: Any) -> None:
        return None


class SdlcSynthesizerLoop:
    """One tick: for every Initiative the engine wants a ``spec`` or ``plan``
    proposed, spawn the artifact session (deduped downstream), record the
    artifact index row, and park at ``awaiting_human``. Also enriches all
    artifacts with PR metadata once the session's PR exists."""

    def __init__(
        self,
        ctx: Any,
        *,
        list_initiatives: ListInitiatives,
        list_artifacts: ListArtifacts,
        record_artifact: RecordArtifact,
        set_status: SetStatus,
        spawn: Spawn,
        pr_lookup: PrLookup,
        update_artifact: UpdateArtifact,
        read_config: ReadConfig,
        clock: Callable[[], float],
        spawn_materialize: SpawnMaterialize | None = None,
        has_pending_materialization: HasPendingMaterialization | None = None,
        materialization_attempts: MaterializationAttempts | None = None,
        read_policies: ReadPolicies | None = None,
        live_sessions: LiveSessions | None = None,
        advance_stage: AdvanceStage | None = None,
        autoresolve_enabled: AutoresolveEnabled | None = None,
        arm_auto_merge: ArmAutoMerge | None = None,
        read_framework_gate: ReadFrameworkGate | None = None,
        list_programs: ListPrograms | None = None,
        close_epic: CloseEpicSeam | None = None,
        close_initiative: CloseInitiativeSeam | None = None,
    ) -> None:
        self._ctx = ctx
        self._list_initiatives = list_initiatives
        self._list_artifacts = list_artifacts
        self._record_artifact = record_artifact
        self._set_status = set_status
        self._spawn = spawn
        self._spawn_materialize = spawn_materialize
        self._has_pending_materialization = has_pending_materialization
        self._materialization_attempts = materialization_attempts
        #: slugs already warned about a missing materialize seam — once per
        #: initiative, or an unwired deployment would warn on every tick forever.
        self._materialize_unwired: set[str] = set()
        #: `<slug>:<total attempts>` keys already warned about spending their
        #: decomposition attempts. The `blocked` write below normally stops the
        #: second tick from ever asking, but a human who un-blocks without fixing
        #: anything must not get the warn on every tick from then on.
        #:
        #: Keyed on the TOTAL rather than the slug so a retry (#1582) re-arms it
        #: without anything having to reach into this process: the total only goes
        #: up, so the next exhaustion is a key this set has not seen. A bare slug
        #: latched the initiative FOREVER, and the re-block that followed a retry
        #: would then have been silent.
        self._materialize_exhausted: set[str] = set()
        self._pr_lookup = pr_lookup
        self._update_artifact = update_artifact
        self._read_config = read_config
        self._read_policies = read_policies
        self._live_sessions = live_sessions
        self._advance_stage = advance_stage
        #: No seam = no switch = `cautious` everywhere (fail-closed: an unwired
        #: deployment must never resolve a gate by accident).
        self._autoresolve_enabled = autoresolve_enabled
        #: slugs already warned that the engine wanted an advance this
        #: deployment cannot write — once, like the materialize seam.
        self._advance_unwired: set[str] = set()
        self._arm_auto_merge = arm_auto_merge
        #: slugs already warned that the engine wanted auto-merge this
        #: deployment cannot arm — once, like the advance seam.
        self._arm_unwired: set[str] = set()
        #: slug -> `clock()` at the last refusal. The loop stops spending a `gh`
        #: call and a `gate_refused` event on a slug that just refused, but only
        #: for `ARM_REFUSED_RETRY_S`: unlike `_arm_unwired` / `_advance_unwired`,
        #: which latch on a seam this deployment either has or does not, a
        #: refusal is a GitHub-side fact (auto-merge disabled on the repo) an
        #: owner can flip without this process ever finding out.
        self._arm_refused: dict[str, float] = {}
        #: Unwired = no framework gate (today's behaviour). Wired, it is asked
        #: before an artifact merge or advance is executed.
        self._read_framework_gate = read_framework_gate
        #: (slug, pr_number, reason) already reported as `framework_blocked` —
        #: one warn per distinct hold, not one per tick. A slug's entries are
        #: dropped when its gate comes back clear, so the set stays bounded and
        #: a later hold with the same reason is reported again.
        self._framework_blocked: set[tuple[str, int, str]] = set()
        #: The lifecycle sweep's seams (#3108). Unwired = the close is a human's,
        #: exactly as before: the row is counted awaiting, nothing is written.
        self._list_programs = list_programs
        self._close_epic = close_epic
        self._close_initiative = close_initiative
        #: epic ref -> `clock()` at its last refused close (see EPIC_CLOSE_REFUSED_RETRY_S).
        self._close_refused: dict[str, float] = {}
        self._clock = clock
        self._lock = asyncio.Lock()

    async def tick(self) -> None:
        async with self._lock:
            try:
                await self._run()
            except Exception:
                observation_failed(self._ctx)
                log.warning("sdlc_synthesizer.tick_failed", exc_info=True)

    async def _run(self) -> None:
        mode, _config = await self._read_config()
        if mode == "off":
            return
        initiatives = await self._list_initiatives()
        policies = await self._read_policies() if self._read_policies is not None else {}
        # The kill switch is read once per tick (spec §15: a flip takes effect on
        # the next tick, nothing in flight is interrupted).
        enabled = bool(self._autoresolve_enabled()) if self._autoresolve_enabled is not None else False
        counts = {"initiatives": len(initiatives), "proposed": 0, "awaiting": 0,
                  "queued": 0, "auto_resolved": 0}
        # Front-chain slots per product, counted before any spawn this tick so
        # the cap is judged against the whole pool, not the rows visited so far.
        artifacts_by_id = {ini["id"]: await self._list_artifacts(ini["id"]) for ini in initiatives}
        # One batched liveness read for every unmerged artifact session: a slot is
        # a session this daemon still holds, never a dead one (see `is_producing`).
        sids = [a["session_id"] for arts in artifacts_by_id.values() for a in arts
                if a.get("session_id") and a.get("commit_sha") is None]
        live = await self._live_sessions(sids) if self._live_sessions is not None and sids else set()
        producing: dict[str | None, int] = {}
        for ini in initiatives:
            if ini.get("status") == "blocked":
                continue          # the loop refuses to act on it, so it is not *actively* producing
            if is_producing(ini.get("stage"), artifacts_by_id[ini["id"]], live):
                key = ini.get("project_slug")
                producing[key] = producing.get(key, 0) + 1
        #: products already told about their ceiling this tick — five queued rows
        #: are one operator-visible fact, not five.
        warned: set[str | None] = set()
        #: GitHub epic closes left this tick (shared by leaves and programs).
        budget = [EPIC_CLOSES_PER_TICK]
        for ini in initiatives:
            artifacts = artifacts_by_id[ini["id"]]
            state, arts = _to_views(ini, artifacts)
            key = ini.get("project_slug")
            policy = effective_policy(policies.get(key) if key else None)
            # #2416: the spawn seam has no policy read of its own — it takes the
            # resolved layout off `ini`, the same way it already takes `origin`/
            # `epic_repo` (constitution VI: one policy read per tick, not a
            # second one inside the orchestrator's spawn method).
            ini["artifact_layout"] = policy.get("artifact_layout")
            tolerance = effective_tolerance(policy.get("risk_tolerance"), enabled=enabled)
            action = next_action(state, arts, mode, tolerance)
            checked = await self._framework_block(ini, state, action, artifacts)
            block = checked[1] if checked is not None else None
            slug = str(ini.get("slug") or "")
            if checked is not None and block is None:
                self._framework_blocked = {k for k in self._framework_blocked if k[0] != slug}
            if checked is not None and block is not None:
                action = next_action(state, arts, mode, tolerance, framework_block=block)
                if (slug, checked[0], block) not in self._framework_blocked:
                    self._framework_blocked.add((slug, checked[0], block))
                    await self._emit("warn", f"{slug}: {block} — the {state.stage} artifact "
                                     "is held until the evidence is recorded",
                                     kind="framework_blocked", target=slug,
                                     detail={"reasons": block})
            if block is not None or isinstance(action, AwaitApproval) or (
                    isinstance(action, NeedsHuman)
                    and (state.status == "blocked" or state.stage == "build")):
                counts["awaiting"] += 1
            if isinstance(action, MergeArtifact):
                if await self._arm(ini, state, action, artifacts, tolerance):
                    counts["auto_resolved"] += 1
                else:
                    counts["awaiting"] += 1
            if isinstance(action, Advance):
                if await self._advance(ini, state, action, tolerance):
                    counts["auto_resolved"] += 1
                else:
                    counts["awaiting"] += 1
            if isinstance(action, (CloseEpic, CloseInitiative)):
                closing = await self._close(ini, state.stage, action, tolerance, budget)
                counts["auto_resolved" if closing else "awaiting"] += 1
            if isinstance(action, Propose) and action.kind in ("spec", "plan"):
                cap = int(policy["max_initiatives_in_flight"])
                if producing.get(key, 0) >= cap:
                    counts["queued"] += 1
                    if key not in warned:
                        warned.add(key)
                        await self._emit(
                            "info", f"{key or 'unassigned'}: front-chain cap {cap} "
                                    f"reached; queuing {ini.get('slug') or ''}",
                            kind="ceiling", target=str(ini.get("slug") or ""))
                else:
                    rec = await self._spawn(ini, action.kind)
                    if rec is not None:
                        producing[key] = producing.get(key, 0) + 1
                        slug = str(ini.get("slug") or "")
                        await self._record_artifact(
                            initiative_id=ini["id"], kind=action.kind,
                            repo_path=artifact_path(slug, action.kind,
                                                    policy.get("artifact_layout")),
                            session_id=getattr(rec, "id", None),
                            model=getattr(rec, "model", None),
                            upstream_ref=getattr(rec, "upstream_ref", None))
                        await self._set_status(ini["id"], "awaiting_human")
                        await self._emit_proposed(slug, action.kind, rec)
                        counts["proposed"] += 1
            elif isinstance(action, Materialize):
                outcome = await self._materialize(ini)
                if outcome is not None:
                    counts[outcome] += 1
            await self._enrich(artifacts)
        await self._sweep_programs(mode, policies, enabled, counts, budget)
        publish_observation(self._ctx, "sdlc_synthesizer_counts", counts)

    async def _sweep_programs(self, mode: str, policies: dict, enabled: bool,
                              counts: dict, budget: list[int]) -> None:
        """Roll programs up (#3108): a program is never driven through the stage
        engine, so once its phases are all done this closes its epic and then the
        program itself under the product's tolerance."""
        if self._list_programs is None:
            return
        for ini in await self._list_programs():
            key = ini.get("project_slug")
            policy = effective_policy(policies.get(key) if key else None)
            tolerance = effective_tolerance(policy.get("risk_tolerance"), enabled=enabled)
            action = program_action(_to_program_view(ini), mode, tolerance)
            if action is not None:
                closing = await self._close(ini, str(ini.get("stage") or ""), action,
                                            tolerance, budget)
                counts["auto_resolved" if closing else "awaiting"] += 1

    async def _close(self, ini: dict, stage: str, action: CloseEpic | CloseInitiative,
                     tolerance: str, budget: list[int]) -> bool:
        """Execute a lifecycle close (#3108): the epic issue on GitHub (comment +
        close, at most ``EPIC_CLOSES_PER_TICK`` a tick, a refusal not retried for
        ``EPIC_CLOSE_REFUSED_RETRY_S``), or the initiative row (a compare-and-set
        like ``_advance``). Returns whether a gate was resolved this tick; False
        degrades to today's behaviour — a human closes it."""
        slug = str(ini.get("slug") or "")
        now = datetime.now(timezone.utc)
        if isinstance(action, CloseInitiative):
            if self._close_initiative is None:
                return False
            record = auto_gate_record("initiative.close", tolerance, now,
                                      detail={"from": stage, "epic": _epic_ref(ini)})
            if not await self._close_initiative(ini["id"], stage, record):
                log.info("sdlc_synthesizer.close_stale slug=%s from=%s", slug, stage)
                return False
            await self._emit("info", f"{slug}: closed — its epic and every sub-issue are "
                             f"done (under {tolerance}; Step back reverses it)",
                             kind="auto_resolved", target=slug,
                             detail={"gate": "initiative.close", "tolerance": tolerance,
                                     "from": stage})
            return True
        if self._close_epic is None or budget[0] <= 0:
            return False
        refused_at = self._close_refused.get(action.epic)
        if refused_at is not None and self._clock() - refused_at < EPIC_CLOSE_REFUSED_RETRY_S:
            return False
        budget[0] -= 1
        record = auto_gate_record("epic.close", tolerance, now,
                                  detail={"epic": action.epic,
                                          "subIssues": int(ini.get("epic_total") or 0)})
        out = await self._close_epic(ini["id"], action.epic, record)
        if not out.get("closed"):
            self._close_refused[action.epic] = self._clock()
            await self._emit("warn", f"{slug}: could not close finished epic {action.epic} — "
                             "close it by hand", kind="gate_refused", target=slug,
                             detail={"gate": "epic.close", "tolerance": tolerance,
                                     "epic": action.epic, "error": str(out.get("error") or "")})
            return False
        await self._emit("info", f"{slug}: closed epic {action.epic} — every sub-issue is "
                         f"closed (under {tolerance})", kind="auto_resolved", target=slug,
                         detail={"gate": "epic.close", "tolerance": tolerance,
                                 "epic": action.epic})
        return True

    async def _framework_block(self, ini: dict, state: InitiativeView, action: Any,
                               artifacts: list[dict]) -> tuple[int, str | None] | None:
        """``(pr_number, reason | None)`` from the framework gate for this tick's
        artifact merge or artifact-stage advance; None when it was not asked —
        only when the engine would act and the artifact has a PR to judge. An
        already-armed PR is past this gate."""
        if self._read_framework_gate is None:
            return None
        if isinstance(action, MergeArtifact):
            kind = action.kind
        elif isinstance(action, Advance) and state.stage in STAGE_ARTIFACT:
            kind = STAGE_ARTIFACT[state.stage]
        else:
            return None
        art = next((a for a in artifacts if a.get("kind") == kind), None)
        if art is None or not art.get("pr_number"):
            return None
        if isinstance(action, MergeArtifact) and art.get("auto_merge_armed_at"):
            return None
        repo = str(ini.get("repo") or state.repo or "")
        if not repo:
            return None
        pr = int(art["pr_number"])
        try:
            return pr, await self._read_framework_gate(repo, pr)
        except Exception:
            # Fail closed: a held artifact is a human tap; a silently passed
            # obligation is not recoverable.
            log.warning("sdlc_synthesizer.framework_gate_failed slug=%s",
                        ini.get("slug"), exc_info=True)
            return pr, FRAMEWORK_EVIDENCE_UNREADABLE

    async def _advance(self, ini: dict, state: InitiativeView, action: Advance,
                       tolerance: str) -> bool:
        """Execute the engine's ``Advance`` (spec §6): the gate the tolerance
        covered is ``stage.advance_built`` from ``build`` and ``stage.advance``
        elsewhere. The write is the injected compare-and-set; ``False`` from it
        means a human moved the row first (§15) and the loop just moves on.
        Returns whether a gate was resolved this tick."""
        slug = str(ini.get("slug") or "")
        if self._advance_stage is None:
            if slug not in self._advance_unwired:
                self._advance_unwired.add(slug)
                await self._emit("warn", f"{slug}: the stage would advance under "
                                 f"{tolerance} but stage advance is not wired — advance it by hand",
                                 kind="advance_unwired", target=slug)
            return False
        gate_id = "stage.advance_built" if state.stage == "build" else "stage.advance"
        record = auto_gate_record(gate_id, tolerance, datetime.now(timezone.utc),
                                  detail={"from": state.stage, "to": action.to_stage})
        advanced = await self._advance_stage(ini["id"], state.stage, action.to_stage, record)
        if not advanced:
            log.info("sdlc_synthesizer.advance_stale slug=%s from=%s", slug, state.stage)
            return False
        await self._emit("info", f"{slug}: advanced {state.stage} → {action.to_stage} "
                         f"under {tolerance} (Step back reverses it)",
                         kind="auto_resolved", target=slug,
                         detail={"gate": gate_id, "tolerance": tolerance,
                                 "from": state.stage, "to": action.to_stage})
        return True

    async def _arm(self, ini: dict, state: InitiativeView, action: MergeArtifact,
                   artifacts: list[dict], tolerance: str) -> bool:
        """Execute the engine's ``MergeArtifact`` (spec §6): arm GitHub
        auto-merge on the stage artifact PR exactly once.

        Returns whether a gate was resolved this tick. ``False`` means the
        caller counts the artifact as ``awaiting``, which is precisely today's
        behaviour — so an unwired seam, an already-armed PR and a refusal all
        degrade to "a human merges it", never to a lost initiative.

        A refusal (GitHub declines to arm — e.g. auto-merge disabled on the
        repo) is remembered in ``_arm_refused`` for ``ARM_REFUSED_RETRY_S``
        (#2037): without it, every tick (60s) would spend a fresh ``gh`` call
        and re-emit ``gate_refused`` on a slug that has already told us it
        will never arm. Unlike ``_arm_unwired``, the refusal is a GitHub-side
        fact an owner can change (flip auto-merge back on) without this
        process observing it, so the memory expires instead of latching for
        the life of the process.
        """
        slug = str(ini.get("slug") or "")
        if self._arm_auto_merge is None:
            if slug not in self._arm_unwired:
                self._arm_unwired.add(slug)
                await self._emit("warn", f"{slug}: the artifact PR would auto-merge under "
                                 f"{tolerance} but arming is not wired — merge it by hand",
                                 kind="arm_unwired", target=slug)
            return False
        refused_at = self._arm_refused.get(slug)
        if refused_at is not None and self._clock() - refused_at < ARM_REFUSED_RETRY_S:
            return False
        art = next((a for a in artifacts if a.get("kind") == action.kind), None)
        if art is None or not art.get("pr_number"):
            return False
        # The one gh call per PR: a stamped row has already been armed.
        if art.get("auto_merge_armed_at"):
            return False
        repo = str(ini.get("repo") or state.repo or "")
        if not repo:
            return False
        # Built with the SAME helper `_advance` uses (spec §8) so every reader
        # (`gates.py:_summary`, the roadmap `autoResolved` chip) agrees on the
        # shape. Outcome defaults to "resolved"; the seam flips it to "refused"
        # before persisting if gh declines — the caller cannot know that yet.
        record = auto_gate_record("artifact.merge", tolerance, datetime.now(timezone.utc),
                                  detail={"kind": action.kind, "pr": art["pr_number"]})
        out = await self._arm_auto_merge(str(art["id"]), repo, int(art["pr_number"]),
                                         str(ini["id"]), record)
        if not out.get("armed"):
            self._arm_refused[slug] = self._clock()
            await self._emit("warn", f"{slug}: auto-merge unavailable on {repo} — "
                             f"merge {action.kind} PR #{art['pr_number']} by hand",
                             kind="gate_refused", target=slug,
                             detail={"gate": "artifact.merge", "tolerance": tolerance,
                                     "pr": art["pr_number"],
                                     "error": str(out.get("error") or "")})
            return False
        await self._emit("info", f"{slug}: armed auto-merge on {action.kind} "
                         f"PR #{art['pr_number']} under {tolerance} (CI is still the gate)",
                         kind="auto_resolved", target=slug,
                         detail={"gate": "artifact.merge", "tolerance": tolerance,
                                 "pr": art["pr_number"]})
        return True

    async def _materialize(self, ini: dict) -> str | None:
        """Spawn the decompose session for a merged plan (spec 003 §7b).

        The park signal here is NOT ``Initiative.status``: the plan Propose
        already parked the initiative at ``awaiting_human`` and only the human
        Advance tap unparks it — past the plan stage — so a status gate would
        mean no plan is ever materialized. What "already handled" actually means
        is a pending ``MaterializationProposal`` (waiting on the human gate) or a
        live decompose session; the first is asked here, the second inside the
        spawn seam, which answers None when its own session is still running so a
        tick during the decompose neither re-parks, re-emits nor re-chains.

        The status write after a real spawn is kept (idempotent — it is normally
        already parked) so a materialization reached from any other status still
        reads as awaiting the human."""
        slug = str(ini.get("slug") or "")
        if self._spawn_materialize is None:
            if slug not in self._materialize_unwired:
                self._materialize_unwired.add(slug)
                await self._emit("warn", f"{slug}: plan is merged but plan "
                                 "materialization is not wired — decompose it by hand",
                                 kind="materialization_unwired", target=slug)
            return "awaiting"
        if (self._has_pending_materialization is not None
                and await self._has_pending_materialization(ini["id"])):
            return "awaiting"
        # Attempts are counted only once nothing is pending: a proposal waiting on
        # the human gate is not a spent attempt, it is the outcome this loop wanted.
        if self._materialization_attempts is not None:
            attempts = await self._materialization_attempts(ini["id"])
            if attempts.exhausted:
                # Latched on the TOTAL, not on the slug: an in-process set of
                # slugs could never be re-armed from the API process that records
                # a retry (and in remote mode that is a different machine
                # entirely), so a re-block after "Decompose again" would have
                # arrived with no message at all — the exact dead end #1582
                # reports. The total only ever goes up, so the next exhaustion
                # necessarily carries a key this set has not seen.
                latch = f"{slug}:{attempts.total}"
                if latch not in self._materialize_exhausted:
                    self._materialize_exhausted.add(latch)
                    await self._emit(
                        "warn", f"{slug}: {attempts.budget} decomposition attempts have "
                                "produced nothing to review — decompose the plan by "
                                "hand, or tap Decompose again to retry",
                        kind="materialization_attempts_exhausted", target=slug,
                        detail={"attempts": attempts.budget,
                                "totalAttempts": attempts.total,
                                "max": MATERIALIZE_MAX_ATTEMPTS})
                # Blocked is the right end state HERE (unlike a single parse
                # failure): the loop has exhausted what it can do by itself, so it
                # hands the initiative to a human instead of spending a session a
                # tick on a plan it cannot decompose.
                await self._set_status(ini["id"], "blocked")
                return "awaiting"
        rec = await self._spawn_materialize(ini)
        if rec is None:  # no headroom / refused launch — retry next tick
            return None
        await self._set_status(ini["id"], "awaiting_human")
        if isinstance(rec, MaterializedDirectly):
            # #2417: the plan's own tasks.md already carried the decomposition —
            # no session was spawned, the proposal is already on record.
            await self._emit(
                "info", f"materialized {slug} directly from its plan's tasks.md — "
                        "no decompose session was needed",
                kind="materialization_proposed", target=slug)
            return "proposed"
        sid = getattr(rec, "id", None)
        await self._emit("info", f"decomposing the merged plan for {slug} (session {sid})",
                         kind="materialization_proposed", target=slug, session_id=sid)
        return "proposed"

    async def _enrich(self, artifacts: list[dict]) -> None:
        """Fill pr_number/pr_url once the artifact session's PR exists, and
        commit_sha once it merges. Owns enrichment for ALL kinds (incl. intent)
        so there is exactly one writer (constitution VI). A row with a known PR
        but no session (recorded by hand) is looked up by that PR (#3108)."""
        for art in artifacts:
            if not (art.get("session_id") or art.get("pr_number")) or art.get("commit_sha"):
                continue
            info = await self._pr_lookup(art)
            if info is None:
                continue
            if art.get("pr_number") is None and info.get("number") is not None:
                await self._update_artifact(art["id"], pr_number=info["number"],
                                            pr_url=info.get("url"))
            elif info.get("state") == "merged" and info.get("sha"):
                await self._update_artifact(art["id"], commit_sha=info["sha"])

    async def _emit_proposed(self, slug: str, kind: str, rec: Any) -> None:
        await self._emit("info", f"proposed {kind} for {slug}", kind="proposed",
                         target=slug, session_id=getattr(rec, "id", None))

    async def _emit(self, level: str, summary: str, **kw: Any) -> None:
        try:
            await self._ctx.emit(level, summary, **kw)
        except Exception:  # best-effort — the feed must not break the loop
            log.debug("sdlc_synthesizer.emit_failed", exc_info=True)
