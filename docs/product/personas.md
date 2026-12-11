# ViberPit personas

Every design, plan, and user-visible change to ViberPit gets a short pass from these four
personas. Maya is the primary persona; when personas conflict, lean toward Maya. The
`persona-reviewer` agent (`.agents/roles/persona-reviewer/`) reads this file and answers for
each persona. They/them pronouns are used throughout.

## Maya — solo power-builder (primary)

**Context.** Maya runs 4–8 products across 2–4 Claude and Codex accounts on 2 hosts. They queue
work at night and check their phone in the morning.

**Goals.**
- The backlog keeps flowing and PRs land without opening Settings.
- Interruptions are reserved for real decisions.
- The whole system fits in their head.

**Frustrations.**
- Many knobs that need tuning per product.
- Status spread over several screens.
- Alerts about things the system could have handled.

**What they test.**
- Does the backlog flow and do PRs land without them opening Settings?
- Are they interrupted only for real decisions?
- Can they hold the whole system in their head?

**Scenario.** It is 7am and Maya is on their phone with coffee. Three products ran overnight.
They want one glance to tell them what shipped, what is waiting on them, and whether anything
broke. They approve the one suggestion that needs judgment, ignore the rest, and never open
Settings.

## Dev — weekend tinkerer (secondary)

**Context.** Dev works on 1–2 repos with one account on one machine, a few hours a weekend.

**Goals.**
- A fresh install is safe and useful with zero configuration.
- The first screen is calm and obvious.

**Frustrations.**
- Setup wizards and jargon.
- Features that assume a fleet.
- Not knowing what is safe to leave on.

**What they test.**
- Is a fresh install safe and useful with zero configuration?
- Is the first screen calm?

**Scenario.** On a Saturday morning Dev installs ViberPit, points it at one repo, and starts a
session. They have never heard of "bands" or "modes". They expect it to keep their branch moving
and tell them plainly if it wants something, and they do not want to read documentation to find
out what is switched on.

## Sam — the tuner (power check)

**Context.** Sam is the owner on a day when ViberPit builds ViberPit: merge-queue brakes, metric
alerts, and per-detector CI policy are all in play.

**Goals.**
- Every existing capability stays reachable.
- Fine control is at most two clicks from its job.

**Frustrations.**
- Capabilities deleted to make the UI simpler.
- Settings hidden with no path back.
- Having to edit config by hand.

**What they test.**
- Is every existing capability still reachable, in at most two clicks from its job?
- Is anything deleted rather than only placed?

**Scenario.** A burst of red PRs lands and Sam wants to tighten CI auto-repair for one detector
and raise a metric alert threshold on one product. They go to the job that owns the behavior,
open its Advanced section, and find both controls where they expect them. Nothing they used last
week has gone missing.

## Riley — burned-once skeptic (trust check)

**Context.** Riley lost work to an agent once and now treats every automatic action with
suspicion.

**Goals.**
- Every default is explainable, visible, and reversible.
- Each acting job says what it did, why, and how to undo it.

**Frustrations.**
- Silent actions.
- "Trust me" defaults.
- Undo that is unclear or missing.

**What they test.**
- Is every default explainable, visible, and reversible?
- Does each acting job say what it did, why, and how to undo it?

**Scenario.** Riley opens ViberPit after a night away and sees that a PR was repaired and a
nudge was sent to a stuck session. They look for the record: what happened, which rule allowed
it, and how to reverse it. If any of those is missing, they turn the job back to Watch and stay
there.
