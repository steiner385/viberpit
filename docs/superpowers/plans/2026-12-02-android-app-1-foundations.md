# ViberPit for Android — Plan 1: Foundations (shell, bridge, device token)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An installable Android app that connects to a chosen self-hosted ViberPit server, shows that server's full web UI (100% parity by construction), and holds a revocable per-device token for later background features.

**Architecture:** A single-activity Kotlin app hosts the server's own SPA in a WebView. A versioned JS bridge (`window.ViberPitAndroid`) is the only web↔native seam; its contract is one JSON file read by both the vitest and the JVM test suites. The device token is a `ccas2:` user token with a new `device` scope, confined by a closed route allowlist exactly like the kiosk `display` scope.

**Tech Stack:** Python/FastAPI (server), React/TS + vitest (web), Kotlin 2.x, Gradle (Kotlin DSL), Jetpack Compose (server picker only), AndroidX WebKit, AndroidX Browser (Custom Tabs), DataStore, Android Keystore, JUnit4 + Robolectric.

**Spec:** `docs/superpowers/specs/2026-12-02-android-app-design.md`

**This is plan 1 of 4.** Plans 2 (UnifiedPush notifications), 3 (voice loop) and 4 (share target + widget) are written after this one lands, against what it actually shipped. Each adds its own `device`-scope route rows and bridge capabilities.

## Global Constraints

- Android package id: `app.viberpit.android` (permanent once on the Play Store — owner confirms before Task 6 merges).
- `minSdk 28`, `targetSdk 36`, `compileSdk 36`; JDK 17. Local SDK: `~/Android/Sdk` (platforms 34–36, emulator image `android-36;google_apis`).
- Bridge protocol version: `1`. The JS global is `window.ViberPitAndroid`.
- Native code may only call endpoints the web app also calls (spec §7). Every `device`-scope route is one the SPA already uses.
- New settings take the `VIBERPIT_` prefix (brand ratchet).
- No new sign-in method: a device token is minted only by an already-authenticated browser session, never by another bearer token (spec §3).
- Server suite runs per `.agents/instructions/core.md` § Dev/testing (all four `lint-and-test` steps; `env -u` both env prefixes).
- Completion workflow per core.md: branch off `origin/master`, PR ready + `--squash --auto`.

## Review Focus

1. **Server URL typed loosely** (`viberpit.example.ts.net`, trailing slash, a path, `http://` to a public host): normalized to an origin; cleartext refused except to a Tailscale CGNAT address (`100.64.0.0/10`) or, in debug builds, `10.0.2.2`. → Task 6 tests.
2. **URL that answers but is not ViberPit** (a router page returning HTML 200, a 401 login wall): the picker says which, and never saves it. → Task 6 tests.
3. **Links leaving the server's origin** (GitHub PR links, `target=_blank`, OAuth pages): open in a Custom Tab, never inside the WebView where the bridge is exposed. → Task 7 tests.
4. **A revoked or expired device token**: the server answers 401; native clears the stored token and the next WebView load re-runs the handshake — no crash loop, no silent 401 spam. → Task 8 tests.
5. **An older server without `nativeApp` in `/api/config`**: the app runs web-only and shows one banner naming the needed server capability; the bridge never offers a token handshake. → Tasks 5 & 8 tests.

---

### Task 1: Real-device / emulator spike (throwaway, findings only)

Verifies the design's unproven assumptions before code depends on them (constitution III). No production code; output is a findings section appended to the spec.

**Files:**
- Modify: `docs/superpowers/specs/2026-12-02-android-app-design.md` (append `## Spike findings (2026-12-xx)`)
- Scratch (not committed): `/tmp/android-spike/`

