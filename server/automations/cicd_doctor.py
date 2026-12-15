"""The cicd-doctor automation: system-level CI health — flaky tests, advisory-
check graduation, waste. Proactive/per-system, where pr-doctor is reactive/
per-PR (it never touches an individual PR).

v1 (``propose``, this module's loop) never mutates: every verdict is a finding row
+ optional ci-doctor GitHub issue. v2 (spec 2026-10-31, ``cicd/systemic_loop.py``)
adds systemic-red incidents: ``propose`` alerts and files one incident issue;
``correct`` also dispatches a fix session and sets the issue-borne brake (the
``ci:systemic-red`` label + body marker the repo's merge gate reads), each behind
its own bool. Neither mode ever touches the merge queue itself. The same loop also
watches each default-branch tip (#3667, ``cicd/main_red.py``): ``correct`` re-runs a
red tip's failed jobs once and dispatches one fix-forward session per red episode;
``propose`` only records the ``main_red`` finding and alerts. Failing non-PR workflow
runs (nightly ``schedule``, ``workflow_dispatch``; #3745, ``cicd/scheduled_red.py``) get
the same treatment per workflow as ``scheduled_red`` findings."""
from __future__ import annotations

from .context import observation_failed, publish_observation

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, Awaitable, Callable

from viberpit import gitrepos

from .base import AutomationStatus, ConfigField
from .cicd.junit import JUnitCase
from .engine_policy import EnginePolicy
from .issue_filing import Decision, Linked, apply, decide
from server.github.host_failures import is_transient_github_edge_failure, log_gh_failure
from server.obs.logdedupe import LogThrottle, log_event_throttled

log = logging.getLogger(__name__)

# Rows folded per drain-loop batch (_rollup_passed drains batch-by-batch until
# the backlog is empty or the tick's budget is spent). Bounds the transaction so
# a batch never rewrites millions of rows at once. The fold/delete use
# id.in_([...]), one bound parameter per row — kept well under SQLite's
# 32766-parameter ceiling (20_000 was only 1.6x away from it).
_ROLLUP_BATCH = 10_000

# Bound Python/SQLAlchemy parameter preparation per event-loop turn, independently
# of artifact size. Inserts stay in the run ingestion transaction.
_INGEST_BATCH = 500


def _decide(linked: Linked | None, now: datetime) -> Decision:
    """``issue_filing.decide`` with the two knobs the doctor does not have.

    It has no daily cap — `file_issues` is its only filing gate, and its findings are
    already rate-limited by the analyzers' evidence thresholds — so every decision is
    offered a free slot. `comment_every` is inert: the doctor never passes a
    `last_commented_at`, which decide() short-circuits on before it reads the gap.
    """
    return decide(linked, cap_remaining=1, comment_every=timedelta(0), now=now)


def _junit_last_attempts(
    artifacts: list[tuple[str, bytes]],
) -> tuple[dict[tuple[str, str], JUnitCase], int]:
    """Pure parsing/dedup work for a worker thread; never receives a DB session."""
    from .cicd.junit import parse_junit_xml

    last_attempt: dict[tuple[str, str], JUnitCase] = {}
    malformed = 0
    for suite, xml in artifacts:
        try:
            cases = parse_junit_xml(xml)
        except ValueError:
            malformed += 1
            continue
        # Retries, including duplicate suite artifacts, keep the LAST outcome.
        # The suite is part of the key to preserve independently sharded tests.
        for case in cases:
            last_attempt[(suite, case.test_id)] = case
    return last_attempt, malformed


