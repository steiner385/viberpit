# UI conformance scorecard

The in-repo "root scorecard/conformance record" that the UI-audit child issues (#1411–#1415,
epic #1398; G18 #1416, epic #1395) ask each leaf to update. It replaces the audit's local report
(`~/Documents/ViberPit-UI-Review-2026-09-07/report.html`), which automation cannot read, as the
thing those acceptance lines point at (E5 plan §WS-6, spec §7 P5).

One table per leaf, updated by the PR that moves it. Evidence is sanitized: the cross-browser
specs run on a synthetic, frozen-clock backend (`web/e2e/fixtures/seed.ts`), so no screenshot,
trace or axe report carries a real account, prompt or transcript.

Last updated: 2026-12-04 (G18, #1416: emulated AT/device evidence; G12, #1410: automated acceptance evidence).

## G18 — WCAG 2.2 AA with assistive technology and physical devices (#1416)

**Open.** The automated half is done, and since 2026-12-04 every journey and device check in the
record's §3 also has an emulated stand-in (a virtual screen reader, emulated rotation, keyboards, safe
areas, forced colours). The half the issue is named for — a real screen reader on a real phone — is
not done, and cannot be done by an agent. The criterion-level record is
[`wcag-2.2-aa-conformance.md`](wcag-2.2-aa-conformance.md); it makes no conformance claim.

| Criterion | Status | Evidence |
|---|---|---|
| WCAG 2.2 AA as the benchmark | Done | Already the constitution's bar (v1.2.0); no amendment needed. |
| Criterion-level conformance matrix | Done | All 55 Level A/AA criteria, each with a status and how it is known. `web/src/__tests__/wcagConformanceMatrix.test.ts` fails if a criterion goes missing, a gap loses its issue, or a cited evidence file stops existing. |
| 200% text, 400% zoom/reflow, reduced motion, forced colours, focus | Done (emulated) | `web/e2e/cross-browser/wcag-adaptations.spec.ts`, all five top-level routes, three engines in CI. |
| Rotation, software keyboards, safe areas | Done (emulated); devices **not done** | `web/e2e/cross-browser/wcag-device-emulation.spec.ts` (D1–D3, D7, D8): rotation keeps text and focus, a resizing keyboard never covers the focused field, no control under the CDP-emulated notch or home indicator. A real iPhone and Android phone: record §3. |
| VoiceOver/Safari, NVDA/Firefox or Chrome, TalkBack/Chrome | **Not done** | Virtual screen reader stand-ins for J1, J3–J8 (`web/src/__tests__/screen-reader/`); the real readers' results table in record §3 is empty. |
| Announcements, focus and recovery | Done (virtual screen reader); real readers **not done** | Output spoken once per block, hand-backs, Undo toast, field errors, daemon outage *and* recovery; dialog and menu focus in/trap/return. Fixed: per-token output and silent outages. |
| Sibling audit, existing source of truth | Done | See below. |

### Before / after

Measured on Chromium and Firefox, seeded backend, retries off.

| Finding | Before | After |
|---|---|---|
| **Focus in forced colours** (SC 2.4.7). Every ring is a box-shadow next to `outline-none` (193 uses, 0 `outline-hidden`); forced colours drops shadows. | 0 of 81 tab stops across the five routes had any indicator | every stop has an outline — one unlayered rule in `web/src/index.css`, no per-component edits |
| **Current section in forced colours** — a background fill only | indistinguishable | outlined; selected tab takes the highlight colour |
| **Pipeline health lanes** (found once the seed rendered the real page). Unwired lanes dimmed with `opacity-60`; every lane named by an `aria-label` that dropped its visible text. | title 4.3:1, summary 2.4:1 (SC 1.4.3); axe `label-content-name-mismatch` on all 7 lanes (SC 2.5.3) — red on both engines, 3 of 4 modes | muted ink token; named by content, title first |
| **Daemon-health pill** — `aria-label` on a role-less `<span>` (the L4 pattern), visible only with a daemon present, which the seed never had | axe "needs review", unclassified, red in 3 modes | subject is visually-hidden text; no new limitation entry |
| **The #1412 seed rendered error pages.** `/pipeline` and `/roadmap` threw on the default `[]`; `/healthz` was unanswered. | two of five routes were scanned as "This page hit a problem"; all five wore a false daemon-outage banner | the real pages; settling refuses an error page (`web/e2e/support/routes.ts`) |

### Gaps found

Each was filed as an issue and a "Gap" row in the record — none was silenced. All four have since
been fixed, and the record's rows name the test that holds each.

- **#3561** — Sessions and Pipeline lost their content at 320×256 (SC 1.4.10). Fixed in #3570.
- **#3562** — Roadmap inbox single-key shortcuts were page-wide (SC 2.1.4, Level A). Fixed in #3568.
- **#3563** — Undo was reachable only through a 6–8 s toast (SC 2.2.1, Level A). Fixed in #3567.
- **#3564** — the sidebar resizer had no single-pointer alternative to dragging (SC 2.5.7). Fixed in #3569.

### Known limits of this evidence

- **WebKit was not run locally** (as for G14); it runs in CI, where the job is advisory.
- **Forced colours is not testable in WebKit** — it has no such mode; those tests skip there.
- **The gates cover five routes on a seeded backend**, not every screen: an open session's
  transcript, dialogs and the drawer are not walked.
- **Emulation is not a device.** `forced-colors`, `prefers-reduced-motion` and a 320px viewport are
  what the engine is told, not what Windows, iOS or a zoomed browser does.

## G10 — Server-enforced read-only kiosk identity (#1408)

Server half shipped in #3536 (display scope, mint/exchange, `DISPLAY_ROUTE_ALLOW`, socket
refusal, payload minimization); web half in the PR that adds this table.

