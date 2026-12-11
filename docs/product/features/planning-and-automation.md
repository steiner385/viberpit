---
slug: planning-and-automation
title: Planning and automation
state: live
---

# Planning and automation

Turn product outcomes into prioritized, governed work that agents can execute with human oversight.

This parent organizes the capabilities linked below. Its `live` state describes
the standing product area; each child retains its own maturity and delivery evidence.

- [Product-Management Layer](product-management-layer.md)
- [Product Repo Lifecycle](product-repo-lifecycle.md)
- [Autopilot & Backlog Runner](autopilot-backlog-runner.md)
- [Background (maintenance) sessions](background-sessions.md)
- [SDLC Engine, Governance & Evals](sdlc-governance-evals.md)
- [Capacity Governor](capacity-governor.md)

## Jobs and the ladder

Delivery → Automations groups the engines into six jobs, each with one dial
(`server/automations/jobs.py`; design: `docs/superpowers/specs/2026-12-11-automation-jobs-design.md`):

| Job | Promise |
|---|---|
| Keep work moving | Pick up ready issues and start sessions within your capacity. |
| Land PRs | Keep PRs green and mergeable; watch CI and deploys. |
| Look after sessions | Answer routine questions, nudge stalls, archive finished work, and flag any that look archived too early. |
| Keep the board in sync | Mirror GitHub, tidy stale cards, refresh milestones. |
| Plan ahead | Turn metric alerts and ideas into specs and plans for your approval. |
| Report problems | File ViberPit's own errors and session reports as issues. |

Every dial uses one ladder: **Off** (not running), **Watch** (observe, report, keep its own
tracking issues), **Suggest** (prepare proposals for a person), **Act** (do routine work inside
the engine's caps, holds and gates). Each engine mode is placed on a rung by what it does today,
and each engine names a recommended mode: routine engines recommend their top mode, judgment
engines at most Suggest. A dial is derived from the engine rows, never stored. Moving it writes
the engines' modes as one audited `automation.job.set`, and never lifts a judgment engine above
its recommendation. An engine set apart from its job's dial shows **Custom**. The line under
each dial says what is held back.

**Defaults.**
- **Fresh install** (the `automation` table empty at startup): `ensure_rows` creates every
  engine enabled at its recommended mode, and the first visit to Automations shows a one-time
  note saying the jobs are on. An in-memory database (the edge's fallback with no
  `VIBERPIT_DB_URL`) never counts as fresh, so a dev or screenshot boot starts nothing.
- **Existing install**: nothing is overwritten. An engine added in an upgrade starts disabled.
  **Use recommended** (offered only while some engine is off its recommendation) shows the
  diff and applies it only on confirm.
- **Newly-live product**: when onboarding reaches `live`, the product's `dispatch` becomes
  `auto` (Keep work moving at Act) unless a value is already stored; a stored `off` stays `off`.
  The wizard's last step says so while the Backlog Runner is on, and that it can be changed
  on the product's Automation card once live. The seed patches only `dispatch` and is audited
  as a system `pm.project.policy` write. Existing products keep their stored value.

See the [product hierarchy and maintenance rules](../README.md).
