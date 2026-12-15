"""Pure helpers to query GitHub PRs by head branch and parse the response.

No I/O lives here — ``build_pr_query`` produces a GraphQL document and
``parse_pr_response`` maps a parsed response to PullRequestInfo, so both are
fully unit-testable without touching the network or the ``gh`` CLI.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from server.github.deploy_envs import classify_env
from server.pipeline.stage import derive_merged_stage, derive_open_stage

if TYPE_CHECKING:
    from server.pipeline.track import NodeStatus

# The label a repo puts on a PR whose merge a human owns (#3072). No ViberPit
# surface may arm auto-merge on it or tell a session to: cairnea/KinDash#19061
# (draft legal documents under owner review) was re-armed twice by a dispatched
# fix session and entered the merge queue unreviewed.
HUMAN_HOLD_LABEL = "hold:human"

# Refusal codes a REST merge / arm path returns (409) for a PR it must not touch
# (D-15). UNKNOWN: the live label read failed, so the hold state is unproven and the
# irreversible direction fails closed.
PR_HUMAN_HOLD = "PR_HUMAN_HOLD"
PR_HUMAN_HOLD_UNKNOWN = "PR_HUMAN_HOLD_UNKNOWN"


def has_human_hold(labels) -> bool:
    """True when *labels* (label names) carry ``HUMAN_HOLD_LABEL``. GitHub label
    names compare case-insensitively."""
    return any(str(n).strip().lower() == HUMAN_HOLD_LABEL for n in labels or ())


@dataclass(frozen=True)
class CheckDetail:
    name: str
    conclusion: str  # 'success' | 'failure' | 'pending' | 'neutral' | 'skipped' | ...
    # ISO-8601 timestamps from the CheckRun (None for a StatusContext or when the
    # App lacks checks:read). PR Doctor ages a never-finishing check off these.
    started_at: str | None = None
    completed_at: str | None = None
    # The Actions workflow run the CheckRun belongs to and that run's CURRENT attempt
    # (None for a StatusContext or a non-Actions check). A re-run keeps the run id, so
    # these tell a superseded red from a terminal one (``stage.superseded_failures``).
    run_id: int | None = None
    run_attempt: int | None = None

    def to_dict(self) -> dict:
        return {"name": self.name, "conclusion": self.conclusion,
                "started_at": self.started_at, "completed_at": self.completed_at,
                "run_id": self.run_id, "run_attempt": self.run_attempt}

    @classmethod
    def from_dict(cls, d: dict) -> "CheckDetail":
        return cls(name=d.get("name", ""), conclusion=d.get("conclusion", ""),
                   started_at=d.get("started_at"), completed_at=d.get("completed_at"),
                   run_id=d.get("run_id"), run_attempt=d.get("run_attempt"))


@dataclass(frozen=True)
class CheckRow:
    name: str
    workflow: str | None
    status: str        # GraphQL status passthrough: COMPLETED/IN_PROGRESS/QUEUED/PENDING/...
    conclusion: str    # normalised lowercase: success/failure/pending/neutral/skipped/...
    duration_seconds: int | None
    required: bool
    overdue: bool
    rem_low_seconds: int | None = None
    rem_nominal_seconds: int | None = None
    rem_high_seconds: int | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name, "workflow": self.workflow, "status": self.status,
            "conclusion": self.conclusion, "duration_seconds": self.duration_seconds,
            "required": self.required, "overdue": self.overdue,
            "rem_low_seconds": self.rem_low_seconds,
            "rem_nominal_seconds": self.rem_nominal_seconds,
            "rem_high_seconds": self.rem_high_seconds,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CheckRow":
        return cls(
            name=d.get("name", ""), workflow=d.get("workflow"),
            status=d.get("status", ""), conclusion=d.get("conclusion", ""),
            duration_seconds=d.get("duration_seconds"),
            required=bool(d.get("required", False)), overdue=bool(d.get("overdue", False)),
            rem_low_seconds=d.get("rem_low_seconds"),
            rem_nominal_seconds=d.get("rem_nominal_seconds"),
            rem_high_seconds=d.get("rem_high_seconds"),
        )


@dataclass(frozen=True)
class CheckGroup:
    kind: str  # "head" | "merge"
    checks: tuple[CheckRow, ...]
    total_seconds: int
    cost_usd: float | None
    eta_seconds: int | None = None

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "checks": [c.to_dict() for c in self.checks],
            "total_seconds": self.total_seconds,
            "cost_usd": self.cost_usd,
            "eta_seconds": self.eta_seconds,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CheckGroup":
        return cls(
            kind=d.get("kind", ""),
            checks=tuple(CheckRow.from_dict(c) for c in d.get("checks", [])),
            total_seconds=int(d.get("total_seconds", 0)),
            cost_usd=d.get("cost_usd"),
            eta_seconds=d.get("eta_seconds"),
        )


@dataclass(frozen=True)
class PullRequestInfo:
    number: int
    url: str
    state: str   # 'open' | 'draft' | 'merged' | 'closed'
    checks: str  # 'passing' | 'failing' | 'pending' | 'none'
    title: str
    deployed: bool = False  # merged AND live in a prod-category env (classify_env, not exact "production")
    head_sha: str = ""
    is_draft: bool = False
    merged: bool = False
    updated_at: str = ""
    created_at: str = ""          # GraphQL createdAt — timeline waypoint (SPEC §2)
    merged_at: str = ""           # GraphQL mergedAt — merge waypoint / insert trigger (§2)
    merge_commit_sha: str = ""    # GraphQL mergeCommit.oid — deploy-ancestry key (§2/§3)
    checks_detail: tuple[CheckDetail, ...] = ()
    stage: str = ""  # open-stage classifier output: 'ci' | 'ready' | 'parked' | ''
    repo: str = ""  # nameWithOwner, e.g. "owner/name"; populated by the population poller
    head_ref: str = ""  # PR head branch (headRefName); lets PR Doctor dispatch on population PRs
    eta_seconds: int | None = None
    eta_percent: int | None = None
    eta_overdue: bool = False
    eta_low_seconds: int | None = None
    eta_high_seconds: int | None = None
    # Stale-while-revalidate (issue #671): when a fresh ETA fetch fails the
    # population poller re-serves the last-good ETA with eta_stale=True and
    # eta_updated_at set to when it was last computed (ISO-8601), so the UI can
    # caption it "~3h (from 2h ago)" instead of showing a silent stale number.
    eta_stale: bool = False
    eta_updated_at: str = ""
    deployed_envs: tuple[str, ...] = ()
    check_groups: tuple[CheckGroup, ...] = ()
    mergeable: str = "UNKNOWN"          # MERGEABLE | CONFLICTING | UNKNOWN
    merge_state_status: str = ""        # BEHIND | BLOCKED | CLEAN | DIRTY | DRAFT | UNSTABLE | UNKNOWN
    auto_merge_enabled: bool = False    # autoMergeRequest != null
    in_merge_queue: bool = False        # mergeQueueEntry != null
    # any changed-file path under .github/workflows/ (files page-1, first 100;
    # PRs with >100 files may under-report — same page-1 cap as plotroom) (§4)
    touches_workflows: bool = False
    # True when the PR has at least one changed file and every changed-file path
    # (files page-1, first 100) is under docs/ — a spec/plan-only PR merging does
    # not mean the implementation landed (#1756).
    docs_only: bool = False
    labels: tuple[str, ...] = ()        # label names (first 20)

    @property
    def human_hold(self) -> bool:
        """True when the PR carries ``HUMAN_HOLD_LABEL`` — never arm it (#3072)."""
        return has_human_hold(self.labels)

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "url": self.url,
            "state": self.state,
            "checks": self.checks,
            "title": self.title,
            "deployed": self.deployed,
            "head_sha": self.head_sha,
            "is_draft": self.is_draft,
            "merged": self.merged,
            "updated_at": self.updated_at,
            "created_at": self.created_at,
            "merged_at": self.merged_at,
            "merge_commit_sha": self.merge_commit_sha,
            "checks_detail": [c.to_dict() for c in self.checks_detail],
            "stage": self.stage,
            "repo": self.repo,
            "head_ref": self.head_ref,
            "eta_seconds": self.eta_seconds,
            "eta_percent": self.eta_percent,
            "eta_overdue": self.eta_overdue,
            "eta_low_seconds": self.eta_low_seconds,
            "eta_high_seconds": self.eta_high_seconds,
            "eta_stale": self.eta_stale,
            "eta_updated_at": self.eta_updated_at,
            "deployed_envs": list(self.deployed_envs),
            "check_groups": [g.to_dict() for g in self.check_groups],
            "mergeable": self.mergeable,
            "merge_state_status": self.merge_state_status,
            "auto_merge_enabled": self.auto_merge_enabled,
            "in_merge_queue": self.in_merge_queue,
            "touches_workflows": self.touches_workflows,
            "docs_only": self.docs_only,
            "labels": list(self.labels),
            "human_hold": self.human_hold,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PullRequestInfo":
        """Inverse of ``to_dict`` — rebuild from a daemon→edge RPC payload."""
        return cls(
            number=d["number"],
            url=d["url"],
            state=d["state"],
            checks=d["checks"],
            title=d.get("title", ""),
            deployed=d.get("deployed", False),
            head_sha=d.get("head_sha", ""),
            is_draft=d.get("is_draft", False),
            merged=d.get("merged", False),
            updated_at=d.get("updated_at", ""),
            created_at=d.get("created_at", ""),
            merged_at=d.get("merged_at", ""),
            merge_commit_sha=d.get("merge_commit_sha", ""),
            checks_detail=tuple(CheckDetail.from_dict(c) for c in d.get("checks_detail", [])),
            stage=d.get("stage", ""),
            repo=d.get("repo", ""),
            head_ref=d.get("head_ref", ""),
            eta_seconds=d.get("eta_seconds"),
            eta_percent=d.get("eta_percent"),
            eta_overdue=d.get("eta_overdue", False),
            eta_low_seconds=d.get("eta_low_seconds"),
            eta_high_seconds=d.get("eta_high_seconds"),
            eta_stale=d.get("eta_stale", False),
            eta_updated_at=d.get("eta_updated_at", ""),
            deployed_envs=tuple(d.get("deployed_envs", [])),
            check_groups=tuple(CheckGroup.from_dict(g) for g in d.get("check_groups", [])),
            mergeable=d.get("mergeable", "UNKNOWN"),
            merge_state_status=d.get("merge_state_status", ""),
            auto_merge_enabled=d.get("auto_merge_enabled", False),
            in_merge_queue=d.get("in_merge_queue", False),
            touches_workflows=d.get("touches_workflows", False),
            docs_only=d.get("docs_only", False),
            labels=tuple(d.get("labels") or ()),
        )


@dataclass(frozen=True)
class FixSession:
    """A live automation-spawned session working on a PR (PR Doctor's fix session):
    linked by its ``origin_ref`` ("owner/name#N"), not by authorship, so it shows on
    the PR even when another session (or nobody) authored the branch."""
    id: str
    name: str
    origin: str
    status: str
    started_at: str | None = None  # ISO-8601 UTC

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "origin": self.origin,
                "status": self.status, "startedAt": self.started_at}

    @classmethod
    def from_dict(cls, d: dict) -> "FixSession":
        return cls(id=d["id"], name=d.get("name", ""), origin=d.get("origin", ""),
                   status=d.get("status", ""), started_at=d.get("startedAt"))


