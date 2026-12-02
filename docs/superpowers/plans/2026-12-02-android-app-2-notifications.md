# ViberPit for Android — Plan 2: Actionable notifications (UnifiedPush)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a session needs the operator (a permission card, a hand-back, a decision, a CI break), the phone shows a notification that can be acted on in place: Approve or Deny a permission card, or Reply to a hand-back. The web app's push notifications gain the same structured payload and the same Approve/Deny buttons, so the two stay at parity.

**Architecture:** The server's existing Web Push sender (`server/sessions/push.py:_webpush_sink`, VAPID-signed RFC 8291) already produces what a UnifiedPush endpoint accepts. Plan 2 therefore changes the payload (adding structured fields), adds a `permission_needed` event class, and ties subscriptions to device tokens. The Android app registers a UnifiedPush endpoint through the existing `POST /api/push/subscribe`, using its device token. It renders notifications natively, with channels and actions. Every action calls an endpoint the SPA already calls, through `DeviceAuth`.

**Tech Stack:** Python/FastAPI, SQLAlchemy + an alembic revision, the web service worker (`web/public/sw.js`), Kotlin, the UnifiedPush Android connector library (`org.unifiedpush.android:connector`, with the version pinned in Task 4 after checking it), NotificationCompat (MessagingStyle, RemoteInput), JUnit4 + Robolectric.

