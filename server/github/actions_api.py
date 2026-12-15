"""GitHub Actions reads for the CI/CD Doctor. Sync (the loop wraps them in
asyncio.to_thread). Actions data has no GraphQL API — REST via gh is the
documented exception to the GraphQL-for-reads norm. Every function accepts an
injected runner so tests never touch the network."""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import time
import zipfile
import zlib
from datetime import datetime, timezone
from typing import Any

from viberpit import gitrepos

from server.automations.cicd.systemic import JobObs, RunObs

from .host_failures import log_gh_failure

log = logging.getLogger(__name__)


def _run_gh_bytes(args: list[str], token: str | None = None) -> bytes:
    """gh with binary stdout (artifact zips). Same env discipline as _run_gh.

    ``token`` (an App installation token) is set as ``GH_TOKEN`` so the fetch
    authenticates as the App, not the ambient gh user (issue #913) — without it the
    pinned-but-possibly-expired gh login silently drops to anonymous (60/hr)."""
    env = gitrepos._gh_env()
    if token:
        env["GH_TOKEN"] = token
    proc = subprocess.run(["gh", *args], capture_output=True, env=env)
    if proc.returncode != 0:
        raise gitrepos.GhError(proc.stderr.decode(errors="replace").strip() or "gh failed")
    return proc.stdout


def _run_gh_for(repo: str):
    """A ``_run_gh`` bound to ``repo`` owner's App installation token (issue #913).

    The CI/CD doctor reads Actions data for arbitrary repos; each must authenticate as
    the App installation for that owner, not the ambient gh user. Falls back to the
    pinned/ambient gh identity when no App is registered (CLI) or the owner has no
    installation. Bound once per doctor call — ``token_for_owner`` caches the token."""
    token = gitrepos.app_token_for_repo(repo)

    def run(args: list[str]) -> subprocess.CompletedProcess:
        return gitrepos._run_gh(args, token=token)

    return run


def _run_gh_bytes_for(repo: str):
    """A ``_run_gh_bytes`` bound to ``repo`` owner's App installation token (issue #913)."""
    token = gitrepos.app_token_for_repo(repo)

    def run_bytes(args: list[str]) -> bytes:
        return _run_gh_bytes(args, token=token)

    return run_bytes


