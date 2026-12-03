# ViberPit for Android — Plan 3: Hands-free voice loop and live progress

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With the screen off and earbuds in, the phone tells the user what needs them, and only that: permission cards, hand-backs and decisions. It also takes their spoken answer (approve, deny, skip, reply …), and it keeps one ongoing notification showing whether a followed session is still working.

**Architecture:** A foreground service holds one live, read-only WebSocket to the server's existing `/ws`, authenticated with the device token. The server gains two things. First, a **device watch mode** on `/ws`: read-only, with no attach and no client frames, forwarding only projected `status` frames and a new `attention` frame. Second, the `attention` frame itself, published on the existing lifecycle bus from the same decision points that send the Plan 2 pushes and carrying the same payload shape. On the phone, a pure core (command parser, spoken text, safety policy, queue) is driven by a coordinator over thin Android adapters: TextToSpeech, SpeechRecognizer, audio focus, Bluetooth, keyguard, MediaSession and a Quick Settings tile. Every answer goes through Plan 2's `ActionClient`, which uses the SPA's own HTTP endpoints via `DeviceAuth`.

**Tech Stack:** Python/FastAPI (WebSocket), Kotlin, OkHttp WebSocket (already a dependency), Android `TextToSpeech`, `SpeechRecognizer` (on-device where available), `AudioFocusRequest`, `AudioManager.setCommunicationDevice`, `TileService`, framework `MediaSession`, JUnit4 + Robolectric + MockWebServer, and vitest for the web half of the bridge.

**Spec:** `docs/superpowers/specs/2026-12-02-android-app-design.md`: §5 "Hands-free voice loop", "Voice loop safety", §4's live-progress note, "Calls made" 3, and the Spike findings. Plans 1 (#3609) and 2 (#3613) are merged. They provide `DeviceAuth`, `DEVICE_ROUTE_ALLOW`, the bridge (`android/bridge-contract.json` v1), the structured push payload (`PushPayload`), `ActionClient`/`ActionOutcome` and the channels.

**Plan 3 of 4.** Plan 4 is the share target and the widget.

## Decisions this plan makes (owner may override at review)

1. **Live data comes from `/ws`, not from push.** The voice loop could have been fed by the Plan 2 UnifiedPush payloads, but that would make voice depend on a distributor and a VAPID key, which the owner's live edge doesn't have yet. It would also leave live progress with no source. The spec already gives the foreground service "the live connection". One socket therefore serves both features. Push is unchanged and still the path when voice is off.
2. **Constitution IV: the device token on `/ws`, read-only.** Plan 1 refused device tokens on every socket, because `/ws` carries mutating frames (prompt, permissionResponse, setPermissionMode, command…). Plan 3 admits a device token **only on `/ws`** (never `/ws/stt`), and only in a separate watch handler, under these rules:
   - it never reads a client data frame (any frame closes it with 1008);
   - it never attaches to a session or receives transcript events;
   - it forwards only `status` (projected to five keys) and `attention` frames. That is a strict subset of what the same identity's browser socket already receives, and an `attention` frame carries no tool input, by the same rule as the push payload;
   - it re-validates the token every 60 s and closes when the token is revoked;
   - at most 2 concurrent watch sockets per token.

   **Accepted exposure:** the watch snapshot gives a device token every session's id and status (a 3-key projection). The browser socket for the same identity already broadcasts the same status frames, so this adds no new information to that identity.

   Every *answer* still goes over HTTP through `DEVICE_ROUTE_ALLOW`, audited `via="android-device"`. This is not an Android-only endpoint: it is the SPA's own `/ws` with a narrower mode for a narrower credential.
3. **On-device recognition only.** Short commands and free-form replies both use the phone's `SpeechRecognizer`. Server Whisper (`/ws/stt`) is not wired up, so `/ws/stt` keeps refusing device tokens. *The autopilot chose this, not the owner; it is the recommended option, and it can be revisited.*
4. **Voice never approves on "yes".** Approve needs the explicit verbs "approve" or "allow", and any negation voids the command. A Reply is read back and needs a spoken "send" before it posts.
5. **Deferred, with reasons:**
   - **"New prompt for <session> …"** needs a session directory by name, which the device scope can't read. It belongs with Plan 4's widget read.
   - **Starting voice from a headset long-press while the service is stopped** depends on media-button routing that Android doesn't guarantee to a stopped app. Task 1 measures it. While the service runs, the headset button is push-to-talk.
   - **Answering AskUserQuestion cards by voice.** They are announced and opened in the app, not answered by voice, because the questions route is not on `DEVICE_ROUTE_ALLOW`.
   - **Android Auto** needs no new work: Plan 2's MessagingStyle notifications already reach it.

## Global Constraints