- [ ] **Step 1:** In `/tmp/android-spike/`, build a minimal WebView app (`android-36` emulator) loading a local dev edge at `http://10.0.2.2:<port>` (`VIBERPIT_DEV=1`, loopback tier). Record: does the SPA load and its WebSocket connect; does `CookieManager.getCookie(origin)` return the session cookie the SPA set.
- [ ] **Step 2:** Enable WebView WebAuthn (`WebSettingsCompat.setWebAuthenticationSupport(..., WEB_AUTHENTICATION_SUPPORT_FOR_APP)` where `WebViewFeature.WEB_AUTHENTICATION` is supported) against a passkey-enabled dev edge. Record: the WebView/WebKit version needed, the `clientDataJSON.origin` the server receives (web origin vs `android:apk-key-hash:…`), and whether `server/auth/webauthn.py:expected_origins()` accepts it.
- [ ] **Step 3:** Record whether a self-signed HTTPS dev edge loads (expected: no) and whether a `*.ts.net` HTTPS URL loads with the emulator on a tailnet if available (skip if not; say so).
- [ ] **Step 4:** Append the findings, each as a measured fact or "not measured — why", and state which spec "Calls made" item each confirms or overturns. If WebAuthn origin needs a server change, add it as a numbered item for Plan 2's author; do not change auth code in this plan.
- [ ] **Step 5:** Commit the spec change only: `docs(android): spike findings`.

---

### Task 2: `nativeApp` capability block in `/api/config`

**Files:**
- Modify: `server/api/config.py:99` (`get_config`)
- Modify: `server/config.py` (one new setting)
- Test: `server/tests/test_config_native_app.py`

**Interfaces:**
- Produces: `GET /api/config` → adds `"nativeApp": {"apiLevel": 1, "deviceTokens": bool}`. `apiLevel` is the highest bridge protocol version the server's SPA speaks. Later plans add keys to this object (e.g. `"push": "unifiedpush"`), never a sibling top-level key.
- Produces: setting `device_tokens_enabled: bool` (`VIBERPIT_DEVICE_TOKENS_ENABLED`, default `True`), in both the pydantic and dataclass settings blocks beside `assistant_external_tokens`.

- [ ] **Step 1: Write the failing tests**

```python
def test_config_advertises_native_app_level(client):
    body = client.get("/api/config").json()
    assert body["nativeApp"] == {"apiLevel": 1, "deviceTokens": True}

def test_config_device_tokens_flag_off(client, monkeypatch):
    monkeypatch.setenv("VIBERPIT_DEVICE_TOKENS_ENABLED", "false")
    # rebuild settings the way sibling config tests do
    assert client.get("/api/config").json()["nativeApp"]["deviceTokens"] is False
```

- [ ] **Step 2:** Run `pytest server/tests/test_config_native_app.py -v` — expect FAIL (`KeyError: 'nativeApp'`).
- [ ] **Step 3:** Add the setting and the block. Define `NATIVE_APP_API_LEVEL = 1` once in `server/api/config.py`; Task 5's web constant must equal it (Task 5's contract test checks it).
- [ ] **Step 4:** Run the tests — expect PASS. Run `ruff check server/` and `mypy server/ --ignore-missing-imports`.
- [ ] **Step 5:** Commit: `feat(android): advertise nativeApp capabilities in /api/config`.

---

### Task 3: `device`-scope tokens (mint, confine, revoke)

Reuses the `ccas2:` machinery (`server/assistant/token.py`, `AssistantToken`, `_dispatch_user_token`) — no new token type, table or validator.

**Files:**
- Modify: `server/assistant/api.py:269` (`create_token` accepts scope `"device"`)
- Modify: `server/assistant/policy.py` (add `DEVICE_ROUTE_ALLOW`, `device_route_allowed()`)
- Modify: `server/auth/middleware.py:365` (`_dispatch_user_token` branches on `claims.scope == "device"`)
- Modify: `server/db/models.py` (comment on `AssistantToken.scope` lists `"device"`)
- Test: `server/tests/test_device_tokens.py`