class CicdDoctor:
    id = "cicd-doctor"
    name = "CI/CD Doctor"
    work_class = "maintenance"
    description = ("Watches CI health across repos: flaky tests, advisory-check "
                   "stability and graduation, workflow waste, systemic merge-queue reds "
                   "and a red default branch.")
    modes: tuple[str, ...] = ("off", "propose", "correct")
    #: An enabled row with no (or an unknown) mode runs this (``default_mode_of``).
    default_mode = "propose"
    # Audited engine ceiling (Phase 7, Task 7.1). This origin has no Codex
    # acceptance evidence, so it launches Claude only. Widening it is a
    # reviewable one-line change gated on its acceptance suite passing.
    engine_policy: EnginePolicy = EnginePolicy.CLAUDE_ONLY
    config_schema = [
        ConfigField(key="enabled_repos", essential=True, label="Repositories", type="repo-multiselect",
                    default=[], help="Limit to these repos (empty = all managed repos)."),
        ConfigField(key="file_issues", essential=True, label="File GitHub issues", type="bool", default=True,
                    help="Actionable findings become ci-doctor labeled issues."),
        ConfigField(key="min_window_days", label="Graduation window (days)", type="int",
                    default=21,
                    help="Minimum observation period (days) before an advisory check can graduate to required."),
        ConfigField(key="min_runs", label="Graduation min runs", type="int", default=30,
                    help="Minimum CI runs in the window required before graduation is considered."),
        ConfigField(key="max_flake_pct", label="Graduation max flake %", type="int", default=2,
                    help="Maximum flake rate (%) a check may have and still qualify for graduation."),
        ConfigField(key="max_p95_minutes", label="Graduation max p95 (min)", type="int",
                    default=10,
                    help="Maximum p95 runtime (minutes) a check may have and still qualify for graduation."),
        ConfigField(key="demote_flake_pct", label="Demotion flake %", type="int", default=5,
                    help="Flake rate (%) that triggers demotion — must be sustained over the demotion window (hysteresis vs graduation)."),
        ConfigField(key="demote_window_days", label="Demotion window (days)", type="int",
                    default=7,
                    help="Look-back window (days) over which demotion flake rate is measured."),
        ConfigField(key="retire_days", label="Retirement age (days)", type="int", default=60,
                    help="Advisory checks not seen in any CI run for this many days are flagged for retirement."),
        ConfigField(key="flaky_test_min_pct", label="Flaky-test threshold %", type="int",
                    default=2,
                    help="Tests flaking above this rate (%) are surfaced as actionable findings."),
        ConfigField(key="retention_days", label="History retention (days)", type="int",
                    default=90,
                    help="CI run history older than this is pruned from the local database."),
        ConfigField(key="raw_retention_days", label="Raw test-result window (days)",
                    type="int", default=7,
                    help="Keep individual passed/skipped test rows this long, then fold "
                         "them into per-day counts. Failed rows are kept raw for the "
                         "full retention window."),
        # Systemic red (v2). Defaults mirror cicd.systemic_loop.DEFAULTS.
        ConfigField(key="systemic_window_min", label="Systemic window (min)", type="int",
                    default=60, min=1,
                    help="Merge-queue failures within this window count toward a systemic red."),
        ConfigField(key="systemic_min_prs", label="Systemic min PRs", type="int", default=3,
                    min=2,
                    help="Distinct PRs failing the same job before it is a systemic red."),
        ConfigField(key="systemic_rollup_jobs", label="Rollup jobs", type="string",
                    default="ci,ci-gate",
                    help="Comma-separated aggregate jobs that are never the failing job itself."),
        ConfigField(key="systemic_external_feed_jobs", label="External-feed jobs (regex)",
                    type="string", default="^security: audit$",
                    help="Jobs whose red comes from an outside feed (advisories), not a PR."),
        ConfigField(key="systemic_quiet_clear_min", label="Quiet clear (min)", type="int",
                    default=90, min=1,
                    help="An incident with no new failure for this long clears on its own."),
        ConfigField(key="systemic_brake_ttl_min", label="Brake TTL (min)", type="int",
                    default=240, min=1,
                    help="Brake expiry, pushed forward each tick while the incident is live."),
        ConfigField(key="systemic_brake_max_min", label="Brake ceiling (min)", type="int",
                    default=600, min=1,
                    help="The brake is lifted for good after this long, even if still red."),
        ConfigField(key="systemic_dispatch_fix", label="Dispatch fix sessions", type="bool",
                    default=True,
                    help="Correct mode: dispatch one fix session per braking incident."),
        ConfigField(key="systemic_brake", label="Brake the queue", type="bool", default=True,
                    help="Correct mode: set the issue-borne merge-queue brake."),
        ConfigField(key="systemic_max_fix_sessions_per_day", essential=True,
                    label="Max fix sessions per day", type="int", default=3, min=0,
                    help="Per-repo daily cap on fix sessions (systemic and red default "
                         "branch together)."),
        # Red default branch (#3667). Defaults mirror cicd.systemic_loop.DEFAULTS.
        ConfigField(key="main_red_detect", label="Detect a red default branch", type="bool",
                    default=True,
                    help="Watch each repo's default-branch push CI; a required check (or, "
                         "when no required check runs on push, the push rollup job) that "
                         "stays red after one re-run becomes a main_red finding (no merge "
                         "queue needed)."),
        ConfigField(key="main_red_dispatch_fix", label="Fix a red default branch",
                    type="bool", default=True,
                    help="Correct mode: dispatch one fix session per red episode, briefed "
                         "to revert the culprit first (counts toward the daily fix-session "
                         "cap). Propose mode: the card's Dispatch fix starts it."),
        ConfigField(key="main_red_grace_min", label="Red default branch grace (min)",
                    type="int", default=30, min=0,
                    help="Minimum time the branch must stay red (and past its re-run) "
                         "before it is a finding; also how long an ended fix session gets "
                         "for its PR to land before escalation."),
        ConfigField(key="main_red_escalate_after_min",
                    label="Red default branch escalation (min)", type="int", default=180,
                    min=0,
                    help="Escalate to the owner (push + digest) when the branch is still red "
                         "this long after it first went red, or after its fix session ends "
                         "(0 = only on a session ending)."),
        # Red scheduled / non-PR workflow runs (#3745). Defaults mirror
        # cicd.systemic_loop.DEFAULTS.
        ConfigField(key="scheduled_red_detect", label="Detect red scheduled workflows",
                    type="bool", default=True,
                    help="Watch non-PR workflow runs (nightly, manual dispatch); a workflow "
                         "whose latest run stays red after one re-run becomes a "
                         "scheduled_red finding."),
        ConfigField(key="scheduled_red_dispatch_fix", label="Fix red scheduled workflows",
                    type="bool", default=True,
                    help="Correct mode: dispatch one fix session per red workflow episode "
                         "(counts toward the daily fix-session cap)."),
        ConfigField(key="scheduled_red_events", label="Scheduled-red events", type="string",
                    default="schedule,workflow_dispatch",
                    help="Comma-separated workflow-run events to watch (e.g. schedule, "
                         "workflow_dispatch, repository_dispatch, push). push only counts "
                         "on non-default branches; the default branch is the red-default-"
                         "branch check's."),
        ConfigField(key="scheduled_red_workflows", label="Scheduled-red workflows (regex)",
                    type="string", default="",
                    help="Only workflows whose name matches this regex open a finding "
                         "(empty = all; an invalid regex matches none)."),
        ConfigField(key="scheduled_red_grace_min", label="Scheduled-red grace (min)",
                    type="int", default=15, min=0,
                    help="Minimum time a workflow must stay red (and past its re-run) "
                         "before it is a finding."),
        ConfigField(key="thrash_min_failed_per_hour", label="Thrash min failed/hour",
                    type="int", default=6, min=1,
                    help="Failed merge-queue runs per hour before queue thrash is reported."),
        ConfigField(key="aws_alarm_prefix", label="AWS alarm prefix", type="string",
                    default="",
                    help="CloudWatch alarms with this name prefix are bridged as spend "
                         "alarms (empty = off)."),
        ConfigField(key="aws_profile", label="AWS profile", type="string", default="",
                    help="AWS CLI profile for the alarm read (empty = the default chain)."),
    ]

    def status(self, ctx: Any) -> AutomationStatus:
        counts = getattr(ctx, "cicd_doctor_counts", None) if ctx is not None else None
        systemic = getattr(ctx, "cicd_systemic_counts", None) if ctx is not None else None
        incidents = int((systemic or {}).get("incidents", 0))
        braked = int((systemic or {}).get("braked", 0))
        main_red = int((systemic or {}).get("main_red", 0))
        scheduled_red = int((systemic or {}).get("scheduled_red", 0))
        if not counts and not incidents and not main_red and not scheduled_red:
            return AutomationStatus(text="idle", level="idle")
        counts = dict(counts or {})
        open_n, cand = counts.get("open", 0), counts.get("candidates", 0)
        errors = counts.get("errors", 0)
        bits = [f"{open_n} open finding(s)"]
        if cand:
            bits.append(f"{cand} graduation candidate(s)")
        if errors:
            bits.append(f"{errors} repo error(s)")
        if incidents:
            # Int-only: the web types counts as Record<string, number>.
            counts.update(systemic_incidents=incidents, systemic_braked=braked)
            bits.append(f"{incidents} systemic incident(s)"
                        + (f", {braked} braked" if braked else ""))
        if main_red:
            counts.update(main_red=main_red)
            bits.append(f"{main_red} red default branch(es)")
        if scheduled_red:
            counts.update(scheduled_red=scheduled_red)
            bits.append(f"{scheduled_red} red scheduled workflow(s)")
        if open_n or incidents or main_red or scheduled_red:
            level = "active"
        elif errors:
            level = "warn"
        else:
            level = "idle"
        return AutomationStatus(text=", ".join(bits), level=level, counts=counts)

    async def on_state_change(self, *, enabled: bool, mode: str | None,
                              config: dict, ctx: Any) -> None:
        # The orchestrator's loop reads mode/config each tick; nothing to start here.
        ...