@dataclass(frozen=True)
class PipelinePr:
    """A population PR plus the ViberPit session that authored it (if any)."""
    pr: PullRequestInfo
    session_id: str | None = None
    session_name: str | None = None
    node_states: "tuple[NodeStatus, ...]" = ()  # per-repo track placement
    fix_session: FixSession | None = None

    def to_dict(self) -> dict:
        d = self.pr.to_dict()
        d["session"] = (
            {"id": self.session_id, "name": self.session_name}
            if self.session_id else None
        )
        d["node_states"] = [s.to_dict() for s in self.node_states]
        d["fixSession"] = self.fix_session.to_dict() if self.fix_session else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "PipelinePr":
        from server.pipeline.track import NodeStatus
        sess = d.get("session") or {}
        fix = d.get("fixSession")
        return cls(
            pr=PullRequestInfo.from_dict(d),
            session_id=sess.get("id"),
            session_name=sess.get("name"),
            node_states=tuple(NodeStatus.from_dict(s) for s in d.get("node_states", [])),
            fix_session=FixSession.from_dict(fix) if fix else None,
        )


def _alias(i: int) -> str:
    return f"r{i}"


# Shared deployment-node selection so the main-window and per-env supplement
# queries can never drift in which fields feed _active_deploy_dates. The deploy
# monitor (server/github/deployments.py) reads the same node, which is why the
# selection also carries identity, creator and the status's time/log URL.
_DEPLOY_NODE_FIELDS = (
    "databaseId createdAt latestEnvironment commitOid ref { name } creator { login } "
    "latestStatus { state createdAt logUrl environmentUrl } "
    "commit { committedDate associatedPullRequests(first: 5) "
    "{ nodes { mergedAt mergeCommit { oid } } } }"
)

