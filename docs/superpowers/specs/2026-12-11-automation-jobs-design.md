# Automation jobs — one ladder, six jobs, good defaults

Status: draft for owner review · 2026-12-11

## 1. Intent

ViberPit has 21 registered automations (18 with control loops, 3 invoked-only), ~105 global
config fields, 28 per-product policy fields, and 11 different mode vocabularies for what is
mostly one idea: *how far may this go on its own*. Every automation row is created
`enabled=False` (`registry.ensure_rows`), and a new product's `dispatch` defaults to `off`, so a
fresh install does nothing until the owner finds and switches on the right combination.

Goal: make ViberPit intuitive for its primary user without removing any power. Defaults should
serve the 90% case; tuning stays possible and never becomes mandatory.

**Primary user (owner decision, 2026-12-11):** the *solo power-builder* — one person, many
repos/products, several accounts, more than one host, unattended overnight runs. Most
automations stay first-class; the win is consistency, consolidation and on-by-default, not
hiding features.

**Default autonomy (owner decision, 2026-12-11):** *act on routine, ask on judgment.* Out of the
box ViberPit syncs, dispatches backlog, repairs red PRs, nudges stuck sessions and files
problems. Anything that changes product direction — specs and plans, closing issues, merge-queue
brakes, reopening archived work — waits as a suggestion.

## 2. Personas

Every decision in this design, its plan, and each implementation PR that changes what a user
sees gets a short pass from these four. They live in `docs/product/personas.md` (new) and as a
reviewer agent (§9).

| Persona | Who | Tests |
|---|---|---|
| **Maya — solo power-builder** (primary) | 4–8 products, 2–4 Claude/Codex accounts, 2 hosts. Queues work at night, checks the phone in the morning. | Does the backlog flow and do PRs land without her opening Settings? Is she interrupted only for real decisions? Can she hold the whole system in her head? |
| **Dev — weekend tinkerer** (secondary) | 1–2 repos, one account, one machine. | Is a fresh install safe and useful with zero configuration? Is the first screen calm? |
| **Sam — the tuner** (power check) | The owner on a ViberPit-builds-ViberPit day: merge-queue brakes, metric bands, per-detector CI policy. | Is every existing capability still reachable, in at most two clicks from its job? Nothing deleted, only placed. |
| **Riley — burned-once skeptic** (trust check) | Lost work to an agent once. | Is every default explainable, visible and reversible? Does each acting job say what it did, why, and how to undo it? |

Use they/them in persona prose except where the persona file assigns otherwise.

## 3. Goals, non-goals, anti-goals

**Goals**
- One autonomy vocabulary everywhere: **Off · Watch · Suggest · Act**.
- Six outcome-named **jobs**, each with one dial, replacing 18 separately-toggled rows as the
  primary surface.
- A fresh install and a newly onboarded product run the recommended set without configuration.
- Settings split into a few **essentials** per engine and **advanced** for the rest.
- Merge the duplication that users actually feel: two owner digests, two problem-filing inboxes.

**Non-goals**
- Merging the automation *modules* (approach C). Engines keep their code and ids.
- Renaming persisted mode values or config keys (wire/persisted contracts stay).
- Changing the capacity structure settled in the 2026-09-20 capacity spec.
- Changing human approval cards, hold semantics, or `request_model` policy.

**Anti-goals** (failure even if it works)
- An existing install acting *more* than it does today without the owner choosing it.
- A dial whose label lies: a job at Act whose judgment steps silently wait, with no word on
  screen saying so.
- A capability that becomes unreachable from the UI.
- A second source of truth for grouping (the new job map must *replace* `Responsibility`, not
  sit beside it).

## 4. Approaches considered

- **A. One vocabulary + presets.** Keep 21 rows; unify mode words; add a Recommended preset and
  an essentials/advanced split; merge only obvious duplicates. Lowest risk; Maya still faces
  21 rows.
- **B. Six jobs, one dial (chosen).** A's ladder, plus outcome-grouped jobs as the primary
  surface with engines underneath. Medium effort, mostly the registry/config layer and the
  Delivery and product UI.
- **C. Merge the modules.** Same user outcome as B for weeks of rewriting ~27k working lines;
  rejected under constitution VI unless real duplicated logic turns up (then merge that piece).

Owner picked **B** on 2026-12-11.

## 5. The ladder