def flake_counts_stmt(repo: str, since_ts: float):
    """SELECT (test_id, distinct_shas, shas_with_both_a_pass_and_a_fail) for *repo*.

    Collapses the whole window to ONE ROW PER TEST inside the database. The
    previous code streamed every raw attempt row into Python and folded it with
    ``test_flake_pcts``; on 2026-08-29 that was 14,530,499 rows for a single repo
    over a 7-day window (26.4M-row table). Because SQLAlchemy's async layer runs
    ORM row construction via greenlet on the CALLING thread, that fold happened on
    the daemon's event loop — 624 loop blocks in 12h, worst 99.02s, during which
    the daemon served nothing and every session socket hung.

    ``SELECT DISTINCT`` is not a substitute: 33,798 distinct tests x 320 distinct
    shas leaves ~10.8M distinct triples, barely a quarter off. The aggregate has
    to happen in SQL.

    Two levels, because flakiness is a property of a (test, sha) PAIR — a sha that
    shows both a pass and a fail — not of a single row:
      inner: one row per (test_id, head_sha), flagging whether it saw a pass / a fail
      outer: one row per test_id, counting shas and the both-flagged subset

    ``max(CASE ...)`` rather than ``bool_or``/``FILTER`` so the same statement runs
    on SQLite and Postgres alike (this DB is reconciled on both — see CLAUDE.md).
    Outcome filtering reuses the exported sets from ``stats`` so the SQL and the
    in-memory fold cannot drift.
    """
    from sqlalchemy import case, func, select

    from server.db.models import CiTestResult
    from .cicd.stats import FAIL_OUTCOMES, FLAKE_OUTCOMES, PASS_OUTCOMES

    saw_pass = func.max(case((CiTestResult.outcome.in_(sorted(PASS_OUTCOMES)), 1),
                             else_=0)).label("saw_pass")
    saw_fail = func.max(case((CiTestResult.outcome.in_(sorted(FAIL_OUTCOMES)), 1),
                             else_=0)).label("saw_fail")
    per_sha = (
        select(CiTestResult.test_id.label("test_id"), saw_pass, saw_fail)
        .where(CiTestResult.repo == repo,
               CiTestResult.created_ts >= since_ts,
               CiTestResult.outcome.in_(sorted(FLAKE_OUTCOMES)))
        .group_by(CiTestResult.test_id, CiTestResult.head_sha)
        .subquery()
    )
    return (
        select(
            per_sha.c.test_id,
            func.count().label("shas"),
            func.sum(case(((per_sha.c.saw_pass == 1) & (per_sha.c.saw_fail == 1), 1),
                          else_=0)).label("flaky_shas"),
        )
        .group_by(per_sha.c.test_id)
    )


def rollup_day_expr(dialect_name: str):
    """The YYYY-MM-DD UTC day bucket for ``CiTestResult.created_ts``, in SQL.

    Anti-drift contract: this must produce exactly what the Python reference
    ``datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")`` produced —
    every existing ``ci_test_daily`` row was bucketed by that expression, so a
    bucket that drifts (off-by-timezone, or truncating vs rounding a fractional
    second across midnight) would silently split history under duplicate day
    keys. Pinned by the boundary-timestamp oracle in test_cicd_rollup_drain (and
    on the real dialect by test_postgres_compat), like ``flake_counts_stmt``'s
    outcome sets (#791).

    No single expression runs on both dialects — SQLite reads epoch seconds via
    ``strftime(..., 'unixepoch')``, Postgres via ``to_timestamp`` (a timestamptz,
    shifted to UTC before formatting so the server TimeZone can't leak in) — so
    the caller passes the LIVE engine's dialect name, same rule as
    ``dialect_insert``.
    """
    from sqlalchemy import func

    from server.db.models import CiTestResult

    if dialect_name == "postgresql":
        return func.to_char(
            func.timezone("UTC", func.to_timestamp(CiTestResult.created_ts)),
            "YYYY-MM-DD")
    if dialect_name == "sqlite":
        return func.strftime("%Y-%m-%d", CiTestResult.created_ts, "unixepoch")
    raise RuntimeError(
        f"rollup_day_expr(): unsupported dialect {dialect_name!r} — only "
        "'sqlite' and 'postgresql' are supported")