# Per-env supplement depth: an environments:-filtered window only holds that
# env's deploys, so this just needs to skip past a run of failed/in-progress
# deploys to reach the newest SUCCESS.
_ENV_DEPLOYMENTS_FIRST = 10


# Shared PR-node selection so build_pr_query (per-branch) and the population
# query (per-repo) can never drift in which fields they fetch.
_PR_NODE_FIELDS = (
    "number url title state isDraft createdAt updatedAt mergedAt headRefName headRefOid mergeStateStatus mergeable\n"
    "      files(first: 100) { nodes { path } }\n"
    "      mergeCommit { oid }\n"
    "      autoMergeRequest { enabledAt }\n"
    "      mergeQueueEntry { state }\n"
    "      labels(first: 20) { nodes { name } }\n"
    "      commits(last: 1) { nodes { commit { statusCheckRollup { state\n"
    "        contexts(first: 100) { nodes {\n"
    "          __typename\n"
    "          ... on CheckRun { name conclusion startedAt completedAt\n"
    "            checkSuite { workflowRun { databaseId runAttempt } } }\n"
    "          ... on StatusContext { context state }\n"
    "        } }\n"
    "      } } } }"
)


def build_pr_query(pairs: list[tuple[str, str]]) -> str:
    """One GraphQL doc aliasing a repository(...).pullRequests block per pair.

    Strings are JSON-encoded so a branch/owner/name can never break out of the
    string literal. Returns "" for an empty list (caller skips the gh call).
    """
    if not pairs:
        return ""
    blocks = []
    for i, (name_with_owner, branch) in enumerate(pairs):
        owner, _, name = name_with_owner.partition("/")
        blocks.append(
            f"{_alias(i)}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
            f"  pullRequests(headRefName: {json.dumps(branch)}, first: 5, "
            f"orderBy: {{field: UPDATED_AT, direction: DESC}}) {{\n"
            f"    nodes {{ {_PR_NODE_FIELDS} }}\n"
            f"  }}\n"
            f"  deployments(orderBy: {{field: CREATED_AT, direction: DESC}}, first: 30) {{\n"
            f"    nodes {{ {_DEPLOY_NODE_FIELDS} }}\n"
            f"  }}\n"
            f"  environments(first: 100) {{ nodes {{ name }} }}\n"
            f"}}"
        )
    return "query {\n" + "\n".join(blocks) + "\n}"


