"""PM Sync — maintains the WorkItem mirror + Feature index (spec §4).

Same two-object mold as SdlcIntake: ``PmSync`` is the Automation contract
surface; ``PmSyncLoop`` is the supervised control loop with every I/O seam
injected. Sync rules: backfill is resumable (cursor saved per page), the
incremental watermark advances ONLY after a fully successful pass, and one
repo's failure never stalls the others.
"""
from __future__ import annotations

from .context import observation_failed, publish_observation

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from server.github.host_failures import log_gh_failure as _log_gh_failure
from server.obs.context import log_event
from server.obs.logdedupe import LogThrottle, log_event_throttled
from server.pm.feature_index import (
    FeatureDocsRead, FeatureIndexPlan, FeatureRowView, plan_feature_index)
from server.pm.evidence import PathResolution
from server.pm.featuredoc import FeatureDoc, FeatureDocError, NotAFeatureDoc, parse_feature_doc
from server.pm.artifactdoc import ArtifactDocError, parse_artifact_doc
from server.pm.artifact_sync_seams import ArtifactFrontmatterResult
from server.pm.gh_projects import (
    GhProjectItemView, GhProjectView, IssueRelView,
    build_issue_relations_query, build_owner_projects_query,
    build_project_fields_query, build_project_items_query,
    parse_issue_relations, parse_project_fields, parse_project_items,
    parse_viewer_projects, project_node_missing)
from server.pm.github_sync import (
    WorkItemView, build_issues_query, build_prs_query, canonical_repo_name, parse_page)
from server.pm.map_changes import MAP_CHANGES_STATUS_OPEN, Pointer
from server.pm.milestone_index import LadderRowsView, LadderSyncPlan, plan_ladder_sync
from server.pm.mirror_store import ProductSyncView
from server.pm.persona_index import PersonaIndexPlan, PersonaRowView, plan_persona_index
from server.pm.personadoc import NotAPersonaDoc, PersonaDoc, PersonaDocError, parse_persona_doc
from server.sdlc.constitution_status import classify_document

from .base import AutomationStatus, ConfigField
from .engine_policy import EnginePolicy

log = logging.getLogger(__name__)

#: gh's message when a registered repo no longer exists on GitHub (#3412).
_REPO_GONE_MARKER = "Could not resolve to a Repository"


def log_gh_failure(*args: Any, **kwargs: Any) -> None:
    """``host_failures.log_gh_failure`` with GitHub-edge 5xx demoted to INFO:
    the Projects v2 queries are heavy and 504 on GitHub's side (#3018) — the
    sync retries next tick and the observation stays marked degraded."""
    _log_gh_failure(*args, demote_edge_failures=True, **kwargs)

# NOTE on the two feature-doc log throttles (``_bad_doc_log`` /
# ``_skipped_docs_log``, built per loop in ``__init__``): a doc that cannot be
# parsed cannot be parsed on the NEXT pass either, so these warnings were one
# record per doc per tick for as long as the doc stood — 254 records in a day
# for one file (#1635), one auto-error issue per distinct path (#1874, #1903)
# and one more for the aggregate (#1902). Worse, closing such an issue while the
# doc is still broken re-files it as a "regression" of itself: #1874 carries
# #1569's fingerprint AND its first-seen timestamp. The keys are the failure's
# identity, never the tick, so a doc that is fixed or newly broken reports
# immediately and a standing one keeps the six-hourly "still broken" heartbeat
# ``LogThrottle`` is designed around.

NowUtc = Callable[[], datetime]

# Bound one tick's backfill work so a huge history spreads across ticks
# (the saved cursor makes each continuation cheap).
_MAX_PAGES_PER_TICK = 20

# The board-items and issue-relations reads have no saved cursor, and their saves
# PRUNE what they did not see (board rows deleted, dep edges deactivated), so each must
# read EVERYTHING or save nothing. Bound them only as a runaway guard: a ProjectV2
# holds at most 50,000 items, i.e. 500 pages of 100 (#988 — the backfill's 20-page
# bound above silently cut KinDash's 2,119-item board at 2,000).
_MAX_FULL_READ_PAGES = 500

# The Projects v2 + relations pass is far pricier than the work-item mirror
# (~high-hundreds of GraphQL points/hr if run every tick), so it is gated behind
# its own interval (issue #973). A persistently failing owner is backed off this
# long before it is retried, so a missing-credential owner is probed ~4×/hr, not
# every tick — and its warning is emitted once per failure onset, not repeated.
_OWNER_ERROR_BACKOFF = timedelta(minutes=15)


@dataclass(frozen=True)
class RepoSyncView:
    project_id: str
    project_slug: str
    repo: str
    is_primary: bool
    backfill_done: bool
    backfill_phase: str          # "issues" | "prs"
    backfill_cursor: str | None
    watermark: datetime | None   # aware UTC
    last_synced_at: datetime | None
    sync_requested_at: datetime | None


class PmSync:
    id = "pm-sync"
    name = "PM Sync"
    work_class = "maintenance"
    description = (
        "Mirrors onboarded projects' GitHub issues/PRs into the work-item index "
        "and refreshes the feature index from merged docs. Read-only toward "
        "GitHub; the mirror is disposable, GitHub stays the truth.")
    modes: tuple[str, ...] = ("off", "on")
    # Audited engine ceiling (Phase 7, Task 7.1). This origin has no Codex
    # acceptance evidence, so it launches Claude only. Widening it is a
    # reviewable one-line change gated on its acceptance suite passing.
    engine_policy: EnginePolicy = EnginePolicy.CLAUDE_ONLY
    config_schema = [
        ConfigField("min_sync_interval_s", "Min sync interval (s)", "int", 300,
                    help="A repo is re-synced no more often than this unless "
                         "sync-now is requested.", essential=True),
        ConfigField("projects_sync_interval_s", "Projects v2 sync interval (s)",
                    "int", 300,
                    help="The Projects v2 + issue-relations mirror pass runs no "
                         "more often than this (it is far pricier than the "
                         "work-item mirror); a sync-now request bypasses it."),
    ]

    def status(self, ctx: Any) -> AutomationStatus:
        counts = getattr(ctx, "pm_sync_counts", None) if ctx else None
        if not counts:
            return AutomationStatus(text="idle", level="idle")
        text = (f"{counts.get('synced', 0)} synced · "
                f"{counts.get('backfilling', 0)} backfilling · "
                f"{counts.get('gh_projects', 0)} projects · "
                f"{counts.get('errors', 0)} errors")
        level = "error" if counts.get("errors") else (
            "active" if counts.get("backfilling") else "idle")
        return AutomationStatus(text=text, level=level, counts=counts)

    async def on_state_change(self, *, enabled: bool, mode: str | None,
                              config: dict, ctx: Any) -> None:
        return None