| Rung | Means | May | May not |
|---|---|---|---|
| **Off** | Not running. | — | Anything. |
| **Watch** | Observe and report. | Read, compute, record findings, show status, send notifications, and keep its **own tracking issues** (file, comment, close the issue that records its finding). | Change code, PRs, sessions, board cards, holds or any other work item; launch sessions. |
| **Suggest** | Prepare actions for a human. | Everything in Watch, plus create proposals/cards and launch *proposal or read-only* sessions. | Apply a change to work a human has not approved. |
| **Act** | Do it, within guards. | Everything in Suggest, plus apply changes and launch working sessions, subject to the engine's caps, holds and gates. | Bypass a human gate the engine or product policy keeps. |

The ladder is a **classification of existing modes, not new engine behaviour**: each mode is
placed on the rung of its strongest effect *as the code behaves today* (builder check
2026-12-11 found five modes misplaced in the first draft; corrected below). Filing an issue
that records a finding counts as reporting (Watch), because it changes no work.

Each engine declares an ordered **rung map** (mode → rung) and a **recommended mode**. Two modes
may share a rung (e.g. Deploy Monitor `watch` and `file` are both Watch); the order breaks ties.
A job dial offers only rungs at least one of its engines has; an engine with no mode at the
chosen rung takes its highest mode below it.

### 5.1 Engine table

Routine (R) engines recommend their top mode; judgment (J) engines recommend a mode at most
Suggest.

| Job | Engine | Modes today → rung | Class | Recommended mode |
|---|---|---|---|---|
| **Keep work moving** | backlog-runner | off→Off, on→Act (per-product dispatch off/propose/auto decides per product) | R | on |
| | capacity-governor | off→Off, monitor→Watch, act→Act | R | act |
| | decision-escalation | off→Off, notify→Watch | R | notify |
| **Land PRs** | pr-doctor | off→Off, propose→Suggest, auto→Act | R | auto |
| | cicd-doctor | off→Off, propose→Watch (files/closes its own CI and incident issues), correct→Act (brake + fix session) | J | propose |
| | deploy-monitor | off→Off, watch→Watch, file→Watch (own incident issues) | R | file |
| **Look after sessions** | autopilot | off→Off, propose→Suggest, auto→Act | R | auto |
| | archive-audit | off→Off, propose→Suggest, auto_reopen→Act | J | propose |
| **Keep the board in sync** | pm-sync | off→Off, on→Watch (read-only mirror) | R | on |
| | gh-reconcile | off→Off, dry_run→Watch (journal only), apply→Act | R (mirrors decided state) | apply ‡ |
| | needs-you-hygiene | off→Off, dry_run→Watch (record only), on→Act (risk tolerance decides per action) | J | on (cautious products only recommend) |
| | milestones-refresh | off→Off, dry_run→Watch, on→Watch (writes only its own measurements) | R | on |
| | pm-triage | off→Off, propose→Suggest; auto-accept is an Act behaviour gated by the product's `triage_auto_accept` (default off) | J | propose |
| | pm-onboard, pm-onboard-constitution, pm-classify | invoked-only, no dial | — | — |
| **Plan ahead** | sdlc-intake | off→Off, propose→Suggest, auto→Act | J | propose |
| | sdlc-synthesizer | off→Off, on→Act (gates by risk tolerance) | J | on (cautious keeps every gate) |
| | control-band-monitor | off→Off, monitor→Watch, propose→Suggest | J | monitor |
| **Report problems** | error-triage | off→Off, file→Watch | R | file |
| | session-feedback | off→Off, file→Watch | R | file |

Report problems therefore offers Off/Watch only — its whole purpose is reporting.

‡ Builder's call, flagged for owner review: GH Reconcile writes board fields and blocked-by edges
that mirror decisions already made in ViberPit; it is treated as routine. If the owner reads
"board changes" as judgment, flip it to `dry_run` — one table cell.

### 5.2 A job dial is derived, and moving it writes engine modes

There is **no persisted job state and no runtime resolution layer.** The automation rows stay the
single source of truth; `read_automation_config` (`config_store.py:40`) and every engine loop are
unchanged.

- **Reading.** A job's dial = the highest rung among its enabled engines. A disabled row
  (`enabled=False`) reads as Off. The job shows **Custom** when any engine's stored mode differs
  from what moving the dial to its current rung would write; the chip names those engines.
