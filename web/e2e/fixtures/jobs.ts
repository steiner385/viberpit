/**
 * `GET /api/automations/jobs` for a fresh install: every engine enabled at its
 * recommended mode (automation-jobs spec §8), so no job is Custom. Generated from
 * `server/automations/jobs.py` (`LADDERS` + `job_states`) on 2026-12-11; regenerate
 * rather than hand-edit if a ladder changes. `lastAction`/`needsYou`/`autoDispatchProducts`
 * are the empty values a brand-new install (no products yet) reports.
 */
export const RECOMMENDED_JOBS = [
  {"id": "work", "label": "Keep work moving", "promise": "pick up ready issues and start sessions within your capacity.", "rung": "Act", "available": ["Off", "Watch", "Act"], "custom": [], "heldBack": ["escalation only notifies"], "lastAction": null, "needsYou": 0, "autoDispatchProducts": 0, "engines": [
    {"id": "backlog-runner", "name": "Backlog Runner", "mode": "on", "rung": "Act", "recommendedMode": "on", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "on": "Act"}},
    {"id": "capacity-governor", "name": "Capacity Governor", "mode": "act", "rung": "Act", "recommendedMode": "act", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "monitor": "Watch", "act": "Act"}},
    {"id": "decision-escalation", "name": "Decision Escalation", "mode": "notify", "rung": "Watch", "recommendedMode": "notify", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "notify": "Watch"}},
  ]},
  {"id": "prs", "label": "Land PRs", "promise": "keep PRs green and mergeable; watch CI and deploys.", "rung": "Act", "available": ["Off", "Watch", "Suggest", "Act"], "custom": [], "heldBack": ["CI auto-repair waits for you"], "lastAction": null, "needsYou": 0, "autoDispatchProducts": null, "engines": [
    {"id": "pr-doctor", "name": "PR Doctor", "mode": "auto", "rung": "Act", "recommendedMode": "auto", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "auto": "Act", "propose": "Suggest"}},
    {"id": "cicd-doctor", "name": "CI/CD Doctor", "mode": "propose", "rung": "Watch", "recommendedMode": "propose", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "propose": "Watch", "correct": "Act"}},
    {"id": "deploy-monitor", "name": "Deploy Monitor", "mode": "file", "rung": "Watch", "recommendedMode": "file", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "watch": "Watch", "file": "Watch"}},
  ]},
  {"id": "sessions", "label": "Look after sessions", "promise": "answer routine questions, nudge stalls, archive finished work, and flag any that look archived too early.", "rung": "Act", "available": ["Off", "Suggest", "Act"], "custom": [], "heldBack": ["reopening archived work waits for you"], "lastAction": null, "needsYou": 0, "autoDispatchProducts": null, "engines": [
    {"id": "autopilot", "name": "Autopilot", "mode": "auto", "rung": "Act", "recommendedMode": "auto", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "propose": "Suggest", "auto": "Act"}},
    {"id": "archive-audit", "name": "Archive Audit", "mode": "propose", "rung": "Suggest", "recommendedMode": "propose", "recommendedRung": "Suggest", "custom": false, "rungs": {"off": "Off", "propose": "Suggest", "auto_reopen": "Act"}},
  ]},
  {"id": "board", "label": "Keep the board in sync", "promise": "mirror GitHub, tidy stale cards, refresh milestones.", "rung": "Act", "available": ["Off", "Watch", "Suggest", "Act"], "custom": [], "heldBack": ["classifications wait for you"], "lastAction": null, "needsYou": 0, "autoDispatchProducts": null, "engines": [
    {"id": "pm-sync", "name": "PM Sync", "mode": "on", "rung": "Watch", "recommendedMode": "on", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "on": "Watch"}},
    {"id": "pm-triage", "name": "PM Triage", "mode": "propose", "rung": "Suggest", "recommendedMode": "propose", "recommendedRung": "Suggest", "custom": false, "rungs": {"off": "Off", "propose": "Suggest"}},
    {"id": "gh-reconcile", "name": "GitHub Reconcile", "mode": "apply", "rung": "Act", "recommendedMode": "apply", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "dry_run": "Watch", "apply": "Act"}},
    {"id": "needs-you-hygiene", "name": "Needs-you Hygiene", "mode": "on", "rung": "Act", "recommendedMode": "on", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "dry_run": "Watch", "on": "Act"}},
    {"id": "milestones-refresh", "name": "Milestones Refresh", "mode": "on", "rung": "Watch", "recommendedMode": "on", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "dry_run": "Watch", "on": "Watch"}},
  ]},
  {"id": "plan", "label": "Plan ahead", "promise": "turn metric alerts and ideas into specs and plans for your approval.", "rung": "Act", "available": ["Off", "Watch", "Suggest", "Act"], "custom": [], "heldBack": ["new initiatives wait for you", "metric alerts only watch"], "lastAction": null, "needsYou": 0, "autoDispatchProducts": null, "engines": [
    {"id": "sdlc-intake", "name": "SDLC Intake", "mode": "propose", "rung": "Suggest", "recommendedMode": "propose", "recommendedRung": "Suggest", "custom": false, "rungs": {"off": "Off", "propose": "Suggest", "auto": "Act"}},
    {"id": "sdlc-synthesizer", "name": "SDLC Synthesizer", "mode": "on", "rung": "Act", "recommendedMode": "on", "recommendedRung": "Act", "custom": false, "rungs": {"off": "Off", "on": "Act"}},
    {"id": "control-band-monitor", "name": "Control-Band Monitor", "mode": "monitor", "rung": "Watch", "recommendedMode": "monitor", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "monitor": "Watch", "propose": "Suggest"}},
  ]},
  {"id": "problems", "label": "Report problems", "promise": "file ViberPit's own errors and session reports as issues.", "rung": "Watch", "available": ["Off", "Watch"], "custom": [], "heldBack": [], "lastAction": null, "needsYou": 0, "autoDispatchProducts": null, "engines": [
    {"id": "error-triage", "name": "Error Triage", "mode": "file", "rung": "Watch", "recommendedMode": "file", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "file": "Watch"}},
    {"id": "session-feedback", "name": "Session Feedback", "mode": "file", "rung": "Watch", "recommendedMode": "file", "recommendedRung": "Watch", "custom": false, "rungs": {"off": "Off", "file": "Watch"}},
  ]},
]
