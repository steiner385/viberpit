"""Assemble Finding objects from analyzer outputs. Pure."""
from __future__ import annotations

import json as _json

from viberpit import brand

from .main_red import KIND as MAIN_RED_KIND
from .scheduled_red import KIND as SCHEDULED_RED_KIND
from .types import Finding, GateThresholds


def issue_body(title: str, detail: dict, *, regression_of: int | None = None) -> str:
    """The ci-doctor GitHub issue body for a finding — the single source of truth
    shared by the loop's auto-filing and the manual "File issue" action (#465).

    ``regression_of`` is the number of the issue this finding was filed and closed
    under before it came back (#1433): a recurrence files a fresh issue linking its
    predecessor rather than reopening it, so the link is the only thing carrying
    that history."""
    back = f"Recurrence of #{regression_of}, which was closed when this finding last resolved.\n\n" \
        if regression_of is not None else ""
    return (f"{title}\n\n{back}```json\n{_json.dumps(detail or {}, indent=2)}\n```\n\n"
            f"Filed by the {brand.NAME} CI/CD Doctor (propose mode).")

def recurrence_comment(title: str, detail: dict) -> str:
    """The comment posted when a finding recurs while its issue is STILL open —
    the narrow case where the doctor resolved the finding but the close never
    confirmed (#1433). A recurrence after a confirmed close files a fresh issue
    instead; see ``issue_body(regression_of=…)``."""
    return (f"Recurred before this issue was closed: {title}\n\n"
            f"```json\n{_json.dumps(detail or {}, indent=2)}\n```\n\n"
            f"Re-detected by the {brand.NAME} CI/CD Doctor.")


_MIN_SHAS_FOR_FLAKE = 3  # fewer distinct shas is too little evidence to accuse a test

_TRANSITION_TITLES = {
    "graduate": "stable — propose graduating to a required check",
    "demote": "flaky — propose demoting from required checks",
    "retire": "long-term noisy advisory — propose retiring or reassigning",
}


def flaky_test_findings(repo: str, flake_by_test: dict[str, tuple[float, int]],
                        *, th: GateThresholds,
                        messages: dict[str, str] | None = None) -> list[Finding]:
    messages = messages or {}
    out = []
    for test_id, (pct, shas) in sorted(flake_by_test.items()):
        if pct < th.flaky_test_min_pct or shas < _MIN_SHAS_FOR_FLAKE:
            continue
        detail: dict = {"flake_pct": pct, "shas": shas}
        if messages.get(test_id):  # a concrete failure message, when one was parsed
            detail["message"] = messages[test_id]
        out.append(Finding(kind="flaky_test", repo=repo, key=test_id,
                           title=f"flaky test: {test_id} ({pct:.1f}% of shas)",
                           detail=detail))
    return out


# A graduation verdict is a *candidate* surfaced via the counts + activity event;
# there is nothing for a human to "fix", so it must not spawn a ci-doctor issue.
# Demote/retire are actionable (a required check went flaky / an advisory is noise).
_NON_ACTIONABLE_VERDICTS = frozenset({"graduate"})
# The finding KINDS that carry actionable=False. ``Finding.actionable`` is not
# persisted on the ci_finding row, so the card's "File issue" query
# (``orchestrator.cicd_actionable_findings``) excludes by kind — derived here,
# from the same table, so the two can't disagree.
NON_ACTIONABLE_KINDS: frozenset[str] = frozenset(
    f"{v}_check" for v in _NON_ACTIONABLE_VERDICTS)
# Kinds whose rows a loop other than the 900 s analyzer pass opens, files and
# resolves (the red-default-branch episode, ``cicd.main_red``, and the red
# scheduled-workflow episode, ``cicd.scheduled_red``). The doctor's
# reconcile must not resolve them as "absent from fresh", and the card's manual
# "File issue" must not race the loop's own filing.
LOOP_OWNED_KINDS: frozenset[str] = frozenset({MAIN_RED_KIND, SCHEDULED_RED_KIND})


def check_transition_findings(repo: str, verdicts: dict[str, str]) -> list[Finding]:
    return [Finding(kind=f"{verdict}_check", repo=repo, key=check,
                    title=f"check `{check}`: {_TRANSITION_TITLES[verdict]}",
                    detail={"check": check, "verdict": verdict},
                    actionable=verdict not in _NON_ACTIONABLE_VERDICTS)
            for check, verdict in sorted(verdicts.items())]


def missing_junit_finding(repo: str) -> Finding:
    return Finding(kind="missing_junit", repo=repo, key="junit",
                   title="CI emits no JUnit artifacts — test-level sensing is blind",
                   detail={"fix": "emit --junitxml artifacts named junit-* (see plan A)"})
