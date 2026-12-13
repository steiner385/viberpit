#!/usr/bin/env bash
# viberpit-health-check.sh — watchdog + early-warning for the ViberPit session daemon.
#
# Run every ~60s by ccswitch-health.timer (User=tony). Idempotent, no deps beyond
# curl / df / python3 / systemctl / ssh. Two jobs:
#   1. WATCHDOG: probe the daemon's control plane over whatever the daemon unit's OWN
#      environment says it binds — the classic Unix socket, or https+mTLS for a local
#      fleet-runner daemon (#807/#839). If the process is alive but the probe is
#      unresponsive (the "wedge" — invisible to systemd's Restart= policy
#      because the process never exits), restart ${DAEMON_UNIT}. Honors a cooldown
#      so a genuine crash-loop is left to systemd's Restart= policy instead of being thrashed here
#      — until it stops converging: NRestarts climbing with the daemon never healthy is
#      escalated as an urgent alert (1b, #816), never auto-repaired.
#   2. EARLY WARNING: alert on low disk, account needs-reauth, or daemon memory near the
#      MemoryMax ceiling — the three conditions that silently broke prior deploys.
#
#   7. KERNEL HEALTH (#3753): read THIS host's kernel, then SSH to each other enabled fleet
#      host, and alert on a damaged kernel (D/M/L taint), an unclean previous boot, or new
#      pstore crash records.
#
# Alerts always go to the journal; if VIBERPIT_ALERT_WEBHOOK is set (e.g. an ntfy topic
# URL) they are also POSTed there, de-duplicated so a standing condition pings ~every 30m
# rather than every 60s.
#
# --- Remote-daemon mode (cross-host deployments, e.g. dobby edge + rocky daemon) ------
# Sections 1-4 above only ever look at THIS host (unix socket + local systemd unit), so
# once the daemon moves to another host over mTLS (VIBERPIT_SESSIOND_ENDPOINT=https://...)
# they go permanently quiet — "not our job" — and the watchdog is blind to a real outage.
# When a remote https daemon endpoint is configured (VIBERPIT_DAEMON_ENDPOINT, or reusing
# the edge's own VIBERPIT_SESSIOND_ENDPOINT — see server/ipc/paths.py), section 5 adds:
#   5a. Remote daemon reachability — GET /info over mTLS with the edge's client cert/key/CA.
#       Alerted, never auto-restarted: a restart across SSH is a bigger decision than the
#       local wedge-restart in section 1. NOTE: this used to say "systemd Restart=always
#       already owns recovery on the daemon host itself" — that is FALSE for one case, and
#       it cost a 45-minute outage on 2026-08-25 (#765). Restart= only restarts a process
#       that actually ran and exited; a start job CANCELLED by a failed Requires= (e.g.
#       ccswitch-mounts.service not ready at boot) leaves the unit inactive forever and
#       Restart= never engages. That gap is now covered on the daemon host itself by
#       viberpit-daemon-ensure.timer, not by this script.
#   5b. Protocol compatibility — /info's "protocol" must match this checkout's
#       server.ipc.protocol.PROTOCOL_VERSION, or the edge silently refuses the daemon
#       (looks like a hang, is actually a stale build on one side).
#   5c. Remote mount health — the daemon host's sshfs mounts (accounts/config store,
#       archive volume) checked over SSH with a short-timeout read, not just `mountpoint`,
#       because a stale sshfs mount can pass the mountpoint test while every read hangs.
#       Skipped when the endpoint points at THIS host (#839): a local daemon has no SSH
#       hop and no sshfs to go stale — its stores are plain local directories, owned by
#       the disk check in section 2.
#   5d. Remote DB reachability — a TCP-only connect check, run over SSH FROM the daemon
#       host TO the database host/port, so a DB outage doesn't just look like a wedged
#       daemon. With a local daemon the same probe runs from this host directly, no SSH.
#   5e. Split-brain guard — an https endpoint at ANOTHER host AND this host's local
#       ${DAEMON_UNIT} active is the 2026-06-23 "Ready while working" incident
#       shape (two orchestrators, one database) and is alerted loudly regardless of any
#       other check's result. Fleet-aware since #839: a local daemon is NOT split-brain
#       when the endpoint points at THIS host (it IS the configured daemon), or when this
#       host is a registered+enabled fleet host in the hosts table (#807) — both are the
#       deliberate fleet-runner layout, not the two-orchestrators accident.
#   5f. Non-converging restart loop (#816) — while 5a fails, read the daemon host's
#       NRestarts over SSH; a counter that keeps climbing means Restart= is retrying an
#       identical failure (2026-08-29: 57 restarts on a 0-byte module) and is escalated
#       with read-only diagnostics (dirty checkout count, last error) instead of deferred.
# All of 5a-5f are strictly additive and opt-in: with no remote endpoint configured, this
# script's behavior (including section 1's own systemctl check) is unchanged.
set -uo pipefail

# Shell equivalent of server.host_units.resolve_unit; lookup stays on this host.
# Also handed to the restart-loop probe (#816) to resolve the unit on the daemon host.
DAEMON_UNIT_CANDIDATES="viberpit-daemon.service ccswitch-daemon.service"
DAEMON_UNIT=viberpit-daemon.service
for candidate in $DAEMON_UNIT_CANDIDATES; do
  if [[ "$(systemctl show "$candidate" -p LoadState --value 2>/dev/null)" == loaded ]]; then
    DAEMON_UNIT="$candidate"
    break
  fi
done
RUN_ROOT=/run/viberpit
[[ -e "$RUN_ROOT" || ! -e /run/ccswitch ]] || RUN_ROOT=/run/ccswitch
STATE_ROOT=/var/lib/viberpit
[[ -e "$STATE_ROOT" || ! -e /var/lib/ccswitch ]] || STATE_ROOT=/var/lib/ccswitch

