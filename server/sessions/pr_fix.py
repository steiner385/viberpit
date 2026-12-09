"""Pure helpers for the PR auto-fix feature: the policy-mode vocabulary and the
branch-aware fix prompt. No I/O — kept pure so it's trivially testable and so the
orchestrator method that wires it stays small.

Engine-neutral by construction (Phase 7, #1267): every instruction is a git/gh
fact that holds for any native agent. The one engine-specific detail, the commit
attribution trailer, comes from ``server.sessions.completion.commit_trailer`` —
a Codex session must not be told to co-author its commits as Claude.
"""
from __future__ import annotations

from viberpit.engines import AgentEngine

from server.github.pr_status import HUMAN_HOLD_LABEL, PullRequestInfo
from server.sessions.completion import commit_trailer

# The single source of truth for the pr-doctor mode vocabulary. The orchestrator
# validates the pr-doctor automation registry row's `mode` against this set.
VALID_AUTOFIX_MODES: frozenset[str] = frozenset({"off", "propose", "auto"})


def _head_branch(pr: PullRequestInfo) -> str:
    """The PR's head branch for a push refspec, or a placeholder naming where to
    read it when the cached info predates ``head_ref``."""
    return pr.head_ref or f"<head branch from `gh pr view {pr.number} --json headRefName`>"


def _checkout_step(pr: PullRequestInfo) -> str:
    """Check the PR out under a LOCAL name of its own (#2995). A bare
    ``gh pr checkout N`` names the local branch after the PR head, which git
    refuses when another worktree already holds that branch — the original
    session's, usually. ``--branch`` still tracks ``origin/<head>``, so the push
    below and the completion gate's upstream link (``worktrees.push_evidence``)
    both land on the PR itself rather than on a new branch that would invite a
    duplicate PR."""
    return (
        f"Check out the PR branch first — your worktree HEAD may have moved on, and "
        f"the PR's own branch may be checked out in another worktree, so use a local "
        f"name of your own: `gh pr checkout {pr.number} --branch pr-{pr.number}` "
        f"(if git says `pr-{pr.number}` is already used by another worktree, pick "
        f"another local name). It tracks `origin/{_head_branch(pr)}`; push to the PR "
        f"with an explicit refspec — `git push origin HEAD:{_head_branch(pr)}` — never "
        f"a bare `git push`, and never open a new PR: the existing PR #{pr.number} is "
        f"the deliverable."
    )


def _merge_state_step(pr: PullRequestInfo) -> str:
    """Leave the PR's merge state as the dispatch found it (#3072). A fix or
    conflict session's own completion workflow says "arm auto-merge", so the
    prompt must say otherwise: a session re-armed cairnea/KinDash#19061, held
    with ``hold:human`` for owner review, and sent it into the merge queue. Only a
    PR already armed stays armed — and a push leaves it armed on its own."""
    if pr.human_hold:
        return (
            f"This PR carries the `{HUMAN_HOLD_LABEL}` label: a human owns its merge. "
            f"Do NOT arm auto-merge, run `gh pr merge` in any form, mark it ready, or "
            f"remove the label — this overrides any completion workflow that says to "
            f"arm auto-merge. Pushing the fix is the whole deliverable."
        )
    if pr.auto_merge_enabled or pr.in_merge_queue:
        return (
            "Auto-merge was already armed when you were dispatched and stays armed "
            "through your push — do not run `gh pr merge`. If it was disarmed while you "
            "worked, re-arm it only if the PR is still not a draft and still has no "
            f"`{HUMAN_HOLD_LABEL}` label (the tool layer refuses `gh pr merge` on a "
            "held PR)."
        )
    return (
        "Auto-merge was NOT armed when you were dispatched — do not arm auto-merge "
        "(`gh pr merge --auto`) and do not mark the PR ready; whoever owns the PR "
        "decides when it merges. This overrides any completion workflow that says to "
        "arm auto-merge. If it is a draft, it stays one: a session may mark ready only "
        "a draft it opened itself, and the tool layer refuses `gh pr ready` on any "
        "other — ask the owner to click Ready instead."
    )


