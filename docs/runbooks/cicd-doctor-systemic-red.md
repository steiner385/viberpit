# CI/CD Doctor: systemic red

Design: `docs/superpowers/specs/2026-10-31-cicd-doctor-systemic-red-design.md`.

The CI/CD Doctor's systemic-red loop runs every 120 s. It watches merge_group runs, and when
one job fails on candidates of 3 or more distinct PRs within 60 minutes (or on main plus one
candidate), it treats that as one incident:

- it sends one push alert (`ci_systemic_red`) when the incident opens and one when it clears;
- it opens one issue labeled `ci-doctor` + `ci-systemic`;
- it puts a card on the CI/CD Doctor automation, with **Clear brake** and **Dismiss** actions.

## Modes

| Mode | What it does |
|---|---|
| `off` | Nothing runs. Any live brake is lifted on the next tick. |
| `propose` (default when enabled) | Alerts, incident issue, card. Never brakes, never dispatches. |
| `correct` | Adds the brake and one fix session per incident, at most 3 a day per repo. Each is gated by its own setting: `systemic_brake` and `systemic_dispatch_fix`. |

To use `correct`, choose it explicitly on the CI/CD Doctor card. An enabled row with no mode set
resolves to `propose`.

## The brake

For an `external_feed` or `main_regression` incident in `correct` mode, the Doctor adds the
label `ci:systemic-red` to the incident issue. It also writes a body marker:
`<!-- viberpit:systemic-brake {"job": …, "expires_at": …} -->`.

KinDash's `main-red-check.sh` (cairnea/KinDash#20319) reads open issues with that label and
freezes arming and force-enqueuing while the marker is unexpired. Already-queued entries are
left alone.

How long it lasts:
- **TTL:** 240 min, renewed every tick while the incident is live.
- **Hard ceiling:** 600 min. After that the brake is lifted for good and you get one push.
- **Consumer cap:** KinDash ignores any marker more than 12 h out.

How to lift it now:
- close the incident issue; or
- remove the `ci:systemic-red` label; or
- press **Clear brake** on the card; or
- switch the Doctor to `propose` or `off`.

A brake that has been lifted is never re-applied to the same incident.

`poisoner`, `infra` and `unknown` incidents never brake. A poisoner issue includes the owner's
lock-gated dequeue command; the Doctor never runs it.

## AWS spend alarms

To relay the CloudWatch alarms from cairnea/infra#78 as `ci_spend_alarm` pushes, set
`aws_alarm_prefix` to `cairnea-ci-`. Also set `aws_profile` if the daemon host's default AWS
profile is not account 854209349783. The Doctor polls
`aws cloudwatch describe-alarms --state-value ALARM` (read-only) every 5 minutes.

## Red default branch

The systemic rule only sees a red `main` through merge-queue candidates, so a repo that merges
by auto-merge with no queue (e.g. steiner385/viberpit) never trips it, and a queue repo whose push
CI is red can still read "owned" by incidents nobody fixes. The same 120 s loop also judges each
managed repo's **default-branch push CI** directly (#3667, `server/automations/cicd/main_red.py`):

1. **Detect.** The tip is the head SHA of the newest push run on the repo's default branch (read
   from the repo, not assumed to be `main`). The latest run of each workflow on that SHA is
   read; a completed failed job is red when it is a required status check. When no required
   check runs on push (KinDash requires `ci-gate`, which runs only on PRs and merge groups,
   while its push workflow rolls up into `ci`), the rollup jobs (`systemic_rollup_jobs`) on the
   tip stand in. If neither exists, every non-rollup job counts. A tip still in flight, or whose
   run was cancelled (superseded by a newer push), waits: it is never read as green.
2. **Rule out a flake.** In `correct` mode the Doctor re-runs the failed jobs once
   (`rerun-failed-jobs`) and waits for the new attempt. In `propose` mode it never re-runs (it
   never mutates CI) and relies on the grace period. Either way the red must also persist for
   `main_red_grace_min`. A tip that goes green first (the flake passed, or a fix landed) is
   dropped without a finding.