- The voice loop speaks **only** `attention` items: `permission_needed`, `needs_input` and `decision_needed`. It never speaks transcripts, summaries, status changes or `session_ended`. It is silent while sessions work.
- **Voice safety:**
  - When `dangerous` is true and the keyguard is showing (`KeyguardManager.isKeyguardLocked`, read **at the moment of acting**), Approve is refused with the exact copy **"That one needs you to unlock."**, and the card stays pending.
  - Deny is always allowed.
- Native code calls only endpoints the SPA calls, always with the device token (`DeviceAuth`). Answers reuse `ActionClient.perform(ActionRequest)` and the `ActionOutcome` copy unchanged.
- `DEVICE_ROUTE_ALLOW` gains **no** rows in this plan.
- The bridge contract stays `version: 1`. Methods are additive: `startVoice`, `stopVoice`, `followSession`, `unfollowSession`. The web calls them only when `capabilities()` contains `"voice"`. The `nativeApp` block in `/api/config` gains `"voiceWatch": true`, and an app talking to a server without it hides voice and follow.
- The native WebSocket sends **no `Origin` header** (`server/auth/origin.py:scope_refusal` lets an Origin-less upgrade through, as it does for the CLI).
- Stable new channel ids: `voice` ("Voice loop", low) and `progress` ("Session progress", low). Plan 2's ids are unchanged.
- All PendingIntents are immutable. The service, tile and receivers are not exported, except where Android requires export (the `TileService` binds with `BIND_QUICK_SETTINGS_TILE`).
- Nothing spoken or recognized is logged. `toString()` of any item or command carries only its kind and tag, as `PushPayload` does.
- New settings take the `VIBERPIT_` prefix. There is no schema change in this plan.
- Gates before the PR: the four-step server gate, the full web gate (including `npm run budget`) and the Android gate. Give every Android task and Task 3 a **security-weighted** review.

## Review Focus

1. **A card answered elsewhere while it is being spoken, or while the phone waits for the answer:**
   - A `clear` frame stops the speech mid-sentence and says "That one was answered."
   - An answer that still lands after the clear gets 404/409 and says "Already answered". Nothing is approved twice.
   → Tasks 4 and 6.
2. **A misheard or hedged command**, such as "don't approve", "approve?", "yes", or the TV talking in the background: it never approves. The loop asks once more, then says "Skipped. It's still in the app." → Task 4.
3. **The phone locks between the question and the answer**, on a dangerous card: the lock state is read when acting, not when speaking, so the approve is refused. → Tasks 4 and 6.
4. **The socket drops** (Wi-Fi to cellular, an edge or daemon restart) **or the token is revoked:**
   - The socket reconnects with backoff, and the follow notification shows "Reconnecting…" rather than a stale "Working".
   - The server's snapshot on reconnect corrects the state.
   - A refusal triggers `DeviceAuth.revalidate`, which clears the token only on a real 401. The service then stops with **"Sign in to ViberPit to use voice"**.
   → Tasks 3 and 5.
5. **A phone call or another app takes audio focus mid-item:** speaking and listening stop at once, and the item goes back to the head of the queue. It is re-spoken once focus returns. Music is ducked, never paused for good. → Task 6.

---

### Task 1: Device spike (throwaway, findings only)

Verify, before code depends on them, the Android behaviours this plan assumes (constitution III).

**Files:**
- Modify: `docs/superpowers/specs/2026-12-02-android-app-design.md`. Append `## Spike findings — voice (2026-12-xx)`.
- Scratch (not committed): `/tmp/android-voice-spike/`. Use your **own** AVD (`android-36;google_apis` and `android-34`). Never use `cairn_api36`, and never touch `127.0.0.1:8787`.

- [ ] **Step 1:** Build a minimal app with a `TileService` that starts a foreground service declared `foregroundServiceType="microphone|specialUse"`. Record on API 34 and 36:
  - whether a tile click may start it (with the microphone type) while the app is in the background;
  - whether `SpeechRecognizer` then captures with the screen off **and** the keyguard showing.
- [ ] **Step 2:** Record:
  - `SpeechRecognizer.isOnDeviceRecognitionAvailable` and `createOnDeviceSpeechRecognizer` on the image, and the fallback `createSpeechRecognizer` + `EXTRA_PREFER_OFFLINE` result;
  - whether `TextToSpeech` speaks while locked;
  - what `isKeyguardLocked` and `isDeviceLocked` report with no lock, a swipe lock and a PIN.
- [ ] **Step 3:** With a framework `MediaSession` active in the service, send `adb shell input keyevent KEYCODE_HEADSETHOOK` and `KEYCODE_MEDIA_PLAY_PAUSE`. Record whether the session receives them, and whether they reach the app at all once the service has stopped (this is the deferred long-press start).
- [ ] **Step 4:** Against a dev edge on a free port, open an OkHttp WebSocket to `/ws` with `Authorization: Bearer <device token>`. Record today's refusal: the HTTP status of the failed upgrade and the close code. Task 3 and Task 5 rely on that value.
- [ ] **Step 5:** Record Bluetooth as **not measured — the emulator has no BT headset**, unless one is available. Name what Task 7's manual check must cover on a real phone: SCO input via `setCommunicationDevice`, and TTS output over A2DP.
- [ ] **Step 6:** Append the findings, each one a measured fact or "not measured — why". If Step 1 shows a tile cannot start a microphone service from the background, say which entry point works (for example, the tile launching a translucent activity that starts the service), and update Task 7's interface note in this plan before Task 7 starts. Commit: `docs(android): voice spike findings`.