**Interfaces:**
- Consumes: `device_tokens_enabled` (Task 2).
- Produces: `POST /api/assistant/tokens` with `{"scope": "device", "label": "<device name>", "ttlDays": n}` → existing response shape incl. `token`, `id`. List/revoke via the existing `GET`/`DELETE /api/assistant/tokens[/{id}]`.
- Produces: `DEVICE_ROUTE_ALLOW` — exactly these rows in Plan 1:
  `POST /api/sessions/{id}/permissions/{perm_id}`, `POST /api/sessions/{id}/permissions/{perm_id}/always`, `POST /api/sessions/{id}/prompt`, `GET /api/config`, `GET /api/auth/me`. (Plan 2 adds the push-subscribe rows when it uses them.) A separate tuple, disjoint from `ASSISTANT_ROUTE_ALLOW` and `DISPLAY_ROUTE_ALLOW` by construction (a separate tuple, as `DISPLAY_ROUTE_ALLOW` is).
- Produces: `request.state.via = "android-device"` for device-token requests (audit channel).

- [ ] **Step 1: Write the failing tests** (`test_device_tokens.py`), using the existing assistant-token test fixtures:
  - `test_browser_can_mint_device_token` — 201, `scope == "device"`, token starts `ccas2:`.
  - `test_bearer_token_cannot_mint_device_token` — minting with an existing `ccas2:` act token → 403 `ASSISTANT_RECURSION` (or route-forbidden).
  - `test_device_token_reaches_allowlisted_route` — `POST /api/sessions/{id}/prompt` with the device token is not 401/403 (session-not-found 404 is acceptable).
  - `test_device_token_refused_outside_allowlist` — `GET /api/accounts` and `POST /api/assistant/tokens` → 403 `DEVICE_ROUTE_FORBIDDEN`.
  - `test_device_token_works_with_external_tokens_off` — `VIBERPIT_ASSISTANT_EXTERNAL_TOKENS=false`, device token still accepted.
  - `test_device_token_refused_when_device_tokens_disabled` — `VIBERPIT_DEVICE_TOKENS_ENABLED=false` → 401; minting → 422/403.
  - `test_revoked_device_token_is_401`.
  - `test_device_token_requests_audit_via_android_device`.
  - `test_every_device_row_matches_a_real_route` — each `DEVICE_ROUTE_ALLOW` row's method+pattern matches at least one route in `create_app().routes` (catches a typo'd or stale row).
- [ ] **Step 2:** Run `pytest server/tests/test_device_tokens.py -v` — expect FAIL.
- [ ] **Step 3:** Implement. In `_dispatch_user_token`, resolve claims first; if `claims.scope == "device"`, check `device_tokens_enabled` (not `assistant_external_tokens`) and `device_route_allowed()`; otherwise keep today's path unchanged. Device tokens must never pass `route_allowed()` and vice versa. Also refuse `scope == "device"` on the WebSocket bearer path (`middleware.py:~745`) — Plan 1 has no device WebSocket use.
- [ ] **Step 4:** Run the new tests plus `pytest server/tests -k "assistant_token or display or middleware" -n 4` — expect PASS. Run ruff + mypy.
- [ ] **Step 5:** Invoke the `security-self-review` skill on the diff (new credential scope, constitution IV). Fix anything it finds, with a test.
- [ ] **Step 6:** Commit: `feat(android): device-scoped ccas2 tokens with a closed route allowlist`.

---

### Task 4: `/.well-known/assetlinks.json`

**Files:**
- Create: `server/api/well_known.py`
- Modify: `server/app.py` (include router), `server/auth/middleware.py:56` (`_EXEMPT_PATHS` gains `/.well-known/assetlinks.json`), `server/config.py`
- Test: `server/tests/test_assetlinks.py`