SOCK="${VIBERPIT_SESSIOND_SOCKET:-${CCSWITCH_SESSIOND_SOCKET:-$RUN_ROOT/sessiond.sock}}"
LEDGER="${VIBERPIT_LEDGER:-${CCSWITCH_LEDGER:-/home/tony/.claude-accounts/ledger.json}}"
DISK_PATH="${VIBERPIT_DISK_PATH:-${CCSWITCH_DISK_PATH:-/}}"
DISK_WARN_PCT="${VIBERPIT_DISK_WARN_PCT:-${CCSWITCH_DISK_WARN_PCT:-85}}"
# Explicit memory-alert threshold. Unset (the default) = 92% of the daemon unit's real
# MemoryMax as systemd reports it, so a host drop-in that raises the ceiling (dobby: 15G)
# moves the alert with it (#2673); 11 GiB if the unit has no MemoryMax.
MEM_WARN_BYTES="${VIBERPIT_MEM_WARN_BYTES:-${CCSWITCH_MEM_WARN_BYTES:-}}"
PROBE_RETRIES="${VIBERPIT_PROBE_RETRIES:-${CCSWITCH_PROBE_RETRIES:-3}}"
PROBE_TIMEOUT="${VIBERPIT_PROBE_TIMEOUT:-${CCSWITCH_PROBE_TIMEOUT:-5}}"
RESTART_COOLDOWN="${VIBERPIT_RESTART_COOLDOWN:-${CCSWITCH_RESTART_COOLDOWN:-300}}"        # >=1 auto-restart per 5 min
STARTUP_GRACE="${VIBERPIT_STARTUP_GRACE:-${CCSWITCH_STARTUP_GRACE:-60}}"              # don't restart a still-booting daemon
DRAIN_WAIT="${VIBERPIT_DRAIN_WAIT:-${CCSWITCH_DRAIN_WAIT:-20}}"                    # how long a wedge-restarted daemon gets to exit on its own before SIGKILL
ALERT_WEBHOOK="${VIBERPIT_ALERT_WEBHOOK:-${CCSWITCH_ALERT_WEBHOOK:-}}"
STATE_DIR="${VIBERPIT_HEALTH_STATE_DIR:-${CCSWITCH_HEALTH_STATE_DIR:-$STATE_ROOT/health}}"

# --- Remote-daemon mode config (all opt-in; empty DAEMON_ENDPOINT == section 5 is a no-op) --
# VIBERPIT_DAEMON_ENDPOINT is health-check-specific; falls back to the edge's own
# VIBERPIT_SESSIOND_ENDPOINT (server/ipc/paths.py's sessiond_endpoint()) since a cross-host
# install already sets that for the edge process and EnvironmentFile= sources the same file
# here. Only an https:// value turns remote mode on — unix:// / unset stays local-only.
DAEMON_ENDPOINT="${VIBERPIT_DAEMON_ENDPOINT:-${CCSWITCH_DAEMON_ENDPOINT:-${VIBERPIT_SESSIOND_ENDPOINT:-${CCSWITCH_SESSIOND_ENDPOINT:-}}}}"
DAEMON_SSH_HOST="${VIBERPIT_DAEMON_SSH_HOST:-${CCSWITCH_DAEMON_SSH_HOST:-}}"
CLIENT_CERT="${VIBERPIT_SESSIOND_CLIENT_CERT:-${CCSWITCH_SESSIOND_CLIENT_CERT:-}}"
CLIENT_KEY="${VIBERPIT_SESSIOND_CLIENT_KEY:-${CCSWITCH_SESSIOND_CLIENT_KEY:-}}"
CLIENT_CA="${VIBERPIT_SESSIOND_CLIENT_CA:-${CCSWITCH_SESSIOND_CLIENT_CA:-}}"
# Space-separated mountpoints the daemon host must have live+readable (default: the rocky
# sshfs cutover's three mounts — account store, shared ~/.claude, archive volume).
REMOTE_MOUNTS="${VIBERPIT_HEALTH_REMOTE_MOUNTS:-${CCSWITCH_HEALTH_REMOTE_MOUNTS:-/home/tony/.claude-accounts /home/tony/.claude /mnt/hdd-storage}}"
# Database host:port as reachable FROM the daemon host — deliberately separate from
# VIBERPIT_DB_URL, whose host is typically 127.0.0.1 (the edge's own loopback to a
# same-host Postgres), which is meaningless from a remote daemon host.
REMOTE_PG_HOST="${VIBERPIT_HEALTH_REMOTE_PG_HOST:-${CCSWITCH_HEALTH_REMOTE_PG_HOST:-100.102.11.121}}"
REMOTE_PG_PORT="${VIBERPIT_HEALTH_REMOTE_PG_PORT:-${CCSWITCH_HEALTH_REMOTE_PG_PORT:-5432}}"
# The shared DB (fleet hosts registry), resolved once; python helpers get it as VIBERPIT_DB_URL.
HEALTH_DB_URL="${VIBERPIT_DB_URL:-${CCSWITCH_DB_URL:-}}"
SSH_CONNECT_TIMEOUT="${VIBERPIT_SSH_CONNECT_TIMEOUT:-${CCSWITCH_SSH_CONNECT_TIMEOUT:-5}}"
SSH_TIMEOUT="${VIBERPIT_SSH_TIMEOUT:-${CCSWITCH_SSH_TIMEOUT:-15}}"          # overall budget per ssh invocation
# Local checkout used to read this build's PROTOCOL_VERSION (defaults to this script's repo).
HEALTH_REPO_ROOT="${VIBERPIT_HEALTH_REPO_ROOT:-${CCSWITCH_HEALTH_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)}}"
HEALTH_PYTHON="${VIBERPIT_HEALTH_PYTHON:-${CCSWITCH_HEALTH_PYTHON:-}}"
if [ -z "$HEALTH_PYTHON" ]; then
  if [ -x "$HEALTH_REPO_ROOT/.venv/bin/python3" ]; then
    HEALTH_PYTHON="$HEALTH_REPO_ROOT/.venv/bin/python3"
  else
    HEALTH_PYTHON="python3"
  fi
fi

mkdir -p "$STATE_DIR" 2>/dev/null || true
log() { echo "ccswitch-health: $*"; }   # -> journal via systemd

now() { date +%s; }

# alert <key> <message>: journal always; webhook on first sighting then every 30m.
alert() {
  local key="$1"; shift; local msg="$*"
  log "ALERT[$key] $msg"
  [ -z "$ALERT_WEBHOOK" ] && return 0
  local statef="$STATE_DIR/alert-$key" last=0 t; t=$(now)
  [ -f "$statef" ] && last=$(cat "$statef" 2>/dev/null || echo 0)
  if [ $(( t - last )) -ge 1800 ]; then
    curl -fsS -m 10 -H "Title: ViberPit alert" ${ALERT_PRIORITY:+-H "Priority: $ALERT_PRIORITY"} \
      -d "$msg" "$ALERT_WEBHOOK" >/dev/null 2>&1 || true
    echo "$t" > "$statef"
  fi
}
# alert_urgent <key> <message>: as alert, at ntfy's top priority — for conditions that
# stay down until a human acts, so the push breaks through do-not-disturb.
alert_urgent() { ALERT_PRIORITY=urgent alert "$@"; }
clear_alert() { rm -f "$STATE_DIR/alert-$1" 2>/dev/null || true; }

