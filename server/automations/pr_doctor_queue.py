"""Pure merge-queue group-failure attribution for PR Doctor (#3617). No I/O.

A PR can be green on its own head and still fail as part of a merge-queue group:
GitHub tests each queue entry on a ``gh-readonly-queue`` commit that is main plus
every PR ahead of it plus itself. Every PR in a failed group then reads "Queue
group failed" and nothing merges until someone works out which one broke it.

The queue already bisects for us. Entry *k*'s group contains entries 1..k, so once
an entry ahead of *k* has a group that PASSED, main + those PRs is proven green and
none of them is the culprit. The first failing entry is therefore blamed on itself,
or on whatever ahead of it is not yet proven (a batch sharing its group commit, or
an entry whose own group is still running). Only when that leaves more than one
candidate does the changed-files vs. failing-paths overlap pick between them, and
when that cannot either, the later half of the candidates is re-queued so the next
group splits them.

A PR whose own CI skips a suite-wide test (affected-test selection) can still
break every group it joins while each group looks like a fresh, evidence-less
batch (#3683). ``correlate`` therefore keeps a short per-repo history of failed
groups and, when the same job (or, better, the same failing test) failed in two or
more groups whose only common member is one PR at an unchanged head, blames that PR
with ``recurrent`` evidence.

``attribute`` answers "who broke this group"; ``plan_group`` turns the answer, the
probe memory and the automation config into the effects the orchestrator runs.
Fix sessions still go through ``pr_doctor_engine.plan_recovery`` on the culprit's
own target state, so ``max_attempts`` and the single ``gave_up`` apply unchanged.
"""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from server.automations.cicd.systemic import normalize_job
from server.automations.pr_doctor_engine import ROLLUP_CHECKS

KIND = "queue_group_failed"

# Verdicts.
MAIN = "main"          # the failing jobs are red on main alone: no PR is blamed
CULPRIT = "culprit"    # one PR broke the group
PAIR = "pair"          # two PRs only fail together: fix the later one
UNKNOWN = "unknown"    # several candidates, no evidence to choose between them

# How a culprit was found. ``files`` is direct evidence (its diff touches what
# failed); ``recurrent`` means the same failure recurred across groups whose only
# common member is this PR (#3683); ``isolated`` means the queue's own ordering left
# only this PR. ``files`` and ``recurrent`` skip the one-retry flake probe: a
# recurrence already is the retry.
FILES = "files"
RECURRENT = "recurrent"
ISOLATED = "isolated"
NONE = "none"

# Bounds on the persisted memory row, so it cannot grow without limit.
MAX_FLAKES = 20
MAX_REPORTED = 50
MAX_HISTORY = 30
# How far back a failed group still counts as evidence for ``correlate``.
RECURRENT_WINDOW_S = 6 * 3600


@dataclass(frozen=True)
class GroupEntry:
    """One merge-queue entry as the attribution read sees it."""
    number: int
    position: int
    state: str                       # QUEUED | AWAITING_CHECKS | MERGEABLE | UNMERGEABLE | LOCKED
    group_sha: str | None            # the gh-readonly-queue commit (batch identity)
    head_sha: str
    head_ref: str
    node_id: str = ""
    failed_jobs: tuple[str, ...] = ()     # normalized, rollups dropped
    transient_jobs: tuple[str, ...] = ()  # the failed jobs that only timed out / never started
    pending: bool = False                 # some group check has no verdict yet
    failure_paths: tuple[str, ...] = ()   # annotation paths on the failing checks
    files: tuple[str, ...] = ()           # the PR's changed files (first page)
    human_hold: bool = False

    @property
    def failed(self) -> bool:
        return bool(self.failed_jobs)

    @property
    def passed(self) -> bool:
        """The group reported and nothing failed: main + this entry's stack is green."""
        return self.group_sha is not None and not self.failed and not self.pending


@dataclass(frozen=True)
class QueueSnapshot:
    repo: str
    entries: tuple[GroupEntry, ...]
    main_sha: str | None = None
    main_failed_jobs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Attribution:
    verdict: str
    group_sha: str | None
    jobs: tuple[str, ...]
    failing: int                      # the first failing entry's PR number
    candidates: tuple[int, ...]       # PRs the failure could come from, queue order
    culprit: int | None = None        # the PR to fix (the later one for a pair)
    earlier: int | None = None        # a pair's other half
    evidence: str = NONE
    innocent: tuple[int, ...] = ()    # failed-group PRs this attribution clears
    paths: tuple[str, ...] = ()       # annotation paths on the failing group's checks
    evidence_groups: tuple[str, ...] = ()  # the failed groups a ``recurrent`` verdict rests on


