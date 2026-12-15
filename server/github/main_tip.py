"""Pure helpers for the default-branch tip read behind the Pipeline ``main`` lane (#3733).

One aliased GraphQL query per population cycle reads, for every watched repo, the
default branch's tip commit + its ``statusCheckRollup`` and the open issues labelled
as a red default branch. Before this the lane's only source was the deploy
controller, which watches ViberPit's own checkout — so a red cairnea/KinDash ``main``
left the header reading "All systems green" (2026-12-10).

No I/O here: ``server/github/pr_population.py`` runs the query via gh and feeds the
response to :func:`parse_main_tip_response`; ``server/pipeline/lane_health.py`` turns
a :class:`MainTip` into the lane's ``laneHealth`` block.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

# Labels that mean "the default branch is red", whoever filed them: ``main-red`` is
# KinDash's red-watchdog convention, ``ci-main-red`` the CI/CD Doctor's own
# (``server/automations/cicd/main_red.py:ISSUE_LABELS``). A red-watchdog issue can
# outlive a single tip run (a re-run went pending/green before anyone fixed it), so
# an open one keeps the lane red on its own.
MAIN_RED_LABELS = ("main-red", "ci-main-red")
# The CI/CD Doctor labels a main-red issue it escalated to the owner
# (``server/automations/cicd/main_red.py:ESCALATED_LABEL``): still red after its fix
# session, or past the escalation threshold.
ESCALATED_LABEL = "ci-escalated"


@dataclass(frozen=True)
class MainTip:
    """``rollup``: the tip's ``statusCheckRollup.state`` (``SUCCESS`` / ``FAILURE`` /
    ``ERROR`` / ``PENDING`` / ``EXPECTED``), or ``None`` when no check reported on it.
    ``red_issues``: open main-red issue numbers, newest first. ``escalated``: one of
    them carries ``ESCALATED_LABEL``."""
    branch: str
    sha: str
    rollup: str | None
    red_issues: tuple[int, ...] = ()
    escalated: bool = False


def _alias(i: int) -> str:
    return f"r{i}"


def build_main_tip_query(repos: list[str]) -> str:
    if not repos:
        return ""
    labels = json.dumps(list(MAIN_RED_LABELS))
    blocks = []
    for i, repo in enumerate(repos):
        owner, _, name = repo.partition("/")
        blocks.append(
            f"{_alias(i)}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
            f"  defaultBranchRef {{ name target {{ ... on Commit {{\n"
            f"    oid statusCheckRollup {{ state }}\n"
            f"  }} }} }}\n"
            f"  issues(labels: {labels}, states: OPEN, first: 5,\n"
            f"         orderBy: {{field: CREATED_AT, direction: DESC}}) {{\n"
            f"    nodes {{ number labels(first: 20) {{ nodes {{ name }} }} }}\n"
            f"  }}\n"
            f"}}"
        )
    return "query {\n" + "\n".join(blocks) + "\n}"


def parse_main_tip_response(response: dict, repos: list[str]) -> dict[str, MainTip]:
    """``{repo: MainTip}`` for each repo whose default branch resolved. A repo the
    response does not cover (deleted, empty, aliased out by a partial error) is
    absent: no reading is not a reading of green."""
    data = (response or {}).get("data") or {}
    out: dict[str, MainTip] = {}
    for i, repo in enumerate(repos):
        node = data.get(_alias(i)) or {}
        ref = node.get("defaultBranchRef") or {}
        target = ref.get("target") or {}
        sha = target.get("oid")
        if not sha:
            continue
        rollup = (target.get("statusCheckRollup") or {}).get("state")
        issues = ((node.get("issues") or {}).get("nodes")) or []
        out[repo] = MainTip(
            branch=str(ref.get("name") or ""),
            sha=str(sha),
            rollup=str(rollup) if rollup else None,
            red_issues=tuple(int(n["number"]) for n in issues
                             if n and isinstance(n.get("number"), int)),
            escalated=any(ESCALATED_LABEL == (lab or {}).get("name")
                          for n in issues if n
                          for lab in ((n.get("labels") or {}).get("nodes") or [])),
        )
    return out