# --- Fleet-aware topology helpers (#839) -----------------------------------------
# The wedge watchdog must probe whatever the LOCAL daemon actually binds, which is
# decided by the daemon unit's OWN environment (server/ipc/paths.py sessiond_endpoint()),
# not this script's: a fleet-runner daemon (#807) binds https and never creates the UDS,
# and probing the missing socket is how a healthy, freshly onboarded daemon got
# wedge-restarted every cooldown during the 2026-08-30 dobby cutover (#839).
daemon_unit_env() {  # daemon_unit_env VAR — VAR's value in ${DAEMON_UNIT}'s env
  local var="$1" val="" f v
  # systemd applies Environment= first, then EnvironmentFile= files in order — later wins.
  val=$(systemctl show ${DAEMON_UNIT} -p Environment --value 2>/dev/null \
        | tr ' ' '\n' | sed -n "s/^${var}=//p" | tail -1)
  while IFS= read -r f; do
    f="${f%% *}"                      # strip systemd's " (ignore_errors=...)" suffix
    [ -n "$f" ] && [ -r "$f" ] || continue
    v=$(sed -n "s/^${var}=//p" "$f" | tail -1)
    v="${v%\"}"; v="${v#\"}"          # env files may quote values
    [ -n "$v" ] && val="$v"
  done < <(systemctl show ${DAEMON_UNIT} -p EnvironmentFiles --value 2>/dev/null)
  printf '%s' "$val"
}