---

### Task 2: `attention` frames on the lifecycle bus

**Files:**
- Modify: `server/sessions/push.py` (add `attention_frame`, `attention_clear_frame`, and make `_webpush_payload` share the builder)
- Modify: `server/sessions/orchestrator.py`:
  - the `permission_needed` site (`_notify_permission_card`, ~11333) and `_on_permission_settled` (~11320);
  - `_maybe_push` (~11254, for `needs_input` and its latch clear);
  - the `decision_needed` site (~18556).
- Modify: `server/sessions/status.py` (add `status_phase`)
- Test: `server/tests/test_attention_frames.py`, plus `web/src/ws/client.attention.test.ts` (the SPA ignores the new frame)

**Interfaces:**
- `attention_frame(event_class, title, body, *, url, session_id, kind_fields) -> dict` returns `{"type": "attention", **_webpush_payload(title, body, url, _structured_fields(event_class, session_id, kind_fields))}`. The keys and the 140-character body bound are the push payload's own, so there is no second shape.
- `attention_clear_frame(tag: str) -> dict` returns `{"type": "attention", "kind": "clear", "tag": tag}`.
- The orchestrator publishes with the existing `_publish_event`, through one private helper, `_publish_attention(...)`, called at each site listed above **before** rule routing. Rules and quiet hours govern push delivery, not the live feed. Specifically:
  - The permission frame is published for every card.
  - The clear frame is published on every settle, whether or not a push went out.
  - `needs_input` is published where `_maybe_push` would fire it, and its clear (tag `session:<id>:needs`) where the latch clears. The permission-only wait is **always** skipped for frames, because the permission frame already covers it.
- `status_phase(status: str) -> Literal["working", "needs_you", "finished", "other"]`, defined once in `server/sessions/status.py` from the existing sets: `MID_TURN_STATUSES` gives `working`, `PUSH_STATUSES` gives `needs_you`, and `SESSION_FINISHED_STATUSES` gives `finished`. Move `PUSH_STATUSES` and `SESSION_FINISHED_STATUSES` into `status.py` if importing them from the orchestrator would cycle, leaving re-exports and no second copy.

- [ ] **Step 1: Write the failing tests:**
  - `test_permission_card_publishes_attention_frame`: subscribe with `orch.subscribe_events()`, pend a `Bash` card, and assert a frame with `type == "attention"`, `kind == "permission_needed"`, `permId`, `sessionId`, `tool == "Bash"`, `dangerous is True`, `tag == f"perm:{permId}"` and `len(body) <= 140`.
  - `test_attention_frame_matches_push_payload`: the frame minus `type` equals the payload `_webpush_sink` receives for the same card.
  - `test_settle_publishes_clear_even_when_push_suppressed`: a rule ignores `permission_needed`, yet the clear frame is still published.
  - `test_hand_back_publishes_needs_input_with_handback_true`, and `test_leaving_needs_you_publishes_needs_clear`.
  - `test_permission_only_wait_publishes_no_needs_input_frame`.
  - `test_decision_needed_publishes_proposal_id`.
  - `test_attention_frame_has_no_tool_input`: the card input holds a long secret-like string, which appears in no frame value.
  - `test_status_phase` covers every status string `server/sessions/status.py` knows, plus an unknown string, which gives `other`.
  - vitest `client.attention.test.ts`: an `attention` frame and a `statusSnapshot` frame reach no listener and do not throw.
- [ ] **Step 2:** Run `pytest server/tests/test_attention_frames.py -v`. Expect FAIL.
- [ ] **Step 3:** Implement. Publishing must never raise into the permission path, following `_on_permission_settled`'s pattern.
- [ ] **Step 4:** Run the new tests, then `pytest server/tests -k "push or notify or permission or status" -n 4`, then ruff and mypy, then `(cd web && npx vitest run src/ws)`.
- [ ] **Step 5:** Commit: `feat(sessions): attention frames on the lifecycle bus`.

---

### Task 3: Device watch mode on `/ws`

**Files:**
- Create: `server/bridge/device_watch.py`
- Modify: `server/auth/middleware.py` (`require_ws_identity`, ~787), `server/bridge/ws.py` (`ws_endpoint`: branch right after `accept()`), `server/api/config.py` (`nativeApp.voiceWatch`)
- Test: `server/tests/test_device_watch_ws.py`