- **Moving the dial to rung R** writes, for each engine in the job, the highest mode whose rung ≤
  min(R, rung of its recommended mode), and `enabled = (rung > Off)`. One audited event
  (`automation.job.set`) lists every engine change. Raising the dial never lifts a judgment engine
  above its recommendation; Sam does that per engine under **Advanced**, and the job then shows
  Custom.
- **The effective-state line** under each dial says what is held back: "Act · CI brakes and
  reopening archived work wait for you". This is the anti-lie rule from §3.

Because nothing changes until a dial is moved, existing installs keep their exact behaviour
(anti-goal 1) and the job map can stay display-plus-one-write-helper.

## 6. Jobs replace `Responsibility`

`server/automations/oversight.py:Responsibility` (5 display-only groups) is the existing grouping
and does not match the six jobs (e.g. Decision Escalation sits in EXECUTION, Needs-You Hygiene in
ORGANIZATION). It is **replaced** by a `Job` enum in a new `server/automations/jobs.py` (id,
label, promise, order, plus the rung maps and the set-job write helper of §5.2), so
`oversight.py` stays display-only as its docstring promises. `AutomationOversight.responsibility`
becomes `job`; the payload key changes in the same PR with every reader: `AutomationDetail.tsx`,
`web/src/api/automations.ts`, the delivery fixtures and `CapacityDetail.test.tsx`. No parallel
map.

Job promises (the one line under each dial):
- **Keep work moving** — pick up ready issues and start sessions within your capacity.
- **Land PRs** — keep PRs green and mergeable; watch CI and deploys.
- **Look after sessions** — answer routine questions, nudge stalls, archive finished work, and flag any that look archived too early.
- **Keep the board in sync** — mirror GitHub, tidy stale cards, refresh milestones.
- **Plan ahead** — turn metric alerts and ideas into specs and plans for your approval.
- **Report problems** — file ViberPit's own errors and session reports as issues.

## 7. Per-product: one row, same six jobs

The product **Automation** card (`AutomationPolicyCard.tsx`) shows a per-product cap only for
the jobs that already have a product-scoped key, using the ladder words over the existing enums
(display mapping only — no new keys, no new enum values):

| Existing product field | Shown as | Choices |
|---|---|---|
| `dispatch` (off/propose/auto) | Keep work moving | Off · Suggest · Act |
| `session_assistance` (off/on) | Look after sessions | Off · Follow fleet |
| `needs_you_automation` | Keep the board in sync | its existing values in ladder words |
| `risk_tolerance` (cautious/balanced/bold) | **How much may run without you** — the per-product line between routine and judgment for engines that already read it (synthesizer gates, hygiene actions). Default stays `cautious`. | unchanged |

Land PRs and Report problems are repo-scoped or global and show no product cap (they show the
fleet state read-only with a link). Plan ahead is governed per product by risk tolerance. The
remaining product fields (`queue_min_status`, `max_in_flight`, `triage_auto_accept*`,
`trusted_authors`, …) move under the card's **Advanced**.

New products: when onboarding reaches `live`, `dispatch` is written as `auto` instead of today's
`off` — the owner's "act on routine" decision for newly onboarded products, on fresh and
existing installs alike. The onboarding wizard's final step states it ("This product will start
picking up Ready issues — change") so it is a visible, reversible default. Existing products keep
their stored value.

## 8. Defaults, migration, settings tiers

**Fresh install.** `ensure_rows` creates rows at each engine's recommended mode with
`enabled=True`. An install is "fresh" when the `automations` table is empty at startup. The
first visit to Delivery → Automations shows a one-time, dismissable note: "These jobs are on.
Act means ViberPit does routine work inside your gates; anything that changes direction waits
for you. Turn any job down here."