**Interfaces:**
- Produces: setting `android_cert_sha256: list[str]` (`VIBERPIT_ANDROID_CERT_SHA256`, comma-separated, default = the Play App Signing fingerprint constant `ANDROID_RELEASE_CERT_SHA256` in `server/api/well_known.py`; the constant is a placeholder `""` until the owner enrols, and an empty list yields `[]`).
- Produces: `GET /.well-known/assetlinks.json` → `[{"relation": ["delegate_permission/common.get_login_creds", "delegate_permission/common.handle_all_urls"], "target": {"namespace": "android_app", "package_name": "app.viberpit.android", "sha256_cert_fingerprints": [...]}}]`, `Content-Type: application/json`, no auth. Empty fingerprint list → `[]`.

- [ ] **Step 1: Tests:** `test_assetlinks_unauthenticated_200`, `test_assetlinks_lists_configured_fingerprints` (two comma-separated values, whitespace trimmed, uppercased colon form preserved), `test_assetlinks_empty_when_unconfigured` (`[]`), `test_assetlinks_not_shadowed_by_spa` (with a built `web/dist` present the route still returns JSON — see memory "web/dist breaks server traversal tests" for the fixture pattern).
- [ ] **Step 2:** Run — expect FAIL.
- [ ] **Step 3:** Implement; the router is registered before the SPA catch-all.
- [ ] **Step 4:** Run — expect PASS; ruff + mypy.
- [ ] **Step 5:** Commit: `feat(android): serve assetlinks.json for app passkeys`.

---

### Task 5: Web side of the bridge + contract file

**Files:**
- Create: `android/bridge-contract.json`
- Create: `web/src/native/bridge.ts`, `web/src/native/useDeviceTokenHandshake.ts`, `web/src/native/NativeAppBanner.tsx`
- Create: `web/src/native/bridge.test.ts`, `web/src/native/useDeviceTokenHandshake.test.tsx`, `web/src/native/contract.test.ts`
- Modify: the app shell root (`web/src/shell/AppShell.tsx`) to mount the handshake hook and banner once.

**Interfaces:**
- `android/bridge-contract.json` (single source for both sides):
  ```json
  {"version": 1,
   "nativeMethods": {"bridgeVersion": [], "capabilities": [], "storeDeviceToken": ["tokenId", "token"], "hasDeviceToken": []},
   "webMethods": {"navigate": ["path"]}}
  ```
  Native methods are `@JavascriptInterface` methods returning strings (JSON for `capabilities`). `webMethods` are functions the web registers on `window.ViberPitWeb`.
- `bridge.ts` exports:
  - `getNativeBridge(): NativeBridge | null` — `null` unless `window.ViberPitAndroid` exists **and** its `bridgeVersion()` ≥ 1.
  - `negotiatedLevel(serverApiLevel: number, shellVersion: number): number` — `min` of the two.
  - `WEB_BRIDGE_VERSION = 1` (must equal `NATIVE_APP_API_LEVEL` from Task 2 and the contract `version`).
  - `registerWebMethods(nav: (path: string) => void): void` — sets `window.ViberPitWeb.navigate`, accepting only same-origin paths starting with `/`.
- `useDeviceTokenHandshake()` — when a bridge exists, `config.nativeApp?.deviceTokens` is true and `bridge.hasDeviceToken()` is `"false"`, POST `/api/assistant/tokens` `{scope: "device", label: <navigator.userAgent-derived device label>, ttlDays: <server max>}` and call `bridge.storeDeviceToken(id, token)`. Runs at most once per page load; failures are logged, never thrown.
- `NativeAppBanner` — when a bridge exists but `config.nativeApp` is absent: one dismissible line, copy: **"This server doesn't support the Android app's extra features yet. Update ViberPit on the server to enable notifications and voice."**