def build_pr_fix_prompt(
    repo: str, pr: PullRequestInfo, *,
    engine: AgentEngine | str = AgentEngine.CLAUDE_CODE,
) -> str:
    """A system-originated prompt instructing the owning session to restore a
    failing PR.

    Branch-aware on purpose: ViberPit's completion workflow moves the worktree
    onto a fresh feat/* branch after opening a PR, so by the time an older PR's
    CI fails the worktree HEAD is usually NOT on the PR's branch. The prompt
    therefore tells the agent to check the PR branch out FIRST rather than
    assuming the current diff is the PR.
    """
    return (
        f"Your pull request {repo}#{pr.number} (\"{pr.title}\") has failing CI checks. "
        f"Investigate and restore it.\n\n"
        f"Steps:\n"
        f"1. {_checkout_step(pr)}\n"
        f"2. Inspect what's red: `gh pr checks {pr.number}` and reproduce the failing "
        f"job locally (run the relevant tests/lint/build).\n"
        f"3. Fix the root cause, commit, and push "
        f"(`git push origin HEAD:{_head_branch(pr)}`) so CI re-runs. End the commit "
        f"message with:\n"
        f"   `{commit_trailer(engine)}`\n"
        f"4. {_merge_state_step(pr)}\n"
        f"5. Briefly report what was broken and what you changed.\n\n"
        f"PR: {pr.url}"
    )


def build_conflict_fix_prompt(
    repo: str, pr: PullRequestInfo, *,
    engine: AgentEngine | str = AgentEngine.CLAUDE_CODE,
) -> str:
    """A system-originated prompt instructing the owning session to resolve a
    merge conflict on a PR.

    Branch-aware, mirroring ``build_pr_fix_prompt``: ViberPit's completion
    workflow moves the worktree onto a fresh feat/* branch after opening a PR, so
    the worktree HEAD is usually NOT on the PR's branch by the time a conflict is
    detected. The prompt therefore tells the agent to check the PR branch out
    FIRST, then rebase onto (or merge) the base branch, resolve the conflicts,
    run the tests, commit, and push. Pure (no I/O), returns a string.
    """
    return (
        f"Your pull request {repo}#{pr.number} (\"{pr.title}\") has a MERGE CONFLICT "
        f"with its base branch and cannot be merged. Resolve it.\n\n"
        f"Steps:\n"
        f"1. {_checkout_step(pr)}\n"
        f"2. Bring in the base branch and rebase onto it (prefer rebase; fall back to "
        f"merge if a rebase is unwieldy): `git fetch origin` then "
        f"`git rebase origin/<base>` (or `git merge origin/<base>`).\n"
        f"3. Resolve every conflict by hand — reconcile both sides, don't blindly "
        f"discard either. Remove all conflict markers.\n"
        f"4. Run the tests/lint/build to confirm the resolution is correct.\n"
        f"5. Commit the resolution and push (a rebase needs "
        f"`git push --force-with-lease origin HEAD:{_head_branch(pr)}`; a merge is a "
        f"plain `git push origin HEAD:{_head_branch(pr)}`) so the PR "
        f"becomes mergeable and CI re-runs. End the commit message with:\n"
        f"   `{commit_trailer(engine)}`\n"
        f"6. {_merge_state_step(pr)}\n"
        f"7. Briefly report which files conflicted and how you reconciled them.\n\n"
        f"PR: {pr.url}"
    )