**Interfaces:**
- `require_ws_identity` behaviour:
  - A `Bearer ccas2:` token whose scope is `device` is validated with `_validate_user_token(token, family="device")` behind `device_tokens_enabled`.
  - It is admitted **only** when `websocket.url.path == "/ws"`. On `/ws/stt` it is refused exactly as today.
  - On success it sets `websocket.state.via = "android-device"`, `websocket.state.device_token_id`, `websocket.state.device_watch = True` and `auth_method = "bearer"`.
  - Every other token path is unchanged.
- `ws_endpoint`: when `websocket.state.device_watch` is set, it delegates to `await serve_device_watch(websocket, orchestrator, token=…)` and returns. None of the attach/prompt machinery is created.
- `serve_device_watch(websocket, orchestrator, *, token: str, revalidate_s: float = DEVICE_WATCH_REVALIDATE_S) -> None`:
  - Sends `{"type": "statusSnapshot", "sessions": [{"sessionId", "status", "phase"}]}` first. It comes from `await orchestrator.list_sessions()`, the same call `GET /api/sessions` makes, so it works on the fleet/remote orchestrator. Archived and assistant sessions are excluded.
  - Then forwards from `subscribe_events()`:
    - `status` frames, projected to exactly `{type, sessionId, status, phase, updatedAt}`;
    - `attention` frames, unchanged;
    - nothing else.
  - Any received data frame → close 1008.
  - Every `revalidate_s` (60), re-runs `_validate_user_token`; if it fails → close 1008.
  - `unsubscribe_events` and `cancel_and_reap` in `finally`.
- `DEVICE_WATCH_MAX_PER_TOKEN = 2`: a third concurrent socket for the same token id is closed with 1013. A process-local counter is enough, since one edge serves `/ws`.
- `GET /api/config`: `nativeApp.voiceWatch = True` (omitted with the rest of `nativeApp` for display scope).

- [ ] **Step 1: Write the failing tests** (TestClient WebSocket, existing device-token fixtures from `test_device_tokens.py`):
  - `test_device_token_opens_watch_socket_and_gets_snapshot`.
  - `test_watch_forwards_projected_status`: publish a status frame with `handBackReason`, `pausedReason` and so on. The watch frame has exactly the five keys, and `phase` is correct.
  - `test_watch_forwards_attention_and_drops_other_lifecycle_frames`: `rotated` and `updatePending` are not forwarded.
  - `test_watch_closes_on_any_client_frame`: send `{"type": "prompt", …}` and `{"type": "attach", …}`. Each closes with 1008, and no prompt reaches the orchestrator fake.
  - `test_device_token_refused_on_ws_stt`.
  - `test_device_token_refused_when_device_tokens_disabled`.
  - `test_revoked_token_closes_open_watch`: `revalidate_s=0.05`, revoke through the API, and the socket closes with 1008.
  - `test_third_watch_socket_for_same_token_refused`.
  - `test_act_token_ws_path_unchanged` and `test_browser_ws_unchanged` (regression).
  - `test_native_app_voice_watch_flag`.
- [ ] **Step 2:** Run `pytest server/tests/test_device_watch_ws.py -v`. Expect FAIL.
- [ ] **Step 3:** Implement. Use `server/aio.py:cancel_and_reap` for the forwarder (core.md cancel rule).
- [ ] **Step 4:** Run the new tests, then `pytest server/tests -k "ws or device or middleware or config" -n 4`, then ruff and mypy.
- [ ] **Step 5:** Invoke `security-self-review` on the diff. It is a credential gaining a socket, so check revocation, frame projection, the `/ws/stt` refusal and the connection cap. Fix anything it finds, with a test. Commit: `feat(ws): read-only device watch mode on /ws`.

---

### Task 4: Android — voice core (pure Kotlin)

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/voice/VoiceCommand.kt`, `voice/SpokenText.kt`, `voice/VoicePolicy.kt`, `voice/AttentionQueue.kt`
- Test: `voice/VoiceCommandTest.kt`, `voice/SpokenTextTest.kt`, `voice/VoicePolicyTest.kt`, `voice/AttentionQueueTest.kt` (plain JVM)

**Interfaces:**
- `sealed interface VoiceCommand`: `Approve`, `Deny`, `Skip`, `Repeat`, `Send`, `Cancel`, `Reply(text: String)`, `Stop`, `Unknown`. `VoiceCommand.parse(utterance: String): VoiceCommand` works on lower-cased, trimmed, punctuation-stripped text:
  - Approve: exactly `approve`, `allow`, `approve it`, `allow it`.
  - Deny: `deny`, `reject`, `block`, `deny it`.
  - Skip: `skip`, `later`, `next`.
  - Repeat: `repeat`, `say again`, `again`.
  - Send: `send`, `send it`.
  - Cancel: `cancel`.
  - Stop: `stop listening`, `voice off`.
  - Reply: an utterance starting with `reply`, `answer` or `tell it`, followed by non-empty text. The text keeps its original casing.
  - Any negation token (`don't`, `do not`, `not`, `never`, `no`) anywhere in a non-Reply utterance gives `Unknown`. So do a trailing `?` in the raw input and bare `yes`/`okay`/`sure`.
  - `toString()` never includes Reply text.
