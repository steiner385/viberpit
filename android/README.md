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
  The server rejects a push endpoint already bound to another device token (`409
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
- Live progress notification and the foreground service are Plan 3.