def build_stuck_checks_prompt(
    repo: str, pr: PullRequestInfo, *,
    engine: AgentEngine | str = AgentEngine.CLAUDE_CODE,
) -> str:
    """A system-originated prompt for a PR whose checks keep hanging (#3723). Pure.

    PR Doctor reaches this only after its capped cancel-and-re-runs at this head
    did not clear the hang, so a plain re-run is already ruled out: the session's
    job is to find why the job never reports — the change itself (a test that
    deadlocks, a step waiting on input), or the CI infrastructure."""
    stuck = [c.name for c in pr.checks_detail if c.conclusion in ("pending", "cancelled")]
    names = ", ".join(f"`{n}`" for n in stuck) or "some of its checks"
    return (
        f"Your pull request {repo}#{pr.number} (\"{pr.title}\") has CI that never "
        f"finishes: {names} did not report for over two hours, and PR Doctor already "
        f"cancelled and re-ran the stuck workflow runs at this head without clearing it. "
        f"Investigate the hang.\n\n"
        f"Steps:\n"
        f"1. {_checkout_step(pr)}\n"
        f"2. Find the stuck run and job: `gh pr checks {pr.number}`, then "
        f"`gh run view <run-id>` and `gh run view <run-id> --log` (or the job's live log) "
        f"to see the last step that made progress.\n"
        f"3. Decide whether THIS change causes the hang (a test that deadlocks or waits "
        f"forever, a step blocked on input, an unbounded retry loop, a job matrix that "
        f"never schedules). Reproduce it locally where you can.\n"
        f"4. If the change causes it, fix the root cause, commit, and push "
        f"(`git push origin HEAD:{_head_branch(pr)}`) so CI re-runs. End the commit "
        f"message with:\n"
        f"   `{commit_trailer(engine)}`\n"
        f"5. If it is NOT this change (runner outage, billing or quota refusal, a "
        f"workflow on the base branch that hangs for every PR), change nothing on this "
        f"branch: report the evidence so a human can fix CI itself.\n"
        f"6. {_merge_state_step(pr)}\n"
        f"7. Briefly report where it hung and what you changed (or why nothing).\n\n"
        f"PR: {pr.url}"
    )


def build_queue_group_fix_prompt(
    repo: str, pr: PullRequestInfo, *, jobs: tuple[str, ...] | list[str],
    paths: tuple[str, ...] | list[str] = (), earlier: int | None = None,
    group_sha: str | None = None, recurrent_groups: int = 0,
    engine: AgentEngine | str = AgentEngine.CLAUDE_CODE,
) -> str:
    """A system-originated prompt for a PR that is green on its own head but broke
    its merge-queue group (#3617). Pure.

    *recurrent_groups* > 0 means the blame rests on the same failure recurring in
    that many groups whose only common member is this PR (#3683): its own CI most
    likely never ran the failing test, so the session is told so.

    The fix lives on THIS PR's branch: the failure is the combination of its
    change with main (or, for a pair, with *earlier*), and it may need a test
    change that only makes sense alongside its own change."""
    job_list = ", ".join(f"`{j}`" for j in jobs) or "the merge-group checks"
    where = (f" The failing checks point at: {', '.join(f'`{p}`' for p in paths[:10])}."
             if paths else "")
    group = f" (merge-group commit `{group_sha[:12]}`)" if group_sha else ""
    if recurrent_groups:
        where += (
            f" The same failure recurred in {recurrent_groups} merge groups whose only "
            f"common member is this PR, so it is this change — even though its own "
            f"PR-level CI is green: that CI most likely did not run the failing test "
            f"(affected-test selection skips suite-wide invariants). Run the failing "
            f"test directly rather than trusting the PR's checks.")
    if earlier is not None:
        cause = (
            f"It passes on its own and so does {repo}#{earlier} ahead of it in the queue, "
            f"but together they fail {job_list}{group} — a semantic conflict between the "
            f"two changes. Fix it on THIS PR: reproduce on top of #{earlier} "
            f"(`git fetch origin pull/{earlier}/head && git merge --no-commit FETCH_HEAD`, "
            f"then abort the merge once you have the failure) and change this PR so it "
            f"works both with and without #{earlier}. Push only this PR's own changes.")
    else:
        cause = (
            f"Its own CI is green, but its merge-queue group{group} fails {job_list}: the "
            f"change breaks when combined with the latest main. Reproduce by rebasing onto "
            f"`origin/<base>` (or merging it) and running the failing job's tests.")
    return (
        f"Your pull request {repo}#{pr.number} (\"{pr.title}\") broke the merge queue. "
        f"{cause}{where}\n\n"
        f"Steps:\n"
        f"1. {_checkout_step(pr)}\n"
        f"2. Read the failing job's log in the merge-group run (`gh run list "
        f"--event merge_group`, then `gh run view <id> --log-failed`) and reproduce it "
        f"locally against the combination above.\n"
        f"3. If it does not reproduce and the log shows an infrastructure or timing "
        f"failure, it may be a flake: say so in your report and change nothing.\n"
        f"4. Otherwise fix the root cause on this PR (often a test that still expects "
        f"what this change removed), commit, and push "
        f"(`git push --force-with-lease origin HEAD:{_head_branch(pr)}` after a rebase, "
        f"else `git push origin HEAD:{_head_branch(pr)}`). A push takes the PR out of the "
        f"queue; it re-enters once its CI is green. End the commit message with:\n"
        f"   `{commit_trailer(engine)}`\n"
        f"5. {_merge_state_step(pr)}\n"
        f"6. Briefly report what broke the group and what you changed.\n\n"
        f"PR: {pr.url}"
    )