- `SpokenText.announce(item: PushPayload, locked: Boolean): String`. The body has Markdown, backticks and URLs stripped, then a suffix per kind:
  - `permission_needed`: `"<body>. Approve or deny?"`; when `dangerous && locked`: `"<body>. That one needs you to unlock to approve. Say deny, or skip."`
  - `needs_input` with `handBack`: `"<body>. Say reply and your answer, or skip."`; without `handBack`: `"<body>. Open ViberPit to answer."`
  - `decision_needed`: `"<body>. Open ViberPit to decide."`
  - Also `SpokenText.readBack(text) = "Sending: <text>. Say send or cancel."`, `SpokenText.outcome(ActionOutcome) = outcome.copy`, `SpokenText.cleared = "That one was answered."`, `SpokenText.skipped = "Skipped. It's still in the app."`, and `SpokenText.started(needsYou: Int)`:
    - 0: `"Voice is on. I'll tell you when something needs you."`
    - 1: `"Voice is on. 1 session is waiting for you in the app."`
    - n: `"Voice is on. <n> sessions are waiting for you in the app."`
- `VoicePolicy.decide(item: PushPayload, command: VoiceCommand, locked: Boolean): VoiceDecision`. It returns `Act(ActionRequest)`, `Refuse(copy)`, `ConfirmReply(text)`, `Next`, `AskAgain` or `StopLoop`, and is the only place the safety rule lives:
  - Approve on `dangerous && locked` gives `Refuse("That one needs you to unlock.")`.
  - Approve or Deny need `item.canAnswerPermission`.
  - Reply needs `item.canReply`. It gives `ConfirmReply`; only a following `Send` gives `Act(reply)`.
  - Everything else not applicable gives `AskAgain`.
  - It builds requests with `ActionRequest.approve/deny/reply` from Plan 2.
- `AttentionQueue`:
  - `offer(item)`: FIFO; a same-tag offer replaces the item in place; at most 20 items, dropping the oldest.
  - `clear(tag): Boolean`: true if the cleared item is the current head.
  - `next(): PushPayload?`, `requeueFront(item)`, and `expire(now)`, which drops items older than 10 min.
  - Only the kinds `permission_needed`, `needs_input` and `decision_needed` are accepted; `offer` ignores anything else.

- [ ] **Step 1: Write the failing tests**, including these Review Focus 2 and 3 cases:
  - `parse("don't approve") == Unknown`, `parse("approve?") == Unknown`, `parse("yes") == Unknown`, and `parse("Reply use the main branch") == Reply("use the main branch")`;
  - `decide(dangerous, Approve, locked=true)` is `Refuse("That one needs you to unlock.")`;
  - `decide(dangerous, Deny, locked=true)` is `Act(deny)`;
  - `decide(nonDangerous, Approve, locked=true)` is `Act(approve)`;
  - a Reply without a following Send never produces `Act`;
  - Approve on a `needs_input` item gives `AskAgain`;
  - the queue replaces same-tag items, a head clear reports true, `session_ended` is ignored, and expiry works;
  - `announce` strips a URL and backticks.
- [ ] **Step 2:** Run `(cd android && ./gradlew :app:testDebugUnitTest --tests 'com.viberpit.android.voice.*')`. Expect FAIL.
- [ ] **Step 3:** Implement. **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit: `feat(android): voice command grammar, spoken copy and safety policy`.

---

### Task 5: Android — watch socket client

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/voice/WatchSocket.kt`, `voice/WatchFrame.kt`
- Test: `voice/WatchSocketTest.kt` (MockWebServer WebSocket), `voice/WatchFrameTest.kt`

**Interfaces:**
- `sealed interface WatchFrame`:
  - `Snapshot(sessions: List<SessionPhase>)`
  - `Status(SessionPhase)`
  - `Attention(PushPayload)`, parsed with Plan 2's `PushPayload.parse` after checking that `type == "attention"`
  - `Connected`
  - `Reconnecting(attempt: Int)`
  - `SignedOut`

  `SessionPhase(sessionId: String, status: String, phase: Phase)`, where `Phase` is `Working`, `NeedsYou`, `Finished` or `Other`; an unknown phase maps to `Other`. Ids are validated with `PushPayload.isSafeId`, and a frame with a bad id is dropped.
- `class WatchSocket(origin: String, tokens: DeviceTokenStore, auth: DeviceAuth, client: OkHttpClient)`. `fun frames(): Flow<WatchFrame>` is cold: collecting it connects, cancelling it closes.
  - URL: `wss://…/ws` for `https` origins, `ws://` only for the http origins `ServerUrl.normalize` already admits.
  - `Authorization` comes from `DeviceAuth.authorize`. A missing token emits `SignedOut` and does not connect.
  - No `Origin` header. `pingInterval(30 s)`. No redirects.