def failed_group_jobs(checks) -> tuple[str, ...]:
    """Normalized names of the group checks that earned a red, rollups dropped.

    *checks* are ``(name, conclusion)`` pairs (conclusion lower-case). A rollup
    aggregator (``ci``/``ci-gate``/``lint-and-test``) is red only because an input
    was, so it is never evidence of its own — the same rule ``failing_ci`` uses."""
    out: list[str] = []
    for name, conclusion in checks:
        job = normalize_job(name)
        if conclusion in _RED and job not in ROLLUP_CHECKS and job not in out:
            out.append(job)
    return tuple(out)


_RED = ("failure", "timed_out", "startup_failure")
# Reds a plain retry can clear: the job ran out of time or never started, so it
# says nothing about the code. A ``failure`` is a job that ran and failed (#3780).
_TRANSIENT = ("timed_out", "startup_failure")


def transient_group_jobs(checks) -> tuple[str, ...]:
    """The ``failed_group_jobs`` whose every red was transient (timed out or never
    started) — the only failures a flake-probe re-queue can be spent on (#3780)."""
    hard = {normalize_job(n) for n, c in checks if c in _RED and c not in _TRANSIENT}
    return tuple(j for j in failed_group_jobs(checks) if j not in hard)


def _stem(path: str) -> str:
    """``web/src/routes/foo.test.tsx`` → ``foo``: the name a test and its subject share."""
    base = posixpath.basename(path)
    for suffix in (".test", ".spec", "_test", "_spec"):
        stem, ext = posixpath.splitext(base)
        if stem.endswith(suffix):
            base = stem[: -len(suffix)] + ext
    stem = posixpath.splitext(base)[0]
    return stem[len("test_"):] if stem.startswith("test_") else stem


def overlap_score(files: tuple[str, ...], paths: tuple[str, ...]) -> int:
    """How strongly a PR's diff touches what failed: 2 per changed file the failure
    names outright, 1 per changed file sharing a name stem with a failing path
    (``routes/foo.ts`` vs ``tests/foo.test.ts``). Zero = no evidence."""
    if not files or not paths:
        return 0
    wanted = set(paths)
    stems = {_stem(p) for p in paths} - {"", "index", "__init__"}
    score = 0
    for f in files:
        if f in wanted:
            score += 2
        elif _stem(f) in stems:
            score += 1
    return score


def attribute(snap: QueueSnapshot) -> Attribution | None:
    """Who broke the first failed group in *snap*, or None when nothing failed. Pure."""
    entries = sorted(snap.entries, key=lambda e: e.position)
    first = next((e for e in entries if e.failed), None)
    if first is None:
        return None
    jobs = first.failed_jobs
    failed_numbers = tuple(e.number for e in entries if e.failed)
    if snap.main_failed_jobs and set(jobs) <= set(snap.main_failed_jobs):
        return Attribution(MAIN, first.group_sha, jobs, first.number, (),
                           innocent=failed_numbers, paths=first.failure_paths)
    # Ahead of the first failure, a passed group proves main + its stack green; an
    # entry that has not passed (still running) is still a suspect. A batch shares
    # one group commit, so every PR in it carries the same red and is a suspect too.
    ahead = [e for e in entries if e.position < first.position]
    proven = max((e.position for e in ahead if e.passed), default=0)
    batch = {e.number for e in entries if first.group_sha and e.group_sha == first.group_sha}
    candidates = [e for e in entries
                  if e is first or e.number in batch
                  or (e.position < first.position and e.position > proven and not e.passed)]
    numbers = tuple(e.number for e in candidates)

    def _done(verdict: str, culprit: int | None, *, earlier: int | None = None,
              evidence: str = NONE) -> Attribution:
        blamed = {culprit, earlier}
        return Attribution(verdict, first.group_sha, jobs, first.number, numbers,
                           culprit=culprit, earlier=earlier, evidence=evidence,
                           innocent=tuple(n for n in failed_numbers if n not in blamed),
                           paths=first.failure_paths)

    paths = first.failure_paths
    scored = sorted(((overlap_score(e.files, paths), e) for e in candidates),
                    key=lambda se: (-se[0], se[1].position))
    if len(candidates) == 1:
        only = candidates[0]
        return _done(CULPRIT, only.number,
                     evidence=FILES if scored[0][0] > 0 else ISOLATED)
    positive = [(s, e) for s, e in scored if s > 0]
    if len(positive) == 1:
        return _done(CULPRIT, positive[0][1].number, evidence=FILES)
    if len(positive) >= 2:
        # Two diffs both touch what failed, neither proven alone: a semantic
        # conflict. Fix the LATER one — rebased on the earlier, it is the change
        # that has to make sense alongside the other.
        a, b = sorted((positive[0][1], positive[1][1]), key=lambda e: e.position)
        return _done(PAIR, b.number, earlier=a.number, evidence=FILES)
    return _done(UNKNOWN, None)