def build_consolidation_prompt(
    repo: str, base: str, prs: list[PullRequestInfo], *,
    engine: AgentEngine | str = AgentEngine.CLAUDE_CODE,
) -> str:
    """A system-originated prompt instructing a fresh session to consolidate
    several open PRs into ONE new PR (saving CI). Pure (no I/O).

    Mirrors build_pr_fix_prompt/build_conflict_fix_prompt: explicit, branch-aware,
    and self-contained because no human will attach to steer the session.

    Never given a ``hold:human`` PR: closing a held original is a human's call,
    so ``_pr_doctor_consolidate`` refuses the set before a prompt is built, and
    no session is ever told to apply a hold label (a repo such as cairnea/KinDash
    makes it a hard merge gate only its owner can lift)."""
    held = [p.number for p in prs if p.human_hold]
    if held:
        raise ValueError(f"cannot consolidate {HUMAN_HOLD_LABEL} PRs: {held}")
    nums = ", ".join(f"#{p.number}" for p in prs)
    listing = "\n".join(f"  - #{p.number} \"{p.title}\" ({p.url})" for p in prs)
    closes = " ".join(f"Closes #{p.number}" for p in prs)
    finish = "open the PR non-draft and arm auto-merge (`gh pr merge --squash --auto`)."
    branch = f"consolidate/{'-'.join(str(p.number) for p in prs)}"
    return (
        f"Consolidate {len(prs)} open pull requests in {repo} into ONE new PR to "
        f"save CI. The PRs to combine ({nums}):\n{listing}\n\n"
        f"Steps:\n"
        f"1. `git fetch origin`, then create a fresh branch off the base: "
        f"`git checkout -b {branch} origin/{base}`.\n"
        f"2. Bring each PR's changes onto this branch — `gh pr checkout <n>` to "
        f"inspect, then cherry-pick or merge its commits. Resolve conflicts by "
        f"reconciling BOTH sides (never blindly discard). Run the tests/lint/build "
        f"after each so you know which PR introduced any breakage. End every commit "
        f"message with:\n"
        f"   `{commit_trailer(engine)}`\n"
        f"3. Push the branch and open ONE consolidated PR whose body summarizes the "
        f"combined change and lists every original with a closing keyword: {closes}\n"
        f"4. Close each original PR with a linking comment — for each number run "
        f"`gh pr close <n> --comment \"Superseded by the consolidated PR.\"`.\n"
        f"5. Follow the project completion workflow: the branch is already off "
        f"origin/{base}; {finish}\n"
        f"6. Report the consolidated PR number and which originals you closed."
    )