- Reconnect: backoff of 1, 2, 4 … s capped at 60 s, with ±20 % jitter. It resets after 60 s connected.
- A handshake refusal (the code recorded in Task 1, Step 4) or close 1008 runs `DeviceAuth.revalidate(origin)`. It emits `SignedOut` and stops if that cleared the token; otherwise it keeps backing off. Any other close or failure, including 1013, keeps backing off.

- [ ] **Step 1: Write the failing tests:**
  - a connect carries the bearer and no Origin;
  - snapshot, status and attention parse;
  - an unknown frame type is ignored;
  - a server close reconnects with increasing delays (virtual time);
  - a 1008 with revalidate returning true gives `SignedOut` and no further connects;
  - a 1008 with revalidate returning false keeps reconnecting;
  - a missing token gives `SignedOut` with zero requests;
  - an `http://example.com` origin is refused.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run. Expect PASS.
- [ ] **Step 5:** Commit: `feat(android): read-only watch socket with device token`.

---

### Task 6: Android — voice loop coordinator + audio adapters

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/voice/VoiceLoop.kt`, `voice/Speaker.kt` (TextToSpeech + focus), `voice/Listener.kt` (SpeechRecognizer + Bluetooth input), `voice/LockState.kt`
- Test: `voice/VoiceLoopTest.kt` (fakes, virtual time), `voice/SpeakerTest.kt` and `voice/ListenerTest.kt` (Robolectric: focus requests, recognizer choice)

**Interfaces:**
- The adapter seams, so `VoiceLoop` is testable without Android:
  - `interface Speaker { suspend fun speak(text: String): Boolean; fun stop() }`. It returns false when interrupted.
  - `interface Listener { suspend fun listen(timeoutMs: Long = 8_000): String?; fun stop() }`.
  - `fun interface LockState { fun locked(): Boolean }`.
  - `interface FocusEvents { val lost: Flow<Unit> }`.
- `class VoiceLoop(frames: Flow<WatchFrame>, speaker, listener, lock, performer: ActionPerformer, focus: FocusEvents, clock)`:
  - `suspend fun run()`
  - `fun pushToTalk()`, called by the headset button: it listens once for `Repeat`, `Skip`, or `Reply` to the last spoken item.
  - On the first `Snapshot`, it speaks `SpokenText.started(count of NeedsYou)`.
  - For each `Attention`: a clear frame calls `queue.clear`; when that hits the head mid-item, it stops speaking and listening and speaks `cleared`. Otherwise the item is `offer`ed.
  - Items are processed one at a time: announce → listen → `VoicePolicy.decide` → act through `performer` → speak the `outcome`. `LockState` is read when deciding, not when announcing.
  - The loop asks again at most once, then speaks `skipped`.
  - A focus loss calls `stop()` on both adapters and `requeueFront`s the item, which is retried after focus returns.
  - `Stop` ends `run()`.
- `AndroidSpeaker`:
  - `AudioFocusRequest(AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)` with `USAGE_ASSISTANT`/`CONTENT_TYPE_SPEECH`, released after each utterance.
  - `UtteranceProgressListener` resumes the coroutine.
- `AndroidListener`:
  - Recognizer: `createOnDeviceSpeechRecognizer` when `isOnDeviceRecognitionAvailable` (API 31+), else `createSpeechRecognizer` with `EXTRA_PREFER_OFFLINE`. It runs on the main thread.
  - Holds `AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE` while listening.
  - Bluetooth: when a BT SCO-capable input is connected, routes it with `setCommunicationDevice` (API 31+) or `startBluetoothSco` (28–30) for the listen, and restores it after.
- `AndroidLockState` = `KeyguardManager.isKeyguardLocked`.

- [ ] **Step 1: Write the failing tests** (`VoiceLoopTest`, fakes):
  - a dangerous card, then Approve, with `locked` flipping to true between announce and decide → speaks the refusal and makes no performer call (Review Focus 3);
  - a clear for the head item during `listen` → the listener is stopped, `cleared` is spoken, no performer call (Review Focus 1);
  - a performer returning `AlreadyAnswered` → speaks "Already answered";
  - two `Unknown`s → `skipped`, then the next item;
  - Reply, then Send → one performer call with the reply text; Reply, then Cancel → none;
  - a focus loss mid-announce → the same item is re-announced after focus returns (Review Focus 5);
  - a decision item → announced, no listen;
  - the snapshot count is spoken once.

  `SpeakerTest`: focus is requested and abandoned around each utterance. `ListenerTest`: the on-device recognizer is chosen when it is available.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run. Expect PASS.
- [ ] **Step 5:** Commit: `feat(android): voice loop with audio focus, Bluetooth input and the lock rule`.

---

### Task 7: Android — foreground service, Quick Settings tile, headset button

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/voice/VoiceService.kt`, `voice/VoiceTileService.kt`, `voice/VoiceControl.kt`
- Modify: `push/Channels.kt` (`voice`, `progress`), `AndroidManifest.xml` (the service with `foregroundServiceType` per Task 1's findings; the `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_MICROPHONE` and `FOREGROUND_SERVICE_SPECIAL_USE` permissions with a `PROPERTY_SPECIAL_USE_FGS_SUBTYPE`; the tile service), `ServerStore.kt` (removing or switching the active server stops the service)
- Test: `voice/VoiceServiceTest.kt`, `voice/VoiceTileServiceTest.kt`, `voice/VoiceControlTest.kt` (Robolectric)

**Interfaces:**
- `VoiceControl` (process-wide, `StateFlow<VoiceMode>`):
  - `VoiceMode` is `Off`, `Voice` or `FollowOnly`. `FollowOnly` is used when a session is followed but voice is off (Task 8): it runs the socket and no microphone, so the service uses the `specialUse` type only.
  - `start(context, mode)` and `stop(context)`.
  - The `RECORD_AUDIO` and `POST_NOTIFICATIONS` runtime permissions are checked **before** starting `Voice`. When either is missing, it opens the app to request it and never starts without it.
- `VoiceService` runs on the **active** server only:
  - The ongoing notification on channel `voice` reads **"Listening for ViberPit"** (or **"Following <title>"** in `FollowOnly`), with a **Stop** action (immutable broadcast to a non-exported receiver).
  - It builds `WatchSocket` → `VoiceLoop`.
  - A framework `MediaSession` (active only in `Voice` mode) maps `KEYCODE_HEADSETHOOK` and `KEYCODE_MEDIA_PLAY_PAUSE` to `VoiceLoop.pushToTalk()`.
  - On `SignedOut` it stops and posts **"Sign in to ViberPit to use voice"** (tap opens the app).
  - When there is no active server or no device token, it does not start, and says why in the same notification.
- `VoiceTileService`:
  - The tile shows On/Off from `VoiceControl`, and a click toggles `Voice`.
  - When the server lacks `nativeApp.voiceWatch`, the tile is unavailable, with the subtitle "Server update needed".
  - It uses the entry point Task 1 proved to work. A tile click cannot start the `microphone` type from the background on API 36 (API 34/35 not measured, assumed the same; `startForeground` throws `SecurityException`; `specialUse` alone is fine). So for `Voice` mode the click calls `startActivityAndCollapse(PendingIntent.getActivity(…, FLAG_IMMUTABLE))` to a translucent, `excludeFromRecents`, non-exported activity (`VoiceStartActivity`) that calls `VoiceControl.start(this, Voice)` and finishes; on API 28–33 the same activity is used so there is one path. `FollowOnly` may start the service directly from the click. Spec "Spike findings - voice", items 1-4.
  - **Controller ruling (after the spike):** no `MediaSession.setMediaButtonReceiver`. It only works with a `FLAG_MUTABLE` PendingIntent (items 11-13), which breaks the immutable-PendingIntent constraint, and it serves only the deferred "start voice from the headset while stopped". No silent audio track either: holding `STATE_PLAYING` with real playback would take audio focus from the user's music. The `MediaSession` is active only while the service runs in `Voice` mode. On API 36 it receives headset keys only while the app is the active player, so headset push-to-talk is best-effort, and the README lists it as "verify on a phone".

- [ ] **Step 1: Write the failing tests:**
  - the service starts in the foreground with the `voice` channel, and its Stop PendingIntent is immutable and targets a non-exported component;
  - a missing `RECORD_AUDIO` means no service start and an activity intent instead;
  - removing the active server stops the service;
  - `SignedOut` stops it and posts the sign-in copy;
  - the tile state follows `VoiceControl`, and a click toggles it;
  - a media-button `KeyEvent` reaches `pushToTalk`;
  - the manifest audit (parse the merged manifest in the test) shows no exported component except the tile and the activities already exported.
- [ ] **Step 2:** Run. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the Android gate (`:app:testDebugUnitTest :app:lintDebug :app:assembleDebug`).
- [ ] **Step 5:** Commit: `feat(android): voice foreground service, Quick Settings tile and headset push-to-talk`.

---

### Task 8: Live progress for a followed session + bridge + web

**Files:**
- Create: `android/app/src/main/java/com/viberpit/android/voice/ProgressNotifier.kt`
- Modify: `android/bridge-contract.json` (add `startVoice: []`, `stopVoice: []`, `followSession: ["sessionId", "title"]` and `unfollowSession: []`; the version stays 1), `bridge/NativeBridge.kt` (`METHOD_ARITY`; `capabilities()` adds `"voice"` when the server's `nativeApp.voiceWatch` is true), `web/src/native/bridge.ts`, and the `nativeApp` type in `web/src/api/types.ts`
- Create: `web/src/native/useNativeVoice.ts`
- Modify: `web/src/features/sessions/SessionActions.tsx` (a **"Follow on this phone"** / **"Stop following"** item) and `web/src/features/settings/sections/NotificationsToggle.tsx` (when the bridge reports `"voice"`, a **"Voice mode"** button calling `startVoice`/`stopVoice`)
- Test: `voice/ProgressNotifierTest.kt`, `bridge/BridgeContractTest.kt` (existing; it must pass with the new methods), `web/src/native/useNativeVoice.test.ts`, `web/src/native/contract.test.ts` (existing), the `SessionActions` test case

**Interfaces:**
- `ProgressNotifier.update(followed: Followed?, frame: WatchFrame)`, with `Followed(origin, sessionId, title, startedAt)`. One notification, id = `"progress:" + sessionId` hashed, on channel `progress`, ongoing:
  - `Working` → **"<title> · Working"** with a chronometer from the time of that frame;
  - `NeedsYou` → the progress notification is removed (the needs-you push or voice item takes over);
  - `Finished` → **"<title> · Finished"**, no longer ongoing, `setTimeoutAfter(10 s)`, and the follow ends;
  - `Other` → **"<title> · Idle"**;
  - `Reconnecting` → **"<title> · Reconnecting…"** (Review Focus 4).
  - The snapshot sets the initial state.
  - A tap opens `WebHostActivity` at `/session/<id>` (the Plan 2 deep-link path, immutable).
- `followSession(sessionId, title)`:
  - validates `PushPayload.isSafeId(sessionId)` and truncates `title` to 80 characters;
  - is accepted only from the active server's origin (the bridge's existing origin check);
  - starts `VoiceService` in `FollowOnly`, or adds the follow to a running `Voice` service.
- One followed session at a time: a new follow replaces the old one. `unfollowSession()` clears it, and the service stops if voice is off.
- `useNativeVoice()` → `{available: boolean, start, stop, follow(id, title), unfollow}`. `available` is true only when the bridge exists, `capabilities` includes `"voice"` and `config.nativeApp?.voiceWatch` is true. The menu item and the button render only when `available`.

- [ ] **Step 1: Write the failing tests:**
  - the notifier maps each phase to the copy above, removes on `NeedsYou`, and times out on `Finished`;
  - the tap intent is immutable;
  - a bad `sessionId` from the bridge is rejected;
  - contract tests on both sides;
  - `useNativeVoice` is unavailable without the capability, and `follow` calls the bridge with `(id, title)`;
  - `SessionActions` shows the item only when it is available.
- [ ] **Step 2:** Run the Android and web tests. Expect FAIL. **Step 3:** Implement. **Step 4:** Run the full web gate (`(cd web && npm run typecheck && npm run lint && npm run test && npm run build && npm run budget)`) and the Android gate. Grep `web/e2e` for any string you changed.
- [ ] **Step 5:** Commit: `feat(android): follow a session with a live progress notification`.

---

### Task 9: Emulator check + docs

**Files:**
- Modify: `android/README.md` (a voice section covering the entry points, the lock rule, the on-device recognizer, what is not verified), `docs/product/features/web-dashboard-mobile.md`, and the spec's §5 (a status line saying what shipped and what is deferred, with reasons)

- [ ] **Step 1: Manual emulator check** on your own AVD against a dev edge on a free port (`VIBERPIT_ALLOWED_ORIGINS=http://10.0.2.2:<port>`, `VIBERPIT_DEV_INSECURE_COOKIE=1`, `VIBERPIT_RULES_TRUST_LOCAL_HOST=true`):
  1. Sign in so a device token is minted.
  2. Start voice from the tile. The snapshot line is spoken (check with `adb logcat` for TTS events only, never content, or by listening).
  3. Trigger a permission card. It is announced. Answer "deny" by voice: feed the emulator mic from the host, or record **not measured** and drive `pushToTalk` with a debug-only intent that injects a transcript. That hook must be `BuildConfig.DEBUG`-gated and is tested as absent from release.
  4. Lock the AVD and trigger a dangerous card. "approve" is refused with the unlock copy.
  5. Follow a working session from the SPA menu. The progress notification shows Working, then Finished.
  6. Revoke the device in Settings. The service stops with the sign-in copy within about 60 s.

  Share one screenshot of the progress notification and one of the voice notification with `share_artifact`. Anything not measured is written up as such, with the reason. Bluetooth and a real lock screen go to the README as **"verify on a phone"**.
- [ ] **Step 2:** Update the docs and run `python scripts/brand_ratchet.py`. Commit: `docs(android): voice loop and live progress shipped`.

---

## After this plan

Open the PR per core.md: ready, with `--squash --auto` armed only once CI is green, including the advisory `android` job. Then write Plan 4 (share target and widget) against the shipped code. Plan 4 also owns the session-directory read that "new prompt for <session>" needs.
