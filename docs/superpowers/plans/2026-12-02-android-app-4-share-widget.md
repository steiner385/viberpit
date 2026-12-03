# ViberPit for Android — Plan 4: Share target, home-screen widget, add-server QR

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Share text, links and images from any Android app into a new or existing ViberPit session; show a home-screen widget with the active server's needs-you, working and waiting counts; let web Settings show a QR code that adds the server in the app.

**Architecture:** A native `ShareActivity` checks and copies the shared items into app cache as one pending share for the active server. The web UI pulls it over the bridge in chunks and hands it to the web's existing upload and composer code. The native side never uploads or composes anything. The widget (Jetpack Glance) shows the server's own needs-you summary (`GET /api/sessions/attention`, the same endpoint and rule as the web Sessions badge, Task 1A), fetched with the device token. It refreshes when a push arrives, on a periodic WorkManager job, and when a voice-watch frame arrives while voice runs. The QR encodes `viberpit://connect?server=<origin>`. The phone's own camera app opens the app with it, and the server picker asks before saving the server.

**Tech Stack:** Python/FastAPI (a config flag plus the shared server triage and its summary endpoint), React/TS + vitest (bridge, share sheet, composer seams, Settings QR), Kotlin, Jetpack Glance (app widget), AndroidX WorkManager, JUnit4 + Robolectric + MockWebServer.

**Spec:** `docs/superpowers/specs/2026-12-02-android-app-design.md` (§6 Share sheet and widget, §1 the QR code, §2 bridge, §3 device token, "Calls made", spike findings). Plans 1–3 (`docs/superpowers/plans/2026-12-02-android-app-{1-foundations,2-notifications,3-voice}.md`) set the conventions used here.

**This is plan 4 of 4.** Once it merges, the spec's status section is updated to say all four plans have shipped (Task 9).

## Decisions taken in this plan (the owner may override at plan review)

- **Widget data source: one server-side triage, shared with the web badge (owner decision, 2026-12-03: "match the badge").** This replaces the earlier device-watch draft.
  - **The server rule.** A new pure module, `server/sessions/triage.py`, ports the web's `sessionTriage` / `needsYouCount` rule (`web/src/session/triageTier.ts` + `statusTier.ts`). That covers:
    - the status table;
    - liveness demotion;
    - the restart relabel;
    - the usage stall;
    - the detached-with-delivered-PR rule;
    - the failing-PR-at-rest lift;
    - exclusion of snoozed sessions;
    - exclusion of background (maintenance, quiet tier) sessions.
  - **The summary endpoint.** A new SPA endpoint, `GET /api/sessions/attention`, returns `{needsYou, working, waiting, onlyNeedsYouSessionId}`. It is computed over the **same** per-session dicts `GET /api/sessions` serializes (`_record_to_dict`), so it sees the same PR, liveness and snooze data.
  - **Who reads it.** The web nav badge (`shell/useNavBadges.ts`) reads this endpoint. The widget reads the same endpoint with the device token. That adds exactly **one** `DEVICE_ROUTE_ALLOW` row, `GET /api/sessions/attention`, which is an SPA endpoint and returns counts plus at most one session id, never titles.
  - **Keeping the two rules in step.** The web keeps `triageTier` for per-card display. A shared fixture, `web/src/session/triage-parity.json`, lists session dicts with their expected tier and needs-you flag. The web test (`triageTier.parity.test.ts`) and the server test (`test_triage_parity.py`) both assert against it, the same pattern as `bridge-contract.json`. So the two copies of the rule cannot drift without a red test.
  - **Not changed.** The tab-title rule (`useNeedsYouTitle`) is left as is; it counts `error` too, on purpose.
  - **Live widget updates.** While voice runs, a watch `status`/`attention` frame triggers `WidgetWork.refreshSoon` rather than folding watch phases, because watch phases are not the badge rule.
- **Share delivery:** the web pulls; native never pushes data. The contract gains native methods `pendingShare`, `readShareChunk` and `finishShare`, and one web method `shareReady` (a nudge that carries no data). All are additive, so the bridge `version` stays `1`. Negotiation uses the native capability `"share"` and the server flag `nativeApp.share`.
- **Who uploads:** the web share sheet uploads each file through the web's own upload code (`POST /api/attachments` with the page's cookie, via a helper split out of `useImageAttachments.addFiles`), then gives the attachment ids to the composer. The device token never uploads.
- **QR:** a custom-scheme deep link, with no scanner library in the app. That means no Google Play services, no CAMERA permission and no ML Kit/ZXing. The system camera or Google Lens opens the link, and the same QR still shows the plain origin as text for anyone typing it in.
- **Out of scope (deferred again):** voice "new prompt for <session>" (spec §5 status). It needs a session directory read with titles, and the watch snapshot has no titles. It is not part of the share/widget/QR scope.

## Global Constraints

