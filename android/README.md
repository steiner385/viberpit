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