| Criterion | Status | Evidence |
|---|---|---|
| Mutations and WS control frames denied for kiosk credentials regardless of URL | Done | `server/tests/test_kiosk_display_scope.py`: route-table sweep over the real router (every non-allowlisted route → 403 `DISPLAY_SCOPE_FORBIDDEN`), `/ws`, `/ws/stt`, `/ws/vnc` → 1008. |
| Allowed feeds, expiry and revocation verified | Done | Same file: allowlisted reads 200; revoked or expired token → next request 401 and the session row revoked. |
| Client follows the server (FR-G10.8) | Done | `web/src/shell/kioskDisplayScope.test.tsx`: `scope: "display"` without `?kiosk=1` and `?kiosk=1` with full scope both render kiosk with no Fix and **no `WebSocket` constructed**; the "neither" control renders Fix and opens `/ws`. |
| Page reads paired with the allowlist (FR-G10.5) | Done | `PipelinePage.test.tsx` "kiosk page requests only the display allowlist" reads `DISPLAY_ROUTE_ALLOW` from `server/assistant/policy.py` itself — no copy. |
| Revocable, least-privilege identity a person can manage | Done | Settings › Display links (`DisplayLinksSection`): mint (link shown once), list label/created/expires/last used, Revoke via the existing route; absent for a display session. `/kiosk?token=` strips the token from the URL before posting it as a form body. |
| Sibling audit, existing source of truth | Done | One `/auth/me` query (`useAuthMe`, now also behind quick replies); one `/ws` switch (`setSessionSocketsAllowed`) instead of a check in each of the six socket-reaching hooks; the existing token list/revoke routes, not an alias. |

### Before / after (deliberate breakage)

Each guard was broken on purpose and the test run, then restored.

| Seeded gap | Before | After |
|---|---|---|
| A display whose URL lost `?kiosk=1` opened `/ws` before its scope was known (hold removed: `socketsAllowed = !kiosk.enabled`) | red: `expected [ '/ws' ] to deeply equal []` | green |
| A kiosk page read outside the allowlist (`/api/pipeline/snapshot` removed from `DISPLAY_ROUTE_ALLOW`) | red: `/api/pipeline/snapshot is not in DISPLAY_ROUTE_ALLOW` | green |
| Before #1408 at all: `?kiosk=1` was the only kiosk, the credential behind it the operator's full identity, and a fixable PR's **Fix** rendered on a wall whenever the caller passed `onFixPr` | — | `PrRow` refuses Fix when not interactive; the server 403s the mutation regardless |