- [ ] **Step 1: Tests:**
  - `contract.test.ts`: reads `android/bridge-contract.json`; asserts `version === WEB_BRIDGE_VERSION`, and that every method `bridge.ts` calls on the native object is a key of `nativeMethods`.
  - `bridge.test.ts`: `getNativeBridge()` null with no global; null when `bridgeVersion()` is `"0"`; `negotiatedLevel(1, 3) === 1`; `navigate("https://evil.example/x")` is ignored, `navigate("/sessions/abc")` calls the router.
  - `useDeviceTokenHandshake.test.tsx`: mints and stores once when eligible; does nothing without a bridge, when `nativeApp` is absent, when `deviceTokens` is false, or when `hasDeviceToken()` is `"true"`; a 403 from mint does not throw.
  - Banner shown only for bridge-present + `nativeApp`-absent.
- [ ] **Step 2:** `(cd web && npx vitest run src/native)` — expect FAIL.
- [ ] **Step 3:** Implement. Reuse `useConfig()` (`web/src/api/hooks.ts:333`) and the existing fetch helper the assistant-token UI uses; add `nativeApp?: {apiLevel: number; deviceTokens: boolean}` to the config type.
- [ ] **Step 4:** Run the **full** web gate: `(cd web && npm run typecheck && npm run lint && npm run test && npm run build && npm run budget)` — expect all green (full `npm run test`: ~47 files mock `@/api/hooks`).
- [ ] **Step 5:** Commit: `feat(android): web half of the native bridge and device-token handshake`.

---

### Task 6: Android project + server picker

**Files:**
- Create: `android/settings.gradle.kts`, `android/build.gradle.kts`, `android/gradle/libs.versions.toml`, Gradle wrapper, `android/app/build.gradle.kts`, `android/app/src/main/AndroidManifest.xml`, `android/app/src/main/res/xml/network_security_config.xml`
- Create: `android/app/src/main/java/app/viberpit/android/server/ServerUrl.kt`, `ServerStore.kt`, `ServerProbe.kt`, `ui/ServerPickerScreen.kt`, `MainActivity.kt`
- Test: `android/app/src/test/java/app/viberpit/android/server/ServerUrlTest.kt`, `ServerProbeTest.kt`, `ServerStoreTest.kt`

