# ViberPit Android app

A native Kotlin shell (`com.viberpit.android`) that hosts the chosen ViberPit server's web UI in a
WebView and adds native capabilities (Keystore device token now; push, voice, share later).
Design: `docs/superpowers/specs/2026-12-02-android-app-design.md`.

## Build and test

JDK 17 required.

```bash
cd android
./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

The debug APK lands in `app/build/outputs/apk/debug/`. CI (`android` job in
`.github/workflows/ci.yml`) runs the same command and uploads the APK; it is advisory, not a
required check.

## Emulator dev loop

Run the server on the host (`VIBERPIT_DEVICE_TOKENS_ENABLED=true`) and point the app at
`http://10.0.2.2:<port>` (the emulator's alias for the host loopback). Install with
`./gradlew :app:installDebug`.

Minting the device token is human-only (`DEVICE_MINT_HUMAN_ONLY`): the server refuses it from any
caller it cannot attest is a person at the UI, and an emulator's requests arrive from a process on
the host itself, indistinguishable from an agent there. For the dev loop, also start the server with
`VIBERPIT_RULES_TRUST_LOCAL_HOST=true` in its **process environment** (`.env` is ignored for this
setting). That opt-in admits every process on the host to the human-only gates, agents included, so
use it only on a dev server, never on the edge.

## Rules

- **Bridge contract.** The JS bridge is a `WebViewCompat.addWebMessageListener` scoped to the
  server origin, main frame only. A bridge change edits `bridge-contract.json`, both sides
  (Kotlin here, `web/src/native/` there) and both contract tests in one PR.
- **Endpoints.** Native code calls only endpoints the SPA itself uses, authenticated through
  `DeviceAuth` (the `device`-scope token). Anything outside the server's `DEVICE_ROUTE_ALLOW`
  list is refused server-side; do not add native-only endpoints.
- **Push** goes through UnifiedPush (`org.unifiedpush.android:connector`, pinned in
  `gradle/libs.versions.toml`; the user installs a distributor such as ntfy). `push/PushRegistrar`
  subscribes the distributor's endpoint and RFC 8291 keys through the server's existing
  `POST /api/push/subscribe`, authenticated with the device token; the VAPID key comes from
  `GET /api/push/config`. The UnifiedPush instance name is the server origin.
- **Passkeys** need the server's `/.well-known/assetlinks.json`, which requires
  `VIBERPIT_ANDROID_CERT_SHA256` to be set to the app's signing-cert fingerprint.

## Push notifications

- **Distributor required.** Delivery is UnifiedPush; install a distributor such as ntfy and pick it
  in Android. With none installed, notifications only appear while the app is open.
- **VAPID required.** The server must have `VIBERPIT_VAPID_PRIVATE_KEY`/`VIBERPIT_VAPID_PUBLIC_KEY`
  set — generate them once with `python -m server.sessions.push --keygen` (raw base64url keys; a PEM
  private key fails every send). The app reads the public key from `GET /api/push/config` and
  registers nothing without it.
  The server rejects a push endpoint already owned by another identity (`409
  PUSH_ENDPOINT_TAKEN`). Revoking the device deletes its subscription; expired tokens are not pushed to.
- **Channels** (one per kind, so sound/Do-Not-Disturb is set per type): `permission`, `needs_you`,
  `decision`, `done`, `ci`, `other`.
- **Actions.** Permission cards: Approve / Deny. Hand-back (`needs_input`): inline Reply, targeted
  by a per-notification nonce. Decisions open the app. Action taps check that the saved server is
  the one that pushed. When the card is answered elsewhere the server sends a `clear` push on the
  same tag and the notification is removed. Tapping a notification deep-links in via a non-exported
  alias activity.
- **Not verified on a device.** The server half is covered by
  `server/tests/test_push_device_roundtrip.py` (RFC 8291 encrypt/decrypt of the structured payload);
  the Kotlin side has unit tests. No emulator run with a real distributor, no notification-shade
  check, and no approve/clear/revoke round trip has been done; do that before relying on it.

## Voice loop and live progress

A foreground service (`voice/VoiceService`, "Listening for ViberPit") holds one read-only watch
socket (`/ws` with the device token; the server's device watch forwards only `status` and
`attention` frames) and serves two features: the hands-free voice loop and the live progress
notification for a followed session.

- **Entry points.** The "ViberPit voice" Quick Settings tile (it hops through a transparent
  foreground activity because API 34+ refuses a microphone service started from a tile), the web
  UI's Voice and Follow controls (through the bridge: `startVoice`, `stopVoice`, `followSession`,
  `unfollowSession`), and a headset button while the service runs (push-to-talk). Stop is on the
  notification, the tile and the web.