# ---------------------------------------------------------------------------
# Cross-group correlation (#3683)
# ---------------------------------------------------------------------------

def history_record(att: Attribution, snap: QueueSnapshot, at: str) -> dict | None:
    """The memory-history entry for *att*'s group: its failing jobs and test paths,
    and its suspect members with their heads. None for a main regression (no PR is
    a member of that failure) or a group with no commit to key it by."""
    if att.verdict == MAIN or not att.group_sha or not att.candidates:
        return None
    heads = {e.number: e.head_sha for e in snap.entries}
    return {"group": att.group_sha, "jobs": list(att.jobs), "tests": list(att.paths),
            "members": {str(n): heads.get(n, "") for n in att.candidates}, "at": at}


def _same_failure(a: dict, b: dict) -> bool:
    """Two failed groups failed the same way: the same failing test when both name
    tests, else the same job."""
    tests_a, tests_b = set(a.get("tests") or ()), set(b.get("tests") or ())
    if tests_a and tests_b:
        return bool(tests_a & tests_b)
    return bool(set(a.get("jobs") or ()) & set(b.get("jobs") or ()))


def _within(at: str | None, now: datetime, window_s: float) -> bool:
    try:
        then = datetime.fromisoformat(at or "")
    except ValueError:
        return False
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() <= window_s


def correlate(att: Attribution, snap: QueueSnapshot, history, now: datetime, *,
              window_s: float = RECURRENT_WINDOW_S) -> Attribution:
    """*att* upgraded with cross-group evidence, or unchanged. Pure.

    An ``unknown`` batch (or an ``isolated`` culprit awaiting its flake probe)
    becomes a ``recurrent`` culprit when the current group and at least one other
    group seen within *window_s* failed the same way and exactly one PR is a member
    of all of them at the same head. Groups that failed with no common member —
    a genuine flake — leave *att* as it was."""
    if not (att.verdict == UNKNOWN or (att.verdict == CULPRIT and att.evidence == ISOLATED)):
        return att
    current = history_record(att, snap, now.isoformat())
    if current is None:
        return att
    matching = [h for h in (history or ())
                if isinstance(h, dict) and h.get("group") != att.group_sha
                and _within(h.get("at"), now, window_s) and _same_failure(current, h)]
    if not matching:
        return att
    members = current["members"]
    common = set(members)
    for h in matching:
        common &= {k for k, head in (h.get("members") or {}).items()
                   if head == members.get(k)}
    if len(common) != 1:
        return att
    number = int(next(iter(common)))
    # A member only counts as common at an unchanged head: a pushed fix starts the
    # count again. An isolated culprit is only confirmed, never replaced.
    if att.verdict == CULPRIT and att.culprit != number:
        return att
    blamed = {number}
    failed = tuple(e.number for e in sorted(snap.entries, key=lambda e: e.position)
                   if e.failed)
    groups = tuple(dict.fromkeys(h["group"] for h in matching)) + (att.group_sha,)
    return replace(att, verdict=CULPRIT, culprit=number, earlier=None, evidence=RECURRENT,
                   innocent=tuple(n for n in failed if n not in blamed),
                   evidence_groups=groups)


# ---------------------------------------------------------------------------
# Planning: attribution + memory + config -> effects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GroupPlan:
    """What the orchestrator should do about one attributed group failure.

    ``fix`` names the PR to hand a session (through ``plan_recovery``);
    ``dequeue`` / ``requeue`` are merge-queue mutations, empty unless the
    ``queue_group_mutate_queue`` toggle allows them; ``probe`` records a
    first, evidence-less failure so a retry can tell a flake from a break."""
    report: bool
    fix: int | None = None
    dequeue: tuple[int, ...] = ()
    requeue: tuple[int, ...] = ()
    probe: int | None = None
    note: str = ""