**Spec:** `docs/superpowers/specs/2026-12-02-android-app-design.md` (§4 Notifications, "Calls made" 2 and 3, Spike findings). Plan 1 (merged in #3609) built the device token, the bridge and `DeviceAuth`.

**Plan 2 of 4.** Plan 3 is the voice loop. It owns the foreground service, so it also owns the **live progress notification** from spec §4, which is moved out of this plan. Plan 4 is the share target and widget.

## Global Constraints

- Native code calls only endpoints the SPA also calls. Each new `DEVICE_ROUTE_ALLOW` row is an SPA endpoint and gets a test.
- One notifier. Every push, permission cards included, goes through `notify_event` and the notification rules (#602). There is no second send path.
- The payload is a superset, so the web service worker ignores any key it doesn't use. Existing keys `title`, `body`, `url` and `tag` keep their meaning.
- The payload carries no secrets and no full tool input. Body text is a bounded summary, at most 140 characters.
- The bridge contract stays `version: 1`. Plan 2 adds the `"notifications"` value to `capabilities()` and changes no method.
- The `nativeApp` block gains `"push": {"webpush": bool, "actions": true}`. `webpush` is true iff `VAPID_PRIVATE_KEY` is set. The block is omitted for display (kiosk) scope (Plan 1 deferred minor).
- New settings take the `VIBERPIT_` prefix. New columns are nullable, with an alembic revision chained off `0122_session_adopted_from`.
- Run the four-step server gate, the full web gate (including `npm run budget`) and the Android gate before the PR.

## Review Focus

1. **A card answered elsewhere** (in the web app, or on a second device) **before the phone's Approve lands**: the server answers "already resolved", the notification updates to "Already answered", and nothing is approved twice. → Tasks 1 and 6.
2. **A permission resolved while its notification is still showing**: a `clear` push with the same `tag` removes it on Android and on web. → Tasks 1, 3 and 5.
3. **Approve on a dangerous tool from a locked phone**: the phone requires an unlock first (`setAuthenticationRequired(true)` on API 31+; on API 28–30 the action opens the app). Deny never requires an unlock. → Task 5.
4. **No UnifiedPush distributor installed**, or the server has no VAPID key: the app says which one, links to ntfy on the Play Store for the first case, and falls back to in-app only. It never fails silently. → Task 4.
5. **A revoked device token**: its push subscription is deleted server-side, so a lost phone stops getting cards. The phone clears its local registration on the next 401. → Tasks 2 and 4.

---

### Task 1: Structured payload + `permission_needed` event

**Files:**
- Modify: `server/sessions/push.py` (`notify_event`, `_push_payload`, `notify`, `_webpush_sink`)
- Modify: `server/sessions/notify_rules.py:35` (`EVENT_CLASSES` gains `permission_needed`)
- Modify: the permission-pend path (`server/sessions/permissions.py:_pend`, or the orchestrator method that broadcasts `permissionRequest` at `server/sessions/events.py:291`; use whichever already has `session_id` and the orchestrator in scope) and `PermissionRegistry.resolve` (`permissions.py:413`)
- Modify: the existing `notify_event` call sites for `needs_input`, `decision_needed`, `session_ended` and `pr_broke` (`server/sessions/orchestrator.py` ~11273, ~18476, ~11296, ~20161, ~20784), so they pass the new structured fields
- Test: `server/tests/test_push_structured_payload.py`

**Interfaces:**
- `notify_event(…, *, kind_fields: dict | None = None)`. The structured keys are merged into the push payload. The final payload keys are `title`, `body`, `url`, `tag`, `kind` (= event_class, or `"clear"`), `sessionId`, and per kind:
  - `permission_needed`: `permId`, `tool`, `dangerous`, where `dangerous` = `tool in PermissionRegistry.DANGEROUS`, read from that constant (spec Call 3; no second classifier).
  - `decision_needed`: `proposalId`.
  - `needs_input`: `handBack` (bool).
- `tag` is deterministic, so a later push can replace or clear it: `perm:<permId>`, `session:<sessionId>:needs`, `decision:<proposalId>`, `pr:<sessionId>`.
- `async def notify_cleared(tag: str) -> None` sends `{"kind": "clear", "tag": tag}` to subscriptions, bypassing rules: a clear is never noise.
- `permission_needed` uses `fanout_when_unconfigured=True`, the same as `needs_input`.

- [ ] **Step 1: Write the failing tests:**
  - `test_permission_card_pushes_structured_payload`: pend a `Bash` permission and assert `_webpush_sink` receives `kind == "permission_needed"`, `permId`, `sessionId`, `tool == "Bash"`, `dangerous is True`, `tag == f"perm:{permId}"`, and `len(body) <= 140`.
  - `test_read_only_tool_card_is_not_dangerous`.
  - `test_resolving_a_permission_sends_clear` with the same tag.
  - `test_permission_needed_respects_rules_ignore`: a rule with `ignore` for `permission_needed` sends no push.
  - `test_needs_input_payload_has_session_and_tag`.
  - `test_decision_needed_payload_has_proposal_id`.
  - `test_payload_has_no_tool_input`: a card whose input contains a long secret-looking string; assert the string is absent from every payload value.
- [ ] **Step 2:** Run `pytest server/tests/test_push_structured_payload.py -v`. Expect FAIL.
- [ ] **Step 3:** Implement. The resolve-path clear must not run inside the permission future's resolution (fire it as a task the way existing notify calls do), and it must never raise into `resolve`.
- [ ] **Step 4:** Run the new tests plus `pytest server/tests -k "push or notify" -n 4`. Expect PASS. Then ruff and mypy.
- [ ] **Step 5:** Commit: `feat(push): structured payload and permission_needed notifications`.

---

### Task 2: Subscriptions belong to a device

**Files:**
- Modify: `server/db/models.py:533` (`PushSubscription` gains nullable `device_token_id: str | None`)
- Create: `server/db/migrations/versions/0123_push_subscription_device_token.py` (check the newest revision first; renumber if master has moved)
- Modify: `server/sessions/push_store.py`, `server/api/push.py`, `server/assistant/api.py` (`revoke_token`), `server/assistant/policy.py` (`DEVICE_ROUTE_ALLOW`), `server/api/config.py` (`nativeApp.push`; omit `nativeApp` for display scope)
- Test: `server/tests/test_push_device_subscriptions.py`

**Interfaces:**
- `POST /api/push/subscribe`: when the caller is a device token (`request.state.via == "android-device"`), the row records `device_token_id` = the token id. The token id must be readable from request state, so set `request.state.device_token_id` in the middleware's device branch.
- `DELETE /api/push/subscribe?endpoint=` deletes only a row whose `identity` matches the caller. This fixes a pre-existing hole: today any identity can delete any endpoint.
- `revoke_token` deletes every subscription with that `device_token_id` in the same transaction, and the audit detail gains `subscriptionsDeleted`.
- `DEVICE_ROUTE_ALLOW` gains `("GET", r"/api/push/config")`, `("POST", r"/api/push/subscribe")` and `("DELETE", r"/api/push/subscribe")`.
- `GET /api/config` → `nativeApp.push = {"webpush": bool(VAPID_PRIVATE_KEY), "actions": True}`.

- [ ] **Step 1: Tests:**
  - `test_device_subscribe_records_token_id`
  - `test_browser_subscribe_has_no_token_id`
  - `test_revoking_device_token_deletes_its_subscriptions`: the other device's rows survive.
  - `test_delete_subscription_requires_same_identity`
  - `test_device_token_can_reach_push_routes`
  - `test_native_app_push_block`: `webpush` follows the VAPID key.
  - `test_native_app_absent_for_display_scope`
  - Add the new table column to the Postgres lists if `test_postgres_compat` / `test_schema_reconcile_coverage` require it (they require it only for NOT NULL; this column is nullable, so confirm and say so).
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the tests above plus `-k "push or device_token or display"`, then ruff and mypy.
- [ ] **Step 5:** Invoke `security-self-review` on the diff (revocation, cross-identity delete). Commit: `feat(push): tie subscriptions to device tokens; revoke stops delivery`.

---

### Task 3: Web parity — actions and clear in the service worker

**Files:**
- Modify: `web/public/sw.js`
- Modify: `web/src/features/settings/sections/NotificationsToggle.tsx` (when the Android bridge reports the `"notifications"` capability, show **"Notifications are managed by the Android app."** instead of the Web Push toggle)
- Test: `web/src/__tests__/sw.test.ts` (load `sw.js` into a fake `self` with stubbed `registration.showNotification`, `getNotifications`, `clients` and `fetch`), plus the `NotificationsToggle.test.tsx` case

**Interfaces:**
- `push` handler:
  - `kind == "clear"`: close every notification with that `tag`, and show nothing.
  - `kind == "permission_needed"`: show actions `[{action:"allow", title:"Approve"}, {action:"deny", title:"Deny"}]` and `requireInteraction: true`, with `data` carrying `sessionId` and `permId`.
  - Anything else: unchanged.
- `notificationclick`:
  - `allow` or `deny`: `fetch('/api/sessions/{sessionId}/permissions/{permId}', {method:'POST', credentials:'same-origin', headers JSON, body {decision}})`. On a non-2xx response, show a follow-up notification **"Couldn't answer — open ViberPit"** linking to the session.
  - No action: today's navigate/focus behaviour.

- [ ] **Step 1: Tests:**
  - clear closes only the matching tag;
  - `permission_needed` shows two actions;
  - `allow` POSTs `{decision:"allow"}` to the right path;
  - a 409/404 shows the follow-up;
  - a legacy `{title, body, url}` payload renders exactly as before.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the full web gate. Grep `web/e2e` for any string you change.
- [ ] **Step 5:** Commit: `feat(web): actionable and clearable push notifications`.

---

### Task 4: Android — UnifiedPush registration

**Files:**
- Modify: `android/gradle/libs.versions.toml`, `android/app/build.gradle.kts`, `android/app/src/main/AndroidManifest.xml`
- Create: `android/app/src/main/java/com/viberpit/android/push/PushRegistrar.kt`, `push/PushService.kt` (the connector's push service or receiver), `push/PushState.kt`, `ui/PushStatusBanner.kt` (or a WebView-hosted equivalent, which is the builder's pick)
- Modify: `bridge/NativeBridge.kt` (`capabilities()` adds `"notifications"` when registration is active), `server/ServerStore.kt` (removing a server unregisters)
- Test: `push/PushRegistrarTest.kt`, `push/PushStateTest.kt`

**Interfaces:**
- Pin the newest stable `org.unifiedpush.android:connector` that supports Web Push encryption keys (RFC 8291) and VAPID. **Verify from its published docs/changelog, not memory** (constitution III), and record the version and the API used in the report.
- `PushRegistrar.register(origin)`:
  - requires `nativeApp.push.webpush` and a device token;
  - gets the VAPID public key from `GET /api/push/config`;
  - registers with the user's distributor;
  - on a new endpoint, calls `POST /api/push/subscribe {endpoint, keys:{p256dh, auth}}` via `DeviceAuth`.
- `unregister(origin)` reverses it and calls `DELETE /api/push/subscribe?endpoint=`.
- A 401 from either call → `DeviceAuth.onUnauthorized`, and `PushState` becomes `NeedsSignIn`.
- `PushState` is a sealed type: `Active`, `NoDistributor`, `ServerHasNoPush`, `NeedsSignIn`, `Error(message)`. The banner copy, verbatim:
  - `NoDistributor`: **"To get notifications, install a UnifiedPush app such as ntfy, then come back."**, with a button **"Get ntfy"** (Play Store intent).
  - `ServerHasNoPush`: **"This server hasn't enabled push notifications (VAPID key not set)."**
- The Android 13+ `POST_NOTIFICATIONS` runtime permission is requested once, the first time registration succeeds.

- [ ] **Step 1: Tests (fake connector and DeviceAuth, MockWebServer):**
  - registration posts the subscribe body;
  - no distributor → `NoDistributor` and no server call;
  - a server without VAPID → `ServerHasNoPush`;
  - a 401 → `NeedsSignIn` and the token cleared;
  - removing a server unregisters and DELETEs.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the Android gate, then the web contract test (the capabilities value changed).
- [ ] **Step 5:** Commit: `feat(android): UnifiedPush registration via device token`.

---

### Task 5: Android — rendering, channels, actions

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/push/NotificationRenderer.kt`, `push/Channels.kt`, `push/ActionReceiver.kt`, `push/PushPayload.kt`
- Modify: `web/WebHostActivity.kt` (open a deep-link path from a notification tap: an intent extra `path`, validated same-origin with `NavigationPolicy`, then loaded)
- Test: `push/PushPayloadTest.kt`, `push/NotificationRendererTest.kt` (Robolectric), `push/ActionReceiverTest.kt`

**Interfaces:**
- `PushPayload.parse(json: String): PushPayload?` is tolerant: unknown kinds render as a generic notification, malformed input returns null.
- **Channels**, one per kind. The ids are stable and part of the user's settings, so they never change:
  - `permission`: "Permission requests", high importance
  - `needs_you`: "Needs you", high
  - `decision`: "Decisions", default
  - `done`: "Finished sessions", low
  - `ci`: "CI and PRs", default
  - `other`: "Other", low
- **Rendering:**
  - Notification id = hash of `tag`, so updates replace and `clear` cancels.
  - Notifications group per `sessionId`.
  - `needs_you` uses `MessagingStyle`, so it works in Android Auto.
- **Actions:**
  - `permission_needed`: Approve and Deny. Approve uses `setAuthenticationRequired(true)` when `dangerous` on API 31+; on API 28–30, a dangerous Approve opens the app at the session instead of acting.
  - `needs_input` with `handBack`: Reply, using RemoteInput to `POST /prompt {text}`.
  - Decisions: tap only.
- **`ActionReceiver`** runs through `goAsync()` with an 8 s cap and calls the SPA endpoints via `DeviceAuth`. Outcomes:
  - 2xx → the notification updates to "Approved", "Denied" or "Sent", then auto-cancels after 4 s.
  - 409 or 404 → **"Already answered"**.
  - 401 → **"Sign in to ViberPit to answer"**, tapping opens the app.
  - Network error → **"Couldn't reach the server — tap to open"**.
- Tapping any notification opens `WebHostActivity` with `path = payload.url`.

- [ ] **Step 1: Tests:**
  - parse round-trips each kind, with legacy and malformed input;
  - the renderer picks the right channel, actions and auth flag;
  - `clear` cancels by tag;
  - the receiver maps each HTTP outcome to the copy above;
  - the deep-link path is rejected when cross-origin.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the Android gate.
- [ ] **Step 5:** Commit: `feat(android): channels and Approve/Deny/Reply notification actions`.

---

### Task 6: End-to-end check + docs

**Files:**
- Modify: `android/README.md`, `docs/product/features/web-dashboard-mobile.md`, and the spec's §4 (mark what shipped and note live progress moved to Plan 3)
- Test: `server/tests/test_push_device_roundtrip.py` (encrypt a structured payload with `pywebpush` against a locally generated p256dh/auth keypair, decrypt it with the same primitives the connector uses, and assert the fields round-trip: this proves the server side of the UnifiedPush path without a phone)

- [ ] **Step 1:** Write the roundtrip test and run it. Expect PASS.
- [ ] **Step 2: Manual emulator check.** Use your own AVD with a local ntfy server and the ntfy Android app. If you can't obtain the ntfy APK or binary offline, record it as **not measured, with the reason**, and rely on Step 1. Check:
  1. Subscribe.
  2. Trigger a permission card on a dev edge; the notification shows with Approve and Deny.
  3. Approve; the session continues.
  4. Answer the next card in the web UI; the phone notification clears.
  5. Revoke the device in Settings; no more pushes arrive.
  Share one screenshot of the notification shade with `share_artifact`.
- [ ] **Step 3:** Update the docs. Commit: `docs(android): notifications shipped; roundtrip test`.

---

## After this plan

Open the PR per core.md (ready, `--squash --auto` once CI, including `android`, is green). Then write Plan 3 (voice loop, foreground service, live progress notification) against the shipped code.