- **What is spoken.** Only `attention` items (permission, hand-back, decision) and the snapshot
  line on start. Never transcripts or status changes. Commands: approve/allow, deny, skip, reply
  (read back, needs a spoken "send"). "Yes" never approves, and any negation voids a command.
- **Not governed by notification rules.** Notification rules and quiet hours govern push only:
  while voice is on it reads every permission card, hand-back and decision as it arrives, whatever
  the rules would do with the push. Turn voice off for quiet.
- **Bounded retries.** An item interrupted twice after it was read out in full (focus loss, a
  failed utterance, a recognizer error) is skipped ("Skipped. It's still in the app."); a refused
  announcement (focus refused, e.g. during a call) costs nothing, and a retried item still expires
  10 minutes after it arrived. Three items in a row skipped that way stop voice with "Voice
  stopped: speech recognition isn't working on this phone." After a reconnect, sessions that
  started waiting meanwhile are named once ("1 more session is waiting for you in the app.").
- **Lock rule.** A dangerous permission cannot be approved by voice while the keyguard is
  showing (read at the moment of acting): the app says "That one needs you to unlock." and the card
  stays pending. Deny is always allowed.
- **Recognizer.** `SpeechRecognizer` on-device first, falling back to the phone's default
  recognizer. The fallback may be network-backed, so audio may leave the phone through the system
  recognizer. Server Whisper (`/ws/stt`) is not used and still refuses device tokens.
- **Known limitations.**
  - Headset push-to-talk is best-effort: on API 36 the media session only receives keys while the
    app is the active player. Starting voice from a headset while the service is stopped is
    deferred. With nothing to talk back to (no item being handled or recently read out), the voice
    loop declines play/pause; whether Android then hands the key to the music app is not verified
    (the framework may simply drop it while our session is active), so this is on the phone list.
  - The web's Follow/Voice labels are page memory and can be stale after a reload or after a
    tile/notification stop.
  - The device watch snapshot exposes every session's id and status to a device token (a 3-key
    projection; the browser socket already broadcasts the same status frames). Accepted.
  - "New prompt for <session>" is Plan 4 (it needs a session directory read).
  - AskUserQuestion cards are announced and opened in the app, not answered by voice.

### Emulator check (2026-12-02, API 36 google_apis, dev edge behind a header-stamping proxy)

Measured: the device token mints on first load (201); starting voice from the tile creates the
foreground service (`microphone|specialUse`), speaks the snapshot line (TTS engine log events
only), shows the tile as On, and the "Listening for ViberPit" notification with Stop; an attention
frame is announced and the on-device recognizer then opens; a followed session shows "pr-doctor
 · Working" then "pr-doctor · Finished" in the shade; revoking the device ends the service (about
95 s after the revoke in that run, on a socket fed by a stand-in watch server, so the 60 s
revalidation bound is not confirmed).

Not measured: a spoken answer (the emulator has no audio input and no language pack, recognizer
error 13), the lock-rule refusal under a real keyguard, a real permission card (no live Claude
credentials were used), and the SPA's own Follow menu click (the bridge call was sent from the
page's JS instead; there was no session on the dev edge). The attention and status frames came from
a stand-in server; the real watch handler is covered by server tests.

### Verify on a phone

Bluetooth SCO input and A2DP output; a real lock screen and a tile tap under the keyguard; the
progress notification's chronometer; headset push-to-talk; headset PLAY_PAUSE passthrough to a
music app when voice has nothing to talk back to; whether the 3 s focus retry barges into
navigation prompts or a VoIP call; that a broken recognizer skips a card after two tries and, after
three such cards, stops voice with "Voice stopped: speech recognition isn't working on this phone."
(on the emulator, before the cap, a card repeated about every 6 s forever because the recognizer
errored).

## Share target

ViberPit appears in the system share sheet for plain text and images (`ShareActivity`, no UI of its
own). Text, a URL, or up to 5 images of up to 10 MiB each are copied to app-private storage, then
`WebHostActivity` opens on top and the web UI shows a "Share to ViberPit" sheet: **New session**
fills the dispatch bar, **an existing session** fills that session's composer. The web's own
compose and attachment flow does the rest, so nothing is sent until the user presses Create or
Send.

- **Untrusted input.** Image types are decided from the file's first bytes, never from the sender's
  MIME type or file name; anything that is not an allowed image is skipped with a toast. The shared
  text and file names render as text. A share is held for the server it was made for, up to 10
  minutes; it is offered again if the user switches back to that server in time. It needs a saved server and a device token; with none, the app says so.
- **Which server.** The share belongs to the active server. The page hands it to the web UI only
  when the page's origin is that server.

