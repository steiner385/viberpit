"""SystemicRedLoop: the systemic-red incident state machine (spec 2026-10-31 §3-§6).

Per tick and per repo it reads merge_group candidates and the latest push:main runs,
clears or renews live incidents, opens new ones (issue + one push), and in ``correct``
mode sets the issue-borne brake and dispatches one fix session per incident. It also
raises the queue-thrash finding and bridges AWS spend alarms. It also judges the
default branch's tip directly (#3667, ``cicd.main_red``): a repo with no merge queue never
trips the systemic rule, so a red tip that survives one re-run becomes one ``main_red``
finding and, in ``correct`` mode, one fix-forward session per red episode. Failing
non-PR workflow runs (nightly, dispatch; #3745, ``cicd.scheduled_red``) run the same
episode machine per workflow. Every I/O seam is
injected. State lives in the ctx's target-state rows and is written after each
successful side effect, so a restart never replays one. Fail-open: an unreadable repo
changes nothing, and a tick never raises.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from viberpit import gitrepos

from server.github.host_failures import is_transient_github_edge_failure, log_gh_failure

from ..base import ActionableItem, ActionSpec
from ..context import observation_failed
from . import main_red as mr
from . import scheduled_red as sr
from . import systemic as sy
from .systemic import RunObs

log = logging.getLogger(__name__)

BRAKE_LABEL = "ci:systemic-red"
ISSUE_LABELS = ["ci-doctor", "ci-systemic"]
_DAY_S = 24 * 3600.0
_CONSUMER_CAP_S = 12 * 3600.0  # the KinDash consumer rejects markers further out
_ALARM_EVERY_S = 300.0
DEFAULTS: dict[str, Any] = {
    "systemic_window_min": 60, "systemic_min_prs": 3, "systemic_rollup_jobs": "ci,ci-gate",
    "systemic_external_feed_jobs": "^security: audit$", "systemic_quiet_clear_min": 90,
    "systemic_brake_ttl_min": 240, "systemic_brake_max_min": 600,
    "systemic_dispatch_fix": True, "systemic_brake": True,
    "systemic_max_fix_sessions_per_day": 3, "thrash_min_failed_per_hour": 6,
    "main_red_detect": True, "main_red_dispatch_fix": True, "main_red_grace_min": 30,
    "main_red_escalate_after_min": 180,
    "scheduled_red_detect": True, "scheduled_red_dispatch_fix": True,
    "scheduled_red_events": sr.DEFAULT_EVENTS, "scheduled_red_workflows": "",
    "scheduled_red_grace_min": 15,
    "file_issues": True,
}
_META_TTL_S = 1800.0  # default branch + required checks change rarely


def _cfg(config: dict, key: str) -> Any:
    value = config.get(key)
    return DEFAULTS[key] if value is None or value == "" else value


def _short(repo: str) -> str:
    return repo.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class _Episode:
    """What differs between the loop-owned red episodes (``main_red``,
    ``scheduled_red``) when ``_episode_act`` records, files, alerts and dispatches."""
    kind: str  # event-kind prefix and the finding kind
    what: str  # human label in event summaries
    labels: tuple[str, ...]
    dispatch_knob: str
    fingerprint: str
    origin_ref: str
    title: Callable[[dict], str]
    body: Callable[[dict], str]
    detail: Callable[[dict], dict]
    prompt: Callable[[dict], str]
    alert_title: Callable[[dict], str]
    alert_body: Callable[[dict], str]
    flaky_xref: bool = False


class SystemicRedLoop:
    def __init__(self, ctx: Any, *, read_config, list_repos,
                 fetch_runs: Callable[[str, str, float, str | None], Awaitable[list[RunObs]]],
                 fetch_log: Callable[[str, int], Awaitable[str]],
                 file_issue: Callable[[str, str, str, list[str]], Awaitable[int | None]],
                 comment_issue: Callable[[str, int, str], Awaitable[bool]],
                 edit_issue_body: Callable[[str, int, str], Awaitable[bool]],
                 add_label: Callable[[str, int, str], Awaitable[bool]],
                 remove_label: Callable[[str, int, str], Awaitable[bool]],
                 close_issue: Callable[[str, int], Awaitable[bool]],
                 issue_snapshot: Callable[[str, int], Awaitable[dict | None]],
                 notify: Callable[..., Awaitable[object]],
                 spawn_fix: Callable[[str, str, str], Awaitable[tuple[str, bool] | None]],
                 failed_hourly_counts: Callable[[str], Awaitable[tuple[int, list[int], float, int]]],
                 alarms_in_alarm: Callable[[dict], Awaitable[list[dict] | None]],
                 clock: Callable[[], float],
                 fetch_repo_meta: Callable[[str], Awaitable[tuple[str, set[str]]]]
                 | None = None,
                 rerun_failed: Callable[[str, int], Awaitable[bool]] | None = None,
                 upsert_finding: Callable[..., Awaitable[None]] | None = None,
                 resolve_finding: Callable[[str, str, bool], Awaitable[None]] | None = None,
                 open_flaky_tests: Callable[[str], Awaitable[list[str]]] | None = None,
                 window_commits: Callable[[str, str, str], Awaitable[list[dict]]]
                 | None = None,
                 session_live: Callable[[str], Awaitable[bool | None]] | None = None,
                 ) -> None:
        self._ctx = ctx
        self._read_config = read_config
        self._list_repos = list_repos
        self._fetch_runs = fetch_runs
        self._fetch_log = fetch_log
        self._file_issue = file_issue
        self._comment = comment_issue
        self._edit = edit_issue_body
        self._add_label = add_label
        self._remove_label = remove_label
        self._close = close_issue
        self._snapshot = issue_snapshot
        self._notify = notify
        self._spawn = spawn_fix
        self._hourly = failed_hourly_counts
        self._alarms = alarms_in_alarm
        self._clock = clock
        self._repo_meta = fetch_repo_meta
        self._rerun = rerun_failed
        self._upsert_finding = upsert_finding
        self._resolve_finding = resolve_finding
        self._open_flaky = open_flaky_tests
        self._window_commits = window_commits  # (repo, good, bad) -> commits newest first
        self._session_live = session_live  # session id -> live? (None: unknown)
        self._meta: dict[str, tuple[float, str, frozenset[str]]] = {}
        self._lock = asyncio.Lock()
        self._last_alarm_check: float | None = None
        self._failed_hour: dict[str, int] = {}  # repo -> failed merge_group runs, last hour

    async def tick(self) -> None:
        async with self._lock:
            try:
                await self._run()
            except Exception:  # noqa: BLE001 — a tick must never crash the loop
                observation_failed(self._ctx)
                log.warning("cicd_systemic.tick_failed", exc_info=True)

    async def _safe(self, fn: Callable[..., Awaitable[Any]], *args: Any, default: Any = None,
                    **kw: Any) -> Any:
        """Call one seam; any exception is logged and read as ``default`` (fail-open)."""
        try:
            return await fn(*args, **kw)
        except Exception:  # noqa: BLE001
            log.warning("cicd_systemic.seam_failed %s", getattr(fn, "__name__", fn), exc_info=True)
            return default

    async def _save(self, key: str, state: dict) -> None:
        await self._ctx.set_target_state(key, state)

    async def _run(self) -> None:
        mode, config = await self._read_config()
        if mode == "off":
            await self._lift_all()
            self._ctx.cicd_systemic_counts = {"incidents": 0, "braked": 0, "thrash": False,
                                              "alarms": 0, "main_red": 0,
                                              "scheduled_red": 0}
            return
        now = self._clock()
        for repo in await self._list_repos(config):
            try:
                await self._repo_tick(str(repo), mode, config, now)
            except Exception:  # noqa: BLE001 — one repo must never stall the tick
                log.warning("cicd_systemic.repo_failed repo=%s", repo, exc_info=True)
        await self._aws(config, now)
        states = await self._ctx.list_target_states()
        # Dismissed and clearing incidents are off the card, so they are not counted.
        incidents = [s for k, s in states.items() if k.startswith("systemic:")
                     and not s.get("dismissed") and not s.get("clearing")]
        self._ctx.cicd_systemic_counts = {
            "incidents": len(incidents),
            "braked": sum(1 for s in incidents if s.get("brake_state") == "set"),
            "thrash": any(k.startswith("systemic-thrash:") for k in states),
            "alarms": sum(1 for k in states if k.startswith("systemic-alarm:")),
            "main_red": sum(1 for k, s in states.items()
                            if k.startswith(mr.STATE_PREFIX) and s.get("confirmed")),
            "scheduled_red": sum(1 for k, s in states.items()
                                 if k.startswith(sr.STATE_PREFIX) and s.get("confirmed")),
        }

    async def _lift_all(self) -> None:
        """Off mode: lift every live brake now. No fetching, detection or alerts."""
        for key, state in (await self._ctx.list_target_states()).items():
            if key.startswith("systemic:") and state.get("brake_state") in ("set", "failed"):
                repo = key[len("systemic:"):].rsplit(":", 1)[0]
                try:
                    await self._lift(repo, key, state, "lifted")
                except Exception:  # noqa: BLE001
                    log.warning("cicd_systemic.lift_failed key=%s", key, exc_info=True)

    # --- per repo -----------------------------------------------------------------

    async def _branch_meta(self, repo: str, now: float) -> tuple[str, frozenset[str]]:
        """(default branch, required checks), cached. A failed read keeps the last
        good answer, else assumes ``main`` with no readable required set."""
        hit = self._meta.get(repo)
        if hit is not None and now - hit[0] < _META_TTL_S:
            return hit[1], hit[2]
        if self._repo_meta is None:
            return "main", frozenset()
        try:
            branch, required = await self._repo_meta(repo)
        except Exception:  # noqa: BLE001 — fail-open on the last good answer
            log.info("cicd_systemic.repo_meta_failed repo=%s", repo, exc_info=True)
            return (hit[1], hit[2]) if hit is not None else ("main", frozenset())
        self._meta[repo] = (now, str(branch or "main"), frozenset(required or ()))
        return self._meta[repo][1], self._meta[repo][2]

    async def _repo_tick(self, repo: str, mode: str, config: dict, now: float) -> None:
        window_s = float(_cfg(config, "systemic_window_min")) * 60
        quiet_s = float(_cfg(config, "systemic_quiet_clear_min")) * 60
        branch, required = await self._branch_meta(repo, now)
        try:  # both reads first: a failed read changes nothing this tick
            cands = await self._fetch_runs(repo, "merge_group", now - max(window_s, quiet_s), None)
            pushes = await self._fetch_runs(repo, "push", now - _DAY_S, branch)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, gitrepos.GhError) and is_transient_github_edge_failure(str(exc)):
                # GitHub's own edge failing, self-healing next tick: WARNING would
                # file a non-actionable auto-error (same stance as cicd_doctor).
                log.info("cicd_systemic.fetch_unavailable repo=%s: %s", repo, exc)
            elif isinstance(exc, gitrepos.GhError):
                # Host-wide outages (unreachable, auth, rate limit) collapse into
                # the debounced host event instead of one issue per repo (#3379).
                log_gh_failure(log, str(exc), "cicd_systemic.fetch_failed repo=%s",
                               repo, exc_info=True)
            else:
                log.warning("cicd_systemic.fetch_failed repo=%s", repo, exc_info=True)
            return
        mains: dict[int, RunObs] = {}
        for r in pushes:
            if r.status == "completed" and (r.workflow_id not in mains
                                            or r.created_ts > mains[r.workflow_id].created_ts):
                mains[r.workflow_id] = r
        windowed = [c for c in cands if now - window_s < c.created_ts <= now]
        rollups = frozenset(j.strip() for j in str(_cfg(config, "systemic_rollup_jobs")).split(",")
                            if j.strip())
        await self._thrash(repo, cands, config, now)
        prefix = f"systemic:{repo}:"
        cooldown_prefix = f"systemic-cleared:{repo}:"
        all_states = await self._ctx.list_target_states()
        live = {k: s for k, s in all_states.items() if k.startswith(prefix)}
        cleared_at: dict[str, float] = {}
        for k, s in all_states.items():
            if not k.startswith(cooldown_prefix):
                continue
            if now - float(s.get("cleared_ts", 0)) >= window_s:
                await self._ctx.delete_target_state(k)  # its failures left the window
            else:
                cleared_at[k[len(cooldown_prefix):]] = float(s["cleared_ts"])
        hits = {h.job: h for h in sy.detect(windowed, mains, now=now, window_s=window_s,
                                            min_prs=int(_cfg(config, "systemic_min_prs")),
                                            rollups=rollups)}
        for key, state in live.items():
            if state.get("clearing") or sy.is_cleared(
                    state["job"], float(state["opened_ts"]), cands, mains, now=now,
                    quiet_s=quiet_s, rollups=rollups):
                await self._clear(repo, key, state, now)
                continue
            if state.get("dismissed"):
                continue  # operator dismissed: tracked only so it can clear, never acted on
            hit = hits.get(state["job"])
            if hit is not None:
                await self._reclassify(repo, key, state, hit, windowed, mains, config)
            await self._live(repo, key, state, mode, config, now)
        live_jobs = {s.get("job") for s in live.values()}
        created = {r.run_id: r.created_ts for r in windowed}
        for job, hit in hits.items():
            if job in live_jobs:
                continue
            since = cleared_at.get(job)
            if since is not None and not any(created.get(r, 0.0) > since
                                             for r in hit.failing_runs):
                continue  # only failures the just-cleared incident already covered
            await self._open(repo, prefix, hit, windowed, mains, mode, config, now)
        # After the systemic pass, so an incident opened this tick is already live
        # when the main-red episode checks whether the queue path owns its jobs.
        await self._main_red(repo, pushes, mode, config, now, branch=branch,
                             required=set(required), rollups=rollups)
        await self._scheduled_red(repo, mode, config, now, branch=branch)

    async def _reclassify(self, repo: str, key: str, state: dict, hit: sy.Hit,
                          cands: list[RunObs], mains: dict[int, RunObs], config: dict) -> None:
        """§5c: re-run the pure classifier; a move out of BRAKE_CLASSES lifts the brake
        (in ``_correct``) and the incident is never re-braked or re-dispatched. The issue
        body is refreshed so the owner sees the new class (and a poisoner's dequeue
        command); with a brake on the issue, ``_correct`` rewrites the body instead."""
        klass = sy.classify(hit, cands, mains, normalized_sig=state.get("signature") or "",
                            external_feed_re=str(_cfg(config, "systemic_external_feed_jobs")))
        klass, queue_pr = await self._queue_attributed(repo, hit.job, klass)
        if klass == state.get("class"):
            return
        state["class"] = klass
        if klass == "poisoner":
            state["poisoner_pr"] = queue_pr or sy.poisoner_pr(hit, cands, mains)
        if klass not in sy.BRAKE_CLASSES:
            state["reclassified_out"] = True
        await self._save(key, state)
        await self._ctx.emit("info", f"{state['job']} reclassified as {sy.class_label(klass)}",
                             kind="systemic_reclassified", target=key)
        number = state.get("issue_number")
        if (number is not None and not state.get("owner_closed")
                and state.get("brake_state") not in ("set", "failed")):
            await self._safe(self._edit, repo, int(number), sy.issue_body(state, repo=repo),
                             default=False)

    async def _queue_attributed(self, repo: str, job: str, klass: str) -> tuple[str, int | None]:
        """Upgrade an ``unknown`` red to ``poisoner`` when PR Doctor's merge-queue
        attribution (#3617) has already named the queued PR that breaks *job*.

        The stack proof in ``sy.classify`` needs the job green on push:main and every
        failing stack to share one PR; PR Doctor's read adds the per-entry group
        results and the diff-vs-failure overlap, so it can name a culprit this loop
        could only call ``unknown``. ``poisoner`` is never a brake class, so the
        upgrade can only remove a brake, never add one."""
        from server.automations.pr_doctor_queue import attributed_pr, row_key
        if klass != "unknown":
            return klass, None
        try:
            pr = attributed_pr(await self._ctx.get_target_state(row_key(repo)), job)
        except Exception:  # noqa: BLE001 — fail-open: keep the classifier's answer
            log.debug("cicd_systemic.queue_attribution_read_failed repo=%s", repo, exc_info=True)
            return klass, None
        return ("poisoner", pr) if pr is not None else (klass, None)

    async def _live(self, repo: str, key: str, state: dict, mode: str, config: dict,
                    now: float) -> None:
        if state.get("owner_closed"):
            return
        number = state.get("issue_number")
        if number is None:
            await self._file(repo, key, state)
        elif (await self._safe(self._snapshot, repo, number) or {}).get("state") == "closed":
            state["owner_closed"] = True
            if state.get("brake_state") in ("set", "failed"):
                state["brake_state"] = "lifted"
            await self._save(key, state)
            await self._ctx.emit("info", f"{repo} #{number} closed by a human; brake lifted, "
                                 "incident left to clear on its own", kind="systemic_owner_closed",
                                 target=key)
            return
        await self._correct(repo, key, state, mode, config, now)
        await self._alert_open(repo, key, state)

    async def _open(self, repo: str, prefix: str, hit: sy.Hit, cands: list[RunObs],
                    mains: dict[int, RunObs], mode: str, config: dict, now: float) -> None:
        log_text = ""
        if hit.failing_job_ids:
            log_text = await self._safe(self._fetch_log, repo, hit.failing_job_ids[-1],
                                        default="") or ""
        sig, excerpt = sy.signature(log_text)
        fp = sy.fingerprint(repo, hit.job, sig)
        klass = sy.classify(hit, cands, mains, normalized_sig=sig,
                            external_feed_re=str(_cfg(config, "systemic_external_feed_jobs")))
        klass, queue_pr = await self._queue_attributed(repo, hit.job, klass)
        state: dict[str, Any] = {
            "job": hit.job, "class": klass, "rule": hit.rule, "fingerprint": fp,
            "opened_ts": now, "first_failed_ts": hit.first_failed_ts,
            "last_failed_ts": hit.last_failed_ts, "prs": list(hit.prs),
            "runs": list(hit.failing_runs), "signature": sig, "excerpt": excerpt,
            "poisoner_pr": (queue_pr or sy.poisoner_pr(hit, cands, mains))
                           if klass == "poisoner" else None,
            "issue_number": None, "brake_set_ts": None, "brake_expires_ts": None,
            "brake_state": "none", "session_id": None, "alerted_open": False,
            "owner_closed": False, "failed_per_hour": self._failed_hour.get(repo),
        }
        key = prefix + fp
        await self._save(key, state)
        await self._ctx.emit("warn", f"{repo}: {hit.job} systemic red on {sy.pr_count(hit.prs)} "
                             f"({sy.class_label(klass)})", kind="systemic_open", target=key)
        await self._file(repo, key, state)
        await self._correct(repo, key, state, mode, config, now)
        await self._alert_open(repo, key, state)

    async def _file(self, repo: str, key: str, state: dict) -> None:
        number = await self._safe(self._file_issue, repo, sy.issue_title(state),
                                  sy.issue_body(state, repo=repo), list(ISSUE_LABELS))
        if number is None:
            if not state.get("file_failed_emitted"):  # once per incident, not every tick
                state["file_failed_emitted"] = True
                await self._save(key, state)
                await self._ctx.emit("warn", f"{repo}: incident issue for {state['job']} not "
                                     "filed; will retry", kind="systemic_file_failed", target=key)
            return
        state["issue_number"] = int(number)
        await self._save(key, state)

    async def _alert_open(self, repo: str, key: str, state: dict) -> None:
        if state.get("alerted_open"):
            return
        brake = {"set": ", queue braked", "failed": ", brake NOT set"}.get(
            state.get("brake_state", ""), "")
        title = (f"{_short(repo)}: {state['job']} red on {sy.pr_count(state.get('prs'))} "
                 f"({sy.class_label(state['class'])}{brake})")
        body = sy.recommended_action(state)
        state["alerted_open"] = True  # persisted first: a crash can't double-push
        await self._save(key, state)
        await self._safe(self._notify, "ci_systemic_red", title, body, repo=repo,
                         url=self._issue_url(repo, state))

    @staticmethod
    def _issue_url(repo: str, state: dict) -> str | None:
        n = state.get("issue_number")
        return f"https://github.com/{repo}/issues/{n}" if n else None

    # --- correct mode: brake and fix dispatch -------------------------------------

    async def _correct(self, repo: str, key: str, state: dict, mode: str, config: dict,
                       now: float) -> None:
        brake_class = state.get("class") in sy.BRAKE_CLASSES
        if (mode == "correct" and brake_class and not state.get("reclassified_out")
                and bool(_cfg(config, "systemic_brake"))):
            if state.get("issue_number") is not None:
                await self._brake(repo, key, state, config, now)
        elif state.get("brake_state") in ("set", "failed"):
            # Braking turned off (mode, knob, or the class left BRAKE_CLASSES): lift now.
            await self._lift(repo, key, state, "lifted")
        if (mode == "correct" and brake_class and not state.get("reclassified_out")
                and bool(_cfg(config, "systemic_dispatch_fix")) and not state.get("session_id")):
            await self._dispatch(repo, key, state, config, now)

    async def _lift(self, repo: str, key: str, state: dict, final: str) -> bool:
        """Remove the label and marker, then record ``final`` ("lifted" | "ceiling").
        On a failed write the state is unchanged, so the next tick retries."""
        number = state.get("issue_number")
        if number is not None and not await self._unbrake(repo, int(number),
                                                          {**state, "brake_state": final}):
            await self._ctx.emit("warn", f"{repo} #{number}: brake lift failed; will retry",
                                 kind="systemic_lift_failed", target=key)
            return False
        state["brake_state"] = final
        await self._save(key, state)
        return True

    async def _brake(self, repo: str, key: str, state: dict, config: dict, now: float) -> None:
        if state.get("brake_state") in ("lifted", "ceiling"):
            return  # never re-brake an incident once lifted
        number = int(state["issue_number"])
        max_s = float(_cfg(config, "systemic_brake_max_min")) * 60
        set_ts = state.get("brake_set_ts")
        if set_ts is not None and now - float(set_ts) >= max_s:
            if not await self._lift(repo, key, state, "ceiling"):
                return
            hours = max_s / 3600
            await self._safe(self._notify, "ci_systemic_red",
                             f"{_short(repo)}: brake lifted after {hours:g} h; incident still live",
                             f"{state['job']} is still red; the brake will not be re-applied.",
                             repo=repo, url=self._issue_url(repo, state))
            return
        anchor = float(set_ts) if set_ts is not None else now
        ttl_s = float(_cfg(config, "systemic_brake_ttl_min")) * 60
        expires = min(now + ttl_s, anchor + max_s, now + _CONSUMER_CAP_S)
        marker = sy.brake_marker(job=state["job"], klass=state["class"],
                                 incident=state["fingerprint"], set_at=anchor, expires_at=expires)
        state["failed_per_hour"] = self._failed_hour.get(repo, state.get("failed_per_hour"))
        snap = await self._safe(self._snapshot, repo, number)
        if (snap is not None and state.get("brake_state") == "set"
                and BRAKE_LABEL not in (snap.get("labels") or [])):
            # The Doctor only removes the label inside _lift/_unbrake, which never leaves
            # brake_state "set" behind: a set brake with no label is a human's kill
            # switch. Honor it like a closed issue: strip the marker, never re-brake.
            if await self._lift(repo, key, state, "lifted"):
                await self._ctx.emit("info", f"{repo} #{number}: {BRAKE_LABEL} removed by a "
                                     "human; brake lifted and not re-applied",
                                     kind="systemic_owner_lifted", target=key)
            return
        ok = False
        if snap is not None:  # a failed read never opens or renews a brake
            shown = {**state, "brake_state": "set", "brake_expires_ts": expires}
            body = sy.issue_body(shown, repo=repo, marker=marker)
            if BRAKE_LABEL not in (snap.get("labels") or []):
                await self._safe(self._add_label, repo, number, BRAKE_LABEL, default=False)
            if await self._safe(self._edit, repo, number, body, default=False):
                check = await self._safe(self._snapshot, repo, number)
                # Verify what the consumer will honor: its FIRST marker match is ours.
                ok = bool(check) and sy.first_brake_marker(check.get("body") or "") == marker \
                    and BRAKE_LABEL in (check.get("labels") or [])
        if ok:
            state.update(brake_state="set", brake_set_ts=anchor, brake_expires_ts=expires)
        else:
            what = "brake renewal failed" if state.get("brake_state") == "set" else "brake NOT set"
            state["brake_state"] = "failed"
            await self._ctx.emit("warn", f"{repo} #{number}: {what} for {state['job']}; "
                                 "will retry next tick", kind="systemic_brake_failed", target=key)
        await self._save(key, state)

    async def _unbrake(self, repo: str, number: int, shown: dict) -> bool:
        """Make the issue carry no brake. Label absent and marker absent is success; a
        present marker is replaced by the body rebuilt from ``shown``."""
        snap = await self._safe(self._snapshot, repo, number)
        if snap is None:
            return False
        if BRAKE_LABEL in (snap.get("labels") or []) and not await self._safe(
                self._remove_label, repo, number, BRAKE_LABEL, default=False):
            return False
        body = snap.get("body") or ""
        if sy.strip_brake_marker(body) == body:
            return True
        return bool(await self._safe(self._edit, repo, number, sy.issue_body(shown, repo=repo),
                                     default=False))

    async def _dispatch(self, repo: str, key: str, state: dict, config: dict, now: float, *,
                        origin_ref: str | None = None, prompt: str | None = None,
                        kind: str = "systemic_dispatch") -> str:
        """Spawn (or join) one fix session, under the per-repo daily cap that
        systemic incidents and main-red episodes share. Returns ``spawned``,
        ``joined``, ``capped`` or ``failed`` (retried next tick)."""
        day_key = f"systemic-dispatch:{repo}:{time.strftime('%Y-%m-%d', time.gmtime(now))}"
        counter = await self._ctx.get_target_state(day_key) or {}
        count = int(counter.get("count", 0))
        if count >= int(_cfg(config, "systemic_max_fix_sessions_per_day")):
            return "capped"
        spawned = await self._safe(self._spawn, repo,
                                   origin_ref or f"{repo}#systemic:{state['fingerprint']}",
                                   prompt or sy.fix_prompt(state, repo=repo))
        if not spawned or not spawned[0]:
            return "failed"  # not spawned: retry next tick, counter untouched
        sid, created = str(spawned[0]), bool(spawned[1])
        state["session_id"] = sid
        await self._save(key, state)
        if not created:  # joined a live session for this incident: not a new spawn
            return "joined"
        await self._ctx.set_target_state(day_key, {"count": count + 1})
        what = state.get("job") or ", ".join(state.get("jobs") or ())
        await self._ctx.emit("info", f"{repo}: fix session {sid} dispatched for {what}",
                             kind=kind, target=key, session_id=sid)
        return "spawned"

    # --- red default branch (#3667) ------------------------------------------------

    async def _main_red(self, repo: str, pushes: list[RunObs], mode: str, config: dict,
                        now: float, *, branch: str, required: set[str],
                        rollups: frozenset[str]) -> None:
        """One red episode per repo, keyed ``main-red:<repo>`` and deduped by its first
        red SHA: a later commit that lands while the tip is still red joins it.

        suspect -> (correct mode) re-run the failed jobs once -> still red after the
        re-run and ``main_red_grace_min`` -> confirmed: finding, issue, alert and (in
        correct mode) one fix session. A green tip ends the episode at any stage; an
        unconfirmed one (a flake the re-run cleared) leaves no trace."""
        key = f"{mr.STATE_PREFIX}{repo}"
        state = await self._ctx.get_target_state(key) or {}
        verdict = mr.tip_verdict(pushes, required=required, rollups=rollups, now=now)
        if verdict.status == "green":
            if state:
                await self._main_red_resolve(repo, key, state, verdict, branch=branch)
            return
        if not bool(_cfg(config, "main_red_detect")):
            if state and not state.get("confirmed"):
                await self._ctx.delete_target_state(key)  # stand down; a finding still clears
            return
        if verdict.status != "red":
            return  # nothing pushed yet, or the tip (or its re-run) is still in flight
        if not state:
            state = {"first_red_sha": verdict.sha, "first_red_ts": now, "confirmed": False,
                     "rerun": {}, "rerun_requested": False, "issue_number": None,
                     "session_id": None, "alerted_open": False, "branch": branch}
            await self._ctx.emit("info", f"{repo}: {branch} red at {verdict.sha[:8]} "
                                 f"({', '.join(verdict.jobs)}); checking for a flake",
                                 kind="main_red_suspect", target=key)
        states = await self._ctx.list_target_states()
        state.update(tip_sha=verdict.sha, jobs=list(verdict.jobs), runs=list(verdict.runs),
                     job_ids=list(verdict.job_ids), branch=branch,
                     correlated=mr.correlate(states, repo, list(verdict.jobs)),
                     queue_failed_per_hour=self._failed_hour.get(repo),
                     queue_thrash=f"systemic-thrash:{repo}" in states)
        if state.get("confirmed"):
            await self._save(key, state)
            await self._main_red_enrich(repo, key, state, pushes, required=required,
                                        rollups=rollups, now=now)
            await self._main_red_act(repo, key, state, mode, config, now, branch=branch)
            await self._main_red_escalate(repo, key, state, config, now, branch=branch)
            return
        owned = self._systemic_jobs(states, repo)
        if set(verdict.jobs) <= owned:
            # The merge-queue path already owns this red AND dispatches its fix
            # (a braking class); never double up on it.
            if not state.get("systemic_skip"):
                state["systemic_skip"] = True
                await self._ctx.emit("info", f"{repo}: {branch} red is already a systemic "
                                     "incident; not opening a main-red finding",
                                     kind="main_red_systemic_skip", target=key)
            await self._save(key, state)
            return
        state["systemic_skip"] = False
        if mode == "correct" and self._rerun is not None:
            if not state.get("rerun_requested"):
                await self._main_red_rerun(repo, key, state, verdict)
                return
            if not self._rerun_settled(state, verdict.tip_runs):
                await self._save(key, state)
                return
        if now - float(state["first_red_ts"]) < float(_cfg(config, "main_red_grace_min")) * 60:
            await self._save(key, state)
            return
        state["rerun_outcome"] = ("done" if state.get("rerun") else "unavailable") \
            if mode == "correct" and self._rerun is not None else "skipped"
        state.update(confirmed=True, confirmed_ts=now)
        await self._save(key, state)
        await self._ctx.emit("warn", f"{repo}: {branch} red since "
                             f"{state['first_red_sha'][:8]} ({', '.join(verdict.jobs)})",
                             kind="main_red_open", target=key)
        await self._main_red_enrich(repo, key, state, pushes, required=required,
                                    rollups=rollups, now=now)
        await self._main_red_act(repo, key, state, mode, config, now, branch=branch)

    async def _main_red_enrich(self, repo: str, key: str, state: dict, pushes: list[RunObs],
                               *, required: set[str], rollups: frozenset[str],
                               now: float) -> None:
        """Once per confirmed episode, before the finding, issue and brief are built:
        the bisect window (last green commit -> first red commit, with the PR each
        commit landed from) and the suspected culprit PR. A failed commit read leaves
        the window with just the first red commit; it is never retried, so one bad
        read cannot hold back the issue or the fix session."""
        if "window" in state:
            state["suspect_pr"] = mr.suspect_pr(state["window"], state.get("correlated") or [])
            return
        first = str(state["first_red_sha"])
        good = mr.last_green_sha(pushes, first, required=required, rollups=rollups, now=now)
        window: list[dict] = []
        if self._window_commits is not None:
            window = list(await self._safe(self._window_commits, repo, good, first,
                                           default=[]) or [])
        state.update(last_green_sha=good, window=window or [{"sha": first}])
        state["suspect_pr"] = mr.suspect_pr(state["window"], state.get("correlated") or [])
        await self._save(key, state)

    async def _main_red_escalate(self, repo: str, key: str, state: dict, config: dict,
                                 now: float, *, branch: str) -> None:
        """Still red past ``main_red_escalate_after_min``, or after its fix session
        ended: tell a person once (``ci_main_red_escalated`` push, an issue comment and
        ``ci-escalated`` label, and the finding marked escalated, which puts it in the
        owner digest). Each side effect is journaled before the next."""
        if state.get("escalated"):
            return
        sid = state.get("session_id")
        if sid and self._session_live is not None:
            live = await self._safe(self._session_live, str(sid))
            if live is False and state.get("session_ended_ts") is None:
                state["session_ended_ts"] = now
                await self._save(key, state)
                await self._ctx.emit("info", f"{repo}: main-red fix session {sid} ended; "
                                     f"{branch} still red", kind="main_red_session_ended",
                                     target=key, session_id=str(sid))
        reason = mr.escalation_reason(
            state, now=now,
            escalate_after_s=float(_cfg(config, "main_red_escalate_after_min")) * 60,
            session_grace_s=float(_cfg(config, "main_red_grace_min")) * 60)
        if reason is None:
            return
        state.update(escalated=True, escalated_ts=now, escalation_reason=reason)
        await self._save(key, state)  # persisted first: a crash can't double-push
        await self._ctx.emit("warn", f"{repo}: {branch} red since "
                             f"{state['first_red_sha'][:8]}: {reason}; escalated",
                             kind="main_red_escalated", target=key)
        ep = self._main_red_episode(repo, state, branch=branch)
        await self._safe(self._notify, "ci_main_red_escalated",
                         f"{_short(repo)}: {branch} still red; needs you",
                         f"{ep.alert_body(state)}; {reason}.", repo=repo,
                         url=self._issue_url(repo, state))
        number = state.get("issue_number")
        if number is not None:
            await self._safe(self._comment, repo, int(number),
                             f"Escalated to the owner: {reason}.", default=False)
            await self._safe(self._add_label, repo, int(number), mr.ESCALATED_LABEL,
                             default=False)
        if self._upsert_finding is not None:
            await self._safe(self._upsert_finding, repo, ep.fingerprint, ep.title(state),
                             ep.detail(state), number)

    @staticmethod
    def _systemic_jobs(states: dict[str, dict], repo: str) -> set[str]:
        """Normalized jobs the merge-queue path owns AND fixes: the repo's live
        incidents in a braking class (the only ones it dispatches a session for), and
        any it cleared within the window (a green candidate carrying the fix is on
        its way to the branch; ``systemic-cleared:`` rows expire with the window).
        A poisoner, infra or unknown incident dispatches nothing, so it never
        suppresses main-red: that is how a red KinDash main went 6.5 h unfixed while
        its jobs read as "owned" (2026-12-15)."""
        live, cooled = f"systemic:{repo}:", f"systemic-cleared:{repo}:"
        jobs = {sy.normalize_job(str(s.get("job") or "")) for k, s in states.items()
                if k.startswith(live) and not s.get("dismissed")
                and s.get("class") in sy.BRAKE_CLASSES and not s.get("reclassified_out")}
        jobs |= {sy.normalize_job(k[len(cooled):]) for k in states if k.startswith(cooled)}
        return jobs

    async def _main_red_rerun(self, repo: str, key: str, state: dict,
                              verdict: mr.TipVerdict) -> None:
        """Re-run the failed jobs of every failing tip run, once per episode. Waits
        while a failing run is still in flight (GitHub refuses to re-run it)."""
        by_id = {r.run_id: r for r in verdict.tip_runs}
        failing = [by_id[r] for r in verdict.runs if r in by_id]
        if any(r.status != "completed" for r in failing):
            await self._save(key, state)
            return
        rerun: dict[str, int] = {}
        for r in failing:
            assert self._rerun is not None
            if await self._safe(self._rerun, repo, r.run_id, default=False):
                rerun[str(r.run_id)] = r.attempt
        state.update(rerun=rerun, rerun_requested=True)
        await self._save(key, state)
        await self._ctx.emit("info", f"{repo}: re-ran the failed jobs of {len(rerun)} of "
                             f"{len(failing)} run(s) at {verdict.sha[:8]} to rule out a flake",
                             kind="main_red_rerun", target=key)

    @staticmethod
    def _rerun_settled(state: dict, runs: tuple[RunObs, ...]) -> bool:
        """Every re-run run has a newer, completed attempt (or left ``runs``)."""
        by_id = {r.run_id: r for r in runs}
        for rid, attempt in (state.get("rerun") or {}).items():
            run = by_id.get(int(rid))
            if run is not None and (run.attempt <= int(attempt) or run.status != "completed"):
                return False
        return True

    @staticmethod
    def _main_red_episode(repo: str, state: dict, *, branch: str) -> _Episode:
        return _Episode(
            kind="main_red", what="main-red", labels=tuple(mr.ISSUE_LABELS),
            dispatch_knob="main_red_dispatch_fix",
            fingerprint=mr.finding_fingerprint(repo, state["first_red_sha"]),
            origin_ref=mr.origin_ref(repo, state["first_red_sha"]),
            title=lambda st: mr.title(st, branch=branch),
            body=lambda st: mr.issue_body(st, repo=repo, branch=branch),
            detail=lambda st: {"branch": branch, "first_red_sha": st["first_red_sha"],
                               "tip_sha": st.get("tip_sha"), "jobs": st.get("jobs"),
                               "runs": st.get("runs"), "rerun": st.get("rerun_outcome"),
                               "flaky_tests": st.get("flaky_tests") or [],
                               "last_green_sha": st.get("last_green_sha") or None,
                               "suspect_pr": st.get("suspect_pr"),
                               "correlated": st.get("correlated") or [],
                               "queue_failed_per_hour": st.get("queue_failed_per_hour"),
                               "session_id": st.get("session_id"),
                               "first_red_ts": st.get("first_red_ts"),
                               "escalated": bool(st.get("escalated")),
                               "escalation_reason": st.get("escalation_reason")},
            prompt=lambda st: mr.fix_prompt(st, repo=repo, branch=branch),
            alert_title=lambda st: f"{_short(repo)}: {branch} red ({', '.join(st['jobs'])})",
            alert_body=lambda st: (f"Red since {st['first_red_sha'][:8]} "
                                   f"({mr.RERUN_TEXT.get(str(st.get('rerun_outcome')), 'red')})"
                                   + (f"; suspect #{st['suspect_pr']}"
                                      if st.get("suspect_pr") else "")),
            flaky_xref=True)

    async def _main_red_act(self, repo: str, key: str, state: dict, mode: str, config: dict,
                            now: float, *, branch: str) -> None:
        await self._episode_act(repo, key, state, mode, config, now,
                                self._main_red_episode(repo, state, branch=branch))

    async def _episode_act(self, repo: str, key: str, state: dict, mode: str, config: dict,
                           now: float, ep: _Episode) -> None:
        """Confirmed: record the finding, file the issue, alert once, and (correct mode)
        dispatch the one fix session. Every step retries next tick until it lands.
        Shared by the loop-owned red episodes (main_red, scheduled_red)."""
        if not state.get("finding_recorded"):
            if state.get("job_ids"):
                log_text = await self._safe(self._fetch_log, repo, state["job_ids"][-1],
                                            default="") or ""
                state["signature"], state["excerpt"] = sy.signature(log_text)
            if ep.flaky_xref and self._open_flaky is not None:
                state["flaky_tests"] = list(await self._safe(self._open_flaky, repo,
                                                             default=[]) or [])
        title = ep.title(state)
        detail = ep.detail(state)
        if not state.get("finding_recorded") and self._upsert_finding is not None:
            await self._safe(self._upsert_finding, repo, ep.fingerprint, title, detail, None)
        state["finding_recorded"] = True
        await self._save(key, state)
        if state.get("issue_number") is None and bool(_cfg(config, "file_issues")):
            number = await self._safe(self._file_issue, repo, title, ep.body(state),
                                      list(ep.labels))
            if number is not None:
                state["issue_number"] = int(number)
                await self._save(key, state)
                if self._upsert_finding is not None:
                    await self._safe(self._upsert_finding, repo, ep.fingerprint, title, detail,
                                     int(number))
            elif not state.get("file_failed_emitted"):
                state["file_failed_emitted"] = True
                await self._save(key, state)
                await self._ctx.emit("warn", f"{repo}: {ep.what} issue not filed; will retry",
                                     kind=f"{ep.kind}_file_failed", target=key)
        dispatch = mode == "correct" and bool(_cfg(config, ep.dispatch_knob))
        if not state.get("alerted_open"):
            state["alerted_open"] = True  # persisted first: a crash can't double-push
            await self._save(key, state)
            act = ("a fix session is being dispatched" if dispatch
                   else "no fix session (propose mode)" if mode != "correct"
                   else "no fix session (dispatch off)")
            await self._safe(self._notify, "ci_systemic_red", ep.alert_title(state),
                             f"{ep.alert_body(state)}; {act}.", repo=repo,
                             url=self._issue_url(repo, state))
        if dispatch and not state.get("session_id"):
            await self._dispatch(repo, key, state, config, now, origin_ref=ep.origin_ref,
                                 prompt=ep.prompt(state), kind=f"{ep.kind}_dispatch")

    async def _main_red_resolve(self, repo: str, key: str, state: dict,
                                verdict: mr.TipVerdict, *, branch: str) -> None:
        """The tip is green: close the episode."""
        sha = verdict.sha[:8]
        await self._episode_resolve(
            repo, key, state, kind="main_red",
            fingerprint=mr.finding_fingerprint(repo, state.get("first_red_sha") or ""),
            recovered=f"`{branch}` is green again at {sha}.",
            flake=f"{repo}: {branch} green again at {sha} before the red was confirmed "
                  "(flake or quick fix)",
            green_title=f"{_short(repo)}: {branch} green",
            green_body=f"{branch} is green again at {sha}; the main-red finding is resolved.",
            cleared=f"{repo}: {branch} green again at {sha}")

    async def _episode_resolve(self, repo: str, key: str, state: dict, *, kind: str,
                               fingerprint: str, recovered: str, flake: str,
                               green_title: str, green_body: str, cleared: str) -> None:
        """Close a loop-owned red episode. An unconfirmed one was a flake (or a red
        fixed inside the grace period) and is dropped without a trace."""
        if not state.get("confirmed"):
            await self._ctx.delete_target_state(key)
            await self._ctx.emit("info", flake, kind=f"{kind}_flake", target=key)
            return
        number = state.get("issue_number")
        closed = number is None
        if number is not None:
            await self._safe(self._comment, repo, int(number), f"Recovered: {recovered} Closing.",
                             default=False)
            closed = bool(await self._safe(self._close, repo, int(number), default=False))
        if self._resolve_finding is not None:
            # A failed close stays issue_closed NULL; the doctor's sweep retries it.
            await self._safe(self._resolve_finding, repo, fingerprint, closed)
        if state.get("alerted_open"):
            await self._safe(self._notify, "ci_systemic_red", green_title, green_body,
                             repo=repo, url=self._issue_url(repo, state))
        await self._ctx.delete_target_state(key)
        await self._ctx.emit("info", cleared, kind=f"{kind}_cleared", target=key)

    # --- red scheduled / non-PR workflow runs (#3745) -------------------------------

    async def _scheduled_red(self, repo: str, mode: str, config: dict, now: float, *,
                             branch: str) -> None:
        """One red episode per (workflow, branch) of the watched non-PR events, keyed
        ``scheduled-red:<repo>:<workflow_id>:<branch>`` and deduped by its first red
        run: later red runs of the same workflow join it.

        Same machine as ``_main_red``: suspect -> (correct mode) re-run the latest red
        run's failed jobs once -> still red after it and ``scheduled_red_grace_min`` ->
        confirmed: finding, issue, alert and (correct mode) one fix session. The next
        green run of the workflow ends the episode at any stage."""
        prefix = f"{sr.STATE_PREFIX}{repo}:"
        live = {k: s for k, s in (await self._ctx.list_target_states()).items()
                if k.startswith(prefix)}
        detect = bool(_cfg(config, "scheduled_red_detect"))
        if not detect and not live:
            return  # nothing to open and nothing left to resolve: no reads
        events = sr.parse_events(_cfg(config, "scheduled_red_events"))
        runs: list[RunObs] = []
        try:
            for event in events:
                runs += await self._fetch_runs(repo, event, now - sr.LOOKBACK_S, None)
        except Exception:  # noqa: BLE001 — a failed read changes nothing this tick
            log.info("cicd_scheduled_red.fetch_failed repo=%s", repo, exc_info=True)
            return
        pattern = sr.workflow_pattern(_cfg(config, "scheduled_red_workflows"))
        verdicts = sr.verdicts(sr.eligible(runs, events=events, default_branch=branch))
        for (wf, wf_branch), verdict in sorted(verdicts.items()):
            key = sr.state_key(repo, wf, wf_branch)
            state = live.get(key) or {}
            try:
                await self._scheduled_red_one(repo, key, state, verdict, mode, config, now,
                                              detect=detect, pattern=pattern)
            except Exception:  # noqa: BLE001 — one workflow must never stall the rest
                log.warning("cicd_scheduled_red.workflow_failed key=%s", key, exc_info=True)

    async def _scheduled_red_one(self, repo: str, key: str, state: dict,
                                 verdict: sr.WorkflowVerdict, mode: str, config: dict,
                                 now: float, *, detect: bool,
                                 pattern: re.Pattern[str] | None) -> None:
        if verdict.status == "green":
            if state:
                await self._scheduled_red_resolve(repo, key, state, verdict)
            return
        if not detect:
            if state and not state.get("confirmed"):
                await self._ctx.delete_target_state(key)  # stand down; a finding still clears
            return
        if verdict.status != "red" or verdict.run is None:
            return  # its newest run (or its re-run) is still in flight
        if not state:
            if pattern is None or not pattern.search(verdict.name):
                return  # filtered out: never opens (a live episode still resolves)
            first = verdict.streak[-1]
            state = {"workflow_id": verdict.workflow_id, "branch": verdict.branch,
                     "first_red_run": first.run_id, "first_red_sha": first.head_sha,
                     "first_red_ts": now, "confirmed": False, "rerun": {},
                     "rerun_requested": False, "issue_number": None, "session_id": None,
                     "alerted_open": False}
            await self._ctx.emit("info", f"{repo}: workflow {verdict.name} red on "
                                 f"{verdict.branch} (run {verdict.run.run_id}); checking "
                                 "for a flake", kind="scheduled_red_suspect", target=key)
        run = verdict.run
        state.update(workflow=verdict.name, event=run.event, run_id=run.run_id,
                     sha=run.head_sha, jobs=list(verdict.jobs), job_ids=list(verdict.job_ids),
                     consecutive_red=len(verdict.streak))
        if state.get("confirmed"):
            await self._save(key, state)
            await self._episode_act(repo, key, state, mode, config, now,
                                    self._scheduled_red_episode(repo, state))
            return
        if mode == "correct" and self._rerun is not None:
            if not state.get("rerun_requested"):
                ok = await self._safe(self._rerun, repo, run.run_id, default=False)
                state.update(rerun={str(run.run_id): run.attempt} if ok else {},
                             rerun_requested=True)
                await self._save(key, state)
                await self._ctx.emit("info", f"{repo}: re-ran the failed jobs of "
                                     f"{verdict.name} run {run.run_id} to rule out a flake"
                                     if ok else f"{repo}: re-run of {verdict.name} run "
                                     f"{run.run_id} refused", kind="scheduled_red_rerun",
                                     target=key)
                return
            if not self._rerun_settled(state, verdict.runs):
                await self._save(key, state)
                return
        grace_s = float(_cfg(config, "scheduled_red_grace_min")) * 60
        if now - float(state["first_red_ts"]) < grace_s:
            await self._save(key, state)
            return
        state["rerun_outcome"] = ("done" if state.get("rerun") else "unavailable") \
            if mode == "correct" and self._rerun is not None else "skipped"
        state.update(confirmed=True, confirmed_ts=now)
        await self._save(key, state)
        await self._ctx.emit("warn", f"{repo}: workflow {verdict.name} red on "
                             f"{verdict.branch} ({state['consecutive_red']} consecutive run(s))",
                             kind="scheduled_red_open", target=key)
        await self._episode_act(repo, key, state, mode, config, now,
                                self._scheduled_red_episode(repo, state))

    @staticmethod
    def _scheduled_red_episode(repo: str, state: dict) -> _Episode:
        return _Episode(
            kind="scheduled_red", what="scheduled-red", labels=tuple(sr.ISSUE_LABELS),
            dispatch_knob="scheduled_red_dispatch_fix",
            fingerprint=sr.finding_fingerprint(repo, state),
            origin_ref=sr.origin_ref(repo, state),
            title=sr.title, body=lambda st: sr.issue_body(st, repo=repo),
            detail=lambda st: sr.finding_detail(repo, st),
            prompt=lambda st: sr.fix_prompt(st, repo=repo),
            alert_title=lambda st: f"{_short(repo)}: workflow {st.get('workflow')} red",
            alert_body=lambda st: (
                f"{st.get('consecutive_red', 1)} consecutive red run(s) on {st.get('branch')} "
                f"({sr.RERUN_TEXT.get(str(st.get('rerun_outcome')), 'red')})"))

    async def _scheduled_red_resolve(self, repo: str, key: str, state: dict,
                                     verdict: sr.WorkflowVerdict) -> None:
        run_id = verdict.run.run_id if verdict.run is not None else "?"
        name = state.get("workflow") or verdict.name
        await self._episode_resolve(
            repo, key, state, kind="scheduled_red",
            fingerprint=sr.finding_fingerprint(repo, state),
            recovered=f"workflow `{sy.defang(str(name))}` ran green on "
                      f"`{verdict.branch}` (run {run_id}).",
            flake=f"{repo}: workflow {name} green again (run {run_id}) before the red "
                  "was confirmed (flake or quick fix)",
            green_title=f"{_short(repo)}: workflow {name} green",
            green_body=f"{name} ran green on {verdict.branch} (run {run_id}); the "
                       "scheduled-red finding is resolved.",
            cleared=f"{repo}: workflow {name} green again (run {run_id})")

    # --- card actions (spec §5a) ---------------------------------------------------

    @staticmethod
    def _main_red_needs_session(st: dict) -> bool:
        """No fix session is working the episode: none was dispatched (propose mode,
        dispatch off, the daily cap) or the one dispatched has ended."""
        return not st.get("session_id") or st.get("session_ended_ts") is not None

    def _main_red_item(self, key: str, st: dict) -> ActionableItem:
        """A confirmed red default branch. ``Dispatch fix`` while no session works it:
        propose mode's approval, and the retry once an escalated session has ended."""
        repo = key[len(mr.STATE_PREFIX):]
        branch = str(st.get("branch") or "main")
        status = ("Escalated" if st.get("escalated")
                  else "Fix session running" if not self._main_red_needs_session(st)
                  else "No fix session")
        actions = ([ActionSpec(kind="dispatch_fix", label="Dispatch fix", style="default")]
                   if self._main_red_needs_session(st) else [])
        jobs = ", ".join(st.get("jobs") or ()) or "CI"
        return ActionableItem(
            id=key, subtitle=repo, url=self._issue_url(repo, st), actions=actions,
            title=f"{branch} red since {str(st.get('first_red_sha') or '')[:8]} ({jobs})",
            status=status)

    async def actionable_items(self) -> list[ActionableItem]:
        """One row per live incident: Clear brake while a brake is (or may be) on the
        issue, Dismiss always. One row per confirmed red default branch."""
        items: list[ActionableItem] = []
        for key, st in sorted((await self._ctx.list_target_states()).items()):
            if key.startswith(mr.STATE_PREFIX) and st.get("confirmed"):
                items.append(self._main_red_item(key, st))
                continue
            if not key.startswith("systemic:") or st.get("clearing") or st.get("dismissed"):
                continue
            repo = key[len("systemic:"):].rsplit(":", 1)[0]
            brake = st.get("brake_state")
            actions = []
            if brake in ("set", "failed"):
                actions.append(ActionSpec(kind="clear_brake", label="Clear brake",
                                          style="risky"))
            actions.append(ActionSpec(kind="dismiss", label="Dismiss", style="risky"))
            items.append(ActionableItem(
                id=key, subtitle=repo, url=self._issue_url(repo, st), actions=actions,
                title=(f"{st.get('job')} red on {sy.pr_count(st.get('prs'))} "
                       f"({sy.class_label(str(st.get('class')))})"),
                status={"set": "Queue braked", "failed": "Brake NOT set",
                        "lifted": "Brake lifted", "ceiling": "Brake lifted at ceiling"
                        }.get(str(brake))))
        return items

    async def action_result(self, key: str, kind: str) -> str:
        """``clear_brake``: lift the brake now and record ``lifted``, so the incident is
        never re-braked. ``dismiss``: lift, close the issue with a dismiss comment and
        keep the state marked ``dismissed``, so a still-red job never re-opens; it takes
        no further side effects and is dropped silently when the job clears.
        Returns brake_cleared | dismissed | not_found | failed. A main-red key goes to
        ``_main_red_action``."""
        if key.startswith(mr.STATE_PREFIX):
            return await self._main_red_action(key, kind)
        async with self._lock:  # never interleave with a tick's writes
            state = await self._ctx.get_target_state(key) if key.startswith("systemic:") \
                else None
            if not state:
                return "not_found"
            if state.get("dismissed"):
                return "dismissed" if kind == "dismiss" else "not_found"
            if kind not in ("clear_brake", "dismiss"):
                return "failed"
            repo = key[len("systemic:"):].rsplit(":", 1)[0]
            if not await self._lift(repo, key, state, "lifted"):
                return "failed"
            if kind == "clear_brake":
                await self._ctx.emit("info", f"{repo}: brake cleared for {state['job']} by "
                                     "the operator", kind="systemic_brake_cleared", target=key)
                return "brake_cleared"
            number = state.get("issue_number")
            if number is not None and not state.get("owner_closed"):
                if not state.get("dismiss_commented") and await self._safe(
                        self._comment, repo, int(number),
                        f"Dismissed by the operator from ViberPit; `{state['job']}` is no "
                        "longer tracked as a systemic incident. Closing.", default=False):
                    state["dismiss_commented"] = True  # a retried dismiss never re-comments
                    await self._save(key, state)
                if not await self._safe(self._close, repo, int(number), default=False):
                    return "failed"  # not yet dismissed (brake lifted): a retry re-closes
            state["dismissed"] = True
            await self._save(key, state)
            await self._ctx.emit("info", f"{repo}: {state['job']} incident dismissed by the "
                                 "operator", kind="systemic_dismissed", target=key)
            return "dismissed"

    async def _main_red_action(self, key: str, kind: str) -> str:
        """``dispatch_fix``: dispatch the episode's fix session now, whatever the mode
        (a person's tap is the approval propose mode waits for), still under the
        shared daily cap. Returns dispatched | already_running | capped | not_found |
        failed."""
        async with self._lock:
            state = await self._ctx.get_target_state(key)
            if not state or not state.get("confirmed"):
                return "not_found"
            if kind != "dispatch_fix":
                return "failed"
            if not self._main_red_needs_session(state):
                return "already_running"
            _mode, config = await self._read_config()
            repo, branch = key[len(mr.STATE_PREFIX):], str(state.get("branch") or "main")
            ep = self._main_red_episode(repo, state, branch=branch)
            prior = (state.get("session_id"), state.get("session_ended_ts"))
            state.update(session_id=None, session_ended_ts=None)
            outcome = await self._dispatch(repo, key, state, config, self._clock(),
                                           origin_ref=ep.origin_ref, prompt=ep.prompt(state),
                                           kind="main_red_dispatch")
            if outcome in ("spawned", "joined"):
                await self._ctx.emit("info", f"{repo}: main-red fix session dispatched by "
                                     "the operator", kind="main_red_operator_dispatch",
                                     target=key, session_id=state.get("session_id"))
                return "dispatched"
            state["session_id"], state["session_ended_ts"] = prior  # unchanged on refusal
            await self._save(key, state)
            return "capped" if outcome == "capped" else "failed"

    # --- clearing -----------------------------------------------------------------

    async def _clear(self, repo: str, key: str, state: dict, now: float) -> None:
        """Lift, comment, close, notify, forget; each step journaled so none replays.
        A dismissed incident already had its issue closed: it is dropped silently.
        Forgetting leaves a ``systemic-cleared:<repo>:<job>`` cooldown row, so the job
        re-opens only from a failing run created after the clear."""
        if state.get("dismissed"):
            await self._cooldown(repo, state, now)
            await self._ctx.delete_target_state(key)
            await self._ctx.emit("info", f"{repo}: dismissed {state['job']} incident cleared",
                                 kind="systemic_cleared", target=key)
            return
        if not state.get("clearing"):
            state["clearing"] = True
            await self._save(key, state)
        number = state.get("issue_number")
        done = set(state.get("clear_done") or ())
        braked = state.get("brake_state") in ("set", "failed")
        if number is not None and not state.get("owner_closed"):
            lifted = " Brake lifted;" if braked and state.get("brake_set_ts") is not None else ""
            steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                ("comment", lambda: self._safe(
                    self._comment, repo, number,
                    f"Recovered: `{state['job']}` ran green again.{lifted} Closing.",
                    default=False)),
                ("close", lambda: self._safe(self._close, repo, number, default=False)),
            ]
            if braked:
                steps.insert(0, ("unbrake", lambda: self._unbrake(
                    repo, int(number), {**state, "brake_state": "lifted"})))
            for name, step in steps:
                if name in done:
                    continue
                if not await step():
                    return  # retry the rest next tick
                done.add(name)
                state["clear_done"] = sorted(done)
                await self._save(key, state)
        if state.get("alerted_open") and not state.get("cleared_notified"):
            state["cleared_notified"] = True  # persisted first: a crash can't double-push
            await self._save(key, state)
            await self._safe(self._notify, "ci_systemic_red",
                             f"{_short(repo)}: {state['job']} cleared",
                             f"{state['job']} is green again; the incident is closed.",
                             repo=repo, url=self._issue_url(repo, state))
        await self._cooldown(repo, state, now)
        await self._ctx.delete_target_state(key)
        await self._ctx.emit("info", f"{repo}: {state['job']} systemic red cleared",
                             kind="systemic_cleared", target=key)

    async def _cooldown(self, repo: str, state: dict, now: float) -> None:
        await self._ctx.set_target_state(f"systemic-cleared:{repo}:{state['job']}",
                                         {"cleared_ts": now})

    # --- thrash and AWS -----------------------------------------------------------

    async def _thrash(self, repo: str, cands: list[RunObs], config: dict, now: float) -> None:
        counts = await self._safe(self._hourly, repo)
        if counts is None:
            return
        failed, hourly, ratio, runs = counts
        self._failed_hour[repo] = int(failed)
        key = f"systemic-thrash:{repo}"
        on = sy.thrash(failed, list(hourly), float(ratio), int(runs),
                       min_failed=int(_cfg(config, "thrash_min_failed_per_hour")))
        seen = bool(await self._ctx.get_target_state(key))
        if not on:
            if seen:
                await self._ctx.delete_target_state(key)
            return
        if seen:
            return
        # Upper bound: job completion minus run creation (the jobs API start time is
        # not in RunObs), over failed candidates of the last hour.
        minutes = sum((j.completed_ts - r.created_ts) / 60 for r in cands
                      if r.conclusion == "failure" and r.created_ts > now - 3600
                      for j in r.jobs if j.completed_ts is not None)
        body = (f"{failed} failed merge_group runs in the last hour ({ratio:.0%} of {runs}); "
                f"about {minutes:.0f} runner-minutes (upper bound) burned.")
        await self._ctx.set_target_state(key, {"since": now, "failed": failed})
        await self._ctx.emit("warn", f"{repo}: queue thrash. {body}", kind="queue_thrash",
                             target=key)
        await self._safe(self._notify, "ci_systemic_red", f"{_short(repo)}: merge queue thrash",
                         body, repo=repo, url=None)

    async def _aws(self, config: dict, now: float) -> None:
        if self._last_alarm_check is not None and now - self._last_alarm_check < _ALARM_EVERY_S:
            return
        self._last_alarm_check = now
        alarms = await self._safe(self._alarms, config)
        if alarms is None:
            return  # a failed read forgets nothing
        names = {str(a.get("name")) for a in alarms if a.get("name")}
        states = await self._ctx.list_target_states()
        for key in states:
            if key.startswith("systemic-alarm:") and key.split(":", 1)[1] not in names:
                await self._ctx.delete_target_state(key)
                await self._ctx.emit("info", f"AWS alarm {key.split(':', 1)[1]} left ALARM",
                                     kind="spend_alarm_ok", target=key)
        for a in alarms:
            name = str(a.get("name") or "")
            key = f"systemic-alarm:{name}"
            if not name or key in states:
                continue
            body = f"{name} is in ALARM: {a.get('reason') or 'no reason given'}"
            await self._ctx.set_target_state(key, {"since": now})
            await self._ctx.emit("warn", body, kind="spend_alarm", target=key)
            await self._safe(self._notify, "ci_spend_alarm", f"AWS spend alarm: {name}", body,
                             repo=None, url=None)