- Android package `com.viberpit.android`; `minSdk 28`, `targetSdk 36`, `compileSdk 36`; JDK 17; Robolectric `sdk=35`.
- Bridge protocol version stays `1`. Every change here is additive and goes through `android/bridge-contract.json`, both sides and both contract tests (`web/src/native/contract.test.ts`, `android/.../bridge/BridgeContractTest.kt`) in this one PR.
- Native code calls only endpoints the SPA itself calls, through `DeviceAuth`/`DeviceApi`, and never sends a request without the token. This plan adds exactly **one** `DEVICE_ROUTE_ALLOW` row, `GET /api/sessions/attention`, which the web nav badge also calls (Task 1A). `server/tests/test_device_tokens.py`'s row count goes from 7 to 8, and Task 1A adds a test pinning the new row and that `GET /api/sessions` stays off the list.
- Shared input is untrusted. Only `content://` URIs are read, never `file://`, and never a URI whose authority belongs to this app. The type comes from magic-byte sniffing, never from `Intent.type` or `ContentResolver.getType` alone. Each read stops at the limit + 1 byte. Every `EXTRA_*` is type-checked and length-capped.
- Share limits are defined once, in the contract's new `limits` block, and both sides assert against them: `shareMaxFiles: 5` (= web `MAX_IMAGES`), `shareMaxFileBytes: 10485760` (= web `MAX_BYTES`), `shareMaxTextChars: 100000`, `shareChunkBytes: 196608` (192 KiB raw, 256 KiB of base64, which keeps a chunk well inside `BRIDGE_TIMEOUT_MS`).
- Allowed shared image types (sniffed): `image/png`, `image/jpeg`, `image/gif`, `image/webp`, `image/heic`, `image/heif`. HEIC/HEIF are passed on as they are: the web's `maybeConvertHeic` already converts them in `addFiles`' path.
- A pending share is bound to the origin that was active when it was shared, expires 10 minutes after it was created, and only one exists at a time (a newer share replaces it and deletes its files). It is handed only to a bridge whose `serverOrigin` equals that origin.
- The widget shows counts and the server's host only, never session titles or text (it can be visible on the lock screen).
- Android-only web code stays lazy behind `inNativeApp()` (`web/src/native/present.ts`). `npm run budget` must stay green (initial JS is ≈301.2 of 301.5 kB). Main-bundle edits are limited to the composer seams in Task 4, which are kept minimal.
- New dependencies are pinned in `android/gradle/libs.versions.toml` (Android) and `web/package.json` (web) at the **latest stable release, checked when the task starts** (Google Maven / npm metadata), with the check date noted in a comment, as Plan 2 did for UnifiedPush. Candidates: `androidx.glance:glance-appwidget` (1.1.x), `androidx.work:work-runtime-ktx` (2.10.x), and the zero-dependency SVG QR encoder `uqr` (web). If a pick turns out not to be maintained, use an equivalent and say why in the commit.
- New settings take the `VIBERPIT_` prefix. No new settings are expected.
- The server suite runs per `.agents/instructions/core.md` § Dev/testing (all four `lint-and-test` steps). The web gate is `npm run typecheck && npm run lint && npm run test && npm run build && npm run budget`. The Android gate is `./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug`.
- **Every task gets a security-weighted review.** Reviewers in Plans 1–3 found a real bug in every Android task: `Intent.fillIn` merging extras into mutable PendingIntents, bridge exposure to iframes, and unauthenticated 401s clearing tokens.

## Review Focus

1. **A hostile or oversized share:** a `content://` URI to a 2 GB stream; a URI whose authority is this app's own package; `EXTRA_STREAM` claiming `image/png` for what is really an APK or HTML file; 40 URIs in `SEND_MULTIPLE`; a `file:///data/data/...` URI; `EXTRA_TEXT` as a `CharSequence` span bomb or 5 MB of text; `EXTRA_STREAM` of the wrong type (a String). The expected result: refused or capped with a one-line toast, nothing read past limit + 1 bytes, never a crash. → Task 3 tests.
2. **The share outlives its context:** no server saved; the user is signed out (no device token); the server is too old (no `nativeApp.share`); the active server is switched before the web takes the share; the process dies and the page reloads twice; the 10-minute TTL passes. Expected: a clear message, the payload never reaches a different origin, and it is consumed exactly once. → Tasks 3 and 5 tests.
3. **Sharing into a session that has an unsent draft,** whether that session is open or not, or into the new-session bar that already holds text. Expected: the shared text is added after a blank line, attachments are added up to `MAX_IMAGES` (with the extras refused and the user told), and nothing already in the draft is lost. → Task 4 tests.
4. **Widget refresh failures:** the token is revoked or missing; the server is unreachable; the server is too old (no `nativeApp.attention`); no server is saved. Expected: "Sign in", "Update server", or the last counts marked stale with their age. Never a crash, never a stale count presented as fresh, never a retry loop that drains the battery. → Task 6 tests.
5. **A hostile QR / deep link:** `viberpit://connect?server=http://evil.example`, `javascript:`, a path or credentials in the URL, repeated `server` params, an over-long value, or a link sent while another server is active. Expected: it goes through `ServerUrl.normalize` and `ServerProbe`, a confirmation shows the full origin, nothing is saved or made active without an explicit tap, and the bad cases are refused with the normalizer's message. → Task 8 tests.

---

### Task 1: Server — `nativeApp.share` and `nativeApp.attention`

**Files:**
- Modify: `server/api/config.py` (`nativeApp` block)
- Test: `server/tests/test_config_native_app.py`