LOCAL_BIND=$(daemon_unit_env VIBERPIT_SESSIOND_ENDPOINT)
[ -z "$LOCAL_BIND" ] && LOCAL_BIND=$(daemon_unit_env CCSWITCH_SESSIOND_ENDPOINT)
if [ -z "$LOCAL_BIND" ]; then
  LOCAL_BIND=$(daemon_unit_env VIBERPIT_SESSIOND_SOCKET)
  [ -z "$LOCAL_BIND" ] && LOCAL_BIND=$(daemon_unit_env CCSWITCH_SESSIOND_SOCKET)
  if [ -n "$LOCAL_BIND" ] && [[ "$LOCAL_BIND" != *://* ]]; then LOCAL_BIND="unix://$LOCAL_BIND"; fi
fi
# An env file this user cannot read (a secrets file kept root-only, #3391) may hold the
# bind. With none found elsewhere the bind is UNKNOWN, not the default UDS: guessing the
# socket for an https daemon is #839 again, so the wedge check stands down (below) and
# alerts. Publish the endpoint in a world-readable file the unit also loads
# (/etc/viberpit/daemon-endpoint.env, deploy/README.md).
daemon_unit_unreadable_env_files() {  # the unit's EnvironmentFile= paths we cannot read
  local f
  while IFS= read -r f; do
    f="${f%% *}"
    [ -n "$f" ] && [ -e "$f" ] && [ ! -r "$f" ] && printf '%s ' "$f"
  done < <(systemctl show ${DAEMON_UNIT} -p EnvironmentFiles --value 2>/dev/null)
}
LOCAL_BIND_UNKNOWN=""
if [ -z "$LOCAL_BIND" ]; then
  LOCAL_BIND_UNKNOWN=$(daemon_unit_unreadable_env_files)
  LOCAL_BIND="unix://$SOCK"   # pre-fleet default: the well-known UDS
fi
LOCAL_BIND_SCHEME=unix LOCAL_BIND_SOCK="${LOCAL_BIND#unix://}"
[[ "$LOCAL_BIND" == https://* ]] && LOCAL_BIND_SCHEME=https

endpoint_host() {  # endpoint_host <https://host:port> — the bare hostname
  local h="${1#https://}"; h="${h%%/*}"; printf '%s' "${h%%:*}"
}

# host_is_local <name-or-ip> — does this endpoint host refer to THIS machine? Matches
# the kernel hostname (short / fqdn / first label, which covers tailnet MagicDNS names
# like dobby.<tailnet>.ts.net) and falls back to comparing resolved addresses against
# this host's own interface addresses.
host_is_local() {
  local h="$1" short fqdn ip addrs
  [ -z "$h" ] && return 1
  case "$h" in localhost|127.*|::1) return 0 ;; esac
  short=$(hostname 2>/dev/null); fqdn=$(hostname -f 2>/dev/null)
  [ -n "$short" ] && [ "${h%%.*}" = "${short%%.*}" ] && return 0
  [ -n "$fqdn" ] && [ "$h" = "$fqdn" ] && return 0
  addrs=$(ip -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
  for ip in $(timeout 2 getent ahosts "$h" 2>/dev/null | awk '{print $1}' | sort -u); do
    grep -qxF "$ip" <<<"$addrs" && return 0
  done
  return 1
}

DAEMON_IS_LOCAL=0
if [[ "$DAEMON_ENDPOINT" == https://* ]] && host_is_local "$(endpoint_host "$DAEMON_ENDPOINT")"; then
  DAEMON_IS_LOCAL=1
fi

# A deliberately onboarded local fleet runner is registered + enabled in the hosts
# table (#807); ask the shared DB via the checkout's venv. Any failure to read the
# registry (no VIBERPIT_DB_URL, DB down, missing deps) returns non-zero so the
# split-brain guard fails CLOSED — it keeps its teeth when we cannot tell.
local_daemon_is_registered_fleet_host() {
  [ -n "$HEALTH_DB_URL" ] || return 1
  local eps ep
  eps=$(cd "$HEALTH_REPO_ROOT" 2>/dev/null && VIBERPIT_DB_URL="$HEALTH_DB_URL" timeout 15 "$HEALTH_PYTHON" - <<'PY' 2>/dev/null
import asyncio, os

async def main() -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    engine = create_async_engine(os.environ["VIBERPIT_DB_URL"])
    try:
        async with engine.connect() as conn:
            for (ep,) in await conn.execute(text("SELECT endpoint FROM hosts WHERE enabled")):
                print(ep)
    finally:
        await engine.dispose()

asyncio.run(main())
PY
)
  [ -n "$eps" ] || return 1
  while IFS= read -r ep; do
    case "$ep" in
      unix://*|/*) return 0 ;;   # a UDS registry entry is this host by definition
      https://*) host_is_local "$(endpoint_host "$ep")" && return 0 ;;
    esac
  done <<<"$eps"
  return 1
}

mount_alert_key() {  # mount_alert_key <path> — stable alert-state key for a mount path
  printf 'mount-%s' "$(printf '%s' "$1" | tr -c 'a-zA-Z0-9' '-' | sed 's/-\{2,\}/-/g;s/^-//;s/-$//')"
}

# --- Restart-loop convergence (#816) -----------------------------------------------
# A restart loop is either CONVERGING (a transient fault; systemd's Restart= owns it and
# deferring is right) or NON-CONVERGING (the same failure every time — a 0-byte module
# after a hard reset, a broken venv, a deploy importing something that isn't there —
# which Restart= will retry forever). On 2026-08-29 rocky's daemon crash-looped 57 times
# while every check here deferred to Restart=, and nobody was told. This tracks the
# unit's NRestarts from the first unhealthy sighting and escalates once it climbs by
# CRASHLOOP_RESTARTS with the daemon still down. Escalation only: auto-repairing a
# checkout is a bigger decision, so the alert carries the read-only diagnostics instead.
CRASHLOOP_RESTARTS="${VIBERPIT_CRASHLOOP_RESTARTS:-5}"
# Run as `bash -s -- $DAEMON_UNIT_CANDIDATES` on whichever host owns the daemon (locally,
# or over SSH). Prints KEY=VALUE lines; every probe is read-only and best-effort.
# shellcheck disable=SC2016  # expanded by the bash that runs it, not here
UNIT_LOOP_PROBE='
u="$1"
for c in "$@"; do
  if [ "$(systemctl show "$c" -p LoadState --value 2>/dev/null)" = loaded ]; then u="$c"; break; fi
done
echo "UNIT=$u"
systemctl show "$u" -p NRestarts -p ActiveState -p Result -p WorkingDirectory 2>/dev/null
wd=$(systemctl show "$u" -p WorkingDirectory --value 2>/dev/null)
if [ -n "$wd" ] && [ -e "$wd/.git" ]; then
  echo "DIRTY=$(timeout 10 git -C "$wd" status --porcelain 2>/dev/null | wc -l)"
fi
echo "LASTERR=$(timeout 5 journalctl -u "$u" -n 50 -o cat --no-pager 2>/dev/null \
  | grep -E "Error|Exception" | tail -1 | cut -c1-200)"
'

# crashloop_check <scope> <where> <probe output> — scope keys the alert/baseline state
# ("local" / "remote"), where names the host in the alert text.
crashloop_check() {
  local scope="$1" where="$2" out="$3" basef n base unit active result wd dirty lasterr diag
  basef="$STATE_DIR/crashloop-baseline-$scope"
  n=$(sed -n 's/^NRestarts=//p' <<<"$out")
  unit=$(sed -n 's/^UNIT=//p' <<<"$out")
  active=$(sed -n 's/^ActiveState=//p' <<<"$out")
  result=$(sed -n 's/^Result=//p' <<<"$out")
  wd=$(sed -n 's/^WorkingDirectory=//p' <<<"$out")
  dirty=$(sed -n 's/^DIRTY=//p' <<<"$out" | tr -dc '0-9')
  lasterr=$(sed -n 's/^LASTERR=//p' <<<"$out")
  if ! [[ "$n" =~ ^[0-9]+$ ]]; then
    log "restart-loop check ($where) skipped — could not read NRestarts"
    return 0
  fi
  base=$(cat "$basef" 2>/dev/null)
  # First unhealthy sighting, or the counter went backwards (a manual start resets it):
  # (re)baseline. Only restarts observed WHILE unhealthy count toward the threshold.
  if ! [[ "$base" =~ ^[0-9]+$ ]] || [ "$n" -lt "$base" ]; then
    echo "$n" > "$basef"; base="$n"
  fi
  # systemd's own give-up (StartLimitBurst) is the same verdict, reached by systemd.
  if [ $(( n - base )) -lt "$CRASHLOOP_RESTARTS" ] \
      && ! { [ "$active" = failed ] && [ "$result" = start-limit-hit ]; }; then
    return 0
  fi
  diag=""
  if [ -n "$dirty" ] && [ "$dirty" -gt 0 ]; then
    diag+=" Checkout $wd has $dirty uncommitted change(s) (git status --porcelain) — a deploy-managed checkout should be clean; damaged files there were the 2026-08-29 cause (restored by hand with git checkout -- .)."
  fi
  [ -n "$lasterr" ] && diag+=" Last error: $lasterr"
  alert_urgent "daemon-crashloop-$scope" "NON-CONVERGING RESTART LOOP: ${unit:-the daemon unit} on $where has restarted $(( n - base )) time(s) while unreachable (NRestarts=$n, state=${active:-?}/${result:-?}) — systemd Restart= retries the same failure forever, so nothing will recover this without manual action.${diag}"
}
crashloop_clear() {  # crashloop_clear <scope> — the daemon is healthy again
  rm -f "$STATE_DIR/crashloop-baseline-$1" 2>/dev/null || true
  clear_alert "daemon-crashloop-$1"
}

# --- 1. Control-plane watchdog --------------------------------------------------
# Probes the local daemon over whatever IT binds (LOCAL_BIND above): the UDS in the
# classic layout, https+mTLS for a fleet-runner daemon.
curl_daemon() {  # curl_daemon <path> [curl args...] — hit the local daemon's control plane
  local path="$1"; shift
  if [ "$LOCAL_BIND_SCHEME" = https ]; then
    curl -fsS -m "$PROBE_TIMEOUT" --cacert "$CLIENT_CA" --cert "$CLIENT_CERT" --key "$CLIENT_KEY" \
      "$@" "${LOCAL_BIND}${path}" 2>/dev/null
  else
    curl -fsS -m "$PROBE_TIMEOUT" --unix-socket "$LOCAL_BIND_SOCK" "$@" "http://daemon${path}" 2>/dev/null
  fi
}
probe_ok() { curl_daemon /healthz | grep -q '"status"'; }

# Restart the daemon without waiting the unit's full TimeoutStopSec on a wedged loop.
# The daemon drains its own in-flight turns on SIGTERM (server/ipc/drain_on_signal.py)
# — a merely slow/overloaded daemon (the common near-wedge) keeps its turns without any
# help from us, so the old RPC pre-drain here is gone. But that drain runs ON the
# daemon's event loop: a truly wedged loop never starts it, and systemd would then sit
# out TimeoutStopSec (660s, sized for the drain) before SIGKILLing. We know the control
# plane is dead — that is why we are here — so give the old process DRAIN_WAIT to exit
# on its own and SIGKILL the unit if it has not. Returns non-zero only if systemd
# refused the restart job itself.
restart_daemon_bounded() {
  local old_main
  old_main=$(systemctl show ${DAEMON_UNIT} -p MainPID --value 2>/dev/null)
  case "$old_main" in ''|*[!0-9]*) old_main=0 ;; esac
  sudo -n systemctl restart ${DAEMON_UNIT} --no-block 2>/dev/null || return 1
  local deadline=$(( $(now) + DRAIN_WAIT ))
  while [ "$old_main" -gt 0 ] && kill -0 "$old_main" 2>/dev/null && [ "$(now)" -lt "$deadline" ]; do
    sleep 2
  done
  if [ "$old_main" -gt 0 ] && kill -0 "$old_main" 2>/dev/null; then
    log "old daemon (pid $old_main) still alive ${DRAIN_WAIT}s after SIGTERM — loop wedged, drain can't run; SIGKILLing the unit"
    sudo -n systemctl kill -s SIGKILL ${DAEMON_UNIT} 2>/dev/null
  fi
  return 0
}
# An https-bound daemon can only be probed with the edge's client cert material. With
# it missing, a probe "failure" says nothing about the daemon — restarting on a probe
# we cannot run is #839's failure mode with a different root cause, so don't.
PROBE_POSSIBLE=1 UNPROBEABLE_WHY=""
if [ -n "$LOCAL_BIND_UNKNOWN" ]; then
  PROBE_POSSIBLE=0
  UNPROBEABLE_WHY="local daemon's bind is unknown: no endpoint or socket in its readable env, and ${LOCAL_BIND_UNKNOWN% } is unreadable to $(id -un) — publish VIBERPIT_SESSIOND_ENDPOINT in a readable env file the unit loads (/etc/viberpit/daemon-endpoint.env)"
elif [ "$LOCAL_BIND_SCHEME" = https ] && { [ -z "$CLIENT_CERT" ] || [ -z "$CLIENT_KEY" ] || [ -z "$CLIENT_CA" ]; }; then
  PROBE_POSSIBLE=0
  UNPROBEABLE_WHY="local daemon binds $LOCAL_BIND but VIBERPIT_SESSIOND_CLIENT_CERT/KEY/CA are incomplete in the health-check env"
fi

healthy=0
if [ "$PROBE_POSSIBLE" -eq 1 ]; then
  for _ in $(seq 1 "$PROBE_RETRIES"); do
    if probe_ok; then healthy=1; break; fi
    sleep 2
  done
fi

LOCAL_DAEMON_ACTIVE=0
systemctl is-active --quiet ${DAEMON_UNIT} && LOCAL_DAEMON_ACTIVE=1

if [ "$PROBE_POSSIBLE" -eq 0 ]; then
  if [ "$LOCAL_DAEMON_ACTIVE" -eq 1 ]; then
    alert local-daemon-unprobeable "$UNPROBEABLE_WHY — wedge watchdog is blind (and deliberately NOT restarting on a probe it cannot run)"
  else
    clear_alert local-daemon-unprobeable
  fi
elif [ "$healthy" -eq 1 ]; then
  clear_alert daemon-wedged
  clear_alert local-daemon-unprobeable
elif [ "$LOCAL_DAEMON_ACTIVE" -eq 1 ]; then
  # Process up but socket dead == wedged. Restart within cooldown.
  rf="$STATE_DIR/last-restart"; last=0; t=$(now)
  [ -f "$rf" ] && last=$(cat "$rf" 2>/dev/null || echo 0)
  # Don't fight a still-booting daemon: rehydrate/relaunch can briefly outlast the
  # probe window, and a deploy restart must be allowed to come up on its own.
  started=$(date -d "$(systemctl show ${DAEMON_UNIT} -p ActiveEnterTimestamp --value 2>/dev/null)" +%s 2>/dev/null || echo 0)
  age=$(( t - started ))
  if [ "$started" -gt 0 ] && [ "$age" -lt "$STARTUP_GRACE" ]; then
    log "daemon active only ${age}s (< ${STARTUP_GRACE}s grace) — still booting, deferring wedge check"
  elif [ $(( t - last )) -ge "$RESTART_COOLDOWN" ]; then
    log "daemon control plane ($LOCAL_BIND) unresponsive after ${PROBE_RETRIES} probes — restarting ${DAEMON_UNIT}"
    if restart_daemon_bounded; then
      echo "$t" > "$rf"
      alert daemon-wedged "control plane was wedged (socket unresponsive); auto-restarted $(date -Is)"
    else
      alert daemon-restart-failed "daemon wedged AND auto-restart failed — manual action needed"
    fi
  else
    log "daemon unresponsive but within ${RESTART_COOLDOWN}s restart cooldown — leaving to systemd Restart= policy"
  fi
else
  # Restart= covers a process that ran and died; viberpit-daemon-ensure.timer (on the
  # daemon host) covers a start job cancelled by a failed dependency, which Restart=
  # does NOT cover (#765). Neither is this script's job.
  log "daemon service not active — not our job (systemd Restart= + viberpit-daemon-ensure.timer own this)"
fi

# 1b. ...unless that restart loop is not converging (#816). A local daemon that never
# comes up healthy while NRestarts climbs is escalated, not deferred.
if [ "$healthy" -eq 1 ]; then
  crashloop_clear local
else
  crashloop_check local "$(hostname 2>/dev/null || echo this host)" "$(bash -s -- $DAEMON_UNIT_CANDIDATES <<<"$UNIT_LOOP_PROBE" 2>/dev/null)"
fi

# --- 2. Disk --------------------------------------------------------------------
use=$(df --output=pcent "$DISK_PATH" 2>/dev/null | tail -1 | tr -dc '0-9')
if [ -n "$use" ] && [ "$use" -ge "$DISK_WARN_PCT" ]; then
  alert disk "disk ${DISK_PATH} at ${use}% (>= ${DISK_WARN_PCT}%) — archive/rehydrate writes at risk"
else
  clear_alert disk
fi

# --- 3. Account needs-reauth ----------------------------------------------------
reauth=$(python3 -c "
import json,sys
try: d=json.load(open('$LEDGER'))
except Exception: sys.exit(0)
print(','.join(n for n,i in (d.get('accounts') or {}).items()
                if isinstance(i,dict) and i.get('status')=='needs-reauth'))
" 2>/dev/null)
if [ -n "$reauth" ]; then
  alert reauth "account(s) need reauth: ${reauth} — their sessions fail to authenticate until reauth"
else
  clear_alert reauth
fi

# --- 4. Daemon memory near the ceiling ------------------------------------------
mem=$(systemctl show ${DAEMON_UNIT} -p MemoryCurrent --value 2>/dev/null)
mem_max=$(systemctl show ${DAEMON_UNIT} -p MemoryMax --value 2>/dev/null)
if [[ "$mem_max" =~ ^[0-9]+$ ]]; then
  mem_warn="${MEM_WARN_BYTES:-$(( mem_max * 92 / 100 ))}"
  mem_ceiling="$(( mem_max / 1024 / 1024 ))MiB MemoryMax"
else
  mem_warn="${MEM_WARN_BYTES:-11811160064}"
  mem_ceiling="memory ceiling"
fi
if [[ "$mem" =~ ^[0-9]+$ ]] && [ "$mem" -ge "$mem_warn" ]; then
  alert memory "daemon memory $(( mem / 1024 / 1024 ))MiB near the ${mem_ceiling} — OOM-kill risk"
else
  clear_alert memory
fi

# --- 5. Remote-daemon mode (cross-host: dobby edge + rocky daemon) --------------
# No-op (identical to today) unless a remote https endpoint is configured. Every
# sub-check here alerts on its own failure instead of raising, so a slow/unreachable
# remote host degrades to "one more alert" rather than aborting sections 1-4 above —
# those already ran and are unaffected by anything below.
if [[ "$DAEMON_ENDPOINT" == https://* ]]; then

  # 5e. Split-brain guard — checked first regardless of what follows. Two orchestrators
  # over one database (2026-06-23 "Ready while working"). Fleet-aware since #839: an
  # active local daemon is legitimate when the endpoint points at THIS host (it IS the
  # configured daemon — the dobby fleet-runner layout) or when this host is a
  # registered+enabled fleet host (#807, deliberate fleet runner). Only the
  # unregistered second orchestrator — the shape the guard was written for — alerts.
  if [ "$LOCAL_DAEMON_ACTIVE" -eq 1 ] && [ "$DAEMON_IS_LOCAL" -ne 1 ] \
      && ! local_daemon_is_registered_fleet_host; then
    alert split-brain "SPLIT-BRAIN RISK: remote daemon endpoint ($DAEMON_ENDPOINT) is configured but THIS host's ${DAEMON_UNIT} is ALSO active and is NOT a registered+enabled fleet host — two orchestrators over one database. Stop the local unit immediately (systemctl stop ${DAEMON_UNIT}) unless a deliberate rollback to local is in progress."
  else
    clear_alert split-brain
  fi

  # 5a/5b. Remote reachability + protocol compatibility, via one mTLS GET /info.
  remote_probe() {
    curl -fsS -m "$PROBE_TIMEOUT" --cacert "$CLIENT_CA" --cert "$CLIENT_CERT" --key "$CLIENT_KEY" \
      "$DAEMON_ENDPOINT/info" 2>/dev/null
  }
  remote_info="" remote_healthy=0
  if [ -n "$CLIENT_CERT" ] && [ -n "$CLIENT_KEY" ] && [ -n "$CLIENT_CA" ]; then
    for _ in $(seq 1 "$PROBE_RETRIES"); do
      remote_info=$(remote_probe) && [ -n "$remote_info" ] && { remote_healthy=1; break; }
      sleep 2
    done
  else
    log "remote daemon endpoint set but VIBERPIT_SESSIOND_CLIENT_CERT/KEY/CA incomplete — cannot probe"
  fi

  if [ "$remote_healthy" -eq 1 ]; then
    clear_alert remote-daemon-unreachable
  else
    alert remote-daemon-unreachable "remote daemon at $DAEMON_ENDPOINT unreachable after ${PROBE_RETRIES} mTLS probes — NOT auto-restarting (cross-host restart is a bigger decision; systemd Restart=always on the daemon host owns a converging loop, and a non-converging one escalates as daemon-crashloop-remote)"
  fi

  # 5f. Non-convergence (#816) — the handoff above assumes Restart= can fix it. Read the
  # daemon host's NRestarts over SSH (only while unreachable, so a healthy fleet pays
  # nothing) and escalate a loop that climbs without the daemon ever answering. A local
  # daemon is section 1b's job.
  if [ "$remote_healthy" -eq 1 ] || [ "$DAEMON_IS_LOCAL" -eq 1 ]; then
    crashloop_clear remote
  elif [ -n "$DAEMON_SSH_HOST" ]; then
    loop_out=$(timeout "$SSH_TIMEOUT" ssh -o BatchMode=yes -o ConnectTimeout="$SSH_CONNECT_TIMEOUT" \
      "$DAEMON_SSH_HOST" bash -s -- $DAEMON_UNIT_CANDIDATES <<<"$UNIT_LOOP_PROBE" 2>/dev/null)
    crashloop_check remote "$DAEMON_SSH_HOST" "$loop_out"
  fi

  # Protocol check only runs off a successful probe; a failure to read either side's
  # version must not itself alert (per design — this is a best-effort cross-check).
  if [ "$remote_healthy" -eq 1 ]; then
    remote_protocol=$(printf '%s' "$remote_info" | python3 -c \
      'import sys,json
try:
    print(json.load(sys.stdin).get("protocol",""))
except Exception:
    pass' 2>/dev/null)
    local_protocol=$(cd "$HEALTH_REPO_ROOT" 2>/dev/null && "$HEALTH_PYTHON" -c \
      'from server.ipc import protocol; print(protocol.PROTOCOL_VERSION)' 2>/dev/null)
    if [[ "$remote_protocol" =~ ^[0-9]+$ ]] && [[ "$local_protocol" =~ ^[0-9]+$ ]]; then
      if [ "$remote_protocol" != "$local_protocol" ]; then
        alert protocol-mismatch "protocol mismatch: remote daemon at $DAEMON_ENDPOINT speaks protocol $remote_protocol, this edge checkout ($HEALTH_REPO_ROOT) speaks $local_protocol — edge will refuse the daemon (looks like a hang, is actually a stale build on one side)"
      else
        clear_alert protocol-mismatch
      fi
    else
      log "protocol compatibility check skipped — could not read local (${local_protocol:-<empty>}) and/or remote (${remote_protocol:-<empty>}) protocol version"
    fi
  fi

  # 5c/5d. Remote mount health + DB TCP reachability — one SSH round-trip so a slow
  # network doesn't multiply the every-60s cost. If SSH itself is unreachable, alert
  # that once and leave the per-mount/per-DB alert states as they were (no data this
  # cycle to justify flipping them either way).
  #
  # Both assume the daemon host is REMOTE, reached over SSH, with sshfs mounts back to
  # this host. With the daemon local (#839) there is no SSH hop (the configured
  # VIBERPIT_DAEMON_SSH_HOST may even point at a decommissioned host) and nothing sshfs
  # to go stale — the stores are plain local directories owned by the disk check in
  # section 2. The DB probe keeps its value, run from this host directly.
  if [ "$DAEMON_IS_LOCAL" -eq 1 ]; then
    if timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$REMOTE_PG_HOST" "$REMOTE_PG_PORT" 2>/dev/null; then
      clear_alert remote-db-unreachable
    else
      alert remote-db-unreachable "this host (local fleet-runner daemon) cannot reach Postgres at ${REMOTE_PG_HOST}:${REMOTE_PG_PORT} (TCP connect failed) — daemon may be up but every DB-backed operation is failing"
    fi
    # Alert state left over from a previous remote-daemon topology must not linger.
    clear_alert remote-ssh-unreachable
    for m in $REMOTE_MOUNTS; do clear_alert "$(mount_alert_key "$m")"; done
  elif [ -n "$DAEMON_SSH_HOST" ]; then
    # shellcheck disable=SC2086  # intentional: REMOTE_MOUNTS is a space-separated list of paths
    remote_out=$(timeout "$SSH_TIMEOUT" ssh -o BatchMode=yes -o ConnectTimeout="$SSH_CONNECT_TIMEOUT" \
      "$DAEMON_SSH_HOST" bash -s -- "$REMOTE_PG_HOST" "$REMOTE_PG_PORT" $REMOTE_MOUNTS <<'REMOTE_SCRIPT' 2>/dev/null
set -u
pg_host="$1"; pg_port="$2"; shift 2
if timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$pg_host" "$pg_port" 2>/dev/null; then
  echo "PG_OK"
else
  echo "PG_FAIL"
fi
for m in "$@"; do
  if mountpoint -q "$m" 2>/dev/null && timeout 5 ls "$m" >/dev/null 2>&1; then
    echo "MOUNT_OK $m"
  else
    echo "MOUNT_FAIL $m"
  fi
done
REMOTE_SCRIPT
)
    ssh_rc=$?
    if [ "$ssh_rc" -ne 0 ] || [ -z "$remote_out" ]; then
      alert remote-ssh-unreachable "cannot reach daemon host ($DAEMON_SSH_HOST) via SSH to check mounts/DB — mount and DB alert states below are stale until this recovers"
    else
      clear_alert remote-ssh-unreachable

      if grep -q '^PG_OK$' <<<"$remote_out"; then
        clear_alert remote-db-unreachable
      else
        alert remote-db-unreachable "daemon host ($DAEMON_SSH_HOST) cannot reach Postgres at ${REMOTE_PG_HOST}:${REMOTE_PG_PORT} (TCP connect failed) — daemon may be up but every DB-backed operation is failing"
      fi

      for m in $REMOTE_MOUNTS; do
        mount_key="$(mount_alert_key "$m")"
        if grep -qF "MOUNT_OK $m" <<<"$remote_out"; then
          clear_alert "$mount_key"
        else
          alert "$mount_key" "remote mount unhealthy on $DAEMON_SSH_HOST: $m is not a live mount, or a read against it timed out (stale sshfs?) — sessions may run with stale/missing config or fail account/credential reads"
        fi
      done
    fi
  else
    log "remote daemon endpoint set but VIBERPIT_DAEMON_SSH_HOST unset — skipping mount + DB TCP checks"
  fi
fi

# --- 6. Shared-config coherence (#1005) ------------------------------------------
# A host reading the account store through a stale sshfs attribute cache sees dobby's
# atomically-renamed .claude.json as truncated. Claude Code calls that corruption and
# "repairs" it by writing a DEFAULT config back — through the mount, onto dobby's disk.
# rocky did this ~1,100x/day from 2026-09-01 and nothing surfaced it: the only on-disk
# evidence (backups/.claude.json.corrupted.*) was being rmtree'd by every compose().
#
# Two counters, deliberately different scopes:
#   torn reads  — THIS host's own detections (scratch_config drops a local marker before
#                 falling back to its last-known-good copy). Per-host by construction.
#   corruptions — .claude.json.corrupted.* artifacts in the SHARED store, i.e. resets that
#                 actually happened, from any host. Non-zero here with zero torn reads
#                 means some other host still has the cached mount profile.
# Any non-zero count in the last hour is worth an alert: the healthy steady state is 0.
CONFIG_TORN_WARN="${VIBERPIT_CONFIG_TORN_WARN:-${CCSWITCH_CONFIG_TORN_WARN:-1}}"
config_counts=$(cd "$HEALTH_REPO_ROOT" 2>/dev/null && timeout 15 "$HEALTH_PYTHON" - <<'PY' 2>/dev/null
from viberpit import accounts, configdir
from server.sessions.scratch_config import recent_torn_reads

try:
    names = [n for n, _ in accounts.all_accounts()]
except Exception:
    names = []
print(recent_torn_reads(3600.0), sum(configdir.count_recent_corruptions(n, 3600.0) for n in names))
PY
)
if [[ "$config_counts" =~ ^([0-9]+)\ ([0-9]+)$ ]]; then
  torn="${BASH_REMATCH[1]}"; corrupted="${BASH_REMATCH[2]}"
  if [ "$torn" -ge "$CONFIG_TORN_WARN" ] || [ "$corrupted" -ge "$CONFIG_TORN_WARN" ]; then
    alert config-torn-read "shared config coherence: ${torn} torn read(s) detected on this host and ${corrupted} '.claude.json.corrupted.*' reset(s) in the account store in the last hour — the account store is being read through a stale attribute cache; check that it is mounted with attr_timeout=0 (deploy/bin-ccswitch-mounts.sh, #1005)"
  else
    clear_alert config-torn-read
  fi
else
  log "config coherence counters unavailable (repo import failed) — skipping"
fi

# --- 7. Kernel health: this host and every fleet host (#3753) ----------------------
# rocky took a kernel Oops on 2026-12-09 (D-tainted) and ran damaged for three days with
# no alert: this script only ever read THIS host's daemon state, never a kernel. It now
# reads three cheap signals from THIS host directly, then from every other enabled fleet
# host that has an ssh_host registered (the same field the in-app upgrade uses) over one
# SSH round-trip each:
#   TAINT   /proc/sys/kernel/tainted: D (128, oopsed), M (16, machine check) or L (16384,
#           soft lockup) — none recovers without a reboot, so it is urgent and re-pings
#           every 30m. Benign bits (U, O, P, ...) are ignored.
#   UNCLEAN previous boot's journal tail lacks a shutdown/reboot/poweroff target and
#           "Journal stopped" (power loss / panic / hard reset). Alerted once per boot.
#           journald's "Journal stopped" closes every clean shutdown (validated on rocky,
#           docs/runbooks/rocky-session-host.md §9.1).
#   PSTORE  files under /var/lib/systemd/pstore beyond the last-seen count (needs
#           passwordless sudo; silently skipped without it).
# Unreachable hosts are section 5's business, not alerted here.
KERNEL_TAINT_MASK="${VIBERPIT_KERNEL_TAINT_MASK:-16528}"   # D|M|L = 128|16|16384
# THIS host's kernel and pstore paths — overridden only by tests, which must never read the
# CI runner's own kernel. Fleet hosts are always probed at the real paths (the defaults).
KERNEL_PROC_DIR="${VIBERPIT_KERNEL_PROC_DIR:-/proc/sys/kernel}"
KERNEL_PSTORE_DIR="${VIBERPIT_KERNEL_PSTORE_DIR:-/var/lib/systemd/pstore}"
# shellcheck disable=SC2016  # expanded by the bash that runs it, not here
FLEET_KERNEL_PROBE='
kdir="${1:-/proc/sys/kernel}"; pdir="${2:-/var/lib/systemd/pstore}"
t=$(cat "$kdir/tainted" 2>/dev/null); echo "TAINT=${t:-}"
echo "BOOT=$(cat "$kdir/random/boot_id" 2>/dev/null)"
if prev=$(journalctl -b -1 -n 400 --no-pager 2>/dev/null) && [ -n "$prev" ]; then
  if printf "%s" "$prev" | grep -Eq "Reached target (Shutdown|Reboot|Power-Off|System Reboot|System Power Off)|Journal stopped"; then
    echo "UNCLEAN=0"
  else
    echo "UNCLEAN=1"
  fi
fi
if [ -e "$pdir" ] && n=$(sudo -n sh -c "ls -A \"\$1\" 2>/dev/null | wc -l" _ "$pdir" 2>/dev/null); then echo "PSTORE=$n"; fi
'

# kernel_health_eval <key> <label> <probe output> — alert on one host's probe result.
kernel_health_eval() {
  local key="$1" label="$2" out="$3" taint boot unclean pstore bad flags last
  taint=$(sed -n 's/^TAINT=//p' <<<"$out" | head -1)
  boot=$(sed -n 's/^BOOT=//p' <<<"$out" | head -1)
  unclean=$(sed -n 's/^UNCLEAN=//p' <<<"$out" | head -1)
  pstore=$(sed -n 's/^PSTORE=//p' <<<"$out" | head -1)

  bad=0
  [[ "$taint" =~ ^[0-9]+$ ]] && bad=$(( taint & KERNEL_TAINT_MASK ))
  if [ "$bad" -ne 0 ]; then
    flags=""
    (( bad & 128 )) && flags+=" D(oops)"
    (( bad & 16 )) && flags+=" M(machine-check)"
    (( bad & 16384 )) && flags+=" L(soft-lockup)"
    (( bad & ~16528 )) && flags+=" other($(( bad & ~16528 )))"
    alert_urgent "kernel-oops-$key" "${label} kernel is damaged (tainted=${taint}:${flags}): it stays unreliable until rebooted — drain its sessions and reboot; read /var/lib/systemd/pstore for the trace (#3753, runbook rocky-session-host.md §9.1)"
  else
    clear_alert "kernel-oops-$key"
  fi

  if [ "$unclean" = 1 ] && [ -n "$boot" ] && [ "$(cat "$STATE_DIR/unclean-seen-$key" 2>/dev/null)" != "$boot" ]; then
    alert_urgent "unclean-boot-$key" "${label} booted after an UNCLEAN shutdown (previous boot's journal has no shutdown target — crash, power loss or hard reset); check pstore and sessions it owned (#3753)"
    echo "$boot" > "$STATE_DIR/unclean-seen-$key" 2>/dev/null || true
  fi

  if [[ "$pstore" =~ ^[0-9]+$ ]]; then
    last=$(cat "$STATE_DIR/pstore-count-$key" 2>/dev/null)
    if [[ "$last" =~ ^[0-9]+$ ]] && [ "$pstore" -gt "$last" ]; then
      alert_urgent "pstore-$key" "${label} has $(( pstore - last )) new crash record(s) in /var/lib/systemd/pstore (#3753)"
    fi
    echo "$pstore" > "$STATE_DIR/pstore-count-$key" 2>/dev/null || true
  fi
}

# This host first — the primary runs sessions too, and has no ssh_host of its own.
self_name="$(hostname 2>/dev/null)"; self_name="${self_name%%.*}"
kernel_health_eval "$(printf '%s' "${self_name:-local}" | tr -c 'a-zA-Z0-9' '-')" "this host (${self_name:-local})" \
  "$(bash -s -- "$KERNEL_PROC_DIR" "$KERNEL_PSTORE_DIR" <<<"$FLEET_KERNEL_PROBE" 2>/dev/null)"

fleet_kernel_hosts=$(cd "$HEALTH_REPO_ROOT" 2>/dev/null && [ -n "$HEALTH_DB_URL" ] && VIBERPIT_DB_URL="$HEALTH_DB_URL" timeout 15 "$HEALTH_PYTHON" - <<'PY' 2>/dev/null
import asyncio, os

async def main() -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    engine = create_async_engine(os.environ["VIBERPIT_DB_URL"])
    try:
        async with engine.connect() as conn:
            for name, ep, ssh in await conn.execute(
                text("SELECT name, endpoint, ssh_host FROM hosts WHERE enabled AND ssh_host IS NOT NULL")
            ):
                print(f"{name}\t{ep}\t{ssh}")
    finally:
        await engine.dispose()

asyncio.run(main())
PY
)
while IFS=$'\t' read -r fh_name fh_ep fh_ssh; do
  [ -n "$fh_name" ] && [ -n "$fh_ssh" ] || continue
  case "$fh_ep" in
    unix://*|/*) continue ;;
    https://*) host_is_local "$(endpoint_host "$fh_ep")" && continue ;;
  esac
  fh_out=$(timeout "$SSH_TIMEOUT" ssh -o BatchMode=yes -o ConnectTimeout="$SSH_CONNECT_TIMEOUT" \
    "$fh_ssh" bash -s <<<"$FLEET_KERNEL_PROBE" 2>/dev/null) || fh_out=""
  [ -n "$fh_out" ] || continue
  kernel_health_eval "$(printf '%s' "$fh_name" | tr -c 'a-zA-Z0-9' '-')" "fleet host ${fh_name} (${fh_ssh})" "$fh_out"
done <<<"$fleet_kernel_hosts"

exit 0