3. **Confirm.** One episode per **first red SHA**: commits that land while the tip is still red
   join it. The Doctor builds the brief: the **bisect window** (the last commit whose push CI was
   green through the first red commit, each with the PR it landed from), the **suspected culprit
   PR** (a merge-queue poisoner that landed in the window, else the first red commit's PR), the
   repo's live **systemic incidents** (same job or not, with their class and poisoner) and the
   **merge-queue failure rate**. It records one `main_red` finding, files one issue labeled
   `ci-doctor` + `ci-main-red` (when `file_issues` is on), and sends one `ci_systemic_red` push.
4. **Fix.** In `correct` mode with `main_red_dispatch_fix` on, one fix session per episode
   (deduped on the episode, so never two at once), briefed to **revert the culprit first** to
   restore green fast, then file a follow-up issue to re-land the change; it fixes forward only
   when no commit in the window explains the red or the revert does not apply. In `propose` mode
   the CI/CD Doctor card lists the red branch with **Dispatch fix**: the tap is the approval. Both
   count toward `systemic_max_fix_sessions_per_day`, shared per repo with systemic incidents.
5. **Escalate.** Still red `main_red_escalate_after_min` after the first red, or
   `main_red_grace_min` after its fix session ended: once per episode, a
   `ci_main_red_escalated` push, an "Escalated" comment and the `ci-escalated` label on the issue
   (the Pipeline main lane shows "escalated"), and the finding is marked escalated, which lists it
   in the owner digest (kind `ci_red`). The card offers **Dispatch fix** again once the session
   has ended.
6. **Resolve.** When the tip goes green the finding resolves (dropping its digest item), the
   issue gets a "Recovered" comment and closes, and a clear push is sent. A failed close is
   retried by the Doctor's issue sweep.

No double-up: when a live merge-queue systemic incident in a **braking** class (the only ones that
dispatch a fix) or one cleared within `systemic_window_min` covers every failing job, the
main-red episode stands aside. A poisoner, infra or unknown incident never suppresses it.

Per repo: the Doctor's `enabled_repos` limits every check, main-red included.

| Setting | Default | Effect |
|---|---|---|
| `main_red_detect` | `true` | Watch the default branch. Off: no new episodes; an open finding still resolves when the tip goes green. |
| `main_red_dispatch_fix` | `true` | `correct` mode: dispatch one revert-first fix session per red episode. |
| `main_red_grace_min` | `30` | Minimum minutes the tip must stay red (and past its re-run) before it becomes a finding; also the time an ended fix session's PR gets to land before escalation. |
| `main_red_escalate_after_min` | `180` | Escalate when still red this long after the first red (0 = only when the fix session ends). |

## Red scheduled and other non-PR workflows

Nightly builds (`schedule`), manual runs (`workflow_dispatch`) and other non-PR runs are
seen by neither PR Doctor nor the checks above. Each tick the Doctor reads the last 8 days
of runs for the watched events in every managed repo (#3745,
`server/automations/cicd/scheduled_red.py`) and judges each workflow, per branch, by its
latest conclusive run. Cancelled and skipped runs are ignored.

1. **Suspect.** The workflow's latest conclusive run failed. In `correct` mode the
   Doctor re-runs that run's failed jobs once.
2. **Confirm.** The episode is confirmed once the workflow is still red after the re-run
   and `scheduled_red_grace_min` has passed. It is keyed by the first red run, so later
   red runs of the same workflow join it and raise its consecutive-red count. The Doctor
   records one `scheduled_red` finding (workflow, latest and first red run, failing jobs,
   consecutive-red count, commit) and files one issue labeled `ci-doctor` +
   `ci-scheduled-red` (when `file_issues` is on).
3. **Fix (`correct` only).** With `scheduled_red_dispatch_fix` on, the Doctor dispatches
   one investigate-and-fix session per episode. It counts toward
   `systemic_max_fix_sessions_per_day`, the same per-repo daily cap that systemic and
   main-red use.
4. **Resolve.** The next green run of the workflow resolves the finding and closes the
   issue. If the workflow goes green before the episode is confirmed (a flake, or a
   quick fix), the episode is dropped and leaves nothing behind. A later red starts a
   new episode with a new issue.

| Setting | Default | Effect |
|---|---|---|
| `scheduled_red_detect` | `true` | Watch non-PR runs. When off, no new episodes open, but an open finding still resolves on a green run. |
| `scheduled_red_dispatch_fix` | `true` | `correct` mode: dispatch one fix session per red workflow episode. |
| `scheduled_red_events` | `schedule,workflow_dispatch` | Comma-separated events to watch, e.g. add `repository_dispatch` or `push`. `push` counts only on non-default branches, because the default branch belongs to the main-red check. |
| `scheduled_red_workflows` | *(empty = all)* | Regex on the workflow name. Only matching workflows open episodes. An invalid regex matches none. |
| `scheduled_red_grace_min` | `15` | Minimum minutes a workflow must stay red (and past its re-run) before it becomes a finding. |
