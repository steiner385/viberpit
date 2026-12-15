"""Per-repo Delivery-spine lane facts the server can vouch for
(plotroom ``DashboardState.repos[].laneHealth`` / ``.deploy``).

``lane_health_ctx`` populates ``main`` for the repo the deploy controller
watches. Its tip verdict (``steps.ci_verdict`` on ``origin/master``,
cached by the detect loop) is the ONE reading of "is master in CI": the deploy
banner's "CI pending" and the Pipeline's main lane must come from that same
reading, or they disagree exactly when an operator is deciding whether to
deploy. On 2026-09-11 the banner said "CI pending" for #1546 while the
Pipeline said "main · no signal" — the lane had never been wired to anything.

Every other watched repo reads its default-branch tip from GitHub instead
(``tip_lane_health``, #3733): until then the controller was the lane's ONLY source,
so a red cairnea/KinDash ``main`` left the header "All systems green". The
controller still wins for its own repo (``merge_lane_health``), keeping banner and
lane one reading there.

``controller_deploy_snapshot`` fills the same repo's ``deploy`` lane from the
same ``/status`` payload (#1548) — same shape of bug, same attribution.
"""
from __future__ import annotations

from server.github.main_tip import MainTip

# ci_verdict vocabulary (server/deploy/steps.py) → LaneStatus (web/src/pipeline/types.ts).
# "pending" and "unrun" are watch-states: the tip is not known-broken, but nothing
# should deploy on it yet. "unavailable" (and anything unknown) is blind, never a
# false green — a lane that reads green while the verdict is unreadable would let
# the header roll up to "all clear" with master actually mid-run.
_VERDICT_TO_LANE = {
    "green": "green",
    "red": "red",
    "pending": "amber",
    "unrun": "amber",
    "unavailable": "blind",
}


def main_lane_health(pending: dict) -> dict:
    """``laneHealth`` for one repo from the controller's ``pending`` block.

    ``tipCi`` is the tip's own verdict; pre-green-frontier controllers shipped only
    ``ci``, which then equalled it. ``ci`` alone can read "green" for a red tip
    (an older pending commit is deployable), so it is only a fallback.
    """
    verdict = str(pending.get("tipCi") or pending.get("ci") or "unavailable")
    return {
        "main": _VERDICT_TO_LANE.get(verdict, "blind"),
        "tipSha": pending.get("targetSha") or None,
        "tipCi": verdict,
    }


def lane_health_ctx(status: dict | None) -> dict[str, dict]:
    """``{repo: laneHealth}`` from one ``/status`` payload of the deploy controller.

    The controller names the checkout it watches (``repo`` = origin slug). Without
    that name the verdict cannot be attributed to a repo, so an older controller
    (or an unreachable one → ``None``) yields no claim at all — the lane stays
    blind rather than pinning master's verdict on the wrong repository.
    """
    if not status:
        return {}
    repo = status.get("repo")
    pending = status.get("pending")
    if not repo or not isinstance(pending, dict):
        return {}
    return {str(repo): main_lane_health(pending)}


# statusCheckRollup.state → the ci_verdict vocabulary above, so the lane renders a
# GitHub-read tip through the same ``ciLabel`` words as a controller-read one.
# EXPECTED is a required status context nothing has reported yet: still pending.
_ROLLUP_TO_VERDICT = {
    "SUCCESS": "green",
    "FAILURE": "red",
    "ERROR": "red",
    "PENDING": "pending",
    "EXPECTED": "pending",
}


def tip_lane_health(tip: MainTip | None) -> dict | None:
    """``laneHealth`` for a repo the deploy controller does not watch (#3733).

    ``None`` is a repo whose reading went stale (the tip query kept failing): blind,
    never its last green. A tip with no rollup at all (a repo without CI) makes no
    claim, as before — "no signal" for a repo that has none would pin the header
    to blind forever. An open main-red issue reads red whatever the tip says.
    """
    if tip is None:
        return {"main": "blind", "tipSha": None, "tipCi": "unavailable"}
    if tip.rollup is None and not tip.red_issues:
        return None
    verdict = _ROLLUP_TO_VERDICT.get(tip.rollup or "", "unavailable")
    out: dict = {"main": "red" if tip.red_issues else _VERDICT_TO_LANE[verdict],
                 "tipSha": tip.sha, "tipCi": verdict}
    if tip.red_issues:
        out["mainRedIssue"] = tip.red_issues[0]
        if tip.escalated:
            out["mainRedEscalated"] = True
    return out


def merge_lane_health(tip_ctx: dict[str, dict], controller_ctx: dict[str, dict]) -> dict[str, dict]:
    """The frame's ``{repo: laneHealth}``: the GitHub tip reading for every repo,
    overridden by the deploy controller's verdict for the repo it watches. The
    match is case-insensitive (GitHub slugs are), so the controller's repo never
    carries two readings."""
    owned = {r.lower() for r in controller_ctx}
    return {**{r: h for r, h in tip_ctx.items() if r.lower() not in owned}, **controller_ctx}


def controller_deploy_snapshot(status: dict | None) -> dict[str, dict]:
    """``{repo: deploy}`` synthesized for the deploy controller's own repo (#1548).

    ``server/api/pipeline.py:_deploy_ctx`` only builds a ``deploy`` block for repos
    with a ``RepoDeployConfig`` (environment health URLs the env watcher polls).
    ViberPit's own rollout goes through this deploy controller instead — it has no
    such config — so its Deploy lane read "not wired" while the banner above it was
    offering "Deploy now" for the same repo. This mirrors ``lane_health_ctx``'s
    attribution (``status.repo``) to turn the controller's own ``pending`` snapshot
    into one advisory env entry: "prod-edge" is live at ``liveSha`` (the running
    edge answered, so it counts as reachable), with ``awaitingProd`` the commit
    count a deploy right now would ship — ``deployableCount`` when the tip (or an
    older green frontier) is deployable, else every pending commit.
    """
    if not status:
        return {}
    repo = status.get("repo")
    pending = status.get("pending")
    if not repo or not isinstance(pending, dict):
        return {}
    commits = pending.get("commits")
    awaiting_prod = pending.get("deployableCount") or (
        len(commits) if isinstance(commits, list) else 0)
    return {str(repo): {
        "envs": [{"name": "prod-edge", "liveSha": pending.get("liveSha") or None,
                  "reachable": True}],
        "awaitingQa": 0,
        "awaitingProd": awaiting_prod,
    }}