### Not done here (and why)

- **Live smoke (AC-X.7)** — a display link on a non-operator device, a forced mutation from
  devtools, Revoke ending the display on its next poll — needs a deployed build; recorded on the
  issue after deploy.
- **Live smoke** also covers the two follow-ups below once deployed: a display link opened from a
  device the tailnet does not identify (#3543), and a wall's network log showing no off-allowlist
  polls (#3544).

### Follow-ups, closed

- **A device with no ambient identity can open `/kiosk`** (#3543). `GET /kiosk` is a small
  server-rendered exchange page (`server/api/kiosk.py`, CSP-hashed inline script, `no-store`,
  `no-referrer`) — not the SPA shell — and is the only path the auth middleware opens without an
  identity. After the exchange the display cookie admits the shell like any display request. The
  static bundle stays behind identity (no exposure-tier change for #1410).
- **A display shell polls only allowlisted routes** (#3544). `api.get` consults one gate
  (`web/src/api/displayGate.ts`) fed by the server's own list (`allowedReads` in `GET /api/auth/me`
  for a display session), so a blocked read never leaves the browser and a new hook is covered
  without an `enabled:` copy. Residual: the first paint races `/auth/me`, so each off-list query
  can still 403 once before the scope is known.

## G12 — Exposure policy and strong authentication (#1410)

Server, web and docs in one PR (plan PR-E/F/G folded together). Gate decisions taken at the plan's
recommended defaults, as G10 did: P2 (a) remove the anonymous LAN branch, P5 tailnet-only recovery,
Q6 ASVS L2 for `lan`/`public` and L1 for `tailnet`.

| Criterion | Status | Evidence |
|---|---|---|
| Fail-closed exposure policy (FR-G12.1/.2, AC-G12.1) | Done | `server/tests/test_exposure_policy.py`: every tier's satisfied config starts; 20 refusal cells each raise naming tier + rule + fix; `VIBERPIT_DEV=1` relaxes only loopback/tailnet (one warning) and never lan/public. The lifespan runs it (`test_security_hardening.py` Part E). |
| One loopback predicate (FR-G12.4, AC-G12.2) | Done | AST guard `test_no_loopback_literal_comparisons_outside_identity`, proven able to fail on the old `app.py` shape. The one other hit, `library/plugin_policy.py`'s SSRF refusal of the hostname `localhost`, is a DNS-name rule `host_is_loopback` (IP-only) cannot answer, so it stays. |
| No unidentified caller in any tier (FR-G12.3, AC-G12.3) | Done | `test_auth.py::test_unidentified_caller_is_401_in_every_tier` (with the deleted flag still in env); `allow_unauthenticated` and `OPEN_LAN_IDENTITY` gone; tests that used LAN-open to stand for an agent-class caller now assert as `lan@local` explicitly. |
| Real `authMode` (FR-G12.5) | Done | `/api/auth/me` reads `request.state.auth_method` (`tailscale`/`passkey`/`display`/`bearer`), set where identity is resolved. |
| Passkey ceremonies with a software authenticator (AC-G12.4) | Done | `server/tests/test_webauthn.py` with `_soft_authenticator.py` (ES256, `none` attestation) driving real py_webauthn verification: register as a tailnet identity → login with no ambient identity → `Secure; HttpOnly; SameSite=Strict` cookie → cookie-only `/me` = `passkey`. |
| Negative identity paths (AC-G12.5) | Done | Same file: enrol refused for unidentified (401), display scope, and a non-person local caller (403); replayed challenge 400; revoked credential 401; foreign-origin assertion 401 + audit; sign-count regression 401 + audit; tampered cookie 401. |
| Login rate limit (AC-G12.6) | Done | 429 + `Retry-After` after the burst; the limiter is `server/api/ratelimit.py`'s (asserted by identity); one `auth.passkey.fail` audit row per failure. |
| Idle/absolute expiry (AC-G12.7) | Done | Touch advances `last_seen_at`; idle + 1 s → 401; past the 24 h absolute → 401. |
| Revocation and tailnet recovery (AC-G12.8) | Done | Delete revokes the credential and its sessions; the same identity still signs in over Tailscale. |
| Off means absent (AC-G12.10) | Done | Flag off → all six routes 404, `/api/config.webauthnEnabled=false`, passkey sessions stop authenticating; `grep NotImplementedError server/auth/` empty. |
| Persistent secret in lan/public (AC-G12.9) | Done | `test_lan_and_public_require_persistent_secret`; tailnet keeps the one-shot warning. |
| Shell reachable for passkey sign-in (FR-G12.12) | Done | With passkeys on, a GET/HEAD the SPA mount answers loads without identity (exact route match: `/docs`, `/openapi.json`, every `/api` route stay 401). Without this a LAN device could not reach `/login`. |
| Web: `/login`, 401 → `/login`, Settings › Security (AC-G12.11) | Done | See the PR's web test list; e2e `web/e2e/passkey-login.spec.ts` uses a CDP virtual authenticator. |
| Passkeys in a real browser against the real edge (acceptance item 1) | Done (automated) | `web/e2e/real-server/passkey-lifecycle.spec.ts`, CI job `e2e-passkey-real-server`: Chromium's CDP virtual authenticator (CTAP2, resident key, UV) runs `navigator.credentials.create/get` through the app's own UI against the FastAPI edge (no API mocks, fresh SQLite per edge). Register in Settings › Security over the tailnet → copy the passkey to a device with no tailnet identity → bounced to `/login` → sign in (`authMode: passkey`) → revoke from the tailnet device: the other device's session dies at once and the passkey is refused → recovery: enrol a replacement over the tailnet, sign in with it; the old passkey stays refused. Negatives: another user's named login with this passkey, a captured assertion replayed (same ceremony 400, fresh ceremony 401, no cookie), an unidentified device trying to enrol (401). Proven able to fail: with revocation's session kill removed, the lifecycle test fails at the post-revoke `/me`. |
| Further negative identity cases (acceptance item 1) | Done | `test_webauthn.py`, real py_webauthn: wrong user (named login answered with another identity's passkey) 401 + `credential_identity_mismatch`; wrong RP ID 401; captured assertion replayed under a fresh ceremony 401; assertion without user verification 401; right credential id, wrong key 401; unknown credential 401; malformed assertion 401; forged registration (foreign origin, wrong RP ID, no UV) 400 with nothing stored; enrolment begun by one identity and completed by another 400; replayed registration ceremony 400; identity removed from the allowlist loses both its live session and its next login; full lost-device recovery cycle. Proven able to fail: dropping the identity-mismatch check, or the UV requirement, turns them red. |
| Proxy / untrusted-peer cases (acceptance item 1) | Done | `test_webauthn.py` runs the whole app with a LAN peer (`192.168.1.50`): a `Tailscale-User-Login` or `X-Tailscale-User-Login` header — alone or with `X-Forwarded-For: 127.0.0.1` / `X-Real-IP: 127.0.0.1` — is unidentified on `/api/auth/me`, `/api/sessions` and `register/begin` (401); that same LAN device signs in with a passkey, and a spoofed header for another identity changes neither `/me` nor whose credentials it lists; a revoked passkey's cookie is not revived by an ambient header. Unit-level peer trust stays in `test_auth_identity_peer_trust.py`. Proven able to fail: trusting every peer turns them red. |
| Ingress evidence (acceptance item 1) | Done (shipped config) | `server/tests/test_ingress_evidence.py` reads the deploy files as code: the edge unit binds loopback with `--no-proxy-headers` and satisfies the `tailnet` bind rule; the only shipped HTTP ingress (`viberpit-tailnet.nginx`) is TLS-only on a `*.ts.net` name, blanks both identity headers, overwrites `X-Forwarded-For`/`X-Real-IP` with `$remote_addr`, and proxies only to `127.0.0.1`; no shipped file sets `VIBERPIT_EXPOSURE=lan|public`. |
| App-wide security headers (FR-G12.13, ASVS V14.4) | Done — **fixed here** | Before: only `/kiosk` sent any; the API, its 401s and the SPA shell sent none, though the spec said `frame-ancestors 'none'` "ships now". `server/security_headers.py` adds `nosniff`, `frame-ancestors 'none'` + `X-Frame-Options: DENY` and `Referrer-Policy: same-origin` to every HTTP response; a route's own header wins (`/kiosk` keeps its stricter CSP and `no-referrer`). `server/tests/test_security_headers.py`. |
| One source of truth per auth concern (acceptance item 3) | Done | Guards in `test_webauthn.py`: only `server/auth/identity.py` reads the Tailscale identity headers; only `server/auth/webauthn.py` imports py_webauthn; only `web/src/api/webauthn.ts` calls `navigator.credentials`. The tests reuse `_soft_authenticator.py` (extended with `rp_id`/`user_verified` forging) rather than a second authenticator; nothing was replaced, so nothing is left to delete. |

### ASVS 4.0.3 applicability (FR-G12.13, Q6)

Target: Level 2 for `lan`/`public`, Level 1 for `tailnet`. Passkeys are the authenticator in
`lan`/`public`; in `tailnet` the authenticator is Tailscale (out of the app's scope — the app's
job is to trust only the peer allowed to assert it, V1.4 / V13.1).

| Control | Requirement (short) | L1 tailnet | L2 lan/public | Evidence |
|---|---|---|---|---|
| V2.2.1 | Anti-automation on authentication | Met | Met | `test_login_rate_limit_429_retry_after_uses_shared_limiter`; real-server e2e isolates edges because the limiter genuinely bites. |
| V2.2.2 / V2.2.3 | Weak authenticators; notify on credential change | n/a | Partial | No SMS/email factors. Enrol/revoke write audit rows; no out-of-band notification exists. |
| V2.5.6 / V2.5.7 | Secure recovery; re-proofing on factor loss | n/a | Met | Recovery is tailnet-only (P5): `test_lost_passkey_recovery_cycle`, e2e lifecycle. |
| V2.9.x (crypto verifier) / V2.8.x | Replay-resistant, approved algorithms, single-use challenge | n/a | Met | 32-byte single-use server challenges, ES256/py_webauthn; replay tests (same and fresh ceremony), sign-count regression, wrong RP ID, wrong key. |
| V3.2.1 | New session token on authentication | Met | Met | Each login mints a new `AppSession`; `test_register_then_login_round_trip…`. |
| V3.3.1 | Logout/revocation invalidates the session | Met | Met | Revocation kills its sessions (server test + e2e). |
| V3.3.2 | Periodic re-authentication | Met (L1: 30 days) | **Gap** | L2 asks for re-auth within 12 h or after 30 min idle. Passkey sessions: 24 h absolute (`SESSION_TTL`), idle `VIBERPIT_SESSION_IDLE_S` default 8 h. Owner decision — see below. |
| V3.4.1–V3.4.3 | Cookie `Secure`, `HttpOnly`, `SameSite` | Met | Met | `Secure; HttpOnly; SameSite=Strict` asserted; `lan`/`public` refuse `VIBERPIT_DEV_INSECURE_COOKIE`. |
| V3.5.x | Token-based sessions | Met | Met | Display/bearer tokens are scoped and server-side (G10); passkey cookie is a signed server-side session id. |
| V3.7.1 | Re-auth before sensitive operations | Met | Met | Enrolling from a passkey session needs a sign-in within 5 min: `test_passkey_session_enrols_only_right_after_sign_in`. |
| V13.2.x | RESTful API: CSRF / origin | Met | Met | `test_origin_guard.py` (cross-origin writes and WS upgrades refused). |
| V14.4.3 / V14.4.4 / V14.4.5 / V14.4.7 | CSP framing, `nosniff`, `Referrer-Policy`, anti-framing | Met | Met | `test_security_headers.py` (fixed in this change). A full app CSP is the follow-on the spec chose (Q5). |
| V14.4 HSTS | `Strict-Transport-Security` | n/a (tailnet TLS) | Attested | Sent by the ingress, not the loopback edge; `public` refuses to start without `VIBERPIT_INGRESS_HSTS=true`. Not probed: no public ingress exists. |

### Before / after (acceptance item 4)

Sanitized: every identity is synthetic (`owner@example.com`, `alice@example.test`), every key is
generated per test run, and the real-server e2e uses a throwaway SQLite file.

| | Before | After |
|---|---|---|
| Passkey server tests (`test_webauthn.py`) | 23 | 41 functions (46 cases) |
| Browser passkey tests | 2, API mocked | + 2 against the real edge, in CI (`e2e-passkey-real-server`) |
| Untrusted-peer tests through the whole app | 0 (unit-level only) | 6 |
| Shipped ingress config asserted | No | 6 tests |
| Security headers on API/SPA responses | None | Baseline on every response |

### Not done here (and why)

- **A real platform authenticator on the deployed edge (AC-X.7 live smoke).** The virtual
  authenticator speaks real CTAP2 to a real Chromium and the server verifies it for real, but it is
  not Touch ID / Windows Hello / an Android passkey / a hardware key, not cross-device (QR/hybrid)
  sign-in, not a synced-passkey provider, and the run uses the documented
  `VIBERPIT_RULES_TRUST_LOCAL_HOST` opt-in in place of the root-owned `tailscale serve` hop
  (`attested_front_end_hop` itself is covered server-side). One enrol → sign-in → revoke on a phone
  against the deployed edge closes this.
- **`public` is not turned on anywhere.** HSTS is attested by the operator, not probed; there is no
  public ingress to gather evidence from. The shipped (tailnet) ingress is now asserted as code.
- **ASVS V3.3.2 at L2.** Needs an owner decision on passkey session lifetime for `lan`/`public`
  (12 h absolute / 30 min idle), not a test.

## G13 — Field performance and bundle budget (#1411)

Closed. Shipped in #2319: Core Web Vitals collection, `GET /api/web-vitals/summary`, and the
CI-enforced `web/bundle-budget.json` (`npm run budget`). Not re-measured by this change.

## G14 — Cross-browser visual and accessibility regressions (#1412)

| Criterion | Status | Evidence |
|---|---|---|
| Populated, deterministic fixtures | Done | `web/e2e/fixtures/seed.ts`: seeded sessions/accounts/settings/plugins, frozen clock (`page.clock.setFixedTime`), reduced motion, silent WebSocket. No backend. |
| Chromium + Firefox + WebKit, mode/orientation coverage | Done; all three verified (CI every web PR + nightly; locally in the Playwright Docker image since #1412's close-out) | `web/playwright.config.ts` (3 projects); `shell-modes.spec.ts`: 4 modes (desktop 1440×900, tablet-landscape 1024×768, phone-portrait 390×844, phone-landscape 844×390) × 5 routes, plus the phone hand-off and desktop non-overlap flows. |
| Geometry and visual assertions | Done (geometry); pixel-diff deliberately not added | `web/e2e/support/geometry.ts`: overflow, min target (24px AA / 44px touch), in-viewport, non-overlap, silent text clipping. Pixel baselines are not committed: they would have to be generated on the CI runner image (fonts and rasterization differ per host and engine), and a baseline made elsewhere fails in CI for reasons that are not regressions. A per-cell screenshot is published instead. |
| Validated accessibility tooling | Done | `@axe-core/playwright` 4.14.1 in the engine under test. Validated, not assumed: `seeded-defects.spec.ts` shows it catches an unnamed button, an image with no alt, an unlabelled input, and low contrast written as `oklch()`, `color-mix()` and hex. |
| Analyzer limitations classified, no blanket suppression | Done | `web/e2e/support/a11y.ts` `ANALYZER_LIMITATIONS` (5 narrow entries) and `docs/product/ui-a11y-analyzer-limitations.md`. An unclassified violation **or** an unclassified "needs review" result fails the run. |
| Seed confirmed gaps as regressions; demonstrate failure under deliberate breakage | Done | See "Before / after" below — the original three gaps (local) and the two WebKit select gaps the nightly found (CI, red run linked). |
| Publish screenshots and traces | Done | `ci.yml` job `e2e-cross-browser` uploads `e2e-cross-browser-evidence`: per-cell PNG + `axe-results.json`, and the screenshot + `trace.zip` of any failure or retry. |
| Stable required gate + broader nightly | Nightly done; gate **eligible** for promotion; **promotion itself is the owner's** | `.github/workflows/e2e-nightly.yml` (all engines, whole suite). `e2e-cross-browser` is advisory until an owner/admin adds it to branch protection — the flake evidence below now supports doing so. |
| Flake budget < 1% | **Within budget, measured** | 8 nightly runs on the CI runner (2026-11-27 → 2026-12-04), gate specs only (`check-e2e-flake.mjs --strict --only=cross-browser/`): Chromium 0 / 611, Firefox 0 / 611, WebKit 1 / 569 (0.18%), 0 hard failures — every engine past the 300-run floor and under 1%. The one flake: WebKit `wcag-adaptations` › Settings focus walk, passed on retry, once. |

### Before / after (deliberate breakage)

The three product fixes below were reverted, the app rebuilt, and the gate run on Chromium and
Firefox; then re-applied. Retries off.

| Seeded gap (real, not synthetic) | Before the fix | After |
|---|---|---|
| Session-card **Quick replies** chevron 20px wide on a hover pointer (WCAG 2.2 SC 2.5.8, 24px) | red on both engines (geometry assertion + axe `target-size`) | green |
| **Settings › Plugins** / **› MCP** text dimmed with `opacity-*`: 3.2–4.3:1 vs 4.5:1 (SC 1.4.3) | red on both engines (axe `color-contrast`) | green |
| Phone dispatch bar **More options**: `aria-label` replaced its content, so the "non-default selected" hint was never announced (SC 2.5.3) | red on both engines (axe `label-content-name-mismatch`) | green |

Totals: **10 failing tests before** (the 3 gaps trip 5 tests, on each of 2 engines), **370 / 370
passing after** (2 engines × 5 repeats). The gates were also shown to fail on purely synthetic breakage
(`seeded-defects.spec.ts`: overflow, 10px target, off-screen control, overlapping regions, clipped
text, plus the axe cases) — with the expectation inverted so the suite stays green while proving
the check can bite.

### Before / after — the two WebKit select gaps (CI)

The broad nightly (whole suite, all engines) was red on WebKit **8 nights of 8** in
`move-session.spec.ts`: the Move-to-host dialog scrolled sideways at 1440 and 390 px. Probing it in
WebKit found the cause and a sibling, both in every native `<select>` and neither reachable by the
per-PR gate (no top-level route puts a hand-rolled select in the tab order, or a long value in one):

| Seeded gap (real) | Before (#3663 head 1, regressions only) | After (fix, one rule each in `index.css`) |
|---|---|---|
| WebKit lets a select's long **selected** text (an untrusted runner hostname) spill into its ancestors' scrollable overflow: the dialog was 483–560 px wide inside 446 / 356 (SC 1.4.10) | red on WebKit at both widths, all 3 attempts | green — `select { contain: paint }` |
| WebKit computes and paints no `box-shadow` on a native select, so the `focus-visible:ring-*` every hand-rolled select relies on drew nothing — 2 of 2 selects on Settings › Rules (SC 2.4.7; the #1416 checkbox/radio cause) | red on WebKit, all 3 attempts | green — the native-control outline rule now includes `select` |

Red CI run: [47345370348](https://github.com/steiner385/viberpit/actions/runs/47345370348/job/145083631119)
— 3 failed (exactly these, WebKit only, deterministic across retries), 261 passed; screenshots and
`trace.zip` in its `e2e-cross-browser-evidence` artifact. The green run is linked from #3663.
`move-session.spec.ts` now lives in `e2e/cross-browser/` (so it runs on Firefox and WebKit on every
web PR) and `native-controls.spec.ts` is new.

Rejected alternatives, measured in all three engines: `contain: layout` fixes the overflow but
drops the select's baseline (3–11 px off in a baseline-aligned row); `overflow: hidden` on the
select does nothing in WebKit; `overflow: hidden` on the wrapper clips the focus ring.

### Known limits of this evidence

- **WebKit locally runs in Docker only.** This host (Ubuntu 26.04) cannot run Playwright's own
  WebKit build (GStreamer 1.28 dropped a library it links against); the
  `mcr.microsoft.com/playwright:v1.61.0-noble` image runs it. The first G14 evidence predates that
  and covered two engines; CI and the nightly have covered all three since.
- **Remaining broad-nightly reds are engine capability, not product defects:** `milestones-print`
  (`page.pdf` is Chromium-only), `d21-followups` (Firefox/WebKit reject the clipboard permission
  names), and three Firefox 44px checks that time out under `isMobile: true`, which Playwright does not
  support in Firefox. None is in the gate subset, and `--only=cross-browser/` keeps them out of its verdict.
- **Chromium and Firefox here are not the CI runner.** Fonts and rasterization differ; the
  assertions use 1px tolerances and token-driven checks rather than pixel equality for that reason.

### Sibling audit (what this change did *not* fix)

Found while doing the above; each is a follow-up, none is silently ignored.

- **26 files / 65 uses** still use bare `opacity-50/60/70` (some on non-text) — tracked in #3665. The gate
  only reaches the routes it scans; the pattern that failed contrast in Plugins/MCP can recur
  wherever it is on text. Route the text cases through `text-ink-muted`.
- **L4** (usage badge `aria-label` on a role-less `<span>`) is a real, accepted, tracked
  deviation — see the limitations doc.
- **34 of 36** top-level e2e specs each define their own `/api/**` interception. New specs use
  `fixtures/seed.ts`; migrating the old ones is a separate, mechanical change.
- ~~**`ui/Switch` is the shared switch**, yet `PluginsSection` and `McpServerList` each roll their
  own~~ — both moved onto `ui/Switch` in #1412's close-out; the session MCP switch was 16×28 px, under
  the SC 2.5.8 24 px target. No hand-rolled `role="switch"` remains.
- **Native selects**: 12 hand-rolled vs `ui/Select`. Both select gaps above are fixed by element
  rules in `index.css`, so they cover both kinds; consolidating the markup is a separate change.

### Not done here (and why)

- **Promoting the gate to a required check** — the per-engine flake evidence above now supports it;
  what remains is an owner/admin change to branch protection (add `e2e-cross-browser` to the
  required contexts). An agent does not edit branch protection.
- **Pixel-diff baselines** — see the table; revisit once a baseline can be generated on the CI
  image (a `workflow_dispatch` that regenerates and commits them).

## G15 — Usability baseline (#1413)

Not started. Human-subjects research; out of scope for an agent (E5 spec §6).

## G16 — Shared page and token adoption (#1414)

Not recorded here. The E5 plan (§WS-4) records that the audit's four `dark:` hits were false
positives and that the work is substantially met by #993 and finish-line row 7.

## G17 — Maintenance cost and delivery stability (#1415)

Not started. The cost half is blocked on an owner-supplied loaded hourly rate (E5 spec §7 P6).