def _iso_ts(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _json(proc) -> dict:  # type: ignore[return-value]
    if proc.returncode != 0:
        raise gitrepos.GhError(proc.stderr.strip() or "gh api failed")
    return json.loads(proc.stdout)


# First-tick backfill bound. Steady-state ticks carry a cursor and return well
# under one page, so pagination stops after page 1; only the very first tick (no
# cursor) can span multiple pages, and this caps that at MAX_BACKFILL_PAGES*100
# runs — deliberately bounded so a repo with years of history never hammers the
# API in a single tick (constitution III / anti-hammer, #451).
MAX_BACKFILL_PAGES = 10


def list_completed_runs(repo: str, since_ts: float | None, *,
                        run=None, max_pages: int = MAX_BACKFILL_PAGES) -> list[dict]:
    run = run or _run_gh_for(repo)
    from urllib.parse import quote
    date = ""
    if since_ts:
        # Apply a 3-day lookback so runs created before since_ts but completed
        # after it are not permanently dropped by a strict client-side cut.
        lookback_ts = since_ts - 3 * 86400
        day = datetime.fromtimestamp(lookback_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        # URL-encode the qualifier: `>=` are reserved characters in a query string
        # and must be percent-encoded (created=%3E%3DYYYY-MM-DD), not sent raw.
        date = "&created=" + quote(f">={day}", safe="")
    out = []
    for page in range(1, max_pages + 1):
        data = _json(run(["api", f"repos/{repo}/actions/runs"
                                 f"?status=completed&per_page=100&page={page}{date}"]))
        runs = data.get("workflow_runs", [])
        for r in runs:
            # A fork PR's run executes the FORK's code: its test ids, failure text and
            # junit artifacts are attacker-written, and the doctor files issues from
            # them under this repo's own (trusted) identity. Keep only runs of this
            # repo's code; a missing head repository (deleted fork) is foreign too.
            head = (r.get("head_repository") or {}).get("full_name") or ""
            if head.lower() != repo.lower():
                continue
            created = _iso_ts(r.get("created_at")) or 0.0
            # No strict client-side created <= since_ts filter: idempotence lives in
            # _ingest's existing `seen` set (skips already-stored run ids).
            started, updated = _iso_ts(r.get("run_started_at")), _iso_ts(r.get("updated_at"))
            out.append({
                "id": r["id"], "workflow_path": r.get("path") or "",
                "event": r.get("event") or "", "head_sha": r.get("head_sha") or "",
                "head_branch": r.get("head_branch") or "",
                "conclusion": r.get("conclusion") or "", "created_ts": created,
                "duration_s": max(0.0, (updated - started)) if started and updated else 0.0,
            })
        if len(runs) < 100:  # last (or only) page — steady-state ticks stop here
            break
    out.sort(key=lambda r: r["created_ts"])
    return out


_WORKFLOW_RUN_FIELDS = ("id", "status", "conclusion", "event", "updated_at", "html_url",
                        "head_sha")


def list_workflow_runs(repo: str, workflow: str, *, branch: str, event: str | None = None,
                       run=None, limit: int = 30) -> list[dict]:
    """At most ``limit`` runs of one workflow (file name or id) on ``branch`` — only
    ``event`` runs when given (the API filters, so other events can't crowd the page) —
    newest first (the API's order), trimmed to ``_WORKFLOW_RUN_FIELDS``. One page, no
    pagination. A fork's run on a same-named branch is not this repo's code and is
    dropped, as in ``list_completed_runs``."""
    run = run or _run_gh_for(repo)
    from urllib.parse import quote
    per_page = max(1, min(limit, 100))
    event_q = f"&event={quote(event, safe='')}" if event is not None else ""
    data = _json(run(["api", f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
                             f"?branch={quote(branch, safe='')}{event_q}&per_page={per_page}"
                             "&exclude_pull_requests=true"]))
    out = []
    for r in data.get("workflow_runs", []):
        head = (r.get("head_repository") or {}).get("full_name") or ""
        if head.lower() != repo.lower():
            continue
        out.append({k: r.get(k) for k in _WORKFLOW_RUN_FIELDS})
    return out[:limit]


def list_jobs(repo: str, run_id: int, *, run=None) -> list[dict]:
    run = run or _run_gh_for(repo)
    data = _json(run(["api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"]))
    out = []
    for j in data.get("jobs", []):
        s, c = _iso_ts(j.get("started_at")), _iso_ts(j.get("completed_at"))
        out.append({"id": j["id"], "name": j.get("name") or "",
                    "conclusion": j.get("conclusion") or "",
                    "duration_s": max(0.0, (c - s)) if s and c else 0.0})
    return out


#: gh's wording for a GitHub-side server error (``gh: HTTP 503``). Transient by
#: definition — the request reached GitHub and GitHub failed it — so the artifact
#: download retries it instead of dropping that shard's results for good (#1839).
_RE_GH_5XX = re.compile(r"\bHTTP 5\d\d\b")

#: Pauses before each artifact-download retry, seconds. Short and bounded: the
#: fetch runs in a worker thread inside a 900 s doctor tick.
_ARTIFACT_RETRY_DELAYS_S = (2.0, 5.0)


def _fetch_artifact_zip(run_bytes, args: list[str], sleep) -> bytes:
    """``run_bytes(args)``, retrying a GitHub 5xx per :data:`_ARTIFACT_RETRY_DELAYS_S`.
    Any other failure, or a 5xx that outlives the retries, propagates."""
    for delay in _ARTIFACT_RETRY_DELAYS_S:
        try:
            return run_bytes(args)
        except gitrepos.GhError as exc:
            if not _RE_GH_5XX.search(str(exc)):
                raise
            sleep(delay)
    return run_bytes(args)


def junit_artifacts(repo: str, run_id: int, *, run=None,
                    run_bytes=None, sleep=time.sleep) -> list[tuple[str, bytes]]:
    """(artifact name, xml bytes) for every junit-* artifact of the run.
    Contract: Plan A names all JUnit artifacts with the junit- prefix."""
    run = run or _run_gh_for(repo)
    run_bytes = run_bytes or _run_gh_bytes_for(repo)
    data = _json(run(["api", f"repos/{repo}/actions/runs/{run_id}/artifacts"]))
    out: list[tuple[str, bytes]] = []
    for a in data.get("artifacts", []):
        if not str(a.get("name", "")).startswith("junit") or a.get("expired"):
            continue
        try:
            blob = _fetch_artifact_zip(
                run_bytes, ["api", f"repos/{repo}/actions/artifacts/{a['id']}/zip"], sleep)
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                for member in z.namelist():
                    if member.endswith(".xml"):
                        out.append((a["name"], z.read(member)))
        except Exception as exc:
            if isinstance(exc, gitrepos.GhError) and _RE_GH_5XX.search(str(exc)):
                # GitHub's outage, not ours: nothing here to fix, so not an
                # auto-error issue (#1839). The run still ingests without it.
                log.info("cicd.artifact_fetch_unavailable repo=%s run=%s artifact=%s: %s",
                         repo, run_id, a.get("name"), exc)
                continue
            log_gh_failure(log, str(exc),
                           "cicd.artifact_fetch_failed repo='%s' run=%s artifact='%s'",
                           repo, run_id, a.get("name"), exc_info=True)
    return out


#: The artifact a product's CI uploads for release-milestone ``ci_metric`` conditions,
#: and the file inside it (release milestones spec §6; the contract is documented in
#: ``docs/product/features/release-milestones.md``).
METRICS_ARTIFACT = "viberpit-metrics"
METRICS_FILE = "metrics.json"
#: ``metrics.json`` is a handful of numbers; a bigger member is refused unread.
_METRICS_MAX_BYTES = 1 << 20
#: The whole artifact zip, per the listing's ``size_in_bytes``: anything bigger (or
#: unsized) is refused before the download, so the daemon never buffers it.
METRICS_ARTIFACT_MAX_BYTES = 5 * 1024 * 1024


class MetricsContractError(ValueError):
    """The artifact broke the ``metrics.json`` contract (``"metrics.json: <reason>"``).
    Only the zip / document parse raises it; a failed or garbled GitHub read does not."""


def _parse_metrics_zip(blob: bytes) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            try:
                info = z.getinfo(METRICS_FILE)
            except KeyError:
                raise MetricsContractError(f"{METRICS_FILE}: not in the {METRICS_ARTIFACT} artifact") from None
            # Bounded read: the header's file_size is the uploader's claim, not a limit.
            with z.open(info) as f:
                raw = f.read(_METRICS_MAX_BYTES + 1)
            if len(raw) > _METRICS_MAX_BYTES:
                raise MetricsContractError(f"{METRICS_FILE}: larger than {_METRICS_MAX_BYTES} bytes")
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        # RuntimeError: an encrypted member; NotImplementedError: an unknown compression.
        raise MetricsContractError(f"{METRICS_FILE}: bad zip: {exc}") from None
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:  # JSONDecodeError, UnicodeDecodeError, deep nesting
        raise MetricsContractError(f"{METRICS_FILE}: bad JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise MetricsContractError(f"{METRICS_FILE}: expected a JSON object")
    if doc.get("version") != 1:
        raise MetricsContractError(f"{METRICS_FILE}: unsupported version {doc.get('version')!r}")
    if not isinstance(doc.get("metrics"), dict):
        raise MetricsContractError(f"{METRICS_FILE}: 'metrics' is not an object")
    return doc


def metrics_artifact(repo: str, run_id: int, *, run=None, run_bytes=None,
                     sleep=time.sleep) -> dict | None:
    """The parsed ``metrics.json`` of the run's ``viberpit-metrics`` artifact, or None
    when the run has no such artifact or it has expired. Raises
    :class:`MetricsContractError` (a ``ValueError``, ``"metrics.json: <reason>"``) on an
    artifact the listing says is over 5 MiB (or does not size), or a bad zip or document; any other failure (gh, a garbled listing) propagates as is."""
    run = run or _run_gh_for(repo)
    data = _json(run(["api", f"repos/{repo}/actions/runs/{run_id}/artifacts"]))
    artifact = next((a for a in data.get("artifacts", [])
                     if a.get("name") == METRICS_ARTIFACT and not a.get("expired")), None)
    if artifact is None:
        return None
    size = artifact.get("size_in_bytes")
    if type(size) is not int or size > METRICS_ARTIFACT_MAX_BYTES:
        raise MetricsContractError(f"{METRICS_FILE}: artifact larger than 5 MiB")
    run_bytes = run_bytes or _run_gh_bytes_for(repo)
    blob = _fetch_artifact_zip(
        run_bytes, ["api", f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"], sleep)
    return _parse_metrics_zip(blob)


def repo_ci_meta(repo: str, *, run=None, strict: bool = False) -> tuple[str, set[str]]:
    """(default branch, required status-check contexts). Branch-protection reads
    need admin scope — degrade to an empty set (verdicts then skip demotion).
    ``strict`` re-raises a failed repo read instead of guessing ``master``, for a
    caller that keeps its last good answer (the systemic loop's branch cache)."""
    run = run or _run_gh_for(repo)
    branch = "master"
    try:
        meta = _json(run(["api", f"repos/{repo}"]))
        branch = meta.get("default_branch") or "master"
    except Exception as exc:
        if strict:
            raise
        log_gh_failure(log, str(exc), "cicd.repo_meta_failed repo='%s'", repo,
                       exc_info=True)
    required: set[str] = set()
    try:
        data = _json(run(["api",
                          f"repos/{repo}/branches/{branch}/protection/required_status_checks"]))
        required = set(data.get("contexts") or [])
    except Exception:
        log.debug("cicd.protection_unreadable repo=%s", repo, exc_info=True)
    return branch, required


# Process-global cache: repo -> (default-branch HEAD sha, {path: text}). Workflow
# YAML changes only when a commit lands on the default branch, so between 900s
# ticks a repo with an unchanged HEAD skips the whole listing + N content reads
# (#452). Keyed by sha so a genuine workflow change is picked up next tick.
_WORKFLOW_CACHE: dict[str, tuple[str, dict[str, str]]] = {}


def _default_branch_head_sha(repo: str, default_branch: str, *, run) -> str | None:
    """One cheap read of the default branch's HEAD commit sha — the cache key.
    None on any failure, so the caller degrades to an uncached refetch."""
    try:
        data = _json(run(["api", f"repos/{repo}/commits/{default_branch}"]))
    except Exception:
        log.debug("cicd.head_sha_failed repo=%s", repo, exc_info=True)
        return None
    sha = data.get("sha") if isinstance(data, dict) else None
    return sha or None


def workflow_texts(repo: str, default_branch: str, *, run=None,
                   cache: dict[str, tuple[str, dict[str, str]]] | None = None) -> dict[str, str]:
    import base64
    run = run or _run_gh_for(repo)
    cache = _WORKFLOW_CACHE if cache is None else cache
    head_sha = _default_branch_head_sha(repo, default_branch, run=run)
    if head_sha is not None:
        hit = cache.get(repo)
        if hit is not None and hit[0] == head_sha:
            return dict(hit[1])  # copy: callers must not mutate the cached dict
    try:
        listing = _json(run(["api",
                             f"repos/{repo}/contents/.github/workflows?ref={default_branch}"]))
    except Exception:
        # Transient listing failure — do NOT cache the empty result, so the next
        # tick retries instead of masking the outage until HEAD changes.
        return {}
    out: dict[str, str] = {}
    items: list[Any] = listing if isinstance(listing, list) else []
    for item in items:
        path = item.get("path", "")
        if item.get("type") != "file" or not path.endswith((".yml", ".yaml")):
            continue
        try:
            content = _json(run(["api", f"repos/{repo}/contents/{path}?ref={default_branch}"]))
            out[path] = base64.b64decode(content.get("content") or "").decode(errors="replace")
        except Exception:
            log.debug("cicd.workflow_read_failed repo=%s path=%s", repo, path, exc_info=True)
    if head_sha is not None:  # a successful listing (even empty) caches under this sha
        cache[repo] = (head_sha, dict(out))
    return out


# ---- systemic-red seams -----------------------------------------------------

_RECENT_RUN_PAGES = 3
_JOB_CACHE_MAX = 2000
_LOG_TAIL_BYTES = 2 * 1024 * 1024

# (repo, run_id, run_attempt) -> jobs of a COMPLETED run. A finished attempt never
# changes, so it is fetched once; insertion order doubles as eviction order.
_JOB_CACHE: dict[tuple[str, int, int], tuple[JobObs, ...]] = {}


def _jobs_for_run(repo: str, run_id: int, *, run) -> tuple[JobObs, ...]:
    data = _json(run(["api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"]))
    return tuple(
        JobObs(name=j.get("name") or "", conclusion=j.get("conclusion") or "",
               status=j.get("status") or "", completed_ts=_iso_ts(j.get("completed_at")),
               job_id=int(j["id"]))
        for j in data.get("jobs", []))


def list_recent_runs(repo: str, *, event: str, since_ts: float, branch: str | None = None,
                     run=None) -> list[RunObs]:
    """Runs of any status created at or after ``since_ts``, with their jobs.

    Always bounded by ``created>=`` (up to 3 pages of 100). An in_progress run's jobs are
    re-read every call; a completed run's jobs are cached per (repo, run, attempt).
    Raises on a failed read so the caller can fail open."""
    from urllib.parse import quote
    run = run or _run_gh_for(repo)
    iso = datetime.fromtimestamp(since_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    qs = f"event={quote(event, safe='')}&per_page=100&created={quote('>=', safe='')}{iso}"
    if branch:
        qs += f"&branch={quote(branch, safe='')}"
    out: list[RunObs] = []
    for page in range(1, _RECENT_RUN_PAGES + 1):
        data = _json(run(["api", f"repos/{repo}/actions/runs?{qs}&page={page}"]))
        runs = data.get("workflow_runs", [])
        for r in runs:
            # Same fork guard as list_completed_runs: a fork run's job names and
            # conclusions are attacker-written, so skip it before any jobs fetch.
            head = (r.get("head_repository") or {}).get("full_name") or ""
            if head.lower() != repo.lower():
                continue
            run_id = int(r["id"])
            status = r.get("status") or ""
            key = (repo, run_id, int(r.get("run_attempt") or 1))
            jobs = _JOB_CACHE.get(key) if status == "completed" else None
            if jobs is None:
                jobs = _jobs_for_run(repo, run_id, run=run)
                if status == "completed":
                    _JOB_CACHE[key] = jobs
                    while len(_JOB_CACHE) > _JOB_CACHE_MAX:
                        del _JOB_CACHE[next(iter(_JOB_CACHE))]
            out.append(RunObs(
                run_id=run_id, workflow_id=int(r.get("workflow_id") or 0),
                event=r.get("event") or "", head_branch=r.get("head_branch") or "",
                head_sha=r.get("head_sha") or "",
                created_ts=_iso_ts(r.get("created_at")) or 0.0, status=status,
                conclusion=r.get("conclusion") or "", jobs=jobs, attempt=key[2],
                workflow_name=str(r.get("name") or "")))
        if len(runs) < 100:
            break
    return out


def job_log_text(repo: str, job_id: int, *, run=None) -> str:
    """The last 2 MB of a job's log as text; "" on any failure."""
    try:
        run = run or _run_gh_bytes_for(repo)
        blob = run(["api", f"repos/{repo}/actions/jobs/{job_id}/logs"])
        return blob[-_LOG_TAIL_BYTES:].decode(errors="replace")
    except Exception:
        log.debug("cicd.job_log_failed repo=%s job=%s", repo, job_id, exc_info=True)
        return ""


def rerun_failed_jobs(repo: str, run_id: int, *, run=None) -> bool:
    """Re-run a completed run's failed jobs (one new attempt). False on any failure,
    e.g. a run still in progress or older than GitHub's 30-day re-run window."""
    try:
        run = run or _run_gh_for(repo)
        proc = run(["api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs"])
        return getattr(proc, "returncode", 1) == 0
    except Exception:
        log.debug("cicd.rerun_failed repo=%s run=%s", repo, run_id, exc_info=True)
        return False


_WINDOW_MAX = 30


def window_commits(repo: str, good_sha: str, bad_sha: str, *, run=None) -> list[dict]:
    """The commits of the bisect window ``good_sha..bad_sha`` (``bad_sha`` included),
    newest first, as ``{sha, title, pr}``: ``pr`` is the PR a squash or merge-queue
    commit landed from (its subject's trailing ``(#N)``). With no ``good_sha`` it is
    just ``bad_sha``. At most 30 commits. Raises on a failed read so the caller can
    fail open."""
    from server.automations.cicd.main_red import pr_number
    run = run or _run_gh_for(repo)
    if good_sha:
        data = _json(run(["api", f"repos/{repo}/compare/{good_sha}...{bad_sha}"]))
        commits = list(data.get("commits") or [])
    else:
        commits = [_json(run(["api", f"repos/{repo}/commits/{bad_sha}"]))]
    out = []
    for c in reversed(commits[-_WINDOW_MAX:]):  # the compare API lists oldest first
        message = str((c.get("commit") or {}).get("message") or "")
        out.append({"sha": str(c.get("sha") or ""), "title": message.split("\n", 1)[0][:200],
                    "pr": pr_number(message)})
    return out
