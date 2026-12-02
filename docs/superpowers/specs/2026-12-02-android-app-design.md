# ViberPit for Android — Design

**Date:** 2026-12-02
**Status:** Draft (brainstorming) — pending owner approval, then an implementation plan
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

### 6. Share sheet and widget

- **Share target:** the app accepts text, URLs and images from any app. The user picks *new session*
  or *add to an existing session*; the payload is handed to the web UI through the bridge, so the
  web's existing compose/attachment flow does the work (no native composer).
- **Widget:** a home-screen widget (Jetpack Glance) showing the needs-you count and the working /
  waiting session counts for the active server, tapping through to the right screen. It refreshes
  on push arrival and on a periodic WorkManager job; it reads an existing API (the needs-you data
  the web's attention surfaces already use).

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