def build_population_open_query(repo: str) -> str:
    """One GraphQL doc: all OPEN PRs (incl. drafts) in a ``repo:`` block, plus
    recent deployments + environments in a SEPARATE ``deploys:`` block.
    Splitting the deploy fields into their own aliased repository block keeps
    a forbidden Deployments/Environments App permission from null-propagating
    away the PR population; ``_default_query`` folds ``deploys`` back into
    ``data.repo`` for the parser.

    Issued as its OWN ``gh api graphql`` call — see
    :func:`build_population_merged_query` for why this is split from the
    merged-PR search rather than one combined document.

    Strings are JSON-encoded so a repo/owner/name can't break the literal.
    NOTE: deployments are capped at first:30 across ALL environments — on a
    busy repo, one env's active deploy can be pushed out of the window by churn
    in another (KinDash creates 3 deployments per merge, so the window covers
    ~10 merges). The ``environments`` listing lets the caller detect evicted
    envs and re-fetch them via ``build_env_deployments_query``.
    """
    owner, _, name = repo.partition("/")
    return (
        "query {\n"
        f"  repo: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        f"    pullRequests(states: OPEN, first: 100, "
        f"orderBy: {{field: UPDATED_AT, direction: DESC}}) {{\n"
        f"      nodes {{ {_PR_NODE_FIELDS} }}\n"
        f"    }}\n"
        f"  }}\n"
        # deployments/environments live in their OWN aliased repository block so a
        # forbidden Deployments/Environments App permission null-propagates only
        # here — it can never collapse the `repo:` block that carries the PRs (a
        # blank pipeline). _default_query folds this back into data.repo, and a
        # null `deploys` degrades to "no deploy data" rather than "no PRs".
        f"  deploys: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        f"    deployments(orderBy: {{field: CREATED_AT, direction: DESC}}, first: 30) {{\n"
        f"      nodes {{ {_DEPLOY_NODE_FIELDS} }}\n"
        f"    }}\n"
        f"    environments(first: 100) {{ nodes {{ name }} }}\n"
        f"  }}\n"
        "}"
    )


def build_population_merged_query(repo: str, merged_since: str, after: str | None = None) -> str:
    """One GraphQL doc: a search() for PRs merged on/after ``merged_since``
    (ISO date or date-time), in its own request. ``after`` is a ``pageInfo``
    cursor from a previous page; ``issueCount`` tells the caller whether one
    page held every match.

    This used to be bundled into the same document as
    :func:`build_population_open_query` (open PRs + deploys). Both blocks
    select the full, expensive ``_PR_NODE_FIELDS`` (up to 100 changed files
    plus up to 100 check contexts) — the OPEN block for up to 100 PRs, this
    one for up to 50 more. For a repo with enough PRs and big enough diffs
    (verified live against ``cairnea/KinDash``: 46 open PRs, each block alone
    ~5-8s), the combined single document's execution time exceeds GitHub's
    edge timeout and the whole request 504s — with NO usable data, which
    silently emptied that repo from the pipeline board every poll cycle.
    Issuing this as a second, separate ``gh api graphql`` call keeps each
    request comfortably under budget.
    """
    merged_q = f"repo:{repo} is:pr is:merged merged:>={merged_since}"
    cursor = f", after: {json.dumps(after)}" if after else ""
    return (
        "query {\n"
        f"  merged: search(query: {json.dumps(merged_q)}, type: ISSUE, first: 50{cursor}) {{\n"
        f"    issueCount pageInfo {{ hasNextPage endCursor }}\n"
        f"    nodes {{ ... on PullRequest {{ {_PR_NODE_FIELDS} }} }}\n"
        f"  }}\n"
        "}"
    )


def build_eta_checks_query(prs: list[tuple[str, int]]) -> str:
    """One GraphQL doc aliasing a repository(owner,name).pullRequest block per PR.

    Embeds the PR number as a literal in both ``pullRequest(number: N)`` and
    ``isRequired(pullRequestNumber: N)`` so GitHub resolves required-check status
    relative to that exact PR.  Returns "" for an empty list.
    """
    if not prs:
        return ""
    blocks = []
    for i, (name_with_owner, number) in enumerate(prs):
        owner, _, name = name_with_owner.partition("/")
        blocks.append(
            f"{_alias(i)}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
            f"  pullRequest(number: {int(number)}) {{\n"
            f"    commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{\n"
            f"      contexts(first: 100) {{ nodes {{\n"
            f"        __typename\n"
            f"        ... on CheckRun {{ name status conclusion startedAt completedAt "
            f"isRequired(pullRequestNumber: {int(number)}) "
            f"checkSuite {{ workflowRun {{ workflow {{ name }} }} }} }}\n"
            f"        ... on StatusContext {{ context state }}\n"
            f"      }} }}\n"
            f"    }} }} }} }}\n"
            f"    mergeQueueEntry {{ estimatedTimeToMerge headCommit {{ oid statusCheckRollup {{\n"
            f"      contexts(first: 100) {{ nodes {{\n"
            f"        __typename\n"
            f"        ... on CheckRun {{ name status conclusion startedAt completedAt "
            f"checkSuite {{ workflowRun {{ workflow {{ name }} }} }} }}\n"
            f"        ... on StatusContext {{ context state }}\n"
            f"      }} }}\n"
            f"    }} }} }}\n"
            f"  }}\n"
            f"}}"
        )
    return "query {\n" + "\n".join(blocks) + "\n}"


def parse_eta_checks_response(
    response: dict, prs: list[tuple[str, int]]
) -> dict[tuple[str, int], list[dict]]:
    """Parse a GitHub GraphQL response from ``build_eta_checks_query``.

    Returns a mapping from (nameWithOwner, number) to a list of check dicts:
    ``{name, status, conclusion, started_at, completed_at, isRequired, workflowName, event}``.
    GraphQL ``status`` values (``COMPLETED``/``IN_PROGRESS``/``QUEUED``/``PENDING``/etc.)
    are passed through unchanged.  StatusContext (legacy) nodes are treated as
    ``COMPLETED`` with ``started_at`` and ``completed_at`` set to ``None``.
    """
    data = (response or {}).get("data") or {}
    out: dict[tuple[str, int], list[dict]] = {}
    for i, key in enumerate(prs):
        node = data.get(_alias(i)) or {}
        pr = node.get("pullRequest") or {}
        commits = ((pr.get("commits") or {}).get("nodes")) or []
        contexts: list[dict] = []
        if commits:
            rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") or {}
            contexts = ((rollup.get("contexts") or {}).get("nodes")) or []
        checks: list[dict] = []
        for c in contexts:
            if c.get("__typename") == "CheckRun":
                wf = (((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {})
                checks.append({
                    "name": c.get("name", ""), "status": c.get("status", ""),
                    "conclusion": c.get("conclusion"), "started_at": c.get("startedAt"),
                    "completed_at": c.get("completedAt"),
                    "isRequired": bool(c.get("isRequired")), "workflowName": wf.get("name"),
                    "event": "pull_request",
                })
            else:  # StatusContext — legacy, treated as completed
                checks.append({
                    "name": c.get("context", ""), "status": "COMPLETED",
                    "conclusion": c.get("state"), "started_at": None,
                    "completed_at": None,
                    "isRequired": False, "workflowName": None, "event": "pull_request",
                })
        out[key] = checks
    return out


def parse_merge_group_response(
    response: dict, prs: list[tuple[str, int]]
) -> dict[tuple[str, int], dict]:
    """Parse the mergeQueueEntry block of a ``build_eta_checks_query`` response.

    Returns (repo, number) -> {"checks": [...], "eta_seconds": int | None,
    "group_sha": str | None}. group_sha is the merge-group head commit oid
    (the batch identity), used to record group-run/eject history (SPEC §1).
    Empty checks + None eta + None group_sha when the PR is not enqueued
    (mergeQueueEntry null).
    """
    data = (response or {}).get("data") or {}
    out: dict[tuple[str, int], dict] = {}
    for i, key in enumerate(prs):
        node = data.get(_alias(i)) or {}
        entry = (node.get("pullRequest") or {}).get("mergeQueueEntry")
        if not entry:
            out[key] = {"checks": [], "eta_seconds": None, "group_sha": None}
            continue
        head_commit = entry.get("headCommit") or {}
        rollup = head_commit.get("statusCheckRollup") or {}
        contexts = ((rollup.get("contexts") or {}).get("nodes")) or []
        checks: list[dict] = []
        for c in contexts:
            if c.get("__typename") == "CheckRun":
                wf = (((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {})
                checks.append({
                    "name": c.get("name", ""), "status": c.get("status", ""),
                    "conclusion": c.get("conclusion"), "started_at": c.get("startedAt"),
                    "completed_at": c.get("completedAt"),
                    "isRequired": False, "workflowName": wf.get("name"),
                    "event": "merge_group",
                })
            else:
                checks.append({
                    "name": c.get("context", ""), "status": "COMPLETED",
                    "conclusion": c.get("state"), "started_at": None,
                    "completed_at": None, "isRequired": False,
                    "workflowName": None, "event": "merge_group",
                })
        # GitHub's MergeQueueEntry.estimatedTimeToMerge is in SECONDS (per the GraphQL
        # schema) — stored raw and rendered via formatEta (seconds). Do NOT multiply.
        out[key] = {
            "checks": checks,
            "eta_seconds": entry.get("estimatedTimeToMerge"),
            "group_sha": head_commit.get("oid"),
        }
    return out


def parse_population_response(response: dict, repo: str) -> tuple[PullRequestInfo, ...]:
    """Open + recently-merged PRs for one repo, each with ``repo`` set.

    Deduped by PR number; the OPEN listing wins over the merged search (a PR
    can't be both, but a search index lag could surface a stale duplicate).
    Reuses ``_to_info`` so stage/checks/state come from the single classifier.
    """
    data = (response or {}).get("data") or {}
    repo_node = data.get("repo") or {}
    active_dates = _active_deploy_dates(repo_node)
    open_prs = ((repo_node.get("pullRequests") or {}).get("nodes")) or []
    merged_prs = ((data.get("merged") or {}).get("nodes")) or []
    by_number: dict[int, PullRequestInfo] = {}
    for raw in (*open_prs, *merged_prs):
        if not raw:  # search() can return null union members
            continue
        info = replace(_to_info(raw, active_dates), repo=repo)
        by_number.setdefault(info.number, info)
    return tuple(by_number.values())


def _classify_state(gql_state: str, is_draft: bool) -> str:
    if gql_state == "MERGED":
        return "merged"
    if gql_state == "CLOSED":
        return "closed"
    return "draft" if is_draft else "open"


def _classify_checks(rollup_state: str | None) -> str:
    if rollup_state in ("SUCCESS",):
        return "passing"
    if rollup_state in ("FAILURE", "ERROR"):
        return "failing"
    if rollup_state in ("PENDING", "EXPECTED"):
        return "pending"
    return "none"


# Lower rank = more relevant. Tie-break by updatedAt (newest first).
_STATE_RANK = {"open": 0, "draft": 1, "merged": 2, "closed": 3}


_CONCLUSION_MAP = {
    "SUCCESS": "success", "FAILURE": "failure", "ERROR": "failure",
    "PENDING": "pending", "EXPECTED": "pending", "NEUTRAL": "neutral",
    "SKIPPED": "skipped", "CANCELLED": "cancelled", "TIMED_OUT": "failure",
    "ACTION_REQUIRED": "failure", "STARTUP_FAILURE": "failure", "STALE": "neutral",
}


def _checks_detail(pr: dict) -> tuple[CheckDetail, ...]:
    nodes = ((pr.get("commits") or {}).get("nodes")) or []
    if not nodes:
        return ()
    rollup = (nodes[0].get("commit") or {}).get("statusCheckRollup")
    if not rollup:
        return ()
    ctx = ((rollup.get("contexts") or {}).get("nodes")) or []
    out: list[CheckDetail] = []
    for c in ctx:
        if not c:  # forbidden CheckRun contexts null out when the App lacks checks:read
            continue
        if c.get("__typename") == "CheckRun":
            name = c.get("name", "")
            raw = c.get("conclusion") or "PENDING"  # null conclusion = still running
        else:  # StatusContext
            name = c.get("context", "")
            raw = c.get("state", "")
        run = (c.get("checkSuite") or {}).get("workflowRun") or {}
        out.append(CheckDetail(
            name=name, conclusion=_CONCLUSION_MAP.get(raw, raw.lower()),
            started_at=c.get("startedAt"), completed_at=c.get("completedAt"),
            run_id=run.get("databaseId"), run_attempt=run.get("runAttempt")))
    return tuple(out)


def _rollup_state(pr: dict) -> str | None:
    nodes = ((pr.get("commits") or {}).get("nodes")) or []
    if not nodes:
        return None
    rollup = (nodes[0].get("commit") or {}).get("statusCheckRollup")
    return rollup.get("state") if rollup else None


def _deploy_cutoff(dep: dict) -> str | None:
    """The merge-time cutoff a deployment covers: every PR merged at or before
    it is live in that env.

    The ``mergedAt`` of the PR whose merge commit IS the deployed commit — not
    the commit's ``committedDate``. A merge queue builds its squash commit long
    before it lands (KinDash, 2026-12-14: built 15:37Z, merged 22:19Z), so a
    committedDate cutoff marked every PR merged in that gap undeployed though
    the deployed commit contains them. committedDate remains the fallback for a
    commit no PR merged (a direct push).
    """
    commit = dep.get("commit") or {}
    oid = dep.get("commitOid")
    for pr in ((commit.get("associatedPullRequests") or {}).get("nodes")) or []:
        if (pr or {}).get("mergedAt") and oid and ((pr.get("mergeCommit") or {}).get("oid")) == oid:
            return str(pr["mergedAt"])
    return commit.get("committedDate")


def _active_deploy_dates(node: dict) -> dict[str, str]:
    """Map env name → merge-time cutoff (``_deploy_cutoff``) of that env's
    newest SUCCESS deployment."""
    nodes = ((node.get("deployments") or {}).get("nodes")) or []
    out: dict[str, str] = {}
    for dep in nodes:  # newest-first
        env = dep.get("latestEnvironment")
        if not env or env in out:
            continue
        if (dep.get("latestStatus") or {}).get("state") != "SUCCESS":
            continue
        cutoff = _deploy_cutoff(dep)
        if cutoff:
            out[env] = cutoff
    return out


def deploy_frontier(repo_node: dict) -> str | None:
    """The merge time after which a PR is not yet live in every tracked deploy
    category: the oldest of each category's newest cutoff.

    A PR is live in a category when ANY env of it covers the PR (the
    ``awaiting_categories`` rule), so each category counts its newest cutoff,
    and the slowest category (usually prod) sets the frontier. Every PR merged
    after it is still deploying; the PR merged AT it is the deployed one, so a
    ``merged:>=`` search from here also returns a PR proving the category
    present. None when no classified env has a SUCCESS deployment.
    """
    newest: dict[str, str] = {}
    for env, cutoff in _active_deploy_dates(repo_node).items():
        cat = classify_env(env)
        if cat is not None and cutoff > newest.get(cat, ""):
            newest[cat] = cutoff
    return min(newest.values()) if newest else None


def missing_active_envs(repo_node: dict) -> list[str]:
    """Classified envs listed on the repo but with no SUCCESS deployment inside
    the fetched window — candidates for the per-env supplement query.

    Only ``classify_env``-recognized envs qualify, so ephemeral preview envs
    can never fan the supplement query out unboundedly. An env whose newest
    in-window entries are all non-SUCCESS is missing too: its newest SUCCESS
    may lie beyond the window.
    """
    active = _active_deploy_dates(repo_node)
    env_nodes = ((repo_node.get("environments") or {}).get("nodes")) or []
    out: list[str] = []
    for n in env_nodes:
        name = (n or {}).get("name")
        if isinstance(name, str) and classify_env(name) is not None and name not in active:
            out.append(name)
    return out


def build_env_deployments_query(targets: list[tuple[str, list[str]]]) -> str:
    """One GraphQL doc re-fetching specific envs' deployments per repo.

    Each env gets its own ``environments:``-filtered block, so churn in other
    envs can't evict its newest SUCCESS deploy (the first:30 shared-window
    truncation this supplements). Aliases mirror the input indexes —
    ``r{i}`` per target repo, ``e{j}`` per env — and strings are JSON-encoded
    so names can't break the literal. Returns "" when nothing needs fetching.
    """
    blocks = []
    for i, (repo, envs) in enumerate(targets):
        if not envs:
            continue
        owner, _, name = repo.partition("/")
        env_blocks = "\n".join(
            f"  e{j}: deployments(environments: [{json.dumps(env)}], "
            f"orderBy: {{field: CREATED_AT, direction: DESC}}, "
            f"first: {_ENV_DEPLOYMENTS_FIRST}) {{\n"
            f"    nodes {{ {_DEPLOY_NODE_FIELDS} }}\n"
            f"  }}"
            for j, env in enumerate(envs)
        )
        blocks.append(
            f"{_alias(i)}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
            f"{env_blocks}\n"
            f"}}"
        )
    if not blocks:
        return ""
    return "query {\n" + "\n".join(blocks) + "\n}"


def merge_env_deployments(repo_node: dict, env_repo_node: dict) -> None:
    """Append a supplement response's per-env nodes onto the repo node's
    deployments list (in place), so ``_active_deploy_dates`` sees them.

    Safe to append after the main-window nodes: the dates map records the first
    SUCCESS per env, the main window holds none for supplemented envs (that is
    what made them missing), and each env's block is newest-first internally.
    """
    deployments = repo_node.get("deployments")
    if not isinstance(deployments, dict):
        deployments = repo_node["deployments"] = {}
    nodes = deployments.get("nodes")
    if not isinstance(nodes, list):
        nodes = deployments["nodes"] = []
    for key, block in (env_repo_node or {}).items():
        if key.startswith("e"):
            nodes.extend(((block or {}).get("nodes")) or [])


def _is_deployed_envs(pr: dict, state: str, active_dates: dict[str, str]) -> tuple[str, ...]:
    merged_at = pr.get("mergedAt")
    if state != "merged" or not merged_at:
        return ()
    return tuple(env for env, date in active_dates.items() if date and merged_at <= date)


def _touches_workflows(pr: dict) -> bool:
    """True when any changed-file path starts with ``.github/workflows/`` (§4).

    Reads the ``files(first: 100)`` GraphQL page only; a PR touching a workflow
    beyond the first 100 changed files under-reports (accepted page-1 cap,
    matching plotroom map.ts:52-54).
    """
    nodes = ((pr.get("files") or {}).get("nodes")) or []
    return any(
        isinstance(n, dict)
        and isinstance(n.get("path"), str)
        and n["path"].startswith(".github/workflows/")
        for n in nodes
    )


def _is_docs_only(pr: dict) -> bool:
    """True when the PR has at least one changed file and every changed-file path
    is under docs/ (#1756). Reads the ``files(first: 100)`` GraphQL page only,
    same page-1 cap as ``_touches_workflows``.
    """
    nodes = ((pr.get("files") or {}).get("nodes")) or []
    paths = [n["path"] for n in nodes
             if isinstance(n, dict) and isinstance(n.get("path"), str)]
    return bool(paths) and all(p.startswith("docs/") for p in paths)


def _label_names(pr: dict) -> tuple[str, ...]:
    """Label names from a ``labels(first: 20) { nodes { name } }`` selection."""
    nodes = ((pr.get("labels") or {}).get("nodes")) or []
    return tuple(n["name"] for n in nodes
                 if isinstance(n, dict) and isinstance(n.get("name"), str))


def _to_info(pr: dict, active_dates: dict[str, str]) -> PullRequestInfo:
    state = _classify_state(pr.get("state", ""), bool(pr.get("isDraft")))
    checks = _classify_checks(_rollup_state(pr))
    merged_at = pr.get("mergedAt")
    if merged_at:
        stage = derive_merged_stage(merged_at, datetime.now(timezone.utc)) or ""
    else:
        stage = derive_open_stage(
            checks, pr.get("mergeStateStatus"), bool(pr.get("isDraft")),
            pr.get("mergeQueueEntry") is not None)
    deployed_envs = _is_deployed_envs(pr, state, active_dates)
    return PullRequestInfo(
        number=pr["number"],
        url=pr["url"],
        state=state,
        checks=checks,
        title=pr.get("title", ""),
        deployed=any(classify_env(e) == "prod" for e in deployed_envs),
        head_sha=pr.get("headRefOid", ""),
        head_ref=pr.get("headRefName", ""),
        is_draft=bool(pr.get("isDraft")),
        merged=(state == "merged"),
        updated_at=pr.get("updatedAt", ""),
        created_at=pr.get("createdAt", "") or "",
        merged_at=merged_at or "",
        merge_commit_sha=(pr.get("mergeCommit") or {}).get("oid", "") or "",
        checks_detail=_checks_detail(pr),
        stage=stage,
        deployed_envs=deployed_envs,
        mergeable=pr.get("mergeable") or "UNKNOWN",
        merge_state_status=pr.get("mergeStateStatus") or "",
        auto_merge_enabled=pr.get("autoMergeRequest") is not None,
        in_merge_queue=pr.get("mergeQueueEntry") is not None,
        touches_workflows=_touches_workflows(pr),
        docs_only=_is_docs_only(pr),
        labels=_label_names(pr),
    )


def parse_pr_response(
    response: dict, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], PullRequestInfo]:
    data = (response or {}).get("data") or {}
    out: dict[tuple[str, str], PullRequestInfo] = {}
    for i, key in enumerate(pairs):
        node = data.get(_alias(i))
        if not node:
            continue
        active_dates = _active_deploy_dates(node)
        prs = ((node.get("pullRequests") or {}).get("nodes")) or []
        best: PullRequestInfo | None = None
        best_sort: tuple | None = None
        for raw in prs:
            info = _to_info(raw, active_dates)
            # Rank ascending, then newest updatedAt first (negate via reverse compare).
            sort_key = (_STATE_RANK.get(info.state, 99), _neg_iso(raw.get("updatedAt", "")))
            if best_sort is None or sort_key < best_sort:
                best, best_sort = info, sort_key
        if best is not None:
            out[key] = best
    return out


def _neg_iso(iso: str) -> str:
    # ISO-8601 strings sort lexicographically; invert each char so a *newer*
    # timestamp produces a *smaller* key (used as a min tie-break).
    return "".join(chr(0x10FFFF - ord(c)) if ord(c) < 0x10FFFF else c for c in iso)


def build_live_pr_query(repo: str, number: int) -> str:
    """One GraphQL doc for exactly one PR by number, selecting the shared
    ``_PR_NODE_FIELDS`` so the parsed info classifies exactly like a polled
    snapshot. PR Doctor's pre-dispatch re-check (#2912/#2920): a cached snapshot
    can be a poll cycle (or a lagging per-branch cache) behind a PR that has
    since merged, gone green, or been made mergeable."""
    owner, _, name = repo.partition("/")
    return (
        "query {\n"
        f"  repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        f"    pullRequest(number: {int(number)}) {{ {_PR_NODE_FIELDS} }}\n"
        "  }\n"
        "}"
    )


def parse_live_pr_response(response: dict, repo: str) -> PullRequestInfo | None:
    """``build_live_pr_query``'s response as a ``PullRequestInfo`` (``repo`` set),
    or None when the PR is missing or the payload is malformed. Never raises."""
    pr = (((response or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        return None
    try:
        return replace(_to_info(pr, {}), repo=repo)
    except (KeyError, TypeError, ValueError):
        return None


def build_pr_detail_query(repo: str, number: int) -> str:
    """One GraphQL doc for exactly one PR: live ``mergeable``, reviews, and
    check-run detail WITH a url — the fresh half of ``GET /api/prs/{owner}/
    {name}/{number}`` (SPEC v2 Pack G). The cached population poll already
    covers everything else a PR detail needs; it never fetches reviews, and
    its own check fetch (``build_eta_checks_query``) has no url per check.
    Review threads (with comment bodies) feed the session PR tab (D-15).
    """
    owner, _, name = repo.partition("/")
    return (
        "query {\n"
        f"  repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        f"    pullRequest(number: {int(number)}) {{\n"
        "      mergeable\n"
        "      reviews(last: 20) { nodes { author { login } state } }\n"
        "      reviewThreads(first: 50) { nodes {\n"
        "        id isResolved isOutdated path line originalLine\n"
        "        comments(first: 20) { nodes { author { login } body createdAt url } }\n"
        "      } }\n"
        "      commits(last: 1) { nodes { commit { statusCheckRollup {\n"
        "        contexts(first: 100) { nodes {\n"
        "          __typename\n"
        "          ... on CheckRun { name status conclusion url }\n"
        "          ... on StatusContext { context state targetUrl }\n"
        "        } }\n"
        "      } } } }\n"
        "    }\n"
        "  }\n"
        "}"
    )


def parse_pr_detail_response(response: dict) -> dict:
    """Parse ``build_pr_detail_query``'s response into
    ``{"checks": [{name, status, conclusion, url}], "reviews": [{author, state}],
    "mergeable": str | None, "threads": [...]}`` (threads: see
    ``_parse_review_threads``). Never raises — any missing/malformed shape
    (PR not found, forbidden scope, network hiccup already turned into an empty
    response by the caller) degrades to the empty shape, same fail-open
    discipline as the rest of this module.
    """
    empty: dict = {"checks": [], "reviews": [], "mergeable": None, "threads": []}
    pr = (((response or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        return empty
    commit_nodes = ((pr.get("commits") or {}).get("nodes")) or []
    rollup = (((commit_nodes[0] if commit_nodes else {}).get("commit") or {})
              .get("statusCheckRollup") or {})
    context_nodes = ((rollup.get("contexts") or {}).get("nodes")) or []
    checks: list[dict] = []
    for c in context_nodes:
        typename = c.get("__typename")
        if typename == "CheckRun":
            checks.append({
                "name": c.get("name"), "status": c.get("status"),
                "conclusion": (c.get("conclusion") or "").lower() or None,
                "url": c.get("url"),
            })
        elif typename == "StatusContext":
            checks.append({
                "name": c.get("context"), "status": "COMPLETED",
                "conclusion": (c.get("state") or "").lower() or None,
                "url": c.get("targetUrl"),
            })
    reviews = [
        {"author": ((r.get("author") or {}).get("login")), "state": r.get("state")}
        for r in ((pr.get("reviews") or {}).get("nodes")) or []
    ]
    return {"checks": checks, "reviews": reviews, "mergeable": pr.get("mergeable"),
            "threads": _parse_review_threads(pr.get("reviewThreads"))}


def _parse_review_threads(block) -> list[dict]:
    """``reviewThreads`` nodes as ``[{id, path, line, resolved, outdated,
    comments: [{author, body, createdAt, url}]}]`` in API order. ``line`` falls back
    to ``originalLine`` (GitHub nulls ``line`` once a thread is outdated). Fails open
    per item: a thread without a string ``id``/``path`` is dropped, as is a non-dict
    comment; the rest still return. Bodies are the reviewer's markdown, verbatim."""
    nodes = block.get("nodes") if isinstance(block, dict) else None
    out: list[dict] = []
    for t in nodes or []:
        if not isinstance(t, dict):
            continue
        tid, path = t.get("id"), t.get("path")
        if not isinstance(tid, str) or not tid or not isinstance(path, str) or not path:
            continue
        line = t.get("line")
        if not isinstance(line, int):
            line = t.get("originalLine")
        comments_block = t.get("comments")
        raw_comments = (comments_block.get("nodes") if isinstance(comments_block, dict)
                        else None) or []
        comments = [
            {"author": (c.get("author") or {}).get("login"),
             "body": c.get("body") if isinstance(c.get("body"), str) else "",
             "createdAt": c.get("createdAt"), "url": c.get("url")}
            for c in raw_comments if isinstance(c, dict)
        ]
        out.append({"id": tid, "path": path,
                     "line": line if isinstance(line, int) else None,
                     "resolved": bool(t.get("isResolved")),
                     "outdated": bool(t.get("isOutdated")),
                     "comments": comments})
    return out
