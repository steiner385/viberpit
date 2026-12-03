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
  - Voice and progress cover only sessions hosted on the primary daemon until #3616 (worker-daemon
    lifecycle fan-in) lands.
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