**Existing install.** Never overwritten. Dials are derived (§5.2) and show Custom where engines
differ from their recommendation. A **Use recommended** action shows the diff ("PR Doctor:
propose → auto; CI/CD Doctor: unchanged …") and applies only on confirm, as one audited event.
Kill-switch env vars are untouched.

**Settings tiers.** `ConfigField` gains `tier: Literal["essential", "advanced"] = "advanced"`.
Each engine marks at most three essentials (model, scope/repos, its main cap). The generic
`ConfigPanel` shows essentials, then a collapsed **Advanced (N)**. The existing `surface` and
`deprecated` attributes are unchanged. Picking the essentials per engine is part of the plan,
reviewed by the personas.

## 9. Real duplication to merge

1. **One owner digest.** Decision Escalation's `decision_needed` push and Needs-You Hygiene's
   daily owner digest both tell the owner "things need a person" per product. Merge the
   *daily* digest: one composer (in `decision_escalation.py`) builds one daily per-product
   digest from both sources and sends it when **either** engine is on, so turning one off never
   silently drops the other's content. Decision Escalation's threshold pushes (starving, aged,
   blocking) stay as urgent alerts, not digests, under its existing `repeat_hours`. Quiet hours
   apply to both through one check.
2. **One problems inbox.** Error Triage and Session Feedback keep separate engines (different
   inputs, dedupe and caps) but share the Report problems job page: one list of pending and filed
   items with source tags, extending the existing `FeedbackInbox`.
3. **Not merged, by design:** Autopilot/Archive Audit already share one completion predicate;
   capacity ownership was settled on 2026-09-20; PM Sync (read) and GH Reconcile (write) are a
   deliberate read/write split.

## 10. UI sketch

Delivery → Automations (list column), segmented **Jobs | All engines** — a visible segment,
not a hidden toggle, so Sam's 21-row view stays one click away (anti-goal 3):

```
[ Jobs | All engines ]
Keep work moving       [ Act ▾ ]   3 running · 14 ready · 1 needs you
  ↳ holding back: escalation only notifies
Land PRs               [ Act ▾ ]   2 repairing · last: rebased #3731 4m ago
  ↳ holding back: CI auto-repair waits for you          [Custom: CI/CD Doctor]
Look after sessions    [ Act ▾ ]   5 watched · last: archived "fix login" 12m ago
  ↳ holding back: reopening archived work waits for you
Keep the board in sync [ Act ▾ ]   synced 2m ago · cautious products: recommend only
Plan ahead             [Suggest▾]  1 spec proposed · metric alerts: watching
Report problems        [Watch ▾]   2 filed today · 0 pending
```

Persona-review rules baked in (2026-12-11 pass):
- The **holding-back line** is its own line under the row at body contrast, never faint
  inline text — it is the anti-lie mechanism (anti-goal 2).
- **Custom** sits on the row it describes, not in a footer.
- Each job shows its **last action** (what, when, link to the event) — Riley's trust signal.
- Status copy uses user words: "CI auto-repair", "metric alerts", never engine ids or "bands".

Job detail: dial, promise, holding-back line, then the engine table with columns **Engine ·
Recommended · Current · Status · Advanced ›** (into today's `AutomationDetail` — tabs, schedule,
config unchanged). Current ≠ Recommended is highlighted; that is what makes the job Custom.

Product Automation card: a new **Jobs** section at the top holds the per-product caps of §7 and
risk tolerance. The card's existing *Trust / Queue / Gates / Assistance* legends are replaced:
their fields that became job caps live only in Jobs; every other field moves under one collapsed
**Advanced** keeping those legends as sub-headings. No field appears twice (anti-goal 4).

## 11. Persona reviewer

`.agents/roles/persona-reviewer/` (new role; `.claude/agents/persona-reviewer.md` and `.codex/agents/persona-reviewer.toml` are generated by `python3 .agents/agentctl.py render .`): given a
design, plan or diff and a persona name (or "all"), it reads `docs/product/personas.md` and
answers, per persona: what they would do first, where they would get stuck, what surprises or
worries them, and the one change that would help most. The plan uses it at the end of each
user-visible task; findings that change behaviour go back to the owner.

## 12. Phasing (for the plan)

1. Personas file + persona-reviewer agent.
2. Ladder + rung maps + `Job` replacing `Responsibility` (backend, display only; no behaviour
   change). Persona pass.
3. Derived job dials + Custom detection + set-job write helper + Use recommended (backend + API;
   no engine loop changes).
4. Delivery job list and job detail UI. Persona pass with screenshots.
5. Product card six-job caps + Advanced fold. Persona pass.
6. Settings tiers (`tier` attribute, essentials per engine). Persona pass.
7. Digest merge; problems inbox.
8. Fresh-install defaults + new-product `Inherit` dispatch. Persona pass (Dev, Riley focus).

Each phase ships as its own PR, behaviour-preserving for existing installs until phase 8, and
even phase 8 changes only fresh installs and newly-live products.

## 13. Left to the builder

- Exact essentials per engine (≤3 each), reviewed by personas.
- How `decision-escalation` composes the merged digest's sections.
- Test layout: rung maps and the resolution rule are pure functions — table-driven tests over
  every engine, plus a guard that every registered engine with modes declares a complete rung
  map (must be shown able to fail).