**Interfaces:**
- Produces: `GET /api/config` → `nativeApp.share: true`, meaning the SPA served by this server can take a shared payload over the bridge.
- Produces: `GET /api/config` → `nativeApp.attention: true`, meaning this server serves `GET /api/sessions/attention` (Task 1A). The widget treats it as absent on older servers, so a server without it shows "Update server".
- Neither flag is sent to a display session, like the rest of the block.
- (The earlier draft's new `waiting` watch phase is dropped: the widget no longer counts watch phases.)

- [ ] **Step 1: Failing tests:** `test_config_advertises_share` and `test_config_advertises_attention` assert the flags are `True`. A display-scope test asserts `nativeApp` is absent.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Rerun, expect PASS. Then ruff + mypy.
- [ ] **Step 5:** Commit: `feat(android): advertise share and attention in nativeApp`.

---

### Task 1A: Server triage — one needs-you rule for the badge and the widget

**Files:**
- Create: `server/sessions/triage.py` (pure; no I/O)
- Create: `web/src/session/triage-parity.json` (the shared fixture)
- Modify: `server/api/sessions.py` (new route `GET /api/sessions/attention`, built from the same `_record_to_dict` output as `GET /api/sessions`)
- Modify: `server/assistant/policy.py` (`DEVICE_ROUTE_ALLOW` gains `("GET", r"/api/sessions/attention")`)
- Modify: `web/src/shell/useNavBadges.ts` (the Sessions badge reads the new endpoint through a new `useSessionAttention()` hook in `web/src/api/hooks.ts`, invalidated wherever the sessions list is)
- Test: `server/tests/test_triage.py`, `server/tests/test_triage_parity.py`, `server/tests/test_sessions_attention_api.py`, `server/tests/test_device_tokens.py` (row count 7 → 8, plus `GET /api/sessions` stays forbidden), `web/src/session/triageTier.parity.test.ts`, the `useNavBadges` test

**Interfaces:**
- `triage.tier(session: Mapping) -> Literal["needs-you","busy","waiting","your-turn","complete","error","unreachable"]`. It takes the camelCase dict `_record_to_dict` emits (`status`, `interruptedByRestart`, `liveness`, `usageStalled`, `pausedReason`, `prs[]`, `snooze`, `workClass`) and ports `sessionTriage` + `statusPresentation` exactly. That includes the unknown-status fallback to `waiting`, and the PR helpers `deliveredPr` / `anyChecksFailing`.
- `triage.is_background(session) -> bool` ports `isBackgroundSession`.
- `triage.counts(sessions: Iterable[Mapping]) -> AttentionCounts(needs_you, working, waiting, only_needs_you_session_id)`, over **foreground** sessions (`not is_background`):
  - `needs_you` = not snoozed and tier `needs-you`;
  - `working` = tier `busy`;
  - `waiting` = tier `waiting`;
  - `only_needs_you_session_id` = the id iff `needs_you == 1`.
  This matches `useNavBadges`' `needsYouCount(sessions.filter(s => !isBackgroundSession(s)))`.
- `GET /api/sessions/attention` → `{"needsYou": int, "working": int, "waiting": int, "onlyNeedsYouSessionId": str|null}`.
  - It uses the same session listing and `_record_to_dict` path as `GET /api/sessions` (factor the list-building into one helper both routes call; never a second serializer).
  - It returns no titles, repos or text.
  - Identity scoping is identical to `GET /api/sessions`.
- **Fixture** `triage-parity.json`: `{"cases": [{"name", "session": {…}, "tier", "needsYou", "background"}]}`.
  - At least one case per rule: each status row; liveness stale; restart relabel; usage stall; detached + delivered PR (merged / auto-merge / merge-queue); failing PR at rest lifting `your-turn` and `complete` to `error`; failing PR not overriding `needs-you`; snoozed; maintenance at a quiet tier (background) vs. at `needs-you` (foreground); unknown status.
  - Both tests iterate every case. The web test also asserts that `needsYouCount` over the fixture's foreground cases equals the server-computed count stored in the fixture's top-level `"expectedCounts"`.
- Web badge: `useNavBadges` uses `useSessionAttention().data?.needsYou`. While it loads, it falls back to the local `needsYouCount` (same rule, fixture-locked), so the badge never flashes empty.

- [ ] **Step 1: Failing tests:** the fixture plus both parity tests; `test_triage.py` unit cases; the endpoint tests (shape, no titles, identity scoping, a device token reaches it, a device token is still refused on `GET /api/sessions`); the `useNavBadges` test using the endpoint value.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. Before porting, read `triageTier.ts`, `statusTier.ts`, `backgroundSessions.ts` and the existing web tests (`triageTier.test.ts`, `triageTier.needsYou.test.ts`). Every behaviour they pin must appear as a fixture case.
- [ ] **Step 4:** Rerun, expect PASS. Run the full web gate and ruff + mypy. Run `security-self-review` on the new device route.
- [ ] **Step 5:** Commit: `feat(sessions): one server-side needs-you rule for the badge and the widget`.

---

### Task 2: Bridge seam — contract, Kotlin and web method plumbing

The contract and both of its typed halves, behind interfaces that later tasks fill in. After this task both contract tests are green.

**Files:**
- Modify: `android/bridge-contract.json`
- Modify: `android/app/src/main/java/com/viberpit/android/bridge/NativeBridge.kt`, `bridge/BridgeContract.kt`
- Create: `android/app/src/main/java/com/viberpit/android/share/ShareInbox.kt` (interface plus data types only)
- Modify: `web/src/native/bridge.ts`, `web/src/native/contract.test.ts`, `web/src/native/bridge.test.ts`
- Modify: `android/app/src/test/java/com/viberpit/android/bridge/BridgeContractTest.kt`

**Interfaces:**
- Contract additions:
  ```json
  "nativeMethods": { …, "pendingShare": [], "readShareChunk": ["shareId", "fileIndex", "offset"], "finishShare": ["shareId"] },
  "webMethods": { "navigate": ["path"], "shareReady": [] },
  "limits": { "shareMaxFiles": 5, "shareMaxFileBytes": 10485760, "shareMaxTextChars": 100000, "shareChunkBytes": 196608 }
  ```
- Kotlin `share/ShareInbox.kt`:
  - `data class SharedFile(val name: String, val mime: String, val size: Long)`
  - `data class PendingShare(val id: String, val origin: String, val createdAtMs: Long, val text: String?, val files: List<SharedFile>)`
  - `interface ShareInbox { suspend fun pending(origin: String): PendingShare?; suspend fun readChunk(origin: String, shareId: String, fileIndex: Int, offset: Long): ByteArray?; suspend fun finish(origin: String, shareId: String) }`. `readChunk` returns at most `shareChunkBytes`, an empty array at EOF, and null for an unknown, expired or foreign id or index.
  - `object ShareLimits` constants equal to the contract `limits`.
- `NativeBridge(…, share: ShareInbox? = null)`:
  - `pendingShare()` returns the JSON string `{"id","text","files":[{"name","mime","size"}]}` or `"null"`.
  - `readShareChunk(shareId, fileIndex, offset)` takes string args, parsed strictly: `fileIndex` ∈ `0 until shareMaxFiles` and `offset` a non-negative decimal ≤ `shareMaxFileBytes`. It returns base64 without wrapping (`Base64.NO_WRAP`); a bad argument is an error reply.
  - `finishShare(shareId)` returns null.
  - `shareId` must match `[A-Za-z0-9-]{1,64}`.
  - `capabilities()` adds `BridgeContract.CAPABILITY_SHARE = "share"` when `share != null`.
  - With `share == null`, the three methods answer an error (as the voice methods do with `voice == null`).
- Native push of a web method: `WebHostActivity` keeps the `JavaScriptReplyProxy` of the most recent **main-frame, accepted** message (cleared in `onPageStarted`). `fun nudgeShareReady()` posts `{"method":"shareReady","args":[]}` on it, and does nothing when there is no proxy (the web also pulls on mount).
- Web `bridge.ts`: `NativeBridge` gains `pendingShare(): Promise<string>`, `readShareChunk(shareId, fileIndex, offset): Promise<string>`, `finishShare(shareId): Promise<void>`. `registerWebMethods(nav, handlers?: { shareReady?: () => void })` dispatches `shareReady`. Export `SHARE_LIMITS` typed from the contract values (constants, not a runtime JSON import).

- [ ] **Step 1: Failing tests:**
  - `contract.test.ts`: the "registers exactly the contract web methods" expectation becomes `['navigate', 'shareReady']`; `SHARE_LIMITS` equals `contract.limits`; `contract.limits.shareMaxFiles === MAX_IMAGES` and `shareMaxFileBytes === MAX_BYTES` (imported from `features/sessions/composer/useImageAttachments`). Task 5 adds `ShareHost.tsx` and `shareTransfer.ts` to the called-methods scan list.
  - `bridge.test.ts`: a pushed `{method:'shareReady'}` calls the handler; a pushed `shareReady` with no handler is ignored; unregistering removes it.
  - `BridgeContractTest.kt`: `METHOD_ARITY` equals the contract `nativeMethods`, as it does today; `ShareLimits` equals the contract `limits`; `capabilities()` contains `"share"` only with an inbox; `readShareChunk` refuses `fileIndex` `"-1"`, `"5"`, `"1e3"` and `" 1"`, `offset` `"-1"` and `"99999999999"`, and a `shareId` holding `/`; `pendingShare` gives `"null"` with an empty inbox; a chunk comes back as base64 without newlines.
- [ ] **Step 2:** Run both suites (`(cd web && npx vitest run src/native)`; `(cd android && ./gradlew :app:testDebugUnitTest --tests '*BridgeContractTest*')`). Expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Rerun, expect PASS. Then the Android gate, and in `web/`: `npm run typecheck && npm run lint`.
- [ ] **Step 5:** Commit: `feat(android): bridge methods for the share target`.

---

### Task 3: Native share intake (`ShareActivity`, `ShareIntake`, file-backed `ShareInbox`)

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/share/ShareIntake.kt` (pure: intent → validated request), `share/Sniff.kt`, `share/FileShareInbox.kt`, `share/ShareActivity.kt`
- Modify: `android/app/src/main/AndroidManifest.xml`, `res/values/strings.xml`, `web/WebHostActivity.kt` (wire `FileShareInbox` into `NativeBridge`; call `nudgeShareReady()` from `onResume` and `onNewIntent` when `pending(active)` is non-null)
- Test: `android/app/src/test/java/com/viberpit/android/share/ShareIntakeTest.kt`, `SniffTest.kt`, `FileShareInboxTest.kt`, `ShareActivityTest.kt`

**Interfaces:**
- Consumes: `ShareInbox`, `PendingShare`, `SharedFile`, `ShareLimits` (Task 2); `ServerStore.active`, `DeviceTokenStore.lookup`, `DeviceApi.config`/`DeviceApi.nativeApp` (Plans 1–3).
- `ShareIntake.read(intent: Intent, ownPackage: String): IntakeResult`, a sealed type:
  - `Ok(text: String?, uris: List<Uri>)`
  - `Refused(reason: Refusal)`, with `Refusal` ∈ `Empty`, `TooManyFiles`, `TextTooLong`, `UnsupportedUri`, `NotAShareIntent`
  - Accepts `ACTION_SEND` (with `EXTRA_TEXT` and/or one `EXTRA_STREAM`) and `ACTION_SEND_MULTIPLE` (`EXTRA_STREAM` list). Extras are read with the typed `IntentCompat.getParcelableExtra(…, Uri::class.java)` / `getParcelableArrayListExtra` getters; anything of another type is `UnsupportedUri`.
  - Text: `EXTRA_TEXT` taken as `CharSequence.toString()`. When `EXTRA_SUBJECT` is present and not already contained in the text, the text becomes `"$subject\n$text"`. Longer than `shareMaxTextChars` gives `TextTooLong`; the text is never truncated.
  - URIs: scheme `content` only; an authority equal to `ownPackage` or starting with `"$ownPackage."` is refused. More than `shareMaxFiles` gives `TooManyFiles`.
- `Sniff.mime(head: ByteArray): String?` returns an allowed image type or null. PNG `89 50 4E 47 0D 0A 1A 0A`; JPEG `FF D8 FF`; GIF `GIF87a`/`GIF89a`; WEBP `RIFF????WEBP`; HEIC/HEIF is an ISO-BMFF `ftyp` box at offset 4 with brand `heic`, `heix`, `hevc`, `heim`, `heis` or `mif1`.
- `FileShareInbox(dir: File, clock: () -> Long)` implements `ShareInbox`:
  - `suspend fun put(origin: String, text: String?, sources: List<Pair<String, () -> InputStream>>): PutResult`. It copies each stream into `dir/<id>/<n>`, reading at most `shareMaxFileBytes + 1` bytes and refusing a file that reaches it. It sniffs the type from the first 32 bytes. Display names come from `OpenableColumns.DISPLAY_NAME`, reduced to `[A-Za-z0-9._ -]`, at most 80 chars, with the sniffed type's extension forced (fallback `shared-<n>.<ext>`). It writes `manifest.json` last, atomically (write a temp file, then rename), and deletes any earlier share.
  - `PutResult` ∈ `Stored(share: PendingShare, skipped: Int)` (a file that failed sniffing or size is skipped and counted) or `NothingUsable`.
  - `pending(origin)` returns null when the origin differs, when `clock() - createdAtMs > 10 min` (deleting the share), or when the manifest is unreadable (deleting it).
  - `finish` deletes the share. The same id twice is a no-op.
- `ShareActivity`: exported, translucent, `excludeFromRecents`, `taskAffinity=""`, `noHistory`. Intent filters: `SEND` for `text/plain` and `image/*`; `SEND_MULTIPLE` for `image/*`. Flow:
  1. `ShareIntake.read`.
  2. No active server: toast "Choose a ViberPit server in the app first." and open the picker.
  3. Token `Absent`: toast "Open ViberPit and sign in first."
  4. `DeviceApi.config` → `nativeApp.share` false (readable config without the flag): toast "Update ViberPit on <host> to share into it." Unknown or failed: proceed.
  5. Copy on `Dispatchers.IO` inside `lifecycleScope`.
  6. Start `WebHostActivity` (explicit intent, `FLAG_ACTIVITY_NEW_TASK | CLEAR_TOP`, no extras) and `finish()`.
  Copy failures and skips are summed into one toast ("1 item couldn't be shared: only images up to 10 MB."). Copy strings live in `strings.xml`.
- The active server changes (`ServerStore.setActive`/`remove`): the share is dropped (`FileShareInbox` is told through the existing store observer in `ViberPitApplication`, or `pending()`'s origin check covers it; the implementer picks one and tests it).

- [ ] **Step 1: Failing tests:**
  - `ShareIntakeTest` (Robolectric `Intent`s) covers every Review Focus 1 input: `file://` → `UnsupportedUri`; `content://com.viberpit.android.x/…` → `UnsupportedUri`; 6 URIs → `TooManyFiles`; 100 001 chars → `TextTooLong`; a String in `EXTRA_STREAM` → `UnsupportedUri`; subject plus text joins once; a subject already inside the text is not repeated; `ACTION_VIEW` → `NotAShareIntent`; neither text nor stream → `Empty`.
  - `SniffTest`: each allowed signature; an APK (`PK\x03\x04`), HTML and an empty array → null; an `ftyp` with brand `isom` (MP4) → null.
  - `FileShareInboxTest` (temp dir, fake clock): a stream of exactly `shareMaxFileBytes` is stored and `+1` is skipped, with the read stopping at `+1` (assert on a counting stream); an HTML body named `photo.png` is skipped; a name of `../../x` becomes a safe name; chunks reassemble byte-identical for a 1 MB file; at 10 min + 1 ms `pending` is null and the files are gone; a different origin gets null; a second `put` deletes the first share's files; `finish` twice is a no-op; a corrupt manifest gives null and the share is deleted.
  - `ShareActivityTest` (Robolectric): no server → picker started and no share stored; token absent → nothing stored; config without `share` → nothing stored with the update toast; success → `WebHostActivity` started with no extras and the activity finished.
- [ ] **Step 2:** Run them. Expect FAIL.
- [ ] **Step 3:** Implement. Do not call `takePersistableUriPermission`: the grant only has to last while the activity reads.
- [ ] **Step 4:** Rerun, expect PASS. Then the Android gate (lint must not flag the exported activity beyond its documented reason).
- [ ] **Step 5:** Invoke the `security-self-review` skill on the diff (an exported entry point taking untrusted input). Fix what it finds, with tests.
- [ ] **Step 6:** Commit: `feat(android): share target intake into a per-server pending share`.

---

### Task 4: Web composer seams (main bundle, minimal)

The three places a shared payload can land, each taking **already uploaded** attachment refs. No native code is touched here.

**Files:**
- Modify: `web/src/features/sessions/composer/useImageAttachments.ts`, `useSessionDraft.ts`, `Composer.tsx`, `web/src/features/sessions/list/DispatchBar.tsx`
- Test: `useImageAttachments.test.ts`, `useSessionDraft.test.ts`, `Composer.test.tsx`, `DispatchBar.test.tsx` (next to the sources; extend the existing files where they exist)

**Interfaces:**
- `useImageAttachments.ts`:
  - `export async function uploadAttachmentFile(file: File, opts?: { engine?: AgentEngine }): Promise<Attachment>` is the body of `addFiles`' per-file step, moved out unchanged: HEIC conversion, `ALLOWED`, the engine gate, `MAX_BYTES`, then `POST /api/attachments`. It returns an `Attachment` whose `error` is set on refusal or failure. `addFiles` becomes a loop over it, with behaviour unchanged (the existing tests are the proof).
  - The hook gains `adopt(refs: DraftAttachment[]): number`. It adds refs (preview `/api/attachments/<id>`, as draft restore does) up to `MAX_IMAGES` and returns how many it refused.
- `useSessionDraft.ts`:
  - `export function appendShared(draft: string, shared: string): string` returns `shared` when `draft.trim() === ''`, and otherwise `${draft.trimEnd()}\n\n${shared}`.
  - `seedSessionDraft(sessionId, text, attachments?: DraftAttachment[])` **merges** into an existing stored draft: text via `appendShared`, attachments concatenated, de-duplicated by id and capped at `MAX_IMAGES`. The current fork caller passes no attachments and keeps its behaviour, because a fork's target has no draft.
- `Composer.tsx`: `ComposerAttach` gains `addShared(text: string, attachments: DraftAttachment[]): number` (appends text, calls `att.adopt`, focuses, and returns the refused count).
- `DispatchBar.tsx`: `DispatchRequest` gains `{ kind: 'share'; text: string; attachments: DraftAttachment[] }`, taken in the existing render-time block. It sets the text with `appendShared` and calls `att.adopt`. Remember: the bar does not persist attachments (its comment says why), so it adopts them, it does not seed them.

- [ ] **Step 1: Failing tests:**
  - `appendShared('', 'x') === 'x'`; `appendShared('hi  \n', 'x') === 'hi\n\nx'`.
  - `seedSessionDraft` over an existing `{text:'a', attachments:[A]}` with `('b', [A, B])` gives `{text:'a\n\nb', attachments:[A, B]}`; over `MAX_IMAGES` it is capped.
  - `adopt` returns the refused count past `MAX_IMAGES`.
  - `addFiles` is unchanged: the existing tests pass untouched.
  - `ComposerAttach.addShared` on a composer holding a draft appends text and shows the chips.
  - DispatchBar given a `share` request with text already typed appends it, shows the chips, and calls `onDispatchRequestHandled` once.
- [ ] **Step 2:** `(cd web && npx vitest run src/features/sessions)`. Expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the full web gate, including `npm run budget`. If the budget fails, shrink the main-bundle diff (for example, keep `appendShared` as the only new export). Do not raise the budget without saying so in the PR body.
- [ ] **Step 5:** Commit: `feat(web): composer seams for a shared payload`.

---

### Task 5: Web share sheet (lazy, native-only)

**Files:**
- Create: `web/src/native/ShareHost.tsx` (pulls and reassembles the share and owns the sheet's lifecycle), `web/src/native/ShareSheet.tsx` (presentational), `web/src/native/shareTransfer.ts` (pure: chunks → `File`)
- Modify: `web/src/native/NativeHost.tsx` (mount `ShareHost` when `capabilities()` includes `"share"`; wire `shareReady`), `web/src/shell/AppShell.tsx` (pass `onShareToNewSession={(text, attachments) => workspace.newSessionWith({ kind: 'share', text, attachments })}` to `NativeHost`; expose `newSessionWith` from `useSessionsWorkspace` if it is not already returned)
- Test: `web/src/native/ShareHost.test.tsx`, `ShareSheet.test.tsx`, `shareTransfer.test.ts`

**Interfaces:**
- Consumes: `NativeBridge.pendingShare/readShareChunk/finishShare`, `registerWebMethods(…, { shareReady })`, `SHARE_LIMITS` (Task 2); `uploadAttachmentFile`, `seedSessionDraft`, `ComposerAttach.addShared`, `DispatchRequest` `share` (Task 4); `useSessions()`, `useOpenSessionId()`, `useComposerAttachRegistration()`, `sessionPath()`.
- `shareTransfer.ts`: `readSharedFile(bridge, shareId, index, meta: {name, mime, size}): Promise<File>`. It loops `readShareChunk` from offset 0 until an empty chunk, decodes base64, and **fails** if the total differs from `meta.size` or exceeds `SHARE_LIMITS.shareMaxFileBytes`, or if `mime` is not one of the allowed image types.
- `ShareHost`:
  - Pulls on mount, on `shareReady`, and on `visibilitychange` → visible, with at most one pull in flight. It parses `pendingShare()` defensively: `id`, `text` (string or null, ≤ `shareMaxTextChars`) and `files` (≤ `shareMaxFiles`); anything else is ignored and `finishShare` is called.
  - It shows `ShareSheet` with the text preview (first 280 chars, plain text, never HTML) and a file count plus thumbnails.
  - **Targets:** "New session"; the live, non-archived local sessions from `useSessions()`, ordered with needs-you first and then most recent (remote sessions are excluded: their prompt endpoint takes no attachments); Cancel.
  - On a choice: read the files, upload each with `uploadAttachmentFile` (engine = the target session's engine, or the dispatch bar's engine for new), and show failed uploads in the sheet ("1 image couldn't be uploaded" with Continue and Cancel). Then route:
    - New session: `onShareToNewSession(text, refs)`.
    - The **open** session: `useComposerAttachRegistration().current.addShared(text, refs)`.
    - Another session: `seedSessionDraft(id, text, refs)`, then `navigate(sessionPath(id))`.
  - A refused count over `MAX_IMAGES` is reported with `toast`.
  - `finishShare(id)` is called once after routing succeeds, and on Cancel. A failure before routing leaves the share pending (TTL cleans up).
- Copy: sheet title "Share to ViberPit"; buttons "New session", "Cancel".

- [ ] **Step 1: Failing tests:**
  - `contract.test.ts`: add `ShareHost.tsx` and `shareTransfer.ts` to the called-methods scan.
  - `shareTransfer`: chunks reassemble; a size mismatch rejects; an oversize total rejects before the next chunk is requested; a non-image mime rejects.
  - `ShareHost` (fake bridge):
    - no `"share"` capability → `pendingShare` is never called;
    - `"null"` → nothing renders;
    - a valid share → the sheet renders;
    - New session → `onShareToNewSession` gets the uploaded refs, then `finishShare` is called once;
    - the open session → `addShared` is called with no navigation;
    - another session with a stored draft → the draft is merged and we navigate;
    - Cancel → `finishShare` and no upload;
    - malformed JSON or 7 files → `finishShare` and no sheet;
    - two `shareReady` events in a row → one pull;
    - text containing `<img onerror>` renders as text.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the full web gate, including `npm run budget` (the new code must land in the lazy native chunk; check that the initial JS has not grown beyond Task 4's delta).
- [ ] **Step 5: Manual check (own AVD, dev edge on a free port, see Task 9's setup):**
  - share a URL from Chrome → New session → the dispatch bar shows the text;
  - share two screenshots from Photos → an existing session → the chips show in that composer;
  - share an APK file renamed to `.png` from a file manager → the refusal toast.
- [ ] **Step 6:** Commit: `feat(android): web share sheet picks a new or existing session`.

---

### Task 6: Widget data — counts, store, refresher, scheduling

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/widget/WidgetCounts.kt`, `widget/WidgetStore.kt`, `widget/WidgetRefresher.kt`, `widget/WidgetWork.kt`
- Modify:
  - `voice/VoiceControl.kt` (`AndroidVoiceRuntime.consumers` adds a widget consumer that calls `WidgetWork.refreshSoon` on `status`/`attention` frames for the active origin);
  - wherever `PushMessageSink.current` is installed (a delivered push for the active origin also calls `WidgetWork.refreshSoon`);
  - `android/gradle/libs.versions.toml`, `app/build.gradle.kts`.
- Test: `widget/WidgetCountsTest.kt`, `WidgetStoreTest.kt`, `WidgetRefresherTest.kt`, `WidgetWorkTest.kt`

**Interfaces:**
- **Consumes:**
  - `GET /api/sessions/attention` and `nativeApp.attention` (Tasks 1/1A), via `DeviceAuth` and the existing native API client. Never sent without the token, the same rule as `PushRegistrar.send`.
  - `ServerStore.active`, `DeviceTokenStore.lookup`.
- **`WidgetCounts`:** `data class WidgetCounts(val needsYou: Int, val working: Int, val waiting: Int, val onlyNeedsYouSessionId: String?)`.
  - `companion fun parse(json: String): WidgetCounts?` is tolerant: negative or missing counts give null. `onlyNeedsYouSessionId` must pass the Plan 2 safe-id check, otherwise it is null.
  - The counts are **not** computed on the phone. They are the server's badge counts.
- **`WidgetState`:** `sealed interface` with `NoServer`, `SignIn(origin)`, `ServerTooOld(origin)`, and `Counts(origin, host: String, counts, fetchedAtMs, stale: Boolean)`.
- **`WidgetStore`** (DataStore): `state: Flow<WidgetState>` and `suspend fun put(state)`. On a failure it keeps the last `Counts` for the **same origin**, marked `stale = true`, and never shows another origin's counts.
- **`WidgetRefresher(deps).refresh(): WidgetState`** runs these steps in order:
  1. No active server → `NoServer`.
  2. Token `Absent` → `SignIn`. Token `Unavailable` → stale.
  3. `GET /api/config`: no `nativeApp.attention` → `ServerTooOld`. Network error → stale.
  4. `GET /api/sessions/attention` with a 10 s timeout:
     - 2xx and parses → `Counts`;
     - 401 → `DeviceAuth.onUnauthorized` → `SignIn`;
     - 403/404 → `ServerTooOld`;
     - 5xx, network error or timeout → stale.
  It makes exactly one attempt and never retries on its own (WorkManager owns retries).
- **`WidgetWork`:**
  - `fun schedule(context)`: unique periodic work `"viberpit-widget-periodic"`, 30 min, `NetworkType.CONNECTED`, `KEEP`.
  - `fun cancel(context)`.
  - `fun refreshSoon(context)`: unique one-time work `"viberpit-widget-refresh"`, `REPLACE`, 3 s initial delay so a burst of pushes or frames makes one fetch, `CONNECTED`.
  - Both are skipped when no widget is placed.
  - `WidgetWorker : CoroutineWorker` runs `refresh()`, stores the result and updates Glance. It returns `Result.success()` on every outcome.

- [ ] **Step 1: Failing tests:**
  - `WidgetCountsTest`: parse valid, missing, negative and unsafe-id inputs.
  - `WidgetRefresherTest` (MockWebServer and fake stores), covering every Review Focus 4 case:
    - revoked token → `SignIn` and the token cleared only on an authenticated 401;
    - unreachable or timeout → stale last counts;
    - a server without `nativeApp.attention` → `ServerTooOld`;
    - no server → `NoServer`;
    - another origin's last counts are never reused;
    - no request is sent without `Authorization`;
    - exactly one attention request per refresh.
  - `WidgetWorkTest` (WorkManager test helpers):
    - periodic work is `KEEP` with a network constraint;
    - three `refreshSoon` calls in a row give one request;
    - nothing is enqueued with no widget placed.
  - The voice consumer test: a status frame calls `refreshSoon`, and no second socket is opened.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement (pin Glance and WorkManager per the Global Constraints). **Step 4:** Rerun, expect PASS. Then run the Android gate.
- [ ] **Step 5:** Commit: `feat(android): widget counts from the server's needs-you summary`.

---

### Task 7: Glance widget UI and tap-through

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/widget/ViberPitWidget.kt` (`GlanceAppWidget`), `widget/ViberPitWidgetReceiver.kt` (`GlanceAppWidgetReceiver`; `onEnabled` → `WidgetWork.schedule` + `refreshSoon`, `onDisabled` → `WidgetWork.cancel`), `widget/WidgetLink.kt` (pure: state → deep-link path)
- Create: `res/xml/viberpit_widget_info.xml` (min 2×1 cells, resizable, `updatePeriodMillis="0"`, so WorkManager owns refresh), the widget preview layout and strings
- Modify: `AndroidManifest.xml` (receiver `exported="true"`, as the platform requires for `APPWIDGET_UPDATE`, with only that action)
- Test: `widget/WidgetLinkTest.kt`, `widget/ViberPitWidgetTest.kt` (Glance's `runGlanceAppWidgetUnitTest`, if the pinned Glance version ships `glance-appwidget-testing`; otherwise test the pure `WidgetLink` and the text formatter only, and say so)

**Interfaces:**
- Consumes: `WidgetStore.state`, `WidgetState`, `WidgetWork` (Task 6); `WebHostActivity.notificationIntent(context, origin, path)` (Plan 2's non-exported `NotificationLink` alias).
- `WidgetLink.path(state: WidgetState): String?`:
  - `Counts` with `onlyNeedsYouSessionId` → `/session/<id>`;
  - `Counts` otherwise → `/sessions`;
  - `SignIn` / `ServerTooOld` → `null` (open the app at its start page);
  - `NoServer` → `null`, which opens the picker through the launcher activity.
- Taps go through an **immutable** `PendingIntent.getActivity` on `notificationIntent(...)`, keyed by request code, never relying on `Intent.fillIn` (Plan 2's lesson).
- Rendering (Glance `Column`):
  - the host name;
  - "**N** need you" (prominent; "Nothing needs you" at 0);
  - "N working · N waiting";
  - "Updated 12 min ago" when `stale`, from `fetchedAtMs`;
  - `SignIn` → "Open ViberPit to sign in";
  - `ServerTooOld` → "Update ViberPit on <host> for the widget";
  - `NoServer` → "Choose a server".
  - No session titles anywhere. The content description reads the same text.

- [ ] **Step 1: Failing tests:** `WidgetLinkTest` covers each state. The formatter covers 0/1/many and plural copy, plus the stale age ("Updated just now" under 1 min). The PendingIntent built for a tap has `FLAG_IMMUTABLE` and targets the alias component.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the Android gate.
- [ ] **Step 5: Manual check (own AVD):**
  - place the widget → counts appear within a minute;
  - push a permission card on the dev edge → the count rises within ~5 s of the push;
  - tap → the session opens;
  - revoke the device in web Settings → "Open ViberPit to sign in" after the next refresh;
  - take one screenshot and share it with `share_artifact`.
- [ ] **Step 6:** Commit: `feat(android): home-screen widget with needs-you and session counts`.

---

### Task 8: Add-server QR (web Settings + app deep link)

**Files:**
- Create: `web/src/features/settings/sections/AndroidAppCard.tsx` (lazy-loaded; renders the QR with `uqr` to SVG)
- Modify: the Settings section that lists device tokens as "Android device" (`web/src/features/settings/sections/DisplayLinksSection.tsx`, confirmed by grep; if another section lists devices now, use that one), `web/package.json`
- Modify: `android/app/src/main/AndroidManifest.xml` (a `VIEW` intent filter on `MainActivity` for scheme `viberpit`, host `connect`, `BROWSABLE`; `MainActivity` becomes `exported="true"` **only** for that filter), `MainActivity.kt`, `ui/ServerPickerScreen.kt`
- Create: `android/app/src/main/java/com/viberpit/android/server/ConnectLink.kt`
- Test: `AndroidAppCard.test.tsx`, `android/.../server/ConnectLinkTest.kt`, the picker's confirm path in `ServerStoreTest`/a new `MainActivityConnectTest.kt`

**Interfaces:**
- Web:
  - `connectLink(origin: string): string` returns `viberpit://connect?server=${encodeURIComponent(origin)}`.
  - `AndroidAppCard` renders the QR of `connectLink(window.location.origin)` together with the plain origin, a Copy button and the copy "Scan with your phone's camera to add this server in the ViberPit Android app."
  - When the hostname is loopback (`localhost`, `127.0.0.0/8`, `::1`), it renders no QR and shows "Open Settings from the address your phone uses (your tailnet or public URL) to get a code."
  - It is hidden inside the Android app itself (`inNativeApp()`).
- Android:
  - `ConnectLink.parse(uri: Uri?, debug: Boolean): Result<String>`. It needs scheme `viberpit`, host `connect`, exactly one `server` query parameter of at most 2048 chars, and no other parameters, then returns `ServerUrl.normalize(server, debug)`'s origin. The normalizer's message is the failure copy.
  - `MainActivity` on a `VIEW` intent: parse, then open the picker with the origin prefilled **and** a confirmation dialog: "Add <origin>?" with "Add" and "Cancel", and a note when another server is active ("You're using <current>. Adding doesn't switch until you choose it.").
  - "Add" runs the existing `ServerProbe` → `ServerStore.add` path (no new save path) and does not `setActive` unless no server is saved yet.
  - A refused link shows the error and changes nothing.

- [ ] **Step 1: Failing tests:**
  - `ConnectLinkTest` covers Review Focus 5:
    - `server=http://evil.example` → refused;
    - `server=javascript:alert(1)` → refused;
    - `server=https://host/path?x` → origin `https://host`;
    - `https://user:pw@host` → refused, or reduced to the origin only (follow `ServerUrl`'s rule and assert it);
    - two `server` params → refused;
    - an extra param → refused;
    - 2049 chars → refused;
    - scheme `https` → refused;
    - debug `http://10.0.2.2:8787` → ok only when `debug`.
  - `MainActivityConnectTest`: a link while another server is active neither saves nor switches before "Add"; after "Add" the server is saved and still not active.
  - `AndroidAppCard.test.tsx`: the QR SVG renders for `https://x.ts.net`; the loopback copy shows for `http://localhost:5173`; the card is hidden when `inNativeApp()`; `connectLink` encoding.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement (pin `uqr`; the card is lazy, so `npm run budget` must not move). **Step 4:** Run the web gate and the Android gate.
- [ ] **Step 5: Manual check (own AVD):** `adb shell am start -a android.intent.action.VIEW -d 'viberpit://connect?server=http%3A%2F%2F10.0.2.2%3A<port>'` → the confirm dialog shows the origin, and "Add" saves it. Repeat with `server=http%3A%2F%2Fevil.example` → refused.
- [ ] **Step 6:** Commit: `feat(android): add a server from a QR code in web Settings`.

---

### Task 9: Docs, emulator pass, PR

**Files:**
- Modify: `android/README.md` (new sections "Share target", "Widget" and "Add a server by QR", each with "Not verified on a device" lists; note under "Widget" that its count is the server's badge count (`GET /api/sessions/attention`, the same rule as the web Sessions badge, locked by `triage-parity.json`)), `docs/superpowers/specs/2026-12-02-android-app-design.md` (§6 and §1 status: "shipped (Plan 4)" plus what was measured), `docs/product/features/web-dashboard-mobile.md` (one paragraph on share, widget and QR)

- [ ] **Step 1: Emulator pass (own AVD, never `cairn_api36`; never touch `127.0.0.1:8787`).** Run a dev edge on a free port with `VIBERPIT_DEV=1`, an isolated HOME and SQLite, `VIBERPIT_ALLOWED_ORIGINS=http://10.0.2.2:<port>`, `VIBERPIT_DEV_INSECURE_COOKIE=1` and `VIBERPIT_RULES_TRUST_LOCAL_HOST=true` (in the process env). Run Tasks 5, 7 and 8's manual checks end to end on one debug build. Record each as measured or "not measured - why", then stop the edge and the AVD.
- [ ] **Step 2:** Write the docs above with what was measured. Run `python scripts/brand_ratchet.py`; it must be green.
- [ ] **Step 3:** Run every gate: all four `lint-and-test` steps (the full server suite in the foreground or with the maximum background timeout, `-n 4`; known master-red `test_fence_stand_down` and the listed load flakes re-run alone), the full web gate and the Android gate.
- [ ] **Step 4:** Commit: `docs(android): share, widget and QR (Plan 4)`. Whole-branch review (security-weighted), then a ready PR. Arm `gh pr merge <#> --squash --auto` only after CI is green **including the advisory `android` job**.
- [ ] **Step 5 (after merge):** In a small docs PR, update the spec's top `**Status:**` line to say all four plans have shipped (#3609, #3613, #3624, and this PR) and list what remains before a Play Store release:
  - a Play Console account and Play App Signing, with the fingerprint set in `VIBERPIT_ANDROID_CERT_SHA256`;
  - a VAPID key on the edge;
  - an on-device pass: ntfy delivery, passkey sign-in on a physical phone, and the voice loop on a real headset or in Android Auto (plus Plan 4's share/widget/QR device items).
