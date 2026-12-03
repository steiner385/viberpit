# ViberPit for Android — Design

**Date:** 2026-12-02
**Status:** Shipped. All four implementation plans are merged:
- #3609: foundations (shell, bridge, device token).
- #3613: actionable notifications over UnifiedPush.
- #3624: hands-free voice loop and live progress.
- #3655: share target, home-screen widget and add-server QR. The widget's count is the server's badge count, the same rule as the web Sessions badge.

Before a Play Store release, the owner still needs to:
1. **Signing:** set up a Play Console account and Play App Signing, then set the app-signing fingerprint in `VIBERPIT_ANDROID_CERT_SHA256` so `/.well-known/assetlinks.json` publishes it.
2. **Push:** put a VAPID key on the edge. Generate it with `python -m server.sessions.push --keygen`; push is off until then.
3. **On-device pass:** check these on a real phone:
   - ntfy delivery of a real permission card, with Approve/Deny/Reply from the shade and the lock screen;
   - passkey sign-in;
   - the voice loop on a real headset or in Android Auto;
   - share from real apps (several images, into an existing session);
   - the widget count rising on a real push;
   - a camera or Google Lens opening the `viberpit://connect` QR;
   - TalkBack.

   The "Not verified on a device" lists in `android/README.md` are the checklist.

Open follow-ups: #3653 and #3654.
**Topic:** A Play Store Android app that connects to a user's own self-hosted ViberPit server, with
100% feature parity with the web app plus native capabilities a browser cannot deliver.

## Intent and the why

The web app (installable PWA, `docs/superpowers/specs/2026-09-08-pwa-installable-shell-design.md`)
already serves phones. The owner wants a native Android app because three things are hard or
impossible from a browser tab, and they map onto ViberPit's two routine jobs (`PRODUCT.md`):
*answer what needs me* and *start and steer sessions*.

1. **Act from the notification shade.** Approve/deny a permission card and reply to a hand-back
   without opening anything; per-type notification channels; a live progress line for a working
   session.
2. **A hands-free voice loop.** Speak to sessions and hear what needs you, with the screen off,
   over Bluetooth/earbuds and Android Auto.
3. **Being part of the phone.** Share a screenshot/link/text from any app into a session; a
   home-screen widget showing the live needs-you count and session status.

The app is published on the Play Store; each user points it at **their own** ViberPit server.
The owner will keep it current as ViberPit changes: web and Android must always have 100% parity.

## Goals

- Every web capability is available in the app, always, with no Android release needed for a web
  change (parity by construction, not by discipline).
- The three native capability areas above, at release.
- Works against any self-hosted ViberPit server the user chooses, at any supported exposure tier
  (`server/auth/exposure.py`: tailnet, lan, public), and with more than one saved server.
- Notifications are delivered without a central service the project must operate.

## Non-goals

- Wear OS and biometric approval gates (considered; deferred to a later phase).
- Re-implementing any web screen natively. Native code is limited to the three capability areas and
  the shell itself.