def check_stats_stmt(repo: str, since_ts: float, *, now_ts: float,
                     demote_window_days: float, default_branch: str):
    """SELECT one row per check with everything ``check_stats`` needs, folded in SQL.

    ``check_stats`` used to fold a 90-day CiJob window (``ci_job``: 292,216 rows on
    2026-08-30) in pure Python. #791 moved the CiTestResult side into SQL but left
    this one materialized; the GIL-safe stall tracer (#793) then caught the loop
    wedged exactly here — 37.7s / 23.1s / 21.5s / 20.5s in one day, each freezing
    every edge request and session socket (#827). #828 ran the fold off the loop
    thread; this removes the fold entirely — the window collapses to one row per
    check inside the database, so only ~#checks rows (not 292k) are ever built into
    Python objects (SQLAlchemy's async layer constructs rows via greenlet on the
    CALLING thread — the loop — so the row COUNT, not just the fold, is what wedged).

    Grain: the raw rows collapse to per-(check, head_sha) first — flakiness is a
    property of a SHA (one that shows both a pass and a fail), not of a row — then
    to per check. Two order statistics the per-sha grain can't express are computed
    with window functions (``row_number``/``count`` over): the p95 of job durations,
    and the median timestamp that splits the flake-rising window. ``check_stats``
    indexes those as ``durations[min(len-1, ceil(0.95*(len-1)))]`` and
    ``ts[len//2]``; the first index equals ``19*len//20`` for every ``len >= 1``
    (pinned by ``test_p95_index_formula_matches_check_stats``), so no ``ceil``/
    ``min``/``LEAST`` — none reliably portable — is needed. Floor division (``//``)
    renders as integer division on both SQLite and Postgres, and ``row_number`` /
    ``count() OVER`` need only SQLite 3.25+.

    ``max(CASE ...)`` rather than ``bool_or``/``FILTER`` so the same statement runs
    on SQLite and Postgres alike (this DB is reconciled on both — see CLAUDE.md).
    Columns are coalesced to match ``JobObs``'s ``r.x or default`` construction, and
    outcome filtering reuses the exported sets from ``stats`` so the SQL and the
    in-memory fold cannot drift.
    """
    from sqlalchemy import and_, case, func, select

    from server.db.models import CiJob, CiRun
    from .cicd.stats import FAIL_OUTCOMES, PASS_OUTCOMES, PR_EVENTS

    recent_cut = now_ts - demote_window_days * 86400.0
    # Coalesce exactly as JobObs does (check=r.name or "", created_ts=r.created_ts
    # or 0.0, ...): a NULL conclusion must be KEPT (it is not "cancelled"/"skipped")
    # and read as neither pass nor fail, matching the in-memory fold row-for-row.
    conclusion = func.coalesce(CiJob.conclusion, "")
    is_pass = case((conclusion.in_(sorted(PASS_OUTCOMES)), 1), else_=0)
    is_fail = case((conclusion.in_(sorted(FAIL_OUTCOMES)), 1), else_=0)
    # The trigger event lives on the run. LEFT join: a job whose run row is gone
    # (retention races, legacy rows) still counts as a run, just not a PR run —
    # exactly JobObs's ``event=""`` default.
    is_pr = case((func.coalesce(CiRun.event, "").in_(sorted(PR_EVENTS)), 1), else_=0)
    jobs = (
        select(
            func.coalesce(CiJob.name, "").label("name"),
            func.coalesce(CiJob.head_sha, "").label("head_sha"),
            func.coalesce(CiJob.head_branch, "").label("head_branch"),
            func.coalesce(CiJob.duration_s, 0.0).label("duration_s"),
            func.coalesce(CiJob.created_ts, 0.0).label("created_ts"),
            is_pass.label("is_pass"),
            is_fail.label("is_fail"),
            is_pr.label("is_pr"),
        )
        .select_from(CiJob)
        .outerjoin(CiRun, CiRun.id == CiJob.run_id)
        .where(CiJob.repo == repo, CiJob.created_ts >= since_ts,
               conclusion.notin_(("cancelled", "skipped")))
        .cte("jobs")
    )
    j = jobs.c

    in_recent = j.created_ts > recent_cut
    on_default = j.head_branch == default_branch
    per_sha = (
        select(
            j.name.label("name"),
            j.head_sha.label("head_sha"),
            func.min(j.created_ts).label("sha_first_ts"),
            func.max(j.is_pass).label("saw_pass"),
            func.max(j.is_fail).label("saw_fail"),
            func.max(case((in_recent, 1), else_=0)).label("r_any"),
            func.max(case((and_(in_recent, j.is_pass == 1), 1), else_=0)).label("r_pass"),
            func.max(case((and_(in_recent, j.is_fail == 1), 1), else_=0)).label("r_fail"),
            func.max(case((and_(on_default, j.is_pass == 1), 1), else_=0)).label("d_pass"),
            func.max(case((and_(on_default, j.is_fail == 1), 1), else_=0)).label("d_fail"),
        )
        .group_by(j.name, j.head_sha)
        .cte("per_sha")
    )
    ps = per_sha.c

    # Median job timestamp per check == ts[len//2] in check_stats. row_number is
    # 1-based, the index 0-based, so the target row is len//2 + 1. Ties are safe:
    # the k-th ordered row carries the k-th smallest VALUE regardless of tie-break.
    ts_ranked = (
        select(
            j.name.label("name"),
            j.created_ts.label("created_ts"),
            func.row_number().over(partition_by=j.name, order_by=j.created_ts).label("rn"),
            func.count().over(partition_by=j.name).label("cnt"),
        ).cte("ts_ranked")
    )
    mid = (
        select(ts_ranked.c.name.label("name"), ts_ranked.c.created_ts.label("mid_ts"))
        .where(ts_ranked.c.rn == ts_ranked.c.cnt // 2 + 1)
        .cte("mid")
    )

    # p95 duration per check. See the docstring for why the index is 19*len//20.
    dur_ranked = (
        select(
            j.name.label("name"),
            j.duration_s.label("duration_s"),
            func.row_number().over(partition_by=j.name, order_by=j.duration_s).label("rn"),
            func.count().over(partition_by=j.name).label("cnt"),
        ).cte("dur_ranked")
    )
    p95 = (
        select(dur_ranked.c.name.label("name"), dur_ranked.c.duration_s.label("p95"))
        .where(dur_ranked.c.rn == (dur_ranked.c.cnt * 19) // 20 + 1)
        .cte("p95")
    )

    base = (
        select(
            j.name.label("name"),
            func.count().label("runs_total"),
            func.min(j.created_ts).label("min_ts"),
            func.max(j.created_ts).label("max_ts"),
            func.sum(j.is_pr).label("pr_runs_total"),
        )
        .group_by(j.name)
        .cte("base")
    )

    # first/second split the shas by whether their earliest job predates the median
    # job timestamp; the flake % of each half feeds check_stats' rising rule.
    before_mid = ps.sha_first_ts < mid.c.mid_ts
    both = and_(ps.saw_pass == 1, ps.saw_fail == 1)
    return (
        select(
            base.c.name.label("check"),
            base.c.runs_total.label("runs_total"),
            base.c.min_ts.label("min_ts"),
            base.c.max_ts.label("max_ts"),
            p95.c.p95.label("p95_duration_s"),
            func.count().label("shas_total"),
            func.sum(case((both, 1), else_=0)).label("flaky_shas"),
            func.sum(ps.r_any).label("recent_total"),
            func.sum(case((and_(ps.r_pass == 1, ps.r_fail == 1), 1), else_=0)).label("recent_flaky"),
            func.sum(case((and_(ps.d_fail == 1, ps.d_pass == 0), 1), else_=0)).label("default_branch_failures"),
            func.sum(case((before_mid, 1), else_=0)).label("first_total"),
            func.sum(case((and_(before_mid, both), 1), else_=0)).label("first_flaky"),
            func.sum(case((~before_mid, 1), else_=0)).label("second_total"),
            func.sum(case((and_(~before_mid, both), 1), else_=0)).label("second_flaky"),
            base.c.pr_runs_total.label("pr_runs_total"),
        )
        .select_from(base)
        .join(per_sha, ps.name == base.c.name)
        .join(mid, mid.c.name == base.c.name)
        .join(p95, p95.c.name == base.c.name)
        .group_by(base.c.name, base.c.runs_total, base.c.min_ts, base.c.max_ts, p95.c.p95,
                  base.c.pr_runs_total)
    )


def latest_failure_messages_stmt(repo: str, since_ts: float):
    """SELECT (test_id, message) — the most recent failing message per test.

    One row per test, not per attempt. The message is only ever shown attached to
    a flaky-test finding, so fetching every failing row to keep "whichever the scan
    saw last" was both unbounded and arbitrary; ``row_number()`` makes it bounded
    and deterministic (newest wins). Window functions are available on both
    SQLite (3.25+) and Postgres.

    The outcome filter stays ``failed``/``error`` — deliberately NARROWER than
    ``FAIL_OUTCOMES`` — to preserve the original behaviour exactly.
    """
    from sqlalchemy import func, select

    from server.db.models import CiTestResult

    rn = func.row_number().over(
        partition_by=CiTestResult.test_id,
        order_by=CiTestResult.created_ts.desc(),
    ).label("rn")
    ranked = (
        select(CiTestResult.test_id.label("test_id"),
               CiTestResult.message.label("message"), rn)
        .where(CiTestResult.repo == repo,
               CiTestResult.created_ts >= since_ts,
               CiTestResult.outcome.in_(("failed", "error")),
               CiTestResult.message.is_not(None))
        .subquery()
    )
    return select(ranked.c.test_id, ranked.c.message).where(ranked.c.rn == 1)


class CicdDoctorLoop:
    """Restart-safe, non-reentrant sense+advise loop. Every I/O dependency is
    injected. Per tick and per repo: ingest new completed runs (cursor in
    automation_target_state), run the pure analyzers over stored history, then
    reconcile findings (open/update/resolve + file/close ci-doctor issues)."""

    def __init__(self, ctx, *,
                 read_config: Callable[[], Awaitable[tuple[str, dict]]],
                 list_repos: Callable[[dict], Awaitable[list[str]]],
                 fetch_runs: Callable[[str, float | None], Awaitable[list[dict]]],
                 fetch_jobs: Callable[[str, int], Awaitable[list[dict]]],
                 fetch_junit: Callable[[str, int], Awaitable[list[tuple[str, bytes]]]],
                 fetch_repo_meta: Callable[[str], Awaitable[tuple[str, set[str]]]],
                 fetch_workflows: Callable[[str, str], Awaitable[dict[str, str]]],
                 clock: Callable[[], float],
                 run: Callable[..., Any] = gitrepos._run_gh) -> None:
        self._ctx = ctx
        self._read_config = read_config
        self._list_repos = list_repos
        self._fetch_runs = fetch_runs
        self._fetch_jobs = fetch_jobs
        self._fetch_junit = fetch_junit
        self._fetch_repo_meta = fetch_repo_meta
        self._fetch_workflows = fetch_workflows
        # ONE gh seam for every issue write, as in error_triage: the file/comment
        # side effects go through issue_filing.apply(run=…) and the close sweep
        # through ci_issues.close_issue(run=…). Three separate injected callables
        # (file_issue / close_issue / reopen_issue) were a second way to reach gh
        # from this loop and could not be handed to the shared helper at all (#1433).
        self._gh = run
        self._clock = clock
        self._lock = asyncio.Lock()
        # A run with malformed junit artifacts is an expected degrade path (see
        # parse_junit_xml's docstring), not a bug — but a repo whose CI keeps
        # producing bad XML re-enters this path on every ingested run, so an
        # unthrottled warning turns one standing condition into hundreds of
        # error-sink occurrences (#1704: 145 in under a day). Keyed on repo,
        # not run id, since the run id is unbounded like a timestamp.
        self._junit_malformed_log = LogThrottle()
        # The rollup running behind is likewise an anticipated, self-healing
        # state during a CI ingest burst (#2221) — every tick that spends the
        # full budget used to file another occurrence. One global key: the
        # condition is one CiTestResult table, not per repo. A backlog that
        # persists still re-reports each window.
        self._rollup_behind_log = LogThrottle()

    async def tick(self) -> None:
        async with self._lock:
            try:
                await self._run()
            except Exception:  # a tick must never crash the loop
                observation_failed(self._ctx)
                log.warning("cicd_doctor.tick_failed", exc_info=True)

    async def _run(self) -> None:
        mode, config = await self._read_config()
        if mode == "off":
            return
        open_total = candidates = errors = 0
        repos = await self._list_repos(config)
        for repo in repos:
            try:
                await self._ingest(repo)
                fresh = await self._analyze(repo, config)
                o, c = await self._reconcile(repo, fresh, config)
                open_total += o
                candidates += c
            except Exception as exc:  # one repo must never stall the tick
                errors += 1
                if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                    # GitHub's own outage, not ours — every tick re-ingests each
                    # repo, so filing it at WARNING re-mints the same
                    # non-actionable auto-error until GitHub recovers (#2051).
                    log.info("cicd_doctor.repo_unavailable repo=%s: %s", repo, exc)
                elif isinstance(exc, gitrepos.GhError):
                    # An offline host fails every repo identically; the slug in
                    # the message would file one auto-error per repo (#2613).
                    log_gh_failure(log, str(exc), "cicd_doctor.repo_failed repo=%s", repo, exc_info=True)
                else:
                    log.warning("cicd_doctor.repo_failed repo=%s", repo, exc_info=True)
        if repos:  # an empty list is a transient failure, not "every repo is gone"
            await self._resolve_orphans(repos)
        await self._prune(config)
        publish_observation(self._ctx, "cicd_doctor_counts", {"open": open_total, "candidates": candidates, "errors": errors}, degraded=bool(errors))

    async def _ingest(self, repo: str) -> None:
        from sqlalchemy import insert, select
        from server.db import db_session
        from server.db.models import CiJob, CiRun, CiTestResult

        cursor = await self._ctx.get_target_state(f"cursor:{repo}")
        since = cursor.get("last_created_ts")
        runs = await self._fetch_runs(repo, since)
        if not runs:
            return
        max_ts = since or 0.0
        # Keyed on the run id alone, never the slug: ci_run/ci_job ids are global
        # GitHub PKs, and a renamed repo's old slug is a redirect alias that lists
        # the SAME runs. A repo-scoped seen-set re-inserted every run the alias had
        # stored — a UniqueViolation that failed this repo on every tick (#1710).
        run_ids = [r["id"] for r in runs]
        async with db_session() as db:
            seen = set((await db.execute(select(CiRun.id).where(
                CiRun.id.in_(run_ids)))).scalars().all())
        # Fetch/parse every unseen run before the first bulk insert takes a
        # SQLite writer lock. Keep remote waits outside the atomic write phase.
        prepared: list[tuple[dict, list[dict], dict[tuple[str, str], JUnitCase]]] = []
        for r in runs:
            max_ts = max(max_ts, r["created_ts"])
            if r["id"] in seen:
                continue
            jobs = await self._fetch_jobs(repo, r["id"])
            artifacts = await self._fetch_junit(repo, r["id"])
            last_attempt, malformed = await asyncio.to_thread(
                _junit_last_attempts, artifacts)
            if malformed:
                log_event_throttled(log, self._junit_malformed_log, repo,
                                     logging.WARNING, "cicd_doctor.junit_malformed",
                                     repo=repo, run=r["id"], count=malformed)
            prepared.append((r, jobs, last_attempt))
        async with db_session() as db:
            # A different writer may have ingested runs while artifacts fetched.
            seen = set((await db.execute(select(CiRun.id).where(
                CiRun.id.in_(run_ids)))).scalars().all())
            for r, jobs, last_attempt in prepared:
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                db.add(CiRun(id=r["id"], repo=repo, workflow_path=r["workflow_path"],
                             event=r["event"], head_sha=r["head_sha"],
                             head_branch=r["head_branch"], conclusion=r["conclusion"],
                             created_ts=r["created_ts"], duration_s=r["duration_s"]))
                for j in jobs:
                    db.add(CiJob(id=j["id"], run_id=r["id"], repo=repo, name=j["name"],
                                 conclusion=j["conclusion"], duration_s=j["duration_s"],
                                 head_sha=r["head_sha"], head_branch=r["head_branch"],
                                 created_ts=r["created_ts"]))
                attempts = iter(last_attempt.items())
                while batch := list(islice(attempts, _INGEST_BATCH)):
                    # Bulk parameters avoid one ORM constructor/add/flush per
                    # case. The mapped insert retains column defaults and IDs;
                    # render_nulls keeps optional messages in the same batch.
                    await db.execute(insert(CiTestResult), [
                        dict(repo=repo, run_id=r["id"], suite=suite,
                             test_id=test_id, outcome=c.outcome, time_s=c.time_s,
                             message=c.message, head_sha=r["head_sha"],
                             head_branch=r["head_branch"], created_ts=r["created_ts"])
                        for (suite, test_id), c in batch
                    ], execution_options={"render_nulls": True})
                    # DB awaits need not suspend (e.g. a hot driver buffer).
                    await asyncio.sleep(0)
            await db.flush()
        await self._ctx.set_target_state(f"cursor:{repo}", {"last_created_ts": max_ts})

    async def _analyze(self, repo: str, config: dict) -> list:
        from sqlalchemy import func, select
        from server.db import db_session
        from server.db.models import CiRun, CiTestDaily, CiTestResult
        from .cicd.findings import (check_transition_findings, flaky_test_findings,
                                    missing_junit_finding)
        from .cicd.gates import check_verdict
        from .cicd.needs import is_folded, needed_job_names
        from .cicd.types import CheckAgg, GateThresholds
        from .cicd.waste import workflow_waste_findings

        th = GateThresholds.from_config(config)
        now = self._clock()
        # Cap the query to the widest window any analyzer looks at, so a tick
        # never materializes the full retained history (#449). retention_days is
        # the prune horizon and normally the widest; retire/graduation windows are
        # included so a small retention can't silently starve those verdicts.
        horizon_days = max(float(config.get("retention_days", 90)),
                           th.retire_days, th.min_window_days, th.demote_window_days)
        since_ts = now - horizon_days * 86400.0
        # Flakiness is the % of head_shas showing BOTH a pass and a fail over the
        # test_rows window. _rollup_passed folds/deletes raw passed rows older than
        # raw_retention_days, so no sha older than that can ever show a pass again
        # — while old fail-only shas remain. Querying test_rows over the full
        # horizon_days window would therefore silently under-report flakiness (the
        # denominator keeps old fail-only shas with no matching pass evidence).
        # CiTestDaily can't fix this: it drops head_sha, the dimension flakiness is
        # computed over. Clamp this query ALONE to the window where pass evidence
        # still exists; job/run queries below keep the wider horizon_days window.
        raw_retention_days = float(config.get("raw_retention_days", 7))
        test_since_ts = now - raw_retention_days * 86400.0
        default_branch, required = await self._fetch_repo_meta(repo)
        # Every window below is aggregated to a handful of rows INSIDE the database
        # (one per check / one per test), never streamed row-by-row into Python:
        # SQLAlchemy's async layer builds every Row via greenlet on the calling
        # thread — the event loop — so the fix for the 20-40s wedges (#827) is to
        # cut the row COUNT crossing that boundary, not just to fold off-loop (#828).
        async with db_session() as db:
            # check_stats folded a 90-day CiJob window in Python; now one row per
            # check — see check_stats_stmt for the wedge it removes.
            check_rows = (await db.execute(check_stats_stmt(
                repo, since_ts, now_ts=now, demote_window_days=th.demote_window_days,
                default_branch=default_branch))).all()
            # Aggregated in SQL to one row per test — see flake_counts_stmt for why
            # the raw-row fold had to go.
            flake_rows = (await db.execute(
                flake_counts_stmt(repo, test_since_ts))).all()
            msg_rows = (await db.execute(
                latest_failure_messages_stmt(repo, test_since_ts))).all()
            # missing_junit_finding asks whether ANY test evidence exists in the
            # SAME horizon run_count spans — including outcomes the flake aggregate
            # filters out — so it needs its own probe. Not the raw window:
            # _rollup_passed folds passing rows older than raw_retention_days into
            # CiTestDaily and deletes them, so a quiet repo's last run looked
            # JUnit-less days after its push and re-filed the finding (#3257).
            # LIMIT 1: existence, not a count.
            any_test_row = (await db.execute(
                select(CiTestResult.id)
                .where(CiTestResult.repo == repo,
                       CiTestResult.created_ts >= since_ts)
                .limit(1))).first() is not None
            if not any_test_row:
                since_day = datetime.fromtimestamp(since_ts, timezone.utc).strftime("%Y-%m-%d")
                any_test_row = (await db.execute(
                    select(CiTestDaily.id)
                    .where(CiTestDaily.repo == repo, CiTestDaily.day >= since_day)
                    .limit(1))).first() is not None
            run_count = (await db.execute(
                select(func.count()).select_from(CiRun)
                .where(CiRun.repo == repo, CiRun.created_ts >= since_ts))).scalar_one()
        # Fetched before the fold: the verdicts need the `needs:` graph (which
        # checks are folded into an aggregator), the waste pass needs the texts.
        workflows = await self._fetch_workflows(repo, default_branch)

        # The remaining pure-Python work runs in ONE worker thread, not on the loop.
        # Both heavy folds are now SQL aggregates (check_stats -> check_stats_stmt,
        # #827; flakiness -> flake_counts_stmt, #791), so this is only a light
        # per-check / per-test reshape — but it stays off the loop (#828) so a repo
        # with many flaky tests can't creep back into a wedge. Re-binding through the
        # module (not the function refs imported above) keeps monkeypatched seams
        # honest — the off-loop regression test spies via the module attribute.
        def _fold():
            from .cicd import stats as _stats
            # A representative failure message per test (most recent wins) —
            # attached to the flaky-test finding so it points at a concrete
            # failure, not just a %.
            msg_by_test = {r.test_id or "": r.message for r in msg_rows}
            flake_pcts = _stats.flake_pcts_from_sha_counts(
                [(r[0] or "", int(r[1] or 0), int(r[2] or 0)) for r in flake_rows])
            stats = _stats.check_stats_from_agg(
                CheckAgg(check=r.check, runs_total=int(r.runs_total or 0),
                         min_ts=float(r.min_ts or 0.0), max_ts=float(r.max_ts or 0.0),
                         p95_duration_s=float(r.p95_duration_s or 0.0),
                         shas_total=int(r.shas_total or 0),
                         flaky_shas=int(r.flaky_shas or 0),
                         recent_total=int(r.recent_total or 0),
                         recent_flaky=int(r.recent_flaky or 0),
                         default_branch_failures=int(r.default_branch_failures or 0),
                         first_total=int(r.first_total or 0),
                         first_flaky=int(r.first_flaky or 0),
                         second_total=int(r.second_total or 0),
                         second_flaky=int(r.second_flaky or 0))
                for r in check_rows)
            # YAML-parsing ~100 workflow files belongs off the loop too.
            needed = needed_job_names(workflows)
            verdicts = {c: v for c, s in stats.items()
                        if (v := check_verdict(s, is_required=c in required, th=th,
                                               folded=is_folded(c, needed)))}
            out = flaky_test_findings(repo, flake_pcts, th=th, messages=msg_by_test)
            out += check_transition_findings(repo, verdicts)
            return out

        fresh = await asyncio.to_thread(_fold)
        for path, text in workflows.items():
            fresh += workflow_waste_findings(repo, path, text)
        if run_count and not any_test_row:
            fresh.append(missing_junit_finding(repo))
        return fresh

    async def _reconcile(self, repo: str, fresh: list, config: dict) -> tuple[int, int]:
        from sqlalchemy import false, or_, select, update as sa_update
        from server.db import db_session
        from server.db.models import CiFinding
        from server.db.models import _utcnow  # single source for tz-aware now
        from server.github import ci_issues
        from .cicd.findings import LOOP_OWNED_KINDS, issue_body, recurrence_comment

        fresh_by_fp = {f.fingerprint: f for f in fresh}
        file_on = bool(config.get("file_issues"))
        now = _utcnow()

        # Pass 1: compute all DB upserts/resolves; collect side effects for after commit.
        to_emit: list[tuple] = []          # (level, summary, kind, target, detail)
        # (fingerprint, Decision, title, body, Linked|None) -> issue_filing.apply.
        # The shared helper owns the file / comment / regress rule; this loop only
        # owns its CiFinding rows (#1433).
        to_apply: list[tuple] = []
        open_n = candidates = 0

        async with db_session() as db:
            # Loop-owned kinds (main_red, scheduled_red) are opened and resolved by their own
            # episode; absence from ``fresh`` says nothing about them.
            open_rows = (await db.execute(select(CiFinding).where(
                CiFinding.repo == repo, CiFinding.status == "open",
                or_(CiFinding.kind.is_(None),
                    CiFinding.kind.notin_(sorted(LOOP_OWNED_KINDS)))))).scalars().all()
            open_by_fp = {r.fingerprint: r for r in open_rows}
            # Latest resolved row per fingerprint that still links a filed issue —
            # the reopen target when a finding flaps back (#448).
            resolved_rows = (await db.execute(select(CiFinding).where(
                CiFinding.repo == repo, CiFinding.status == "resolved",
                CiFinding.issue_number.is_not(None))
                .order_by(CiFinding.resolved_at.desc()))).scalars().all()
            resolved_by_fp: dict[str, CiFinding] = {}
            for r in resolved_rows:
                if r.fingerprint is not None:
                    resolved_by_fp.setdefault(r.fingerprint, r)  # first == most recent

            for fp, f in fresh_by_fp.items():
                row = open_by_fp.get(fp)
                if row is not None:
                    row.title, row.detail, row.last_seen_at = f.title, f.detail, now
                    # An open row with no issue number means a prior filing attempt
                    # failed (e.g. transient gh error). That is exactly decide()'s
                    # "no linked issue -> file" case, so the retry needs no branch
                    # of its own here.
                    if row.issue_number is None and file_on and f.actionable:
                        to_apply.append((fp, _decide(None, now), f.title,
                                         issue_body(f.title, f.detail), None))
                    continue
                prior = resolved_by_fp.get(fp)
                linked: Linked | None = None
                decision: Decision | None = None
                if prior is not None and file_on and f.actionable:
                    # The doctor closes its own issues with a bare state=closed,
                    # which GitHub records as "completed", and it never reads
                    # stateReason back — so a confirmed close is the only closure
                    # it can claim, and it can never see an operator's not_planned.
                    linked = Linked(number=prior.issue_number,
                                    closed=bool(prior.issue_closed),
                                    closed_reason="completed" if prior.issue_closed else None)
                    decision = _decide(linked, now)
                if prior is not None and decision is not None and decision.kind == "comment":
                    # The finding resolved but its close never confirmed, so the
                    # issue is still open: say so on it and revive the row, rather
                    # than filing a second issue for one that is already open.
                    # Fires at most once per flap — the row is open from here, so
                    # the next tick takes the open_by_fp branch above.
                    prior.status, prior.resolved_at, prior.issue_closed = "open", None, None
                    prior.title, prior.detail, prior.last_seen_at = f.title, f.detail, now
                    to_apply.append((fp, decision, f.title,
                                     recurrence_comment(f.title, f.detail), linked))
                    to_emit.append(("info", f"{repo}: recurred — {f.title}",
                                    "detected", fp, f.detail))
                else:
                    # Everything else — first sighting, and a recurrence after a
                    # confirmed close — opens a NEW row. A recurrence files a fresh
                    # issue linking the closed one instead of reopening it (#1433):
                    # the shared rule across all three filers, and a finding that
                    # comes back after its fix is news, not a continuation.
                    db.add(CiFinding(repo=repo, kind=f.kind, fingerprint=fp,
                                     status="open", title=f.title, detail=f.detail))
                    regressed = (linked is not None and decision is not None
                                 and decision.kind == "regress")
                    to_emit.append(("info",
                                    f"{repo}: {'recurred — ' if regressed else ''}{f.title}",
                                    "detected", fp, f.detail))
                    if file_on and f.actionable:
                        to_apply.append((
                            fp, decision or _decide(None, now), f.title,
                            issue_body(f.title, f.detail,
                                       regression_of=linked.number
                                       if regressed and linked is not None else None),
                            None))
            for fp, row in open_by_fp.items():
                if fp not in fresh_by_fp:
                    # Mark resolved; the close-pending sweep below closes the issue
                    # (and retries on failure) — issue_closed stays NULL until confirmed.
                    row.status, row.resolved_at = "resolved", _utcnow()
                    to_emit.append(("info", f"{repo}: resolved — {row.title}",
                                    "recovered", fp, None))
            open_n = len(fresh_by_fp)
            candidates = sum(1 for f in fresh_by_fp.values() if f.kind == "graduate_check")
        # Pass 1 session committed; SQLite write lock released.

        # Pass 2: run side effects now that the DB write lock is free.
        for level, summary, kind, target, detail in to_emit:
            await self._ctx.emit(level, summary, kind=kind, target=target, detail=detail)
        for fp, decision, title, body, linked in to_apply:
            applied = await apply(decision, repo=repo, title=title, body=body,
                                  labels=[ci_issues.LABEL], linked=linked, run=self._gh)
            # A comment lands on the number the row already carries; only a create
            # has something new to write back. A failed create is issue_number None,
            # which leaves the open row retryable on the next tick.
            if decision.kind == "comment" or applied.issue_number is None:
                continue
            # Write issue_number back in a short second session (match on fingerprint).
            async with db_session() as db:
                await db.execute(
                    sa_update(CiFinding)
                    .where(CiFinding.repo == repo, CiFinding.fingerprint == fp,
                           CiFinding.status == "open")
                    .values(issue_number=applied.issue_number))
        # Close-pending sweep: every resolved finding whose linked issue is still
        # (believed) open. A first close and a retry of a previously-failed close
        # are the same operation here — a failed close leaves issue_closed NULL and
        # is retried next tick, never left open forever (#448).
        async with db_session() as db:
            pending = (await db.execute(select(CiFinding.id, CiFinding.issue_number).where(
                CiFinding.repo == repo, CiFinding.status == "resolved",
                CiFinding.issue_number.is_not(None),
                or_(CiFinding.issue_closed.is_(None),
                    CiFinding.issue_closed == false())))).all()
        for row_id, number in pending:
            if await asyncio.to_thread(ci_issues.close_issue, repo, number, run=self._gh):
                async with db_session() as db:
                    await db.execute(sa_update(CiFinding)
                                     .where(CiFinding.id == row_id)
                                     .values(issue_closed=True))

        return open_n, candidates

    async def _rollup_passed(self, config: dict) -> None:
        """Fold raw passed/skipped rows older than raw_retention_days into
        CiTestDaily day-counts, then delete them — DRAINING the backlog, not
        folding a single batch. Failed AND error rows are never folded — findings
        quote their message, so they stay raw until retention_days. ("error" is a
        distinct outcome from "failed" — see junit.py's _OUTCOME_TAGS — but it is
        still a failure and must be excluded the same way.)

        Why a drain loop (#833): one batch per tick has a hard ceiling of
        _ROLLUP_BATCH rows per 900s ≈ 960k rows/day, and KinDash alone ingests
        ~2M/day. The fold silently lost that race for ~5 weeks: 12.3M stale rows
        (12.0M of them passed) in a 27.4M-row table designed to hold 7 days.
        Every consumer paid — the analyze aggregate read 40% of the table per
        tick, no index could help at that selectivity, and the DB hit 24 GB.

        So: keep folding batches until the backlog is empty or *rollup_budget_s*
        (config, default 20s) is spent. One session per batch, so progress
        commits incrementally and a crash or budget stop never double-counts.
        Stopping early logs a throttled WARNING (first per window, repeats at
        DEBUG) with the exact backlog left — a losing race must be visible long
        before the table is 4x oversized.

        The fold itself runs IN SQL (#833): one grouped INSERT..SELECT upsert
        per batch instead of a Python Counter plus a bucket prefetch — 10k rows
        never cross the wire, and (SQLAlchemy async runs ORM row construction
        via greenlet on the calling thread — see flake_counts_stmt) never touch
        the event loop. Two load-bearing details:
        - the source SELECT pre-aggregates to ONE row per (repo, test_id, day)
          conflict target with SUM(CASE ...) — grouping by outcome instead
          would hand Postgres two source rows for one target, a hard error
          ('ON CONFLICT DO UPDATE command cannot affect row a second time');
        - counts accumulate as COALESCE(existing, 0) + excluded: every count
          column is nullable (the reconcile rule), and NULL + n is NULL.
        Day bucketing is per-dialect SQL pinned to the Python reference by an
        oracle test — see rollup_day_expr.
        """
        from sqlalchemy import case, delete, func, literal, select

        from server.db import db_session, dialect_insert
        from server.db.models import CiTestDaily, CiTestResult

        raw_days = float(config.get("raw_retention_days", 7))
        budget_s = float(config.get("rollup_budget_s", 20.0))
        started = self._clock()
        horizon = started - raw_days * 86400.0
        # "failed" AND "error" stay raw; everything else this predicate matches
        # is folded and deleted. NULL outcomes never match a NOT IN, so they are
        # untouched — same on both dialects.
        stale = (CiTestResult.outcome.notin_(("failed", "error")),
                 CiTestResult.created_ts < horizon)
        batches = folded = 0
        while True:
            async with db_session() as db:
                ids = (await db.execute(
                    select(CiTestResult.id).where(*stale)
                    .limit(_ROLLUP_BATCH))).scalars().all()
                if not ids:
                    return
                day = rollup_day_expr(db.get_bind().dialect.name)
                src = (
                    select(CiTestResult.repo, CiTestResult.test_id,
                           day.label("day"), literal(0).label("failed"),
                           func.sum(case((CiTestResult.outcome == "skipped", 0),
                                         else_=1)).label("passed"),
                           func.sum(case((CiTestResult.outcome == "skipped", 1),
                                         else_=0)).label("skipped"))
                    .where(CiTestResult.id.in_(ids))
                    .group_by(CiTestResult.repo, CiTestResult.test_id, day))
                ins = dialect_insert(CiTestDaily).from_select(
                    ["repo", "test_id", "day", "failed", "passed", "skipped"], src)
                await db.execute(ins.on_conflict_do_update(
                    index_elements=["repo", "test_id", "day"],
                    set_={"passed": func.coalesce(CiTestDaily.passed, 0)
                          + ins.excluded.passed,
                          "skipped": func.coalesce(CiTestDaily.skipped, 0)
                          + ins.excluded.skipped}))
                await db.execute(delete(CiTestResult).where(
                    CiTestResult.id.in_(ids)))
            batches += 1
            folded += len(ids)
            if len(ids) < _ROLLUP_BATCH:
                return  # short batch == backlog drained
            if self._clock() - started >= budget_s:
                async with db_session() as db:
                    remaining = (await db.execute(
                        select(func.count()).select_from(CiTestResult)
                        .where(*stale))).scalar_one()
                log_event_throttled(
                    log, self._rollup_behind_log, "rollup", logging.WARNING,
                    "cicd_doctor.rollup_behind", budget_s=budget_s,
                    batches=batches, folded=folded, remaining=remaining)
                return

    async def _resolve_orphans(self, repos: list[str]) -> None:
        """Resolve open findings for repos the doctor no longer watches.

        ``_reconcile`` runs per watched repo and ``_prune`` drops only resolved
        rows, so a finding for a repo removed from ``enabled_repos`` — or one
        that never was real (23 ``o/r`` fixture rows reached prod while the suite
        ran against live Postgres, 2026-08-25..31) — sat open forever and counted
        on the card. No GitHub side effect: a linked issue belongs to a repo we
        are no longer entitled to touch."""
        from sqlalchemy import update as sa_update
        from server.db import db_session
        from server.db.models import CiFinding, _utcnow

        async with db_session() as db:
            res = await db.execute(sa_update(CiFinding).where(
                CiFinding.status == "open", CiFinding.repo.notin_(repos))
                .values(status="resolved", resolved_at=_utcnow()))
        n = res.rowcount or 0  # type: ignore[attr-defined]  # CursorResult at runtime
        if n:
            log.info("cicd_doctor.orphans_resolved count=%d", n)

    async def _prune(self, config: dict) -> None:
        """Bounded tables: drop history rows older than retention_days, and prune
        long-resolved findings so ci_finding doesn't grow without bound (#448)."""
        from datetime import timedelta

        from sqlalchemy import delete
        from server.db import db_session
        from server.db.models import CiFinding, CiJob, CiRun, CiTestResult
        from server.db.models import _utcnow

        # Fold passed/skipped into day-counts BEFORE the age-based deletes, so a row
        # is always counted before it can be dropped.
        await self._rollup_passed(config)

        retention_days = float(config.get("retention_days", 90))
        horizon = self._clock() - retention_days * 86400.0
        finding_cutoff = _utcnow() - timedelta(days=retention_days)
        async with db_session() as db:
            for model in (CiRun, CiJob, CiTestResult):
                await db.execute(delete(model).where(model.created_ts < horizon))
            # Only resolved findings are pruned; an open finding is never dropped
            # however old. resolved_at NULL (legacy rows) is left for a later tick.
            await db.execute(delete(CiFinding).where(
                CiFinding.status == "resolved",
                CiFinding.resolved_at.is_not(None),
                CiFinding.resolved_at < finding_cutoff))
