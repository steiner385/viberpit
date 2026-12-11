# Automation Jobs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Off·Watch·Suggest·Act ladder and six outcome-named jobs over the 18 moded automations, recommended defaults for fresh installs and newly-live products, essentials/advanced settings, one owner digest, one problems inbox — with no behaviour change on an existing install until the owner moves a dial.

**Architecture:** A new `server/automations/jobs.py` owns `Rung`, `Job`, each engine's `Ladder` (mode→rung, recommended mode, held-back copy) and the pure read/plan functions. Job dials are *derived* from the existing `automation` rows; moving a dial writes engine rows through the same write path `PATCH /api/automations/{id}` uses. `Job` replaces `oversight.Responsibility`. The web renders jobs as the primary Delivery list with an "All engines" segment.

**Tech Stack:** Python 3.12 FastAPI + SQLAlchemy async; React + Vite + TS + Tailwind; pytest, vitest.

**Spec:** `docs/superpowers/specs/2026-12-11-automation-jobs-design.md`

## Global Constraints

- Rung words, exactly: `Off`, `Watch`, `Suggest`, `Act`. Job labels, exactly: `Keep work moving`, `Land PRs`, `Look after sessions`, `Keep the board in sync`, `Plan ahead`, `Report problems`.
- Job promises: copy verbatim from spec §6.
- No persisted job state; no new column or table; `read_automation_config` and every engine loop are unchanged.
- No persisted mode value or config key is renamed. Product caps reuse `dispatch`, `session_assistance`, `needs_you_automation` and their existing enum values.
- Existing installs: no row changes unless the owner moves a dial or confirms Use recommended. Fresh install = `automation` table empty at startup.
- Newly-live products get `dispatch = "auto"` only if `dispatch` is absent from their stored policy.
- Every engine write from a job action goes through one shared helper with `PATCH /api/automations/{id}` (no parallel write path); one `automation.job.set` audit row per job action.
- User-visible copy never shows engine ids, mode ids, or "bands"; use "CI auto-repair", "metric alerts".
- ≤3 essential config fields per engine.
- The settings flag is `ConfigField.essential: bool = False` — not `tier`, which already means attention tier in `web/src/features/delivery/automationTier.ts` (builder's call; spec §8 said `tier`).
- New agent roles are authored under `.agents/roles/<name>/` and projected with `python3 .agents/agentctl.py render .`; `.claude/agents/*.md` is generated (spec §11 named the projection path).
- The merged digest composer lives in `server/pm/digest.py`, the existing digest source of truth (builder's call; spec §9 said `decision_escalation.py`).
- Before running `server/tests/`: `env -u VIBERPIT_TAILNET_ALLOWLIST -u VIBERPIT_DAEMON_ROLE VIBERPIT_DEV=1` and unset every `VIBERPIT_SESSIOND_*`/`CCSWITCH_SESSIOND_*`; use the main checkout's `.venv`; full suite `-n 4`, never two runs at once, tee to `/tmp/`.
- The full lint-and-test gate is four steps: `ruff check src/ server/`, `mypy server/ --ignore-missing-imports`, `pytest tests/`, `pytest server/tests/`. Web: `npm run typecheck && npm run lint && npm run test && npm run build && npm run budget` in `web/`.

## Review Focus

1. **Two-mode engine with `enabled=True, mode=NULL`** (the UI toggle writes this for `off`+one-mode engines) must read as its active mode, not Off — else a running Backlog Runner shows its job as Off. → Task 3 `test_enabled_null_mode_two_mode_engine_reads_active`.
2. **Retired stored mode** (Archive Audit row carrying `act`) must map through `retired_modes_of` before rung lookup, reading as `propose`/Suggest, not crash or Off. → Task 3 `test_retired_mode_maps_before_rung`.
3. **A new automation added in a later release on an existing install** must still be created `enabled=False` — the fresh-install defaults must not leak into `ensure_rows`' per-row path. → Task 8 `test_new_row_on_existing_install_stays_disabled`.
4. **One engine's `on_state_change` raising during a job set** must not abort the others or roll back the DB writes; the response names the engine that failed. → Task 3 `test_set_job_reports_state_change_failure_and_keeps_writes`.
5. **Operator-triggered engines** (pm-onboard, pm-onboard-constitution, pm-classify) must never be written by a job action and never count toward a dial. → Task 3 `test_operator_triggered_engines_excluded`.

---

### Task 1: Personas and the persona-reviewer role

**Files:**
- Create: `docs/product/personas.md`
- Create: `.agents/roles/persona-reviewer/role.json`, `.agents/roles/persona-reviewer/instructions.md`
- Generated: `.claude/agents/persona-reviewer.md`, `.codex/agents/persona-reviewer.toml`
- Modify: `docs/superpowers/specs/2026-12-11-automation-jobs-design.md` §11 (path → `.agents/roles/persona-reviewer/`)

**Interfaces:**
- Produces: agent `persona-reviewer`, input "artifact path(s) + persona name or `all`", output per persona: *first action · where stuck · surprise/worry · one change*, then cross-persona conflicts (lean toward Maya). Used at the end of Tasks 4, 5, 6, 8.

- [ ] **Step 1:** Write `docs/product/personas.md` from spec §2 — one section per persona (Maya primary, Dev, Sam, Riley), each with *Context*, *Goals*, *Frustrations*, *What they test*, and a one-paragraph scenario grounded in ViberPit (e.g. Maya: phone at 7am, three products ran overnight). They/them pronouns throughout.
- [ ] **Step 2:** Write `role.json` mirroring `.agents/roles/viberpit-reviewer/role.json` (`codex.sandbox_mode: "read-only"`) and `instructions.md`: read `docs/product/personas.md`, the named artifact(s), and any referenced UI code; never edit; report format as above under 700 words.
- [ ] **Step 3:** Run `python3 .agents/agentctl.py render . && python3 .agents/agentctl.py check .` — Expected: exit 0, the two projections exist.
- [ ] **Step 4:** Commit `docs: personas and persona-reviewer role` (include the design-doc §11 fix).

---

### Task 2: `jobs.py` ladder and `Job` replaces `Responsibility`

**Files:**
- Create: `server/automations/jobs.py`
- Modify: `server/automations/oversight.py` (drop `Responsibility`; `AutomationOversight.job: Job`; payload key `job: {id, label, promise}`)
- Modify: `server/automations/registry.py` (every `register` passes a `Job`; `validate_oversight` also checks ladders)
- Modify: `web/src/api/automations.ts:79-80`, `web/src/features/delivery/automation/AutomationDetail.tsx:126`, `web/src/features/delivery/__fixtures__/*`, `web/src/features/delivery/capacity/CapacityDetail.test.tsx:41`
- Test: `server/tests/test_automation_jobs.py` (new), `server/tests/test_automation_oversight.py`

**Interfaces:**
- Produces:
  - `class Rung(IntEnum): OFF=0, WATCH=1, SUGGEST=2, ACT=3` with `.label` → `"Off"|"Watch"|"Suggest"|"Act"`.
  - `class Job(Enum)`: members `KEEP_WORK_MOVING, LAND_PRS, LOOK_AFTER_SESSIONS, BOARD_IN_SYNC, PLAN_AHEAD, REPORT_PROBLEMS`; `.id` (`work`, `prs`, `sessions`, `board`, `plan`, `problems`), `.label`, `.promise`, `.order`.
  - `@dataclass(frozen=True) class Ladder: job: Job; rungs: Mapping[str, Rung]  # ordered, includes "off"; recommended: str; held_back: str | None = None`
  - `LADDERS: Mapping[str, Ladder]` keyed by automation id — the spec §5.1 table verbatim (rungs, recommended mode). `held_back` copy for judgment engines: cicd-doctor `"CI auto-repair waits for you"`, archive-audit `"reopening archived work waits for you"`, sdlc-intake `"new initiatives wait for you"`, pm-triage `"classifications wait for you"`, control-band-monitor `"metric alerts only watch"`, decision-escalation `"escalation only notifies"`.
  - `jobs_in_order() -> list[Job]`; `engines_of(job: Job) -> list[str]` (registry order).

- [ ] **Step 1: Failing tests** in `test_automation_jobs.py`:
  - `test_every_moded_engine_has_a_ladder`: `{a.id for a in registry.all() if a.modes} == set(LADDERS)`.
  - `test_ladder_modes_equal_engine_modes`: for each id, `list(LADDERS[id].rungs) == list(registry.get(id).modes)`.
  - `test_recommended_is_a_known_mode` and `test_judgment_recommendations_capped`: recommended rung for cicd-doctor, archive-audit, sdlc-intake, pm-triage, control-band-monitor is ≤ `Rung.SUGGEST`.
  - `test_spec_table_spot_checks`: `LADDERS["cicd-doctor"].rungs["propose"] is Rung.WATCH`, `["deploy-monitor"].rungs["file"] is Rung.WATCH`, `["gh-reconcile"].rungs["dry_run"] is Rung.WATCH`, `["error-triage"].rungs["file"] is Rung.WATCH`, `["pr-doctor"].recommended == "auto"`, `["gh-reconcile"].recommended == "apply"`.
  - `test_guard_can_fail`: build a throwaway `AutomationRegistry`, register a fake moded automation with no ladder, assert `validate_oversight(require_all=True)` raises `ValueError` naming it.
  - In `test_automation_oversight.py`, replace responsibility assertions with `to_dict()["job"] == {"id": ..., "label": ..., "promise": ...}`.
- [ ] **Step 2:** Run `pytest server/tests/test_automation_jobs.py server/tests/test_automation_oversight.py -v` — Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `jobs.py`; swap `Responsibility` → `Job` in `oversight.py` and all 21 registrations (job per spec §5.1; the three operator-triggered engines → `BOARD_IN_SYNC`); extend `validate_oversight` with the ladder checks. `grep -rn Responsibility server web/src` must return nothing.
- [ ] **Step 4:** Update the web type to `job: { id: string; label: string; promise: string }` and its readers/fixtures.
- [ ] **Step 5:** Run the two test files, then `(cd web && npm run typecheck && npm run test)` — Expected: PASS.
- [ ] **Step 6:** Commit `feat(automations): Off/Watch/Suggest/Act ladder and six jobs replace Responsibility`.

---

### Task 3: Derived job state, job/recommended writes, API

**Files:**
- Modify: `server/automations/jobs.py`
- Modify: `server/api/automations.py` (extract the write path; three routes)
- Modify: `web/src/api/automations.ts`, `web/src/api/hooks.ts` (types + hooks only)
- Test: `server/tests/test_automation_jobs.py`, `server/tests/test_automations_api.py`

**Interfaces:**
- Consumes: Task 2 `Rung`, `Job`, `Ladder`, `LADDERS`, `engines_of`.
- Produces (all pure, in `jobs.py`):
  - `@dataclass(frozen=True) class EngineRow: id: str; enabled: bool; mode: str | None`
  - `stored_mode(automation_id: str, row: EngineRow) -> str` — `off` if not enabled; retired modes mapped via `retired_modes_of`; NULL mode on an engine with exactly one non-off mode → that mode; else `off`.
  - `@dataclass(frozen=True) class EngineState: id: str; name: str; mode: str; rung: Rung; recommended_mode: str; recommended_rung: Rung; custom: bool`
  - `@dataclass(frozen=True) class JobState: job: Job; rung: Rung; available: list[Rung]; engines: list[EngineState]; custom: list[str]; held_back: list[str]`
    - `rung` = max engine rung; `available` = `[Rung.OFF]` + distinct rungs any engine has; `custom` = engine ids whose stored mode ≠ `target_mode(id, rung)`; `held_back` = `Ladder.held_back` of engines whose `rung < job rung` (only when job rung > Off).
  - `target_mode(automation_id: str, target: Rung) -> str` — highest mode (ladder order breaks ties: later wins) with rung ≤ `min(target, recommended rung)`.
  - `job_states(rows: Mapping[str, EngineRow]) -> list[JobState]`
  - `@dataclass(frozen=True) class EngineChange: id: str; before_mode: str; after_mode: str; after_enabled: bool`
  - `plan_job(job: Job, target: Rung, rows) -> list[EngineChange]` (only engines that change)
  - `plan_recommended(rows) -> list[EngineChange]` (every engine to its recommended mode, enabled)
- Produces (`server/api/automations.py`):
  - `async def apply_engine_state(db, automation, row, *, enabled: bool | None, mode: str | None, identity: str, audit: bool = True) -> str | None` — the body `patch_automation` uses for mode/enabled + `on_state_change`; returns an error string when `on_state_change` raised (existing behaviour: emit an error event, don't raise). `patch_automation` calls it.
  - `GET /api/automations/jobs` → `[{id, label, promise, rung, available, custom, heldBack, engines:[{id,name,mode,rung,recommendedMode,recommendedRung,custom}], lastAction: {text, at, automationId} | null}]` (rungs as labels). `lastAction` = newest `AutomationEvent` with level `info` or `warn` across the job's engines.
  - `POST /api/automations/jobs/{job_id}` body `{level: "Off"|"Watch"|"Suggest"|"Act", dryRun?: bool}` → `{changes:[{id, before, after}], failures:[{id, error}]}`; 422 for a level not in `available`.
  - `POST /api/automations/jobs/recommended` body `{dryRun?: bool}` → same shape.
  - Both non-dry-run writes record one audit `automation.job.set` `{job | "recommended", level, changes}`.
- Web: `fetchJobs`, `setJobLevel`, `applyRecommended`; hooks `useJobs({poll})`, `useSetJobLevel()`, `useApplyRecommended()` invalidating both `useJobs` and `useAutomations` keys.

- [ ] **Step 1: Failing pure tests** (`test_automation_jobs.py`), with these exact cases:
  - `test_enabled_null_mode_two_mode_engine_reads_active`: `stored_mode("backlog-runner", EngineRow("backlog-runner", True, None)) == "on"`.
  - `test_retired_mode_maps_before_rung`: `stored_mode("archive-audit", EngineRow(..., True, "act")) == "propose"`.
  - `test_job_rung_is_max_and_custom_lists_divergence`: Land PRs rows pr-doctor `auto`, cicd-doctor `correct`, deploy-monitor `file` → rung `ACT`, `custom == ["cicd-doctor"]`, `held_back == []`; with cicd-doctor `propose` → `custom == []`, `held_back == ["CI auto-repair waits for you"]`.
  - `test_target_mode_caps_judgment_at_recommendation`: `target_mode("cicd-doctor", Rung.ACT) == "propose"`; `target_mode("deploy-monitor", Rung.WATCH) == "file"`; `target_mode("error-triage", Rung.SUGGEST) == "file"`; `target_mode("pr-doctor", Rung.WATCH) == "off"`.
  - `test_plan_job_off_disables`: plan_job(LAND_PRS, OFF) → every engine `after_mode="off", after_enabled=False`.
  - `test_report_problems_available_is_off_watch`: `available == [Rung.OFF, Rung.WATCH]`.
  - `test_operator_triggered_engines_excluded`: no JobState engine id in `{"pm-onboard","pm-onboard-constitution","pm-classify"}`.
- [ ] **Step 2:** Run — Expected: FAIL.
- [ ] **Step 3:** Implement the pure functions.
- [ ] **Step 4: Failing API tests** (`test_automations_api.py`, existing client fixtures):
  - `test_jobs_endpoint_shape`: six entries in order, labels exact.
  - `test_set_job_dry_run_writes_nothing`: rows unchanged; changes listed.
  - `test_set_job_writes_rows_and_one_audit`: after `POST jobs/prs {"level":"Act"}` from all-off, pr-doctor row `enabled=True, mode="auto"`, cicd-doctor `mode="propose"`; exactly one `automation.job.set` audit row, zero `automation.config` rows from this call.
  - `test_set_job_rejects_unavailable_level`: `POST jobs/problems {"level":"Act"}` → 422.
  - `test_set_job_reports_state_change_failure_and_keeps_writes`: monkeypatch one engine's `on_state_change` to raise → 200, `failures[0].id` is that engine, all rows still written.
  - `test_patch_automation_unchanged`: an existing PATCH test still passes through `apply_engine_state` (no new assertions; run the existing PATCH tests).
- [ ] **Step 5:** Implement `apply_engine_state` (extract, don't duplicate), the three routes, web types/hooks. Route order: declare `/jobs` routes before `/{automation_id}` ones.
- [ ] **Step 6:** Run `pytest server/tests/test_automation_jobs.py server/tests/test_automations_api.py -v` and `(cd web && npm run typecheck)` — Expected: PASS.
- [ ] **Step 7:** Commit `feat(automations): derived job dials and job/recommended writes`.

---

### Task 4: Delivery jobs list, job detail, first-visit note, Use recommended

**Files:**
- Create: `web/src/features/delivery/jobs/JobRow.tsx`, `JobDetail.tsx`, `UseRecommendedDialog.tsx`, `JobsFirstVisitNote.tsx` (+ `.test.tsx` each)
- Modify: `web/src/features/delivery/AutomationsScopeBody.tsx`, `DeliveryListColumn.tsx`, `deliveryNavState.ts` (segment + job selection in URL state)

**Interfaces:**
- Consumes: Task 3 `useJobs`, `useSetJobLevel`, `useApplyRecommended`, the `/api/automations/jobs` payload.
- Produces: segment values `jobs | engines` (default `jobs`) persisted in the Delivery nav state; `engines` renders today's automation list untouched.

- [ ] **Step 1: Failing tests**:
  - `JobRow`: renders label, a level `Select` with only `available` options, status text, a separate **holding back** line (`"holding back: " + heldBack.join("; ")`) when non-empty, a `Custom: <engine names>` chip on the row when `custom` non-empty, and `lastAction.text` + relative time.
  - `JobRow`: changing the select opens a confirm listing the dry-run `changes` (`"<Engine name>: <before> → <after>"`) and only calls `setJobLevel` without `dryRun` on confirm.
  - `JobDetail`: promise, engine table columns exactly `Engine · Recommended · Current · Status`, row highlighted when Current ≠ Recommended, an `Advanced ›` link opening today's `AutomationDetail` for that engine.
  - `UseRecommendedDialog`: shows the dry-run diff, "Nothing to change" when empty, applies on confirm.
  - `JobsFirstVisitNote`: shows the spec §8 sentence verbatim; dismiss persists (localStorage key `viberpit.jobs.firstVisitDismissed`); not shown once dismissed.
  - Segment: `Jobs | All engines` visible as a `ui/ScopeSegment`; switching to All engines shows the existing list.
- [ ] **Step 2:** Run `(cd web && npx vitest run src/features/delivery)` — Expected: FAIL.
- [ ] **Step 3:** Implement with existing primitives (`ui/ScopeSegment`, `ui/Select`, `ui/Badge`, `SectionHeading`, the `SaveBar`/dialog primitive the Delivery page already uses). Holding-back line uses body text contrast, not muted. No engine ids or mode ids in copy: render rung labels and engine `name`.
- [ ] **Step 4:** Run the full `(cd web && npm run typecheck && npm run lint && npm run test && npm run build && npm run budget)` — Expected: PASS (fix any of the ~47 files that mock `@/api/hooks` to include the new hooks).
- [ ] **Step 5: Persona pass.** Screenshot the Jobs list and a job detail (phone 390px and desktop) per memory "Screenshot a branch against live loopback API"; dispatch `persona-reviewer` with persona `all` on the screenshots + this task's diff. Fix findings that don't change spec behaviour; any that do go back to the owner.
- [ ] **Step 6:** Commit `feat(delivery): jobs list and job detail on the one ladder`.

---

### Task 5: Product Automation card — Jobs section, Advanced fold

**Files:**
- Modify: `web/src/features/roadmap/detail/AutomationPolicyCard.tsx` (+ its test)
- Create: `web/src/features/roadmap/detail/productJobCaps.ts` (+ test)

**Interfaces:**
- Produces: `productJobCaps.ts` — the only mapping between product keys and ladder words:
  - `dispatch`: `off↔Off`, `propose↔Suggest`, `auto↔Act` (label "Keep work moving")
  - `session_assistance`: `off↔Off`, `on↔Follow fleet` (label "Look after sessions")
  - `needs_you_automation`: its `NEEDS_YOU_AUTOMATION_MODES` values mapped to rungs via `LADDERS["needs-you-hygiene"]` as served in `/api/automations/jobs` (label "Keep the board in sync")
  - `risk_tolerance`: label "How much may run without you", values unchanged.

- [ ] **Step 1: Failing tests**: mapping round-trips for every stored value; the card renders a **Jobs** section first containing exactly those four controls; Land PRs and Report problems render read-only fleet rungs with a link to Delivery; the old *Trust / Queue / Gates / Assistance* legends render only inside a collapsed **Advanced** disclosure; `grep`-style test: no field key renders twice in the card.
- [ ] **Step 2:** Run the card tests — Expected: FAIL.
- [ ] **Step 3:** Implement. Saves still go through `PATCH /api/pm/projects/{slug}/policy` with stored keys/values only.
- [ ] **Step 4:** Full web gate (as Task 4 Step 4) — Expected: PASS.
- [ ] **Step 5: Persona pass** (Maya, Riley focus) on a screenshot of a live product's card.
- [ ] **Step 6:** Commit `feat(roadmap): product automation card leads with job caps`.

---

### Task 6: Essentials and Advanced settings

**Files:**
- Modify: `server/automations/base.py` (`ConfigField.essential: bool = False`, in `to_dict` as `essential`)
- Modify: the 18 engine modules + `product_policy.py` (mark essentials)
- Modify: `web/src/api/automations.ts` (`ConfigField.essential`), `web/src/features/delivery/automation/ConfigPanel.tsx` (+ test)
- Test: `server/tests/test_automation_jobs.py`

- [ ] **Step 1:** Draft the essentials list (≤3 per engine: model, scope/repos, the main cap) as a table in the PR description; dispatch `persona-reviewer` (Maya, Sam) on that table; adjust.
- [ ] **Step 2: Failing tests**: `test_essentials_at_most_three` (every registered schema and `PRODUCT_POLICY_SCHEMA` has ≤3 `essential=True`); `test_essential_flag_serialized`; web: `ConfigPanel` renders essentials, then a collapsed `Advanced (N)` with the rest, N exact; deprecated fields stay hidden.
- [ ] **Step 3:** Run — Expected: FAIL. Implement. Run — Expected: PASS, plus the full web gate.
- [ ] **Step 4:** Commit `feat(automations): essentials first, advanced folded`.

---

### Task 7: One owner digest; one problems inbox

**Files:**
- Modify: `server/pm/digest.py` (composer + due/send), `server/automations/needs_you_hygiene.py:662-700` (`_send_digests` delegates), `server/automations/decision_escalation.py` (calls the shared sender; threshold notify unchanged)
- Modify: `web/src/features/delivery/jobs/JobDetail.tsx` (Report problems renders the inbox), `web/src/features/delivery/automation/FeedbackInbox.tsx`
- Test: `server/tests/test_pm_digest.py` (or the existing digest test file), `server/tests/test_needs_you_hygiene*.py`, `server/tests/test_decision_escalation*.py`

**Interfaces:**
- Produces: `async def send_due_owner_digests(*, now: datetime, products_on: set[str], escalations: Mapping[str, str], view_loader, notify, last_sent, record_sent, in_quiet_hours) -> list[str]` in `server/pm/digest.py` — sends at most one daily digest per product (dedupe on the existing `pm.digest.sent` audit row and `digest_due`), body = existing `summary_text` plus the escalation line for that product when present; returns slugs sent. `products_on` = products where hygiene's `needs_you_automation` is not off **or** decision-escalation is on.

- [ ] **Step 1: Failing tests**: both loops calling the sender in one day → exactly one notify per product; hygiene off + escalation on → digest still sent; escalation off + hygiene on → digest sent without escalation line; quiet hours → none sent, sent next tick after; decision-escalation's threshold `decision_needed` push still fires independently under `repeat_hours`.
- [ ] **Step 2:** Run — FAIL. Implement (hygiene and escalation both delegate; delete hygiene's inline send body — no half-dead code). Run — PASS.
- [ ] **Step 3: Failing web test**: Report problems job detail shows one list mixing Session Feedback pending reports and Error Triage actionable items, each with a source tag (`Session report` / `Runtime error`). Implement by composing existing hooks (`fetchAutomationActionable("error-triage")` + the FeedbackInbox data). Full web gate — PASS.
- [ ] **Step 4:** Commit `feat(automations): one daily owner digest and one problems inbox`.

---

### Task 8: Fresh-install defaults and newly-live dispatch

**Files:**
- Modify: `server/automations/registry.py:ensure_rows`
- Modify: `server/automations/product_policy.py` (new `seed_live_dispatch`)
- Modify: `server/sessions/orchestrator.py:17098` and every other site that sets `onboarding_state = "live"` (find with `grep -rn '"live"' server --include=*.py | grep onboarding`)
- Modify: the onboarding wizard's final step in `web/src/features/roadmap/detail/ProductDetail.tsx` (or the component it renders for onboarding)
- Modify: `docs/product/features/planning-and-automation.md` (new "Jobs and the ladder" section), `docs/product/features/autopilot-backlog-runner.md` (dispatch default)
- Test: `server/tests/test_automation_registry.py`, `server/tests/test_product_policy*.py`

**Interfaces:**
- Consumes: Task 2 `LADDERS`.
- Produces: `seed_live_dispatch(policy: dict | None) -> dict` — returns policy with `dispatch="auto"` only when `"dispatch"` is absent; otherwise unchanged.

- [ ] **Step 1: Failing tests**:
  - `test_fresh_install_rows_at_recommended`: empty table → every moded row `enabled=True, mode=LADDERS[id].recommended`; operator-triggered rows `enabled=False`.
  - `test_existing_rows_untouched`: pre-seeded rows survive `ensure_rows` byte-identical.
  - `test_new_row_on_existing_install_stays_disabled`: table has some rows, one id missing → that row created `enabled=False, mode=None`.
  - `test_seed_live_dispatch_only_when_absent`: `{}`→`auto`; `{"dispatch":"off"}`→unchanged; `None`→`{"dispatch":"auto"}`.
  - An orchestrator-level test that the `live` transition writes `automation_policy` through `seed_live_dispatch`.
- [ ] **Step 2:** Run — FAIL. Implement. Run — PASS.
- [ ] **Step 3:** Wizard final step copy, exact: "This product will start picking up Ready issues" + a "Change" link to the Jobs section of the card. Web test asserts it. Full web gate — PASS.
- [ ] **Step 4: Persona pass** (Dev, Riley) on a fresh-install walkthrough: start the edge against an empty SQLite DB, screenshot Delivery → Automations (first-visit note visible) and the wizard's last step.
- [ ] **Step 5:** Full gate: the four lint-and-test steps (server suite `-n 4`, background, tee `/tmp/automation-jobs-suite.log`) + full web gate. Expected: all green.
- [ ] **Step 6:** Commit `feat(automations): recommended defaults on fresh installs and newly-live products`.

---

## Shipping

Three PRs, each off `origin/master`, each ready + `--squash --auto` (CLAUDE.md completion workflow): **PR 1** = design doc + Tasks 1–3 (no user-visible behaviour change), **PR 2** = Tasks 4–6 (UI), **PR 3** = Tasks 7–8 (the two behaviour changes). Grouped from spec §12's per-phase PRs to cut three CI cycles while keeping every behaviour change in its own PR (builder's call). Before each `gh pr create`, run the in-flight-PR GraphQL check from core.md on `server/automations/|web/src/features/delivery/|AutomationPolicyCard`.