def _entry(snap: QueueSnapshot, number: int | None) -> GroupEntry | None:
    return next((e for e in snap.entries if e.number == number), None)


def retry_may_pass(entry: GroupEntry, memory: dict) -> bool:
    """A retry with no change could plausibly pass: every failed job either only
    timed out / never started, or has passed an unchanged retry before (a recorded
    flake). A job that ran and failed with no flake record fails again
    deterministically, and a re-queue would keep its author from pushing the fix
    — GitHub rejects pushes to a queued PR's branch (#3780)."""
    flaky = {j for f in (memory.get("flakes") or []) if isinstance(f, dict)
             for j in (f.get("jobs") or [])}
    return all(j in entry.transient_jobs or j in flaky for j in entry.failed_jobs)


def plan_group(att: Attribution, snap: QueueSnapshot, memory: dict, *,
               mutate: bool) -> GroupPlan:
    """Effects for *att*. Pure. *memory* is the persisted per-repo row
    (``probes`` / ``reported``); *mutate* is mode=auto AND the queue-mutation
    toggle. The fix itself is still gated by the caller's ``plan_recovery``."""
    report = bool(att.group_sha) and att.group_sha not in (memory.get("reported") or [])
    if att.verdict == MAIN:
        return GroupPlan(report=report, note="main is red on the same jobs")
    if att.verdict == UNKNOWN:
        later = att.candidates[len(att.candidates) // 2:]
        movable = tuple(n for n in later if not getattr(_entry(snap, n), "human_hold", True))
        # Bisect once per group: re-queueing the later half sends them to the back,
        # so the earlier half gets a group of its own on the next run.
        return GroupPlan(report=report, requeue=movable if (mutate and report) else (),
                         note="no evidence picks between the candidates")
    culprit = _entry(snap, att.culprit)
    if culprit is None:
        return GroupPlan(report=report)
    probe = (memory.get("probes") or {}).get(str(culprit.number)) or {}
    # A ``hold:human`` PR's queue position is its owner's: never moved (#3072).
    may_move = mutate and not culprit.human_hold
    if att.evidence not in (FILES, RECURRENT) and may_move:
        if probe.get("head") != culprit.head_sha:
            # First failure with no direct evidence: re-queue once — but only when a
            # retry could pass (#3780). A pass on that retry with no change is a
            # flake (recorded by ``flakes_from``); a second failure at the same head
            # is a real break. A hard job failure skips the probe and is ejected.
            if retry_may_pass(culprit, memory):
                return GroupPlan(report=report, requeue=(culprit.number,),
                                 probe=culprit.number,
                                 note="re-queued once to rule out a flake")
        elif probe.get("group") == att.group_sha:
            return GroupPlan(report=False, note="waiting on the retry")
    return GroupPlan(report=report, fix=culprit.number,
                     dequeue=(culprit.number,) if may_move else ())


def flakes_from(snap: QueueSnapshot, memory: dict, merged: dict[int, str]) -> list[dict]:
    """Probes whose retry passed with no change: the PR's group now passes (or it
    merged) at the very head that failed. *merged* maps PR number → merged head
    sha. Pure; the caller records each and drops its probe."""
    out: list[dict] = []
    by_number = {e.number: e for e in snap.entries}
    for key, probe in (memory.get("probes") or {}).items():
        number = int(key)
        head = probe.get("head")
        entry = by_number.get(number)
        passed = (entry is not None and entry.head_sha == head and entry.passed
                  and entry.group_sha != probe.get("group"))
        if passed or merged.get(number) == head:
            out.append({"pr": number, "head": head, "jobs": list(probe.get("jobs") or [])})
    return out


def stale_probes(snap: QueueSnapshot, memory: dict, open_heads: dict[int, str]) -> list[str]:
    """Probe keys to drop: the PR's head moved, or it is no longer open. Pure."""
    out = []
    for key, probe in (memory.get("probes") or {}).items():
        head = open_heads.get(int(key))
        if head is None or head != probe.get("head"):
            out.append(key)
    return out


@dataclass
class Memory:
    """Helpers that keep the persisted row bounded. Mutates ``row`` in place."""
    row: dict = field(default_factory=dict)

    def mark_reported(self, group_sha: str | None) -> None:
        if not group_sha:
            return
        seen = [g for g in (self.row.get("reported") or []) if g != group_sha]
        self.row["reported"] = (seen + [group_sha])[-MAX_REPORTED:]

    def add_probe(self, entry: GroupEntry, group_sha: str | None, jobs, at: str) -> None:
        probes = dict(self.row.get("probes") or {})
        probes[str(entry.number)] = {"head": entry.head_sha, "group": group_sha,
                                     "jobs": list(jobs), "at": at}
        self.row["probes"] = probes

    def drop_probe(self, key: str) -> None:
        probes = dict(self.row.get("probes") or {})
        probes.pop(key, None)
        self.row["probes"] = probes

    def record_group(self, record: dict | None) -> None:
        """Remember one failed group for ``correlate``; a group seen again replaces
        its earlier entry, so a sweep that re-reads it never double-counts."""
        if not record:
            return
        kept = [h for h in (self.row.get("history") or [])
                if isinstance(h, dict) and h.get("group") != record["group"]]
        self.row["history"] = (kept + [record])[-MAX_HISTORY:]

    def add_flake(self, flake: dict, at: str) -> None:
        self.row["flakes"] = ([*(self.row.get("flakes") or []), {**flake, "at": at}])[-MAX_FLAKES:]

    def attribute_jobs(self, att: Attribution, at: str) -> None:
        """Publish who each failing job is blamed on, for CI/CD Doctor's systemic red."""
        jobs = dict(self.row.get("jobs") or {})
        for job in att.jobs:
            jobs[job] = {"verdict": att.verdict, "pr": att.culprit, "earlier": att.earlier,
                         "group": att.group_sha, "at": at}
        self.row["jobs"] = jobs
        self.row["innocent"] = sorted(set(att.innocent))


# ---------------------------------------------------------------------------
# The one GitHub read: the repo's queue entries + main's head checks
# ---------------------------------------------------------------------------

_CHECKS = (
    "statusCheckRollup { contexts(first: 100) { nodes { __typename "
    "... on CheckRun { name status conclusion%s } "
    "... on StatusContext { context state } } } }"
)


def build_queue_query(repo: str) -> str:
    """The attribution read for *repo*: every queue entry with its group checks
    (and their annotation paths), the PR's head, labels and changed files, plus the
    default branch's head checks for the main-regression test."""
    import json
    owner, _, name = repo.partition("/")
    return (
        f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{\n"
        f"  defaultBranchRef {{ target {{ ... on Commit {{ oid {_CHECKS % ''} }} }} }}\n"
        f"  mergeQueue {{ entries(first: 50) {{ nodes {{ position state\n"
        f"    headCommit {{ oid {_CHECKS % ' annotations(first: 20) { nodes { path } }'} }}\n"
        f"    pullRequest {{ id number headRefOid headRefName\n"
        f"      labels(first: 20) {{ nodes {{ name }} }}\n"
        f"      files(first: 100) {{ nodes {{ path }} }} }}\n"
        f"  }} }} }}\n"
        f"}} }}"
    )


_PENDING_STATUS = {"PENDING", "EXPECTED"}
_FAILED_STATUS = {"FAILURE", "ERROR"}


def _contexts(commit: dict | None) -> list[dict]:
    rollup = (commit or {}).get("statusCheckRollup") or {}
    return [c for c in ((rollup.get("contexts") or {}).get("nodes") or []) if c]


def _verdicts(nodes: list[dict]) -> tuple[list[tuple[str, str]], bool, tuple[str, ...]]:
    """(name, lower conclusion) pairs, whether any context lacks a verdict, and the
    annotation paths on the failing ones."""
    pairs: list[tuple[str, str]] = []
    pending = False
    paths: list[str] = []
    for c in nodes:
        if c.get("__typename") == "CheckRun":
            if c.get("status") not in (None, "COMPLETED") or c.get("conclusion") is None:
                pending = True
                continue
            conclusion = str(c["conclusion"]).lower()
            pairs.append((c.get("name") or "", conclusion))
            if conclusion in ("failure", "timed_out", "startup_failure"):
                for a in ((c.get("annotations") or {}).get("nodes") or []):
                    p = (a or {}).get("path")
                    if p and p not in paths and not p.startswith(".github"):
                        paths.append(p)
        else:
            state = c.get("state") or ""
            if state in _PENDING_STATUS:
                pending = True
            elif state in _FAILED_STATUS:
                pairs.append((c.get("context") or "", "failure"))
            else:
                pairs.append((c.get("context") or "", state.lower()))
    return pairs, pending, tuple(paths)


def parse_queue_response(response: dict, repo: str) -> QueueSnapshot:
    """``build_queue_query``'s answer as a ``QueueSnapshot``. Total: a missing or
    null block reads as an empty queue / unknown main."""
    from server.github.pr_status import has_human_hold
    node = (((response or {}).get("data") or {}).get("repository")) or {}
    main = ((node.get("defaultBranchRef") or {}).get("target")) or {}
    main_pairs, _pending, _paths = _verdicts(_contexts(main))
    entries: list[GroupEntry] = []
    for n in ((((node.get("mergeQueue") or {}).get("entries") or {}).get("nodes")) or []):
        pr = (n or {}).get("pullRequest") or {}
        if pr.get("number") is None:
            continue
        head = n.get("headCommit") or {}
        pairs, pending, paths = _verdicts(_contexts(head))
        entries.append(GroupEntry(
            number=int(pr["number"]), position=int(n.get("position") or 0),
            state=n.get("state") or "", group_sha=head.get("oid"),
            head_sha=pr.get("headRefOid") or "", head_ref=pr.get("headRefName") or "",
            node_id=pr.get("id") or "", failed_jobs=failed_group_jobs(pairs),
            transient_jobs=transient_group_jobs(pairs), pending=pending, failure_paths=paths,
            files=tuple(f["path"] for f in ((pr.get("files") or {}).get("nodes") or [])
                        if f and f.get("path")),
            human_hold=has_human_hold(
                lab.get("name") for lab in ((pr.get("labels") or {}).get("nodes") or []) if lab),
        ))
    return QueueSnapshot(repo=repo, entries=tuple(entries), main_sha=main.get("oid"),
                         main_failed_jobs=frozenset(failed_group_jobs(main_pairs)))


# The per-repo memory row lives in CI/CD Doctor's target state, so its systemic
# loop reads PR Doctor's verdict without a seam (it only scans ``systemic*`` keys).
ROW_PREFIX = "queue-attribution:"


def row_key(repo: str) -> str:
    return f"{ROW_PREFIX}{repo}"


def describe(repo: str, att: Attribution, plan: GroupPlan, *, mutate: bool) -> str:
    """The one feed line per group failure: who broke it and what PR Doctor does."""
    jobs = ", ".join(att.jobs)
    if att.verdict == MAIN:
        return (f"{repo} merge-queue group failed on {jobs}: main is red on the same "
                f"jobs, no PR blamed — left to CI/CD Doctor")
    if att.verdict == UNKNOWN:
        who = ", ".join(f"#{n}" for n in att.candidates)
        act = (f"re-queued {', '.join(f'#{n}' for n in plan.requeue)} to split the batch"
               if plan.requeue else "needs a human to split the batch")
        return f"{repo} merge-queue group failed on {jobs}: one of {who}; {act}"
    who = (f"#{att.culprit} with #{att.earlier} (semantic conflict)" if att.verdict == PAIR
           else f"#{att.culprit}")
    if att.evidence == RECURRENT:
        who += f" (failed in {len(att.evidence_groups)} groups that share only it)"
    if plan.probe is not None:
        act = "re-queued once to rule out a flake"
    elif plan.fix is not None:
        act = f"fixing #{plan.fix}" + (" and dequeuing it" if plan.dequeue else "")
    else:
        act = "no action"
    cleared = f"; {len(att.innocent)} other PR(s) cleared" if att.innocent else ""
    return f"{repo} merge-queue group failed on {jobs}: caused by {who}; {act}{cleared}"


def attributed_pr(row: dict | None, job: str) -> int | None:
    """The PR the latest attribution blames for *job* (normalized), or None —
    the read CI/CD Doctor's systemic loop makes before calling a red "unknown"."""
    hit = ((row or {}).get("jobs") or {}).get(normalize_job(job)) or {}
    if hit.get("verdict") in (CULPRIT, PAIR) and isinstance(hit.get("pr"), int):
        return hit["pr"]
    return None