**Interfaces:**
- `ServerUrl.normalize(input: String, debug: Boolean): Result<String>` → an origin string (`scheme://host[:port]`, no path/trailing slash). Bare host → `https://`. `http://` allowed only for host in `100.64.0.0/10`, or `10.0.2.2`/`localhost` when `debug`. Failure messages are user-facing copy.
- `ServerProbe.probe(origin: String): ProbeResult` — sealed: `Ok(apiLevel: Int?, deviceTokens: Boolean)`, `NeedsSignIn` (401/403 or a redirect to a login page — still saveable, sign-in happens in the WebView), `NotViberPit` (non-JSON or JSON without `engines`), `Unreachable(message)`. Uses `HttpURLConnection` or OkHttp (builder's pick), 10 s timeout, follows no cross-origin redirects.
- `ServerStore` (DataStore): `servers: Flow<List<SavedServer>>`, `active: Flow<SavedServer?>`, `add(origin, label)`, `remove(origin)`, `setActive(origin)`. `SavedServer(origin: String, label: String)`.
- Cleartext: `network_security_config.xml` permits cleartext (an XML config can't express a CIDR); `ServerUrl.normalize` is the enforcement point and the WebView host (Task 7) refuses any http origin `normalize` would refuse.

- [ ] **Step 1: Tests:** `ServerUrlTest` — `"viberpit.example.ts.net"` → `https://viberpit.example.ts.net`; `"https://host/x/y/"` → `https://host`; `"http://100.101.102.103:8787"` ok; `"http://example.com"` fails; `"http://10.0.2.2:8787"` ok only when `debug`; `"ftp://x"` fails; blank fails. `ServerProbeTest` (MockWebServer) — `Ok` with `nativeApp`; `Ok(apiLevel=null)` without it; 401 → `NeedsSignIn`; HTML 200 → `NotViberPit`; connection refused → `Unreachable`. `ServerStoreTest` (Robolectric) — add/remove/setActive round-trip; removing the active server clears `active`.
- [ ] **Step 2:** Run `(cd android && ./gradlew :app:testDebugUnitTest)` — expect FAIL. If Gradle cannot download dependencies from this host, stop and hand back with the exact error (do not vendor jars).
- [ ] **Step 3:** Implement. `MainActivity` shows `ServerPickerScreen` when `active` is null, else Task 7's WebView host. QR scanning is **not** in this plan (spec leaves the QR encoding to the builder; deferred to Plan 4 with the share target).
- [ ] **Step 4:** Run tests — PASS. Run `./gradlew :app:lintDebug :app:assembleDebug` — green, APK produced.
- [ ] **Step 5:** Commit: `feat(android): project scaffold and server picker`.

---

### Task 7: WebView host

**Files:**
- Create: `android/app/src/main/java/app/viberpit/android/web/WebHostActivity.kt` (or a Compose `AndroidView` host — builder's pick), `web/NavigationPolicy.kt`, `web/FileChooser.kt`
- Test: `android/app/src/test/java/app/viberpit/android/web/NavigationPolicyTest.kt`

**Interfaces:**
- `NavigationPolicy.decide(serverOrigin: String, url: String): Decision` — `InWebView` iff same origin (scheme+host+port); `CustomTab` for other `http(s)`; `Deny` for `javascript:`, `file:`, `intent:` and anything else. Used by `shouldOverrideUrlLoading` **and** `onCreateWindow` (`target=_blank`).
- WebView config: JS + DOM storage on; `setAllowFileAccess(false)`; `setAllowContentAccess(false)`; mixed content never; third-party cookies off; `WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)`. WebAuthn support enabled when `WebViewFeature.WEB_AUTHENTICATION` is supported (per Task 1 findings). Back button = WebView history, then exit.
- File upload/camera via `onShowFileChooser`; microphone via `onPermissionRequest` granting only `RESOURCE_AUDIO_CAPTURE` for the server origin after the runtime `RECORD_AUDIO` permission (existing dictation, `/ws/stt`).
- A toolbar overflow "Switch server" returns to the picker.

- [ ] **Step 1: Tests:** `NavigationPolicyTest` — same origin → `InWebView`; `https://github.com/...` → `CustomTab`; same host different port → `CustomTab`; `http://` vs `https://` same host → `CustomTab`; `javascript:alert(1)` → `Deny`; `intent://…` → `Deny`.
- [ ] **Step 2:** Run — FAIL. **Step 3:** Implement. **Step 4:** Run — PASS; `lintDebug assembleDebug` green.
- [ ] **Step 5: Manual check (emulator):** against a local dev edge at `http://10.0.2.2:<port>`: SPA loads, a session transcript streams (WebSocket), a GitHub link opens a Custom Tab, file attach opens the picker. Take one screenshot of the sessions list in the app and share it with `share_artifact`.
- [ ] **Step 6:** Commit: `feat(android): WebView host with origin-locked navigation`.

---

### Task 8: Native bridge + device token store

**Files:**
- Create: `android/app/src/main/java/app/viberpit/android/bridge/NativeBridge.kt`, `bridge/BridgeContract.kt`, `auth/DeviceTokenStore.kt`, `auth/DeviceAuth.kt`
- Test: `android/app/src/test/java/app/viberpit/android/bridge/BridgeContractTest.kt`, `auth/DeviceTokenStoreTest.kt`, `auth/DeviceAuthTest.kt`

**Interfaces:**
- `NativeBridge(serverOrigin, tokenStore)` exposes the contract's `nativeMethods` as `@JavascriptInterface` methods: `bridgeVersion(): String` = `"1"`; `capabilities(): String` = `"[]"` in Plan 1 (later plans append `"notifications"`, `"voice"`, `"share"`); `storeDeviceToken(tokenId, token)`; `hasDeviceToken(): String` (`"true"`/`"false"`). Added via `addJavascriptInterface(bridge, "ViberPitAndroid")` **only** while the loaded page's origin equals the active server origin (re-checked in `onPageStarted`; removed otherwise). Each method also re-checks the current URL's origin and no-ops on mismatch.
- `DeviceTokenStore` — per server origin; the token is encrypted with an AES-GCM key held in Android Keystore and persisted in DataStore. `get(origin): DeviceToken?`, `put(origin, DeviceToken(id, token))`, `clear(origin)`.
- `DeviceAuth.authorize(origin, request)` adds `Authorization: Bearer <token>`; `DeviceAuth.onUnauthorized(origin)` clears the token (the next page load re-runs the web handshake, Task 5). Plans 2–4 make every native API call through this.

- [ ] **Step 1: Tests:** `BridgeContractTest` reads `../bridge-contract.json` (path via a Gradle test resource copy) and asserts `NativeBridge`'s `@JavascriptInterface` method names == `nativeMethods` keys, parameter counts match, and `bridgeVersion()` == contract `version`. `DeviceTokenStoreTest` (Robolectric, fake keystore provider) — put/get/clear per origin; origins don't leak into each other. `DeviceAuthTest` — header added; `onUnauthorized` clears only that origin.
- [ ] **Step 2:** Run — FAIL. **Step 3:** Implement. **Step 4:** Run — PASS; lint + assemble green.
- [ ] **Step 5: Manual check (emulator):** after sign-in, the device appears in `GET /api/assistant/tokens` with scope `device`; revoking it then reloading the app mints a fresh one (Review Focus 4); against a server stub whose `/api/config` lacks `nativeApp`, the banner from Task 5 shows and no token is minted (Review Focus 5).
- [ ] **Step 6:** Commit: `feat(android): versioned JS bridge and Keystore-backed device token`.

---

### Task 9: CI job + docs

**Files:**
- Modify: `.github/workflows/ci.yml` (new `android` job; extend the `changes` filter with `android/**`)
- Create: `android/README.md`
- Modify: `PRODUCT.md` (§ Users: replace "there is no native app and none is planned" with the Android app's role), `docs/product/features/web-dashboard-mobile.md`, `.agents/instructions/core.md` (one architecture-map line for `android/`), web Settings › Security token list shows `device` scope rows labelled "Android device".

**Interfaces:**
- `android` job: runs when `android/**`, `web/src/native/**` or `android/bridge-contract.json` change; JDK 17; `./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug`; uploads the debug APK as an artifact. Not added to branch-protection required checks in this plan (owner decision later).

- [ ] **Step 1:** Add the job; push the branch and confirm the job runs green on the PR.
- [ ] **Step 2:** Write `android/README.md`: build/test commands, emulator dev loop against `10.0.2.2`, the bridge contract rule ("a bridge change edits `bridge-contract.json`, both sides, and both tests in one PR"), and the endpoint rule (native calls only SPA endpoints, via `DeviceAuth`).
- [ ] **Step 3:** Update `PRODUCT.md` and `web-dashboard-mobile.md`. Edit core.md's map with one line, then run `agentctl render` and `agentctl check` (core.md is at the render cap — memory "core.md is at the AGENTS.md render cap").
- [ ] **Step 4:** Show device tokens in the existing token list with the "Android device" label; vitest for that row; full web gate green.
- [ ] **Step 5:** Run `python scripts/brand_ratchet.py` — green. Commit: `docs(android): product docs, README and CI job`.

---

## After this plan

Open the PR per core.md (ready, `--squash --auto`). Then write Plan 2 (UnifiedPush notifications: structured push payload from `notify_event`, subscription↔device-token link so revoke deletes the subscription, channels, Approve/Deny/Reply actions, `dangerous` flag) against the shipped code and Task 1's findings.