ReadConfig = Callable[[], Awaitable[tuple[str, dict]]]
ListRepos = Callable[[], Awaitable[list[RepoSyncView]]]
Fetch = Callable[[str], Awaitable[dict]]
UpsertItems = Callable[[list[WorkItemView]], Awaitable[None]]
SaveSyncState = Callable[..., Awaitable[None]]
# Signature is really (repo, ref=None) -> FeatureDocsRead; ``...`` because a
# fixed-arity Callable can't express the optional second positional arg that
# the branch read (R8b-4) needs while the default-branch read omits it.
ReadFeatureDocs = Callable[..., Awaitable[FeatureDocsRead]]
ListFeatureRows = Callable[[str], Awaitable[list[FeatureRowView]]]
ApplyFeaturePlan = Callable[[str, FeatureIndexPlan], Awaitable[None]]
ListPersonaRows = Callable[[str], Awaitable[list[PersonaRowView]]]
ApplyPersonaPlan = Callable[[str, PersonaIndexPlan], Awaitable[None]]
# Persist this pass's (path, error) pairs for docs that could not be parsed
# (issue #2166) onto the project row. None ⇒ no-op — every pre-existing
# PmSyncLoop caller keeps today's behaviour (feed event + log only).
SaveUnindexedDocs = Callable[[str, list[tuple[str, str]]], Awaitable[None]]
# Resolve cited evidence paths against the default-branch tree (#2162):
# (repo, sha, paths, timed) -> {path: PathResolution}. ``timed`` names the
# paths whose last-commit time a health check needs (specs + the docs
# themselves). None ⇒ evidence is indexed unresolved (missing=None).
ResolveEvidencePaths = Callable[
    [str, str, list[str], set[str]], Awaitable[dict[str, PathResolution]]]
# Read `.specify/memory/constitution.md` off the primary repo's default branch
# (issue #2165). None ⇒ text could not be read (missing file or clone/read
# failure — the caller distinguishes the two, see _governance_check).
ReadConstitution = Callable[..., Awaitable[str | None]]
# Persist this pass's classify_document() status onto the project row. None ⇒
# no governance pass — every pre-existing PmSyncLoop caller keeps today's
# behaviour (no constitution check at all).
SaveConstitutionStatus = Callable[[str, str | None], Awaitable[None]]
# Release milestones: read docs/product/milestones.yaml off the primary repo's
# default branch -> (text, head sha); text None ⇒ the file is absent at that
# commit, any other failure raises. Load/apply are the DB halves of
# server/pm/milestone_index.py's planner. Any None ⇒ no milestones pass.
ReadMilestones = Callable[[str], Awaitable[tuple[str | None, str]]]
LoadLadderRows = Callable[[str], Awaitable[LadderRowsView]]
ApplyLadderPlan = Callable[[str, LadderSyncPlan], Awaitable[None]]
# The product's open map-changes pointer, if any (R8b-4/5). None ⇒ no branch
# read — every pre-existing PmSyncLoop caller keeps today's default-branch-only
# behaviour.
ReadMapChanges = Callable[[str], Awaitable[Pointer | None]]
# Move that pointer through its PR's lifecycle (R8b-6): one PR read per open
# pointer per incremental pass. None ⇒ no lifecycle pass.
RefreshMapChanges = Callable[[str], Awaitable[object]]

# --- Projects v2 + relations mirror seams (003 Phase A) ---------------------
# All default to None so the mirror pass is a no-op unless the orchestrator
# wires them — keeping every pre-existing PmSyncLoop test green unchanged.
ListProducts = Callable[[], Awaitable[list[ProductSyncView]]]
# Owner-aware project fetch (args: owner, query). Rooted at ``user(login:)`` and
# authenticated with the owner's GitHub App installation token so it can read
# Projects v2, which the ambient ``gh`` credential lacks scope for (Phase 0).
FetchGhProjects = Callable[[str, str], Awaitable[dict]]
SaveGhProject = Callable[[str, GhProjectView], Awaitable[str]]  # -> gh_project db id
SaveProjectFields = Callable[[str, dict], Awaitable[None]]
SaveProjectItems = Callable[[str, list[GhProjectItemView]], Awaitable[list | None]]
SaveRelations = Callable[[str, list[IssueRelView]], Awaitable[None]]
# Rewrite every mirror key from a stored alias to GitHub's canonical
# ``nameWithOwner`` (args: old, new) and return per-table counts (issue #999).
RenameRepo = Callable[[str, str], Awaitable[dict]]
# Adopt every open, board-linked epic with no Initiative yet as one at
# stage=build (arg: project_id) -> the refs ("repo#number") adopted (#991).
AdoptEpics = Callable[[str], Awaitable[list[str]]]

# --- artifact frontmatter contract (issue #2161) -----------------------------
# Every committed docs/sdlc/<slug>/<kind>.md for one project's initiatives in
# one repo (args: project_id, repo).
ListCommittedArtifacts = Callable[[str, str], Awaitable[list]]
# Read one committed artifact's text off the primary repo's default branch
# (repo, path) -> text, or None on a read failure (best-effort, same posture
# as ReadConstitution — a transient git error must not poison the DB).
ReadArtifactDoc = Callable[..., Awaitable[str | None]]
# Persist a batch of ArtifactFrontmatterResult (project_id, results) -> None.
ApplyArtifactFrontmatter = Callable[[str, list], Awaitable[None]]