### Emulator check (2026-12-03, API 36 google_apis, dev edge behind a header-stamping proxy)

Measured: ViberPit is offered in the share sheet for `text/plain`. A shared URL with text opens the
sheet showing the text; **New session** puts it in the dispatch bar. A shared image shows a
thumbnail; **New session** uploads it (`POST /api/attachments` 201) and shows the chip with its file
name. A `.zip` named `.png` is refused with "1 item couldn't be shared: only images up to 10 MB".
An image the app was not granted read access to is refused the same way and nothing is stored.

Not measured: the existing-session path (the dev edge has no usable agent account, so no session
could be created or listed), several images in one share (`am start` cannot pass a URI list), the
permission-grant path of a real sending app (the images were shared by URI grant from `adb shell`),
a share made while the open WebView shows a different server than the active one (not reachable
through the UI: switching server in the picker replaces the one host activity), Chrome, Photos and
a file manager as senders.

### Not verified on a device

Sharing from Chrome, Photos, a file manager and a messaging app on a physical phone (their grants,
HEIC and very large camera images, `ClipData` lists); the share-sheet ranking and direct-share
placement; a share while the app is in the background on a low-memory phone; the toast copy under
TalkBack.

## Widget

A home-screen widget (Jetpack Glance, 2 x 1 and up) shows the active server's host, **N need you**
and "N working · N waiting". The count is the server's badge count, `GET /api/sessions/attention`:
the same rule as the web Sessions badge, locked by `web/src/session/triage-parity.json` on both
sides. Tapping opens the app on the active server: on the single session when exactly one needs you,
otherwise on the sessions list when there are counts; on the start page when signing in, when the
server is too old, or when there are no counts; and on the server picker when no server is saved. States: "Choose a server" (none saved), "Open ViberPit to sign in" (no token or a 401),
"Update ViberPit on <host> for the widget" (an older server), and "Updated N min ago" when a
refresh fails. The widget never shows session names or ids.

It refreshes on a push (coalesced, so a burst makes one fetch), when the active server or token
changes, and on a 30 minute WorkManager period. It uses the device token only; a 401 clears the
token, the same as everywhere else.

### Emulator check (2026-12-03, API 36 google_apis, dev edge behind a header-stamping proxy)

Measured: placing the widget from the launcher picker on a signed-in server shows
"localhost / Nothing needs you / 0 working · 0 waiting" from the real `/api/sessions/attention`;
tapping it brings WebHostActivity to the front. Earlier checks (Plan 4 Task 7, own AVD): picker
preview, "Choose a server" with none saved, sign-in state after a revoke, a stand-in reply of
"1 needs you" rendering with its tap opening that session, and "Updated 40 min ago" with the server
stopped.

Not measured: the count rising within seconds of a real permission card (no agent credentials, so
no real needs-you session and no UnifiedPush distributor), and the periodic job on a real clock.

### Not verified on a device

How it looks and resizes on real launchers (Pixel, Samsung One UI, Nova), with a dark theme and
dynamic colour; the rounded corner below Android 12; the lock-screen widget (it is `home_screen`
only); battery impact of the 30 minute job under Doze and App Standby; the "Updated N min ago" text
staying current (it only changes when the widget redraws).

## Add a server by QR

The web Settings page, in a browser, has an "Android app" card that shows the server's address as
a QR code with a Copy button. Scanning it with the phone camera or Google Lens opens `viberpit://connect?server=<origin>`,
which `MainActivity` handles. The link is only a suggestion: the app shows "Add <origin>?" with the
host in bold, probes `GET /api/config` and saves the server only after the user taps Add. With
another server active, adding does not switch to it ("You're using <current>. Adding doesn't switch
until you choose it."). Links that are not a ViberPit link, name two servers, use plain HTTP to a
public host, or carry an over-long host are refused with the normalizer's message. The QR draws in
the page, never from a third party, and is hidden inside the app itself.

### Emulator check (2026-12-03, API 36 google_apis)

Measured: a `viberpit://connect` link with no server saved asks, then adds and opens the server on
Add; with a server active it shows the note, saves the second server and keeps the first active,
and the picker's server switch then loads the second. Earlier (Plan 4 Task 8, own AVD): a refused
`http://evil.example`, a repeated `server=` parameter, and the rendered QR decoding to the exact
link with `zbarimg`.

### Not verified on a device

The system camera and Google Lens opening the link from a real QR (the app is exported for this);
how the dialog reads under TalkBack; a QR scanned from a screen in strong light; the Copy button
over a plain-HTTP tailnet address (the Clipboard API is missing there, so the button is hidden and
the address stays selectable).