- iOS. (The shell pattern would transfer, but it is not in scope.)
- Offline mode. ViberPit is a live controller (same reasoning as the PWA spec's non-goal).
- Multi-tenant servers. One server still has one operator plus trusted allowlisted peers; the Play
  Store widens *who runs a server*, not *how many people share one*.

## Anti-goals (would be a failure even if it technically works)

- **Parity drift.** Any native screen that duplicates a web screen and can fall behind it.
- **A second business-logic path.** Native actions (approve, deny, reply, prompt) must call the
  same HTTP endpoints the web app calls (`POST /api/sessions/{id}/permissions/{perm_id}`,
  `POST /api/sessions/{id}/prompt`, the decisions API in `server/api/pm.py`), never new
  Android-only endpoints with their own rules (constitution VI).
- **Weakening auth.** The app must not open a way in that the server's exposure tier would refuse
  from a browser (constitution IV).
- **Voice approving something dangerous unattended.** See "Voice loop safety".

## Constraints

- Constitution v1.2.0 (`.specify/memory/constitution.md`), notably IV (security-first,
  exposure-conditional auth), V (TDD + quality gates), VI (single source of truth).
- Self-hosted servers run **different ViberPit versions**. The app must cope with a server older or
  newer than itself.
- `PRODUCT.md` currently says "Mobile is still the web app — there is no native app and none is
  planned." This design changes that; `PRODUCT.md` and
  `docs/product/features/web-dashboard-mobile.md` must be updated in the same change that lands
  the app.
- Android passkeys: a native app (and its WebView) can only use a passkey for a relying party whose
  `/.well-known/assetlinks.json` names the app's package and signing-cert fingerprint.

## Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | **Native Kotlin shell hosting the chosen server's web UI in a WebView**, with native modules for notifications, voice, share and widget, talking to the server's API directly | Parity is automatic and per-server-version correct; no store release per web change. Scrolling/transitions feel web-like. | **Chosen** |
| B | Trusted Web Activity (Chrome-hosted PWA with a store listing) | Near-zero code, but the page runs in Chrome: no background voice service, no Android Auto, limited native integration. Fails two of the three reasons. | Rejected |
| C | Fully native Kotlin/Compose app | Best feel, but re-implements ~88k lines of `web/src` and every future web PR. 100% parity is not holdable. | Rejected |

Notification delivery was a second choice:

| | Delivery | Trade-off | Verdict |
|---|---|---|---|
| FCM via a relay the project runs | Most reliable; the project operates an always-on relay; Google sees metadata. | Rejected |
| **UnifiedPush** (ntfy or another distributor) | No central service; fits self-hosting. Users must install a distributor app. | **Chosen** |
| Persistent WebSocket in a foreground service | No third party; permanent notification, battery cost, may still be killed. | Rejected as the primary path |
| FCM relay + UnifiedPush | Best coverage; two delivery paths to build and test. | Rejected |

## Decisions made with the owner

- **Approach A** — native shell + the server's own web UI.
- **UnifiedPush** for notifications.
- **Voice narration speaks only what needs you** — hand-backs, questions/decisions and permission
  cards. It is silent while sessions work; it does not read transcripts or summaries.
- Release scope: notifications, voice loop, share sheet + widget. Wear OS / biometrics deferred.

## Design

### 1. The shell

**Status: QR add shipped (Plan 4).** The rest shipped in Plan 1.

- A single-activity Kotlin app. First run shows **Choose a server**: the user enters a URL (or scans
  a QR code shown in the web app's Settings). The app fetches `GET /api/config` to confirm it is a
  ViberPit server and reads its version and capabilities. Multiple servers can be saved; one is
  active at a time.
- The active server's web UI loads in an Android WebView **from the server itself** (not bundled
  assets). This is the parity mechanism: the app always shows exactly the UI that server ships.
- Navigation stays inside the WebView for the server's origin; any other origin opens in a Custom Tab.
- Existing web capabilities keep working in the WebView: file upload and camera capture (via
  `WebChromeClient.onShowFileChooser`), microphone for the existing dictation (`/ws/stt`), and
  WebSockets.

### 2. The bridge (the one parity seam)

The web UI and the native shell talk through a small, **versioned** JavaScript bridge. It is the
only place where web and native meet, so it is where parity is defined and tested.

- The web app detects the shell (`window.ViberPitAndroid` present) and, when present, **hands off**
  rather than duplicating: e.g. the Notifications setting shows "Managed by the Android app"
  instead of the Web Push toggle; dictation can use the native recognizer.
- The shell exposes to the web: bridge version, native capability list, "open voice mode",
  "register for notifications", "share target payload ready".
- The web exposes to the shell: navigate to a deep link (session, decision, permission card).
- Bridge version negotiation: the web code (served by the server) checks the shell's bridge version
  and degrades to plain-web behaviour for anything the installed app doesn't support. The shell
  checks the server's capability list and hides native features the server can't back. This is how
  an old app meets a new server and vice versa.
- The bridge's TypeScript side lives in `web/src/` beside the rest of the web app and is covered by
  vitest; the Kotlin side has its own unit tests; one contract file defines the messages.

### 3. Authentication

- The user signs in **inside the WebView** exactly as a browser would — tailnet identity (phone
  runs Tailscale) or passkeys on lan/public tiers. No new *sign-in* method; the device token below
  is minted only from an already signed-in session.
- Passkeys: the server serves `/.well-known/assetlinks.json` naming the app's package and signing
  fingerprint, so passkeys work in the app on any self-hosted server with no manual setup.
- Native modules call the API with the WebView's session cookie (shared via `CookieManager`), so
  native actions carry the same identity and the same authorization as the web.
- **Device token (owner decision).** Background work (notification actions, voice loop, widget)
  runs when no page is open and must survive cookie expiry. After the user signs in, the WebView
  asks the server (through the bridge, authenticated by the live session) to mint a **per-device
  token**:
  - stored in Android Keystore-backed storage, never in the WebView;
  - scoped to the background surface only: answer a permission card, reply/prompt a session, read
    the needs-you summary. It cannot change settings, accounts, permission rules or exposure;
  - bound to the identity that minted it, so its actions are authorized and audited as that
    identity through the same endpoints;
  - listed in web Settings ("Devices") with last-used time, and revocable there; revocation also
    deletes that device's push subscription;
  - on a tailnet server it is still minted, but tailnet identity already covers background calls.
  This is a new credential type: it needs a constitution IV security review
  (`security-self-review` skill) and must not be accepted by any route outside its scope. The
  existing `ccas1:` assistant token (`server/assistant/token.py`) is the closest prior art; the
  builder should reuse its validation path where it fits rather than add a parallel one.

### 4. Notifications (UnifiedPush)

- **Key fact (verified in code):** the server already sends standard Web Push (RFC 8291 encrypted,
  VAPID-signed) via `pywebpush` in `server/sessions/push.py:_webpush_sink`, to subscriptions stored
  through `POST /api/push/subscribe` (`server/api/push.py`). UnifiedPush endpoints accept exactly
  this format. So the app registers its UnifiedPush endpoint and keys through the **existing**
  subscribe endpoint; the server's send path is unchanged.
- **Server change required:** today's push payload is only `{title, body, url}`. Actionable
  notifications need structured fields: `kind` (permission / decision / hand_back / done / ci),
  `session_id`, `perm_id` or `proposal_id`, the tool name, and a `dangerous` flag. These are added
  to the payload for everyone (the web service worker ignores what it doesn't use), from the same
  `notify_event` call sites — no second notifier.
- **Native rendering:** one Android notification channel per `kind`, so the user sets sound and
  Do-Not-Disturb behaviour per type. Notifications group per session. `MessagingStyle` with a
  reply action, which also makes them work in **Android Auto**.
- **Actions:** permission → Approve / Deny (**Approve always is deferred**: it would mirror
  `POST /api/sessions/{id}/permissions/{perm_id}/always`, which the device token cannot reach, so
  Plan 2 ships Approve / Deny only — always-allow stays in the app); hand-back → inline text Reply (posts to
  `/prompt`); decision → open in app (decisions have options; too rich for a shade action).
- **Live progress:** moved to Plan 3 (needs the foreground service that holds the live connection);
  not shipped with Plan 2.
- **No distributor installed:** the app explains UnifiedPush and links to ntfy on the Play Store.
  Without one, notifications only arrive while the app is open.

**Status: shipped (Plan 2).** Structured payload + `permission_needed` + `clear` pushes; web
service worker Approve/Deny and clear; Android UnifiedPush registration, per-kind channels and
Approve/Deny/Reply actions. Known server-side gap: a Reply on a stale `needs_input` notification
(the session has already moved on) still posts its text as a new prompt; the server does not
check that the notification is current.

### 5. Hands-free voice loop

- Runs as a foreground service (visible "Listening for ViberPit" notification) so it survives the
  screen being off. Started from a **Quick Settings tile**, the in-app voice button, or a headset
  long-press (media session).
- **Speaks only what needs you:** when a permission card, decision or hand-back arrives, Android
  TTS reads a short form of it ("Session *pr-doctor* wants to run `git push`. Approve?").
- **Listens for the answer:** Android's on-device speech recognizer handles short commands
  ("approve", "deny", "skip", "reply …", "new prompt for <session> …"). Free-form replies can use
  the existing server Whisper STT (`/ws/stt`) when higher accuracy is wanted.
- Every voice action calls the same endpoints as the web and the notification actions.
- Respects audio focus (ducks for music, pauses for calls). Works with Bluetooth headsets and in
  Android Auto via the messaging notifications above.

**Voice loop safety (owner may override):** a permission the server marks dangerous cannot be
approved by voice while the phone is locked. The app says "That one needs you to unlock" and leaves
the card pending. Deny is always allowed by voice.

**Status: shipped (Plan 3).** Foreground voice service with the Quick Settings tile, web Voice/Follow
controls and a headset push-to-talk while it runs; spoken attention items; spoken approve/deny/skip/
reply with the dangerous-while-locked refusal; a live progress notification for a followed session;
a read-only device-token watch on `/ws`. On-device recognition first, falling back to the phone's
default recognizer (which may be network-backed); server Whisper is not wired. Deferred: "new prompt
for <session>" (Plan 4, needs a session directory read), starting voice from a headset while stopped
(Android does not route media buttons to a stopped app), voice answers to AskUserQuestion cards (route
not on `DEVICE_ROUTE_ALLOW`). Worker-daemon sessions are covered since #3619 fanned every host's
lifecycle events into the edge `/ws`.

### 6. Share sheet and widget

- **Share target:** the app accepts text, URLs and images from any app. The user picks *new session*
  or *add to an existing session*; the payload is handed to the web UI through the bridge, so the
  web's existing compose/attachment flow does the work (no native composer).
- **Widget:** a home-screen widget (Jetpack Glance) showing the needs-you count and the working /
  waiting session counts for the active server, tapping through to the right screen. It refreshes
  on push arrival and on a periodic WorkManager job; it reads an existing API (the needs-you data
  the web's attention surfaces already use).

**Status: shipped (Plan 4).** Share target (text, URLs, up to 5 images of 10 MiB, typed from the
bytes, held per server), the web share sheet (new or existing session), the Glance widget (host,
needs-you count, working / waiting; the count is the server's badge count from
`GET /api/sessions/attention`, the web Sessions badge rule locked by `triage-parity.json`; refresh on
push, token change and a 30 minute job) and add-a-server-by-QR (§1). Measured on an API 36 emulator
against a dev edge: ViberPit offered in the share sheet; a shared URL lands in the dispatch bar; a
shared image uploads and shows its chip; a zip named `.png` is refused; the widget placed from the
launcher shows the real counts and its tap opens the app; the add-server link asks before saving and
keeps the active server. Not measured: the existing-session share, a real permission card raising the
widget count (no agent credentials), and everything that needs a physical phone (real senders, the
camera or Lens scanning a QR, real launchers, Doze); `android/README.md` lists them.

### 7. Keeping parity ("maintained in real time")

- Because the UI is served by the server, **web changes need no Android work** — they appear in
  the app when the server updates.
- Android releases are only needed when the **shell, bridge or native modules** change. The bridge
  version negotiation (§2) makes those releases independent of server releases.
- CI: the Android project builds and runs its tests on every PR that touches it or the bridge
  contract; a contract test fails the web build if the TS bridge and the contract file disagree.
- Native modules may only call endpoints the web also calls. A test or lint enforces it by checking
  each native endpoint against the server's route table.

### 8. Repo and release

- Lives in this repo under `android/` (Gradle, Kotlin), so a bridge change and its web side land in
  one PR.
- Release to the Play Store via signed AAB from CI on a tag; the signing key is held outside the
  repo.

## Left to the builder

- Package name, app icon (reuse the existing mark), min SDK (suggest 28+), exact Gradle/Compose/
  Glance versions, UnifiedPush connector library version.
- The exact payload schema field names (follow existing server naming).
- Voice command grammar beyond the commands listed.
- Widget layout and sizes.
- How the QR code in web Settings encodes the server URL.

## Calls made during design review (owner may override)

A builder check raised these; each is settled as below.

1. **Passkeys need public verification.** Android verifies `assetlinks.json` through Google over
   public HTTPS with a valid certificate. So at release: **tailnet servers** (no passkeys needed —
   identity comes from Tailscale) and **public servers with a real certificate** are supported for
   sign-in. **lan-tier passkey sign-in** in the app is not promised at release; the first
   implementation task is a real-device spike (constitution III) checking WebView WebAuthn
   (`WebSettings` web-authentication support), the origin the server sees, and self-signed
   certificates. The server's WebAuthn expected-origins list may need the app's origin added; the
   spike decides. Self-signed certificates are not trusted by the WebView; that is a documented
   requirement, not something the app works around.
2. **Which events reach the phone:** exactly what the server's notification rules (#602) route to
   push today — the same rules the web uses, for parity. The builder must verify that permission
   cards and hand-backs pass through `notify_event`; any that don't get added there (one notifier,
   not a second). Subscriptions remain server-wide as today; a revoked device token removes its
   subscription.
3. **"Dangerous" for voice safety** is the server's existing dangerous-tool classification
   (`server/sessions/permissions.py`), computed once on the server and carried on the permission
   card (and the push payload) so web and app read the same flag. If the spike shows nearly every
   card is dangerous under the common permission modes, the rule tightens to "no voice approvals
   while locked" rather than inventing a second classifier.
4. **Oldest supported server:** the first server release that ships the capability list in
   `/api/config`. Against an older server the app runs **web-only** (WebView, no native
   notifications/voice/widget) with a banner saying which server version unlocks them.
5. **Play signing:** with Play App Signing, `assetlinks.json` must list Google's app-signing
   fingerprint; the server also lists a debug fingerprint only when an env setting opts in, so
   sideloaded debug builds work for development. **Owner action before release:** a Play Console
   developer account and app-signing enrolment.

## Spike findings (2026-12-02)

Throwaway Kotlin WebView app (AGP 8.13.1, androidx.webkit 1.14.0, `targetSdk` 36) on an
`android-36;google_apis;x86_64` emulator, loading a local dev edge (`VIBERPIT_DEV=1`, SQLite) through
an nginx loopback proxy that stamps `Tailscale-User-Login` (the dev edge otherwise returns 401 to
the emulator: there is no tailnet identity and passkeys cannot be enrolled locally, see item 10). Gradle
downloads from Google and Maven Central worked from this host. Each line is a measured fact or
"not measured - why".

**Step 1 - SPA, WebSocket, cookie (plain HTTP to `http://10.0.2.2:<port>`)**

1. Measured: the SPA shell loads and renders (Sessions page) in the stock WebView (Chrome
   133.0.6943.137 on the emulator image).
2. Measured: with default settings the SPA's `/ws` upgrade is refused with 403 and every
   `POST /api/*` write is refused with `ORIGIN_FORBIDDEN`, because `Origin: http://10.0.2.2:<port>`
   is not on the allowlist (`server/auth/origin.py:origin_allowed`; a non-loopback hostname is
   trusted only when it is a configured origin's host). With `VIBERPIT_ALLOWED_ORIGINS=http://10.0.2.2:<port>`
   the WebSocket opens (`SPIKEWS open /ws`, reconnects included).
3. Measured: the session cookie is `HttpOnly; SameSite=Strict; Secure` by default, and the WebView
   does NOT store a `Secure` cookie received over plain HTTP from `10.0.2.2`:
   `CookieManager.getCookie(origin)` returned `null` for the whole session. With
   `VIBERPIT_DEV_INSECURE_COOKIE=1` it returned `viberpit_session=<signed id>`. So `CookieManager`
   does expose the HttpOnly session cookie to native code, but only over HTTPS (or a plain-HTTP
   dev setting that the lan/public exposure policy refuses).
4. Measured: the same cookie over `http://localhost:<port>` (via `adb reverse`) loads under a
   secure context (`isSecureContext=true`); the HTTP `10.0.2.2` origin is not secure.
   Not measured: a `getCookie` read of a Secure cookie on `localhost` (that run used the insecure-cookie flag).

**Step 2 - WebView WebAuthn**

5. Measured: `WebViewFeature.WEB_AUTHENTICATION` is supported on WebView 133 and
   `setWebAuthenticationSupport(..., WEB_AUTHENTICATION_SUPPORT_FOR_APP)` takes effect (getter
   returned 1). Minimum WebView/webkit version: not bisected; 133 with androidx.webkit 1.14.0 works.
6. Measured: on `http://10.0.2.2:<port>` `window.PublicKeyCredential` is `undefined`
   (`isSecureContext=false`), so passkeys cannot work on a plain-HTTP non-localhost origin, and a
   bare IP is not a valid RP ID anyway. Passkeys need an HTTPS hostname (or `localhost`).
7. Measured: on `http://localhost:<port>` `navigator.credentials.create` reaches the Android
   Credential Manager sheet (`com.android.credentialmanager`), which offered only "Create passkey on
   another device" - the emulator has no Google account (0 accounts) and no passkey provider; setting
   a PIN screen lock did not change that. The ceremony could not be completed.
8. Not measured - why: the `clientDataJSON.origin` the WebView reports, because no credential was
   created (item 7). From the Credential Manager documentation, a WebView ceremony reports the web
   origin of the page (not `android:apk-key-hash:`, which is for native apps calling Credential
   Manager directly). This is unverified here and must be re-measured on a physical device with a
   Google account.
9. Read from code, not exercised (no ceremony asserted acceptance): `server/auth/webauthn.py:expected_origins()` is exactly
   `configured_origins()` (the Origin allowlist). It contains `http://localhost:<port>` when that
   is allowlisted and does NOT contain any `android:apk-key-hash:` value, so a native-style origin
   would be rejected; a web origin already in the allowlist is accepted.
10. Measured: a dev edge on loopback cannot enrol a passkey at all: `register/begin` returns 403
    `PASSKEY_ENROL_FORBIDDEN` (the human-sender gate treats a process on the edge host as an agent),
    so the full enrol-then-login ceremony needs a real tailnet-fronted or public edge. Not measured
    for that reason: end-to-end enrol and login.

**Step 3 - TLS**

11. Measured: a self-signed HTTPS dev edge does not load. `onReceivedSslError` fires with
    `SSL_UNTRUSTED` (error 3); with the default handler cancelling, `CookieManager` is empty.
12. Measured: an HTTPS `*.ts.net` URL (the dev host's own MagicDNS name, port 8443) loaded without
    any SSL error in the emulator, and the edge issued a `Secure` session cookie that
    `CookieManager.getCookie` returned. Inferred, not measured: that this works because the emulator
    NATs through a host that is on the tailnet. Not measured: a WebSocket over that URL, and a phone
    on a tailnet (the emulator is not a tailnet device). Side effect: that one GET (static manifest
    only) hit the owner's real edge and minted a 24 h app session for the host's identity.
13. NOT confirmed: the design assumption that tailnet servers need no passkeys because identity
    comes from Tailscale for a phone. The emulator is not a tailnet device, and the GET in item 12
    produced a host-identity session, not a phone identity. It needs a real phone on a tailnet.

**Calls made - confirmed or overturned**

- Call 1 (passkeys need public verification; self-signed not trusted): the call itself is
  unresolved. Android verifying `assetlinks.json` through Google over public HTTPS was not measured
  (needs a public HTTPS host and a Google account). Only adjacent WebView facts were measured:
  self-signed HTTPS is rejected (item 11) and plain HTTP has no WebAuthn (item 6). The spike-decided
  question of whether `expected_origins()` needs the app's origin is undetermined, pending a
  physical-device measurement (items 7, 8). Separately, the edge serves no
  `/.well-known/assetlinks.json` route today (no match under `server/`), so Plan 2 must add it.
- Call 2, 4, 5: not exercised by this spike (notifications, `/api/config` capabilities, Play signing).
- Call 3 (dangerous classification): not measured; the spike-conditional clause ("if the spike
  shows nearly every card is dangerous") is deferred to Plan 2.
- Design section 3 "shared via CookieManager": confirmed with the HTTPS caveat in item 3.

**Items for Plan 2's author (server and app changes)**

1. Origin allowlist: a self-hosted edge reached at a raw LAN IP or hostname must be in
   `VIBERPIT_ALLOWED_ORIGINS`, or the WebView gets a 403 on the WebSocket and every write (item 2).
   The app's "connect to server" step should surface that error rather than a blank page.
2. The app must require an HTTPS server URL (tailnet `*.ts.net` or a public certificate): plain
   HTTP loses the Secure cookie and has no WebAuthn (items 3, 6). Treat `http://` as a dev-only mode.
3. Add `/.well-known/assetlinks.json` (none exists today) per section 3 and call 5.
4. Passkeys inside the app: re-measure the origin and a full ceremony on a physical device with a
   Google account before promising lan-tier passkey sign-in (items 7, 8). Whether a server change
   is needed is undetermined; if a real device reports an `android:apk-key-hash:` origin,
   `expected_origins()` would need to admit it.

## Spike findings - voice (2026-12-02)

Throwaway Kotlin app (no AndroidX, AGP 8.13.1, `targetSdk` 36, `minSdk` 28; never committed) with a
`TileService`, a `Service` declared `foregroundServiceType="microphone|specialUse"`, a framework
`MediaSession`, a manifest `MEDIA_BUTTON` receiver and probes for `SpeechRecognizer`, `TextToSpeech` and
`KeyguardManager`. The images are `android-36;google_apis;x86_64` (Android 16) and
`android-33;google_apis;x86_64` (Android 13), run headless with `-no-window -no-audio`. **No
`android-34` image exists on this host**, so API 34 was not measured; API 33 stands in for "before the
FGS-type enforcement" and API 36 for "after". Tile clicks were driven with `adb shell cmd statusbar
click-tile` (a simulated click, not a finger tap), and keys with `adb shell input keyevent`. Each line
is a measured fact or "not measured - why".

**Step 1 - tile to microphone foreground service**

1. Measured, API 36: a tile click with the app in the background (launcher on top, process alive)
   starts the service (`startForegroundService` returns), but `startForeground` with the `microphone`
   type throws `SecurityException: Starting FGS with type microphone ... the app must be in the
   eligible state/exemptions to access the foreground only permission`, with `RECORD_AUDIO` granted.
   `microphone|specialUse` and `microphone` alone fail the same way; `specialUse` alone succeeds from the
   same click. The same call with the app in the foreground succeeds, so the tile click itself is not
   an exemption.
2. Measured, API 36: a tile whose click calls `startActivityAndCollapse(PendingIntent.getActivity(...,
   FLAG_IMMUTABLE))` to a translucent, `excludeFromRecents` activity that calls `startForegroundService`
   and `finish()` starts the `microphone|specialUse` service (`dumpsys` shows types `0x40000080`). **This
   is the entry point that works on API 36 (API 34/35 not measured)**; the tile must not start the microphone service itself.
3. Measured, API 33: the direct tile click starts `microphone|specialUse`, `microphone` alone and
   `specialUse` alone from the background without error, and the translucent-activity path works too. The
   restriction in item 1 is inferred (not measured) to come from the API 34+ foreground-service enforcement.
4. Measured, API 36: a `MEDIA_BUTTON` broadcast to a manifest receiver (see step 3, item 12) may start the
   `microphone|specialUse` service from the background (`startForeground ok type=both`). A headset
   button is therefore a second working entry point.
5. Not measured - a tile click with the keyguard showing (swipe or PIN): `cmd statusbar click-tile`
   delivered no `onClick` while the keyguard was up, and it was not retried by hand. Task 7 must check a
   real tap on a locked phone, including whether `startActivityAndCollapse` needs `showWhenLocked` or an
   `unlockAndRun`.
6. Measured, API 33 and 36: with the service running, the screen off and the keyguard showing (swipe, and
   PIN), `SpeechRecognizer.startListening` reaches `onReadyForSpeech`, and the service keeps running.
   Not measured - that audio is actually captured: the emulator ran with no audio device and the host
   has no loopback source, so every run ended with `onError=7` (`ERROR_NO_MATCH`) after about five
   seconds of silence and no recognized text was ever seen. Real capture with the screen off needs a
   physical phone.

**Step 2 - recognizer, TTS and keyguard**

7. Measured: `SpeechRecognizer.isRecognitionAvailable` and `isOnDeviceRecognitionAvailable` are both
   `true` on both images, and `createOnDeviceSpeechRecognizer` returns a recognizer without throwing. But
   on-device recognition is not usable out of the box: `startListening` on it fails immediately with
   `ERROR_LANGUAGE_UNAVAILABLE` (13). `checkRecognitionSupport` reports 0 installed languages on both
   images; API 36 lists 31 supported on-device languages including `en-US`, API 33 lists none. So
   `isOnDeviceRecognitionAvailable` does not mean the model is installed.
8. Measured: the fallback `createSpeechRecognizer` with no extras reaches `onReadyForSpeech` and then
   `ERROR_NO_MATCH` (silent input). The same recognizer with `EXTRA_PREFER_OFFLINE=true` also fails with
   error 13 on both images, so "prefer offline" does not fall back to online here; it fails. The default
   recognition service is `com.google.android.tts/...GoogleTTSRecognitionService`; the other installed
   implementation is `com.google.android.as/...AiAiSpeechRecognitionService`. Not measured: whether the
   default path used the network (the emulator had a route to the internet) or accuracy of any kind.
   `ListenerTest` and Task 6 must treat error 13 as "pick another recognizer", never as a retry.
9. Measured, API 33 and 36: `TextToSpeech` initialises (`SUCCESS`, engine `com.google.android.tts`) and
   speaks, with `onStart` and `onDone` firing, in every state tried: unlocked, swipe keyguard with the
   screen off, and PIN keyguard with the screen off. Not measured: that sound was audible (no audio
   device) and Bluetooth routing (step 5).
10. Measured, `KeyguardManager`, identical on API 33 and 36:

    | state | `isKeyguardLocked` | `isDeviceLocked` | `isKeyguardSecure` | `isDeviceSecure` |
    |---|---|---|---|---|
    | no lock screen (disabled), screen on or off | false | false | false | false |
    | swipe lock, screen off or keyguard showing | true | false | false | false |
    | PIN, screen off or keyguard showing | true | true | true | true |

    So `isDeviceLocked` is the value that is `false` under a swipe lock; Task 6's `LockState` should use
    `isDeviceLocked` (PIN-locked means true) if the rule is "locked means the PIN is needed", and
    `isKeyguardLocked` if a swipe lock must also count as locked. The no-lock row came from
    `locksettings set-disabled true`, the emulator's default.

**Step 3 - media buttons**

11. Measured, API 36: a framework `MediaSession` that is `setActive(true)` with a `STATE_PAUSED` or even
    `STATE_PLAYING` playback state and a callback does **not** receive `KEYCODE_HEADSETHOOK` or
    `KEYCODE_MEDIA_PLAY_PAUSE` (`dumpsys media_session` shows "Media button session is null"). It
    receives both, `ACTION_DOWN` and `ACTION_UP`, only once the app is also playing audio (a silent
    looping `AudioTrack` with `USAGE_MEDIA`) and the state is `STATE_PLAYING`. Delivery then continued with the
    screen off and a PIN keyguard. Not measured: whether a quieter keep-alive than a silent `AudioTrack`
    works, or what that does to battery. On API 33 a `STATE_PLAYING` session alone is enough (no audio
    track), and keys also arrived with screen off and a PIN. Task 7 must keep a silent track or an
    equivalent playing, and its `ListenerTest` cannot assume the session is the target by being active.
12. Measured, API 33 and 36: after the session is released (service stopped), a key reaches the app only if
    the session had called `setMediaButtonReceiver(PendingIntent)` while it was the media button
    session. The system remembers that receiver ("Last MediaButtonReceiver"), and a later key is delivered
    to it as a broadcast, **including when the app process was killed** (`am kill`; it was relaunched),
    with `ACTION_DOWN` then `ACTION_UP` and the `KeyEvent` in `EXTRA_KEY_EVENT`. With no remembered
    receiver, and just a manifest `MEDIA_BUTTON` receiver, nothing reaches the app. This is the deferred
    long-press start path; it works.
13. Measured: that `PendingIntent` must be `FLAG_MUTABLE`. With `FLAG_IMMUTABLE` the receiver is called but
    `EXTRA_KEY_EVENT` is `null`, because the system cannot fill the key in. Plan 3's "immutable
    PendingIntents" rule has to carve this one out: the receiver is non-exported (the system delivers
    through the PendingIntent), carries no data of its own, and must ignore any intent without a
    `KeyEvent` of the two expected codes.

**Step 4 - today's `/ws` refusal of a device token**

A dev edge on a free port (`VIBERPIT_DEV=1`, isolated HOME and SQLite file, `VIBERPIT_DEVICE_TOKENS_ENABLED=true`,
`VIBERPIT_RULES_TRUST_LOCAL_HOST=true`) was stopped afterwards; `127.0.0.1:8787` was not touched. The
token was a real `device`-scope token minted with `POST /api/assistant/tokens` (HTTP 201, from a loopback
request the dev edge treats as a human). The upgrades were made from the host (curl and the Python
`websockets` client), not from the emulator, with `Authorization: Bearer <token>` and no `Origin`.

14. Measured: the upgrade is refused with **HTTP 403, empty body, and no WebSocket close frame**. The
    socket is closed before it is accepted, so a client sees a failed handshake (the Python client
    raises `InvalidStatus 403`), not a close code 1008. A well-formed but unknown `ccas2:` token, and a
    request with no credential at all, get the same 403, so the status cannot tell "device token not yet
    admitted" apart from "bad token". Task 3's change flips only the first case.
15. Measured: the same socket with a plain browser identity (`Tailscale-User-Login`) and **no `Origin`**
    connects, so a missing `Origin` is not what refuses the device token; today it is
    `require_ws_identity` (`claims.scope != "act"` closes with 1008 and raises `HTTPException(403)`).
    Side effect to expect in Task 3's tests and in the logs: each refusal also logs a
    `RuntimeError: Unexpected ASGI message 'websocket.http.response.start', after sending
    'websocket.close'` traceback (uvicorn websockets-sansio), because the code closes and then raises. The
    client-visible result is still the 403 above. Task 5's `WatchSocket` must treat a failed handshake with
    status 403 as the "server not updated yet" case, and 401 as unknown (never seen here).
16. Not measured: a WebSocket from the emulator through `10.0.2.2` with OkHttp (the status comes from
    the server, and the host client reaches the same code path). The `Origin` allowlist was not
    exercised either, since no `Origin` is sent.

**Step 5 - Bluetooth**

17. Not measured - the emulator has no Bluetooth headset and none was available. Task 7's manual check on a
    real phone must cover: SCO or LE Audio input through `AudioManager.setCommunicationDevice`, and TTS
    output over A2DP (including the A2DP-to-SCO switch while listening, and returning to A2DP after). It
    must also cover the headset button, since item 12's delivery was only exercised through
    `input keyevent`, not a real AVRCP key.

**Calls made - confirmed or overturned**

- Plan 3's tile-starts-the-microphone-service assumption: **overturned on API 36**. The tile must open a
  translucent activity (item 2) or the service must be started from a media-button receiver (item 4).
- The `specialUse` type alone is fine from a tile on both versions (item 1, 3), which is what `FollowOnly`
  needs.
- Local on-device recognition: not available out of the box (item 7). Voice needs a recognizer that works
  without a downloaded model or has the user install the language pack, and the loop must not stall on error 13.
- The long-press start: confirmed, with a mutable `PendingIntent` (items 12, 13).