class PmSyncLoop:
    """One ``tick()`` syncs every due repo: backfill pages (resumable) or an
    incremental pass, then the feature index for the project's primary repo."""

    def __init__(
        self,
        ctx: Any,
        *,
        read_config: ReadConfig,
        list_repos: ListRepos,
        fetch: Fetch,
        upsert_items: UpsertItems,
        save_sync_state: SaveSyncState,
        read_feature_docs: ReadFeatureDocs,
        list_feature_rows: ListFeatureRows,
        apply_feature_plan: ApplyFeaturePlan,
        now_utc: NowUtc,
        save_unindexed_docs: SaveUnindexedDocs | None = None,
        read_constitution: ReadConstitution | None = None,
        save_constitution_status: SaveConstitutionStatus | None = None,
        read_map_changes: ReadMapChanges | None = None,
        refresh_map_changes: RefreshMapChanges | None = None,
        list_products: ListProducts | None = None,
        fetch_gh_projects: FetchGhProjects | None = None,
        save_gh_project: SaveGhProject | None = None,
        save_project_fields: SaveProjectFields | None = None,
        save_project_items: SaveProjectItems | None = None,
        save_relations: SaveRelations | None = None,
        rename_repo: RenameRepo | None = None,
        adopt_epics: AdoptEpics | None = None,
        resolve_evidence_paths: ResolveEvidencePaths | None = None,
        list_committed_artifacts: ListCommittedArtifacts | None = None,
        read_artifact_doc: ReadArtifactDoc | None = None,
        apply_artifact_frontmatter: ApplyArtifactFrontmatter | None = None,
        read_persona_docs: ReadFeatureDocs | None = None,
        list_persona_rows: ListPersonaRows | None = None,
        apply_persona_plan: ApplyPersonaPlan | None = None,
        read_milestones: ReadMilestones | None = None,
        load_ladder_rows: LoadLadderRows | None = None,
        apply_ladder_plan: ApplyLadderPlan | None = None,
    ) -> None:
        self._ctx = ctx
        self._read_config = read_config
        self._list_repos = list_repos
        self._fetch = fetch
        self._upsert_items = upsert_items
        self._save_sync_state = save_sync_state
        self._read_feature_docs = read_feature_docs
        self._list_feature_rows = list_feature_rows
        self._apply_feature_plan = apply_feature_plan
        self._now_utc = now_utc
        self._save_unindexed_docs = save_unindexed_docs
        self._resolve_evidence_paths = resolve_evidence_paths
        # None ⇒ no persona pass — personas are default-branch-only, unlike
        # the feature index's map-changes-branch/evidence machinery (#2164).
        self._read_persona_docs = read_persona_docs
        self._list_persona_rows = list_persona_rows
        self._apply_persona_plan = apply_persona_plan
        self._bad_persona_doc_log = LogThrottle()
        # None ⇒ no governance status pass (issue #2165) — pm_sync predates this
        # check and every test that doesn't care about it should keep working.
        self._read_constitution = read_constitution
        self._save_constitution_status = save_constitution_status
        # None (any of the three) ⇒ no release-milestones pass.
        self._read_milestones = read_milestones
        self._load_ladder_rows = load_ladder_rows
        self._apply_ladder_plan = apply_ladder_plan
        # None ⇒ the feature index only ever reads the default branch (R8b-4).
        self._read_map_changes = read_map_changes
        # None ⇒ no PR-lifecycle pass over the open pointer (R8b-6).
        self._refresh_map_changes = refresh_map_changes
        # Projects v2 + relations mirror seams (003 Phase A); None ⇒ skip pass.
        self._list_products = list_products
        self._fetch_gh_projects = fetch_gh_projects
        self._save_gh_project = save_gh_project
        self._save_project_fields = save_project_fields
        self._save_project_items = save_project_items
        self._save_relations = save_relations
        # None ⇒ the payload's canonical name is informational only (issue #999).
        self._rename_repo = rename_repo
        # None ⇒ epic adoption is skipped (issue #991).
        self._adopt_epics = adopt_epics
        # None (any of the three) ⇒ no artifact-frontmatter pass (issue #2161)
        # — every pre-existing PmSyncLoop caller keeps today's behaviour.
        self._list_committed_artifacts = list_committed_artifacts
        self._read_artifact_doc = read_artifact_doc
        self._apply_artifact_frontmatter = apply_artifact_frontmatter
        self._bad_artifact_doc_log = LogThrottle()
        # Projects v2 pass gating (issue #973). In-memory on the long-lived loop:
        # ``_projects_next_run`` is the earliest UTC time the pass may run again;
        # ``_last_gh_projects`` keeps the status count steady across skipped ticks;
        # ``_owner_next_retry`` / ``_owner_failing`` back off + dedup per-owner
        # discovery failures so a missing-credential owner doesn't warn every tick.
        self._projects_next_run: datetime | None = None
        self._last_gh_projects: int = 0
        # Feature-doc parse failures repeat every tick for as long as the doc
        # stands; see the module note above ``_bad_doc_log``'s rationale. One
        # throttle per record family, on the loop rather than the module, so a
        # fresh loop (and every test) starts with a clean window.
        self._bad_doc_log = LogThrottle()
        self._skipped_docs_log = LogThrottle()
        self._repo_observation_degraded = False
        self._projects_observation_degraded = False
        self._owner_next_retry: dict[str, datetime] = {}
        self._owner_failing: set[str] = set()

    async def tick(self) -> None:
        """One control-loop iteration. Best-effort: swallows exceptions so a
        transient failure never crashes the supervising driver."""
        try:
            await self._run()
        except Exception:  # pragma: no cover — belt+braces, mirrors the mold
            observation_failed(self._ctx)
            log.warning("pm_sync.tick_error", exc_info=True)

    async def _run(self) -> None:
        mode, config = await self._read_config()
        if mode == "off":
            return
        self._observation_degraded = False
        interval = timedelta(seconds=int(config.get("min_sync_interval_s", 300)))
        now = self._now_utc()
        synced = backfilling = errors = 0
        force_projects = False
        repos = await self._list_repos()
        refreshed = False
        projects_next_run = self._projects_next_run
        for view in repos:
            if view.sync_requested_at is not None:
                force_projects = True  # a sync-now request bypasses the gate below
            due = (view.sync_requested_at is not None
                   or view.last_synced_at is None
                   or now - view.last_synced_at >= interval
                   or not view.backfill_done)
            if not due:
                continue
            refreshed = True
            try:
                if view.backfill_done:
                    await self._incremental(view, now)
                    synced += 1
                else:
                    done = await self._backfill(view, now)
                    if done:
                        synced += 1
                    else:
                        backfilling += 1
            except Exception as exc:
                self._observation_degraded = True
                errors += 1
                await self._ctx.emit(
                    "warn", f"sync failed for {view.repo}",
                    kind="sync_error", target=view.repo)
                # A host condition (offline, rate-limited, no credential) hits
                # every repo's fetch in the same tick, so route it through
                # log_gh_failure to collapse into the one host record instead
                # of minting a per-repo auto-error issue — the same fan-out
                # host_failures.py documents for ci_issues/deployments/pr_poller
                # on this exact incident (#1917-#1921, 2026-09-17). Anything
                # else keeps reporting at WARNING with repo= exactly as before.
                if _REPO_GONE_MARKER in str(exc):
                    # The repo was deleted (or renamed away) on GitHub but is
                    # still registered: an owner data fix (re-point or retire,
                    # #3410), not a code fault — the sync_error event above is
                    # the operator signal, so don't auto-file it per tick (#3412).
                    log.info("pm_sync.repo_not_found repo=%s", view.repo)
                    continue
                log_gh_failure(log, str(exc), "pm_sync.repo_error repo=%s",
                                view.repo, exc_info=True)
        if refreshed:
            self._repo_observation_degraded = self._observation_degraded
        else:
            previous = getattr(self._ctx, "pm_sync_counts", None) or {}
            synced = previous.get("synced", 0)
            backfilling = previous.get("backfilling", 0)
            errors = previous.get("errors", 0)
        gh_projects = await self._sync_projects_v2(now, config, force_projects)
        if refreshed or self._projects_next_run != projects_next_run:
            self._stash(synced, backfilling, errors, gh_projects)

    async def _sync_projects_v2(self, now: datetime, config: dict,
                                force: bool) -> int:
        """Best-effort Projects v2 + issue-relations mirror pass.

        Discovery is owner-aware: under the GitHub App installation token
        ``viewer`` resolves to the App bot, and ``user(login: owner)`` 404s on
        an Organization owner, so we root the query at
        ``repositoryOwner(login: owner)`` (resolves both Users and
        Organizations) and iterate the DISTINCT owners of the products'
        repos, deduping discovered projects by node_id across owners. All
        project-scoped fetches ride the owner-aware ``fetch_gh_projects`` seam
        (App token, has ``read:project``); relations are repo-scoped and keep
        using the plain ``fetch`` seam (ambient credential has repo scope).

        Returns the count of products linked to a GhProject this tick. A missing
        ``list_products`` seam (or any other mirror seam) makes this a no-op — the
        seams default to None so pre-existing loops skip the pass entirely.
        Per-product failures are isolated and emitted like per-repo errors."""
        if not (self._list_products and self._fetch_gh_projects
                and self._save_gh_project and self._save_project_fields
                and self._save_project_items and self._save_relations):
            return 0
        # Interval short-circuit (issue #973): skip the whole pass — discovery,
        # project mirror AND relations — until the interval elapses, unless a
        # sync-now request forces it. Return the last count so status holds steady.
        if not force and self._projects_next_run is not None \
                and now < self._projects_next_run:
            return self._last_gh_projects
        interval = timedelta(
            seconds=int(config.get("projects_sync_interval_s", 300)))
        self._projects_next_run = now + interval
        # Preserve a failed project refresh until this pass actually completes.
        self._projects_observation_degraded = True
        projects_degraded = False
        products = await self._list_products()
        owners = {r.split("/", 1)[0] for p in products for r in p.repos
                  if "/" in r}
        discovered: dict[str, GhProjectView] = {}  # node_id -> view (deduped)
        for owner in sorted(owners):
            # Per-owner failure backoff: a persistently failing owner is skipped
            # silently until its retry time, so it never re-warns every tick.
            retry_at = self._owner_next_retry.get(owner)
            if retry_at is not None and now < retry_at:
                continue
            try:
                cursor: str | None = None
                for _ in range(_MAX_PAGES_PER_TICK):
                    payload = await self._fetch_gh_projects(
                        owner, build_owner_projects_query(owner, cursor))
                    views, cursor, more = parse_viewer_projects(payload)
                    for view in views:
                        discovered.setdefault(view.node_id, view)
                    if not more:
                        break
                self._owner_next_retry.pop(owner, None)  # recovered
                self._owner_failing.discard(owner)
            except Exception as exc:
                projects_degraded = True
                self._owner_next_retry[owner] = now + _OWNER_ERROR_BACKOFF
                if owner not in self._owner_failing:  # warn on onset only (dedup)
                    self._owner_failing.add(owner)
                    await self._ctx.emit(
                        "warn", f"project discovery failed for {owner}",
                        kind="gh_projects_error", target=owner)
                log_gh_failure(
                    log, str(exc), "pm_sync.project_discovery_error owner=%s", owner, exc_info=True)
        by_title: dict[str, GhProjectView] = {
            v.title.lower(): v for v in discovered.values()}
        linked = 0
        for product in products:
            try:
                linked += await self._sync_one_product(product, by_title)
            except Exception as exc:
                projects_degraded = True
                await self._ctx.emit(
                    "warn", f"project sync failed for {product.project_id}",
                    kind="gh_projects_error", target=product.project_id)
                log_gh_failure(
                    log, str(exc), "pm_sync.project_error project=%s", product.project_id, exc_info=True)
        self._projects_observation_degraded = projects_degraded
        self._last_gh_projects = linked
        return linked

    async def _sync_one_product(
        self, product: ProductSyncView,
        by_title: dict[str, GhProjectView],
    ) -> int:
        """Sync one product's project (fields + items) and its repos' relations.
        Returns 1 if the product is linked to a GhProject, else 0."""
        assert self._fetch_gh_projects and self._save_gh_project
        assert self._save_project_fields and self._save_project_items
        assert self._save_relations
        view = (by_title.get((product.slug or "").lower())
                or by_title.get((product.name or "").lower()))
        gh_db_id = product.gh_project_db_id
        node_id = product.gh_node_id
        if view is not None:
            gh_db_id = await self._save_gh_project(product.project_id, view)
            node_id = view.node_id
        linked = 1 if (gh_db_id and node_id) else 0
        if gh_db_id and node_id:
            owner = _owner_of(product)
            fields = await self._fetch_gh_projects(
                owner, build_project_fields_query(node_id))
            # Board DELETED on GitHub (node(id:) → null) vs. merely empty: a
            # deletion must NOT prune the mirror silently (spec §10, issue #973).
            # Halt the board mirror loudly (needs human) and leave the rows intact
            # so a human can decide; relations below are board-independent.
            if project_node_missing(fields):
                await self._emit_board_deleted(product, node_id)
                linked = 0
            else:
                await self._save_project_fields(
                    gh_db_id, parse_project_fields(fields))
                items: list[GhProjectItemView] = []
                cursor: str | None = None
                deleted = False
                more = True
                for _ in range(_MAX_FULL_READ_PAGES):
                    payload = await self._fetch_gh_projects(
                        owner, build_project_items_query(node_id, cursor))
                    if project_node_missing(payload):  # deleted mid-tick
                        deleted = True
                        break
                    page, cursor, more = parse_project_items(payload)
                    items.extend(page)
                    if not more:
                        break
                if deleted:
                    await self._emit_board_deleted(product, node_id)
                    linked = 0
                elif more:
                    # Cut off by the runaway guard: an incomplete board. Saving it
                    # would prune the unread rows and stamp the mirror fresh.
                    log.warning("pm_sync.board_truncated product=%s items=%d",
                                product.slug, len(items))
                    await self._ctx.emit(
                        "error",
                        f"board for {product.slug} has more than {len(items)} items; "
                        "mirror left unchanged",
                        kind="gh_project_truncated", target=product.project_id)
                else:
                    # Tolerate a None return: every pre-existing canned test seam
                    # returns None, and only the real mirror_store.upsert_project_items
                    # returns a HumanEdit list (echo suppression, issue #973 follow-on).
                    edits = await self._save_project_items(gh_db_id, items) or []
                    for e in edits:
                        await self._ctx.emit(
                            "info",
                            f"GitHub edit on {e.ref}: {e.field} {e.old!r} -> {e.new!r}",
                            kind="gh_human_edit", target=e.ref)
        # Relations are repo-scoped (ambient credential): always run per repo,
        # independent of whether the project itself linked.
        for stored in product.repos:
            repo = stored
            rels: list[IssueRelView] = []
            cursor = None
            more = True
            for _ in range(_MAX_FULL_READ_PAGES):
                payload = await self._fetch(
                    build_issue_relations_query(repo, cursor))
                # Key the relations on GitHub's canonical name, renaming the
                # mirror if the stored repo is an alias (issue #999).
                repo = await self._canonicalize(repo, payload)
                page_r, cursor, more = parse_issue_relations(payload, repo)
                rels.extend(page_r)
                if not more:
                    break
            if more:
                log.warning("pm_sync.relations_truncated repo=%s issues=%d",
                            repo, len(rels))
                await self._ctx.emit(
                    "error",
                    f"{repo} has more than {len(rels)} open issues; relations left unchanged",
                    kind="gh_relations_truncated", target=repo)
                continue
            await self._save_relations(repo, rels)
        # Epic adoption (issue #991): only when the board itself is actually
        # linked. ``linked == 0`` also covers the board-deleted halt above — a
        # deliberate loud needs-human pause that preserves mirror rows, so
        # creating new Initiative rows here would contradict it.
        if linked == 1 and self._adopt_epics is not None:
            for ref in await self._adopt_epics(product.project_id):
                await self._ctx.emit(
                    "info", f"adopted GitHub epic {ref} as an Initiative (stage=build)",
                    kind="epic_adopted", target=ref)
        return linked

    async def _emit_board_deleted(self, product: ProductSyncView,
                                  node_id: str) -> None:
        """Loud needs-human halt for a board deleted on GitHub (spec §10). Emitted
        at ``error`` level so the automation status flips to ``error`` rather than
        silently pruning every mirrored item."""
        await self._ctx.emit(
            "error",
            f"Projects v2 board deleted on GitHub for {product.project_id} "
            f"(node {node_id}); mirror halted, items preserved — needs human.",
            kind="gh_project_deleted", target=product.project_id)
        log.error("pm_sync.project_board_deleted project=%s node=%s",
                  product.project_id, node_id)

    async def _canonicalize(self, repo: str, payload: dict) -> str:
        """The name GitHub uses for *repo*, renaming the mirror when it differs.

        ``repository(owner:, name:)`` resolves through renames and ignores case,
        so a stale ``ProjectRepo.repo`` keeps syncing — but keyed on the alias,
        while GitHub-sourced refs are canonical, so parents never link and native
        edges never resolve (issue #999). The canonical name is taken from the
        payload the loop already fetched (no extra call) and applied to the
        mirror through the ``rename_repo`` seam BEFORE any row from this payload
        is written, so the alias never widens. Returns *repo* unchanged when the
        payload carries no name or no seam is wired."""
        canonical = canonical_repo_name(payload)
        if not canonical or canonical == repo or self._rename_repo is None:
            return repo
        counts = await self._rename_repo(repo, canonical)
        log.info("pm_sync.repo_renamed old=%s new=%s counts=%s", repo, canonical, counts)
        await self._ctx.emit(
            "info", f"{repo} is {canonical} on GitHub — mirror re-keyed to the canonical name",
            kind="repo_renamed", target=canonical, detail=dict(counts or {}))
        return canonical

    async def _canonical_view(self, view: RepoSyncView, payload: dict) -> RepoSyncView:
        """*view* re-keyed to the canonical repo name (see ``_canonicalize``), so
        the sync-state save that follows lands on the renamed ``ProjectRepo`` row."""
        canonical = await self._canonicalize(view.repo, payload)
        return view if canonical == view.repo else replace(view, repo=canonical)

    async def _backfill(self, view: RepoSyncView, now: datetime) -> bool:
        """Resumable full-history import: issues first, then PRs. Saves the
        cursor after every page; returns True when both phases complete."""
        phase = view.backfill_phase or "issues"
        cursor = view.backfill_cursor
        # max_seen resets to None each tick intentionally: a backfill spanning
        # >_MAX_PAGES_PER_TICK ticks derives its final watermark from only the
        # last tick's pages.  This is safe — any under-set watermark is
        # self-healing: the first incremental pass idempotently re-fetches the
        # missed window.  Do NOT accumulate across ticks (would require
        # persisting an intermediate watermark, adding complexity for no gain).
        max_seen: datetime | None = None
        for _ in range(_MAX_PAGES_PER_TICK):
            if phase == "issues":
                payload = await self._fetch(build_issues_query(view.repo, cursor, None))
                view = await self._canonical_view(view, payload)
                items, cursor, more = parse_page(payload, view.repo, "issue")
            else:
                payload = await self._fetch(build_prs_query(view.repo, cursor))
                view = await self._canonical_view(view, payload)
                items, cursor, more = parse_page(payload, view.repo, "pr")
            if items:
                await self._upsert_items(items)
                for item in items:
                    if item.gh_updated_at and (max_seen is None or item.gh_updated_at > max_seen):
                        max_seen = item.gh_updated_at
            if not more:
                if phase == "issues":
                    phase, cursor = "prs", None
                    await self._save_sync_state(
                        view, backfill_phase=phase, backfill_cursor=None)
                    continue
                # Both phases exhausted — backfill complete.
                await self._save_sync_state(
                    view, backfill_done=True, backfill_cursor=None,
                    backfill_phase="prs", watermark=max_seen or now,
                    last_synced_at=now, sync_requested_at=None)
                await self._persona_index(view)
                await self._feature_index(view)
                await self._governance_check(view)
                await self._milestones_pass(view)
                await self._artifact_frontmatter_sync(view)
                await self._ctx.emit("info", f"backfill complete for {view.repo}",
                                     kind="backfill_done", target=view.repo)
                return True
            await self._save_sync_state(
                view, backfill_phase=phase, backfill_cursor=cursor)
        return False  # page budget exhausted; cursor saved, continues next tick

    async def _incremental(self, view: RepoSyncView, now: datetime) -> None:
        """One incremental pass. State is saved ONCE, after full success —
        a failure mid-pass leaves the watermark untouched (at-least-once)."""
        max_seen = view.watermark
        since = view.watermark.isoformat() if view.watermark else None
        cursor: str | None = None
        while True:  # issues: server-side `since` filter does the bounding
            payload = await self._fetch(build_issues_query(view.repo, cursor, since))
            view = await self._canonical_view(view, payload)
            items, cursor, more = parse_page(payload, view.repo, "issue")
            if items:
                await self._upsert_items(items)
                for item in items:
                    if item.gh_updated_at and (max_seen is None or item.gh_updated_at > max_seen):
                        max_seen = item.gh_updated_at
            if not more:
                break
        cursor = None
        while True:  # PRs: newest-first, stop once nodes fall behind the watermark
            payload = await self._fetch(build_prs_query(view.repo, cursor))
            view = await self._canonical_view(view, payload)
            items, cursor, more = parse_page(payload, view.repo, "pr")
            fresh = [i for i in items
                     if view.watermark is None
                     or (i.gh_updated_at and i.gh_updated_at > view.watermark)]
            if fresh:
                await self._upsert_items(fresh)
                for item in fresh:
                    if item.gh_updated_at and (max_seen is None or item.gh_updated_at > max_seen):
                        max_seen = item.gh_updated_at
            if not more or len(fresh) < len(items):
                break
        # Lifecycle BEFORE the index: the pointer's status is what decides
        # whether the index reads the branch at all, so a PR that merged or
        # closed since the last tick must be moved out of ``open`` first —
        # otherwise this pass indexes its docs as still-proposed (and reads a
        # branch abandon has just deleted) for one whole tick.
        await self._map_changes_lifecycle(view)
        await self._persona_index(view)
        await self._feature_index(view)
        await self._governance_check(view)
        await self._milestones_pass(view)
        await self._artifact_frontmatter_sync(view)
        await self._save_sync_state(
            view, watermark=max_seen or now, last_synced_at=now,
            sync_requested_at=None)

    async def _map_changes_lifecycle(self, view: RepoSyncView) -> None:
        """Move the product's open map-changes PR through its lifecycle (R8b-6).

        Once per incremental pass over the product's PRIMARY repo — the pointer
        is per product and its branch lives in that repo. Best-effort: GitHub
        being down must never stall the work-item mirror, so a failure warns and
        the pass completes (the next tick retries)."""
        if not view.is_primary or self._refresh_map_changes is None:
            return
        try:
            await self._refresh_map_changes(view.project_id)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.map_changes_refresh_failed repo=%s", view.repo, exc_info=True)
            await self._ctx.emit(
                "warn", f"map-changes PR refresh failed for {view.repo}",
                kind="map_changes_refresh_error", target=view.repo)

    async def _persona_index(self, view: RepoSyncView) -> None:
        """Personas run BEFORE the feature index (called first in tick() below)
        so a capability doc citing a persona added the same tick still links —
        apply_feature_plan resolves `personas:` slugs against live Persona rows
        at apply time (#2164)."""
        if (not view.is_primary or self._read_persona_docs is None
                or self._list_persona_rows is None or self._apply_persona_plan is None):
            return
        try:
            read = await self._read_persona_docs(view.repo)
        except Exception:
            self._observation_degraded = True
            log.warning("pm_sync.persona_read_failed repo=%s — skipping reindex",
                        view.repo, exc_info=True)
            return
        docs: list[tuple[str, PersonaDoc]] = []
        for path, text in read.docs:
            try:
                docs.append((path, parse_persona_doc(text, path=path)))
            except NotAPersonaDoc:
                # Deliberately not a persona doc (e.g. a directory README) —
                # expected filtering, not a failure worth warning about (#2478).
                continue
            except PersonaDocError as e:
                log_event_throttled(log, self._bad_persona_doc_log, f"{view.repo}\0{path}\0{e}",
                                    logging.WARNING, "pm_sync.bad_persona_doc",
                                    exc_info=True, repo=view.repo, path=path)
        rows = await self._list_persona_rows(view.project_id)
        plan = plan_persona_index(rows, docs)
        await self._apply_persona_plan(view.project_id, plan)

    async def _feature_index(self, view: RepoSyncView) -> None:
        if not view.is_primary:
            return
        # The read is atomic-or-raise: a partial/untrustworthy read raises rather
        # than returning a subset. Skip the reindex on failure — running the plan
        # over an incomplete doc set would ORPHAN the docs the read missed (the
        # dogfood bug). Best-effort and decoupled from work-item sync: a failed
        # read never propagates out to abort the surrounding incremental pass.
        try:
            main = await self._read_feature_docs(view.repo)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.feature_read_failed repo=%s — skipping reindex", view.repo, exc_info=True)
            await self._ctx.emit(
                "warn", f"feature-doc read failed for {view.repo}; reindex skipped",
                kind="feature_read_error", target=view.repo)
            return

        docs_by_slug: dict[str, tuple[str, FeatureDoc]] = {}
        # Default-branch text per slug, so the branch pass below can tell an
        # edited doc from one the branch merely inherited (see R8b-4 there).
        main_text_by_slug: dict[str, str] = {}
        skipped: list[str] = []
        # Structured twin of `skipped` (issue #2166): persisted onto the
        # project row so roadmap_health can surface it, whereas `skipped`
        # stays the human-readable "path: reason" line the feed event prints.
        skipped_pairs: list[tuple[str, str]] = []
        for path, text in main.docs:
            try:
                doc = parse_feature_doc(text, path=path)
            except NotAFeatureDoc:
                # Deliberately not a feature doc (e.g. a directory README) —
                # expected filtering, not a failure worth reporting (#2478).
                continue
            except FeatureDocError as e:
                # repo and path are names, so a plain message would give every
                # broken doc its own fingerprint and its own filed issue — the
                # #1874/#1635 fan-out. Keyed on the event, they are one.
                log_event_throttled(log, self._bad_doc_log, f"{view.repo}\0{path}\0{e}",
                                    logging.WARNING, "pm_sync.bad_feature_doc",
                                    exc_info=True, repo=view.repo, path=path)
                skipped.append(f"{path}: {e}")
                skipped_pairs.append((path, str(e)))
                continue  # one bad doc never poisons the index (spec §4)
            docs_by_slug[doc.slug] = (path, doc)
            main_text_by_slug[doc.slug] = text

        # Branch head, merged over the default branch BY SLUG (R8b-4 as
        # amended): a doc that is NEW on the map-changes branch, or CHANGED
        # there, overrides the default-branch doc of the same slug and is
        # "proposed" until the PR merges.
        #
        # A branch inherits every default-branch doc, so the branch read returns
        # all of them — stamping the whole set "proposed" would null
        # ``commit_sha`` product-wide and hand every untouched capability this
        # PR's number, at which point abandoning the PR deletes the entire
        # capability index (``cleanup_after_abandon`` matches
        # ``pr_number == N AND commit_sha IS NULL``). An unchanged inherited doc
        # is therefore skipped outright: it keeps its default-branch
        # ``commit_sha`` and gets no PR fields.
        #
        # Best-effort — unlike the default-branch read above, a failure here must
        # never poison the default-branch plan; it only means the branch's
        # proposals are missing from this pass.
        proposed: dict[str, tuple[int | None, str | None]] = {}
        if self._read_map_changes is not None:
            try:
                pointer = await self._read_map_changes(view.project_id)
                if pointer is not None and pointer.status == MAP_CHANGES_STATUS_OPEN and pointer.branch:
                    branch = await self._read_feature_docs(view.repo, pointer.branch)
                    for path, text in branch.docs:
                        try:
                            doc = parse_feature_doc(text, path=path)
                        except NotAFeatureDoc:
                            continue  # expected non-doc filtering (#2478)
                        except FeatureDocError as e:
                            skipped.append(f"{path}: {e}")
                            skipped_pairs.append((path, str(e)))
                            continue
                        if main_text_by_slug.get(doc.slug) == text:
                            continue  # inherited unchanged — not this PR's doing
                        docs_by_slug[doc.slug] = (path, doc)
                        proposed[doc.slug] = (pointer.pr_number, pointer.pr_url)
            except Exception as exc:
                self._observation_degraded = True
                log_gh_failure(
                    log, str(exc), "pm_sync.map_changes_read_failed repo=%s", view.repo, exc_info=True)
                await self._ctx.emit(
                    "warn", f"map-changes branch read failed for {view.repo}",
                    kind="map_changes_read_error", target=view.repo)

        if skipped:
            # The denominator is CAPABILITIES, not doc rows: a doc present on
            # both the default branch and the map-changes branch is one
            # capability read twice (R8b-4 merges them by slug), and counting
            # both would report "1 of 4" where three capabilities exist.
            total_read = len(docs_by_slug) + len(skipped)
            # A skipped doc is invisible everywhere else: the capability simply
            # never appears on the map, and the pm-triage drift branch keeps
            # re-proposing it because an unindexed capability cannot latch. The
            # read-failure path above already emits; parse failures did not, so
            # a repo could sit at zero indexed features indefinitely with the
            # only trace in the process log. Emit once per pass, not per doc —
            # and, since the same docs stay broken tick after tick, once per
            # throttle window rather than once per pass (#1902). The log record
            # and the feed event share one decision so the two surfaces cannot
            # disagree about whether this pass reported.
            key = f"{view.repo}\0" + "\0".join(sorted(skipped))
            if self._skipped_docs_log.should_log(key):
                # Structured for the same reason as bad_feature_doc above: the
                # counts normalize to <n> but the repo does not, so a plain
                # message files one issue per repo (#1902/#1903).
                log_event(log, logging.WARNING, "pm_sync.feature_docs_skipped",
                          repo=view.repo, skipped=len(skipped), of=total_read)
                await self._ctx.emit(
                    "warn",
                    f"{len(skipped)} of {total_read} feature docs in {view.repo} "
                    f"could not be parsed and are NOT on the map: "
                    + "; ".join(skipped[:5])
                    + ("; …" if len(skipped) > 5 else ""),
                    kind="feature_doc_skipped", target=view.repo)
            else:
                log_event(log, logging.DEBUG, "pm_sync.feature_docs_skipped",
                          repo=view.repo, skipped=len(skipped), of=total_read)
        if self._save_unindexed_docs is not None:
            # Unconditional — an empty list clears a previously-broken doc the
            # same pass it gets fixed, not just on the next tick's warning.
            await self._save_unindexed_docs(view.project_id, skipped_pairs)
        resolution = await self._resolve_evidence(view.repo, main.sha, docs_by_slug)
        rows = await self._list_feature_rows(view.project_id)
        plan = plan_feature_index(
            rows, list(docs_by_slug.values()), read_sha=main.sha, proposed=proposed,
            resolution=resolution)
        await self._apply_feature_plan(view.project_id, plan)

    async def _resolve_evidence(
        self, repo: str, sha: str, docs_by_slug: dict[str, tuple[str, FeatureDoc]],
    ) -> dict[str, PathResolution]:
        """Resolve every cited evidence path, and each doc's own path, against
        the default-branch tree at *sha* (#2162) — branch-proposed docs too:
        evidence names what is merged, not what a PR might add. Best-effort: a
        failure indexes the evidence unresolved, which the apply turns into
        "keep the last answer", so it never blanks health or stalls the pass."""
        if self._resolve_evidence_paths is None or not sha:
            return {}
        paths: dict[str, None] = {}
        timed: set[str] = set()
        for path, doc in docs_by_slug.values():
            paths.setdefault(path, None)
            timed.add(path)
            for ev in doc.evidence:
                paths.setdefault(ev.path, None)
                if ev.kind == "specs":
                    timed.add(ev.path)
        try:
            return await self._resolve_evidence_paths(repo, sha, list(paths), timed)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.evidence_resolve_failed repo=%s", repo, exc_info=True)
            return {}

    async def _governance_check(self, view: RepoSyncView) -> None:
        """Best-effort per-primary-repo constitution status (issue #2165): read
        `.specify/memory/constitution.md` off the default branch and store its
        classified status onto the project row so `roadmap_health` can surface a
        Needs-you item without re-reading the repo. A read failure must never
        stall the work-item mirror — it just skips this pass, leaving whatever
        status the last successful pass recorded in place."""
        if (not view.is_primary or self._read_constitution is None
                or self._save_constitution_status is None):
            return
        try:
            text = await self._read_constitution(view.repo)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.constitution_read_failed repo=%s", view.repo, exc_info=True)
            return
        await self._save_constitution_status(view.project_id, classify_document(text))

    async def _milestones_pass(self, view: RepoSyncView) -> None:
        """Best-effort per-primary-repo release-milestone ladder sync: read the
        definition file at the default-branch head, plan against the DB rows
        (``plan_ladder_sync``) and apply. Same failure posture as
        ``_governance_check``: a read, load or apply failure skips the pass and
        leaves the rows as the last successful pass wrote them."""
        if (not view.is_primary or self._read_milestones is None
                or self._load_ladder_rows is None or self._apply_ladder_plan is None):
            return
        try:
            text, sha = await self._read_milestones(view.repo)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.milestones_read_failed repo=%s", view.repo, exc_info=True)
            return
        # Load/plan/apply are best-effort too: a raise here (a bad row, a DB
        # hiccup) must not abort the rest of the repo's incremental pass.
        try:
            rows = await self._load_ladder_rows(view.project_id)
            plan = plan_ladder_sync(
                rows, text=text, sha=sha, primary_repo=view.repo, now=self._now_utc())
            await self._apply_ladder_plan(view.project_id, plan)
        except Exception as exc:
            self._observation_degraded = True
            log_gh_failure(
                log, str(exc), "pm_sync.milestones_apply_failed repo=%s", view.repo, exc_info=True)

    async def _artifact_frontmatter_sync(self, view: RepoSyncView) -> None:
        """Best-effort per-primary-repo pass (issue #2161): re-read every
        committed ``docs/sdlc/<slug>/<kind>.md`` and back-fill the initiative↔
        capability↔epic links the frontmatter states, so they are
        version-controlled rather than DB-only. One artifact's read failure
        or unparseable frontmatter is skipped, never poisoning the batch —
        the same "one bad doc" posture as ``_feature_index``, but per-artifact
        rather than atomic-or-raise, since each committed artifact is an
        independent file with its own git history."""
        if (not view.is_primary or self._list_committed_artifacts is None
                or self._read_artifact_doc is None or self._apply_artifact_frontmatter is None):
            return
        try:
            artifacts = await self._list_committed_artifacts(view.project_id, view.repo)
        except Exception:
            self._observation_degraded = True
            log.warning("pm_sync.artifact_list_failed project=%s", view.project_id, exc_info=True)
            return
        results: list[ArtifactFrontmatterResult] = []
        for art in artifacts:
            try:
                text = await self._read_artifact_doc(view.repo, art.repo_path)
            except Exception:
                self._observation_degraded = True
                log.warning("pm_sync.artifact_read_failed repo=%s path=%s",
                            view.repo, art.repo_path, exc_info=True)
                continue
            if text is None:
                continue  # unreadable this pass — leave the last known answer in place
            try:
                doc = parse_artifact_doc(text, slug=art.initiative_slug, kind=art.kind)
            except ArtifactDocError as e:
                log_event_throttled(
                    log, self._bad_artifact_doc_log, f"{view.repo}\0{art.repo_path}\0{e}",
                    logging.WARNING, "pm_sync.bad_artifact_doc",
                    repo=view.repo, path=art.repo_path)
                continue
            results.append(ArtifactFrontmatterResult(
                artifact_id=art.artifact_id, initiative_id=art.initiative_id,
                frontmatter_present=text.startswith("---"),
                epic=doc.epic, capabilities=doc.capabilities))
        if results:
            await self._apply_artifact_frontmatter(view.project_id, results)

    def _stash(self, synced: int, backfilling: int, errors: int,
               gh_projects: int = 0) -> None:
        publish_observation(self._ctx, "pm_sync_counts", {
            "synced": synced, "backfilling": backfilling, "errors": errors,
            "gh_projects": gh_projects},
                            degraded=bool(errors or self._owner_failing
                                          or self._repo_observation_degraded
                                          or self._projects_observation_degraded))


def _owner_of(product: ProductSyncView) -> str:
    """The owner login for a product's project fetches — the owner of its first
    ``owner/name`` repo. Products in this codebase are single-owner, so any repo
    yields the same owner; the first repo is the stable choice."""
    for repo in product.repos:
        if "/" in repo:
            return repo.split("/", 1)[0]
    return ""
