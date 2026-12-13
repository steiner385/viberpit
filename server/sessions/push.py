"""Fire-and-forget push to an external webhook (ntfy / generic). Never raises."""
from __future__ import annotations
import asyncio, json, logging, urllib.request, base64
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

from server import config
from server.db import db_session
from server.sessions import push_store
# Same literal server/sessions/types.py defines for SessionRecord.kind — reused
# here for NotificationChannel.kind rather than adding a second constant that
# would carry the identical value.

if TYPE_CHECKING:
    # Typing-only: importing SessionOrchestrator at runtime would cycle back here
    # (orchestrator.py imports this module to call notify_event).
    from server.sessions.orchestrator import SessionOrchestrator

log = logging.getLogger(__name__)


def _post(url: str, payload: dict, opener) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with opener(req, timeout=5):
        pass


async def push(
    title: str,
    body: str,
    *,
    url: str | None = None,
    link: str | None = None,
    opener=None,
) -> bool:
    """POST {title, body, url?} to the webhook. ``url`` overrides the configured
    target endpoint; ``link`` is the in-app deep-link carried in the payload."""
    opener = opener or urllib.request.urlopen
    target = url if url is not None else config.PUSH_WEBHOOK_URL
    if not target:
        return False
    payload = {"title": title, "body": body}
    if link:
        payload["url"] = link
    try:
        await asyncio.to_thread(_post, target, payload, opener)
        return True
    except Exception:
        log.warning("push.failed", exc_info=True)
        return False


def _send_one(subscription_info: dict, data: str, *, sender) -> int:
    """Send one Web Push. Returns the HTTP status; raises WebPushException on failure."""
    resp = sender(
        subscription_info=subscription_info,
        data=data,
        vapid_private_key=config.VAPID_PRIVATE_KEY,
        vapid_claims={"sub": config.VAPID_SUBJECT},
        timeout=5,
    )
    return getattr(resp, "status_code", 0)


async def _webpush_sink(payload: dict, *, sender=webpush) -> None:
    """Send `payload` to every deliverable subscription (browser rows and live device
    tokens — never a revoked, expired or missing one). Prune 404/410. Never raises."""
    if not config.VAPID_PRIVATE_KEY:
        return
    data = json.dumps(payload)
    async with db_session() as db:
        subs = await push_store.list_deliverable_subscriptions(db)
        dead: list[str] = []
        for s in subs:
            sub_info = {"endpoint": s.endpoint,
                        "keys": {"p256dh": s.p256dh, "auth": s.auth}}
            try:
                await asyncio.to_thread(_send_one, sub_info, data, sender=sender)
            except WebPushException as e:
                if getattr(getattr(e, "response", None), "status_code", None) in (404, 410):
                    dead.append(s.endpoint)
                else:
                    log.warning("webpush.send_failed", exc_info=True)
            except Exception:
                log.warning("webpush.send_failed", exc_info=True)
        for endpoint in dead:
            await push_store.delete_subscription(db, endpoint)
        if dead:
            await db.commit()


#: The longest body a push payload carries (Android Plan 2 global constraint): a
#: bounded summary, never a dump. Applied to every Web Push payload.
PUSH_BODY_MAX = 140


def _bounded_body(body: str) -> str:
    return body if len(body) <= PUSH_BODY_MAX else body[:PUSH_BODY_MAX - 1] + "…"


def notification_tag(event_class: str, session_id: str | None,
                     kind_fields: dict | None = None) -> str | None:
    """The deterministic ``tag`` of a notification — the ONE place the formats live, so
    a later push (an update, or :func:`notify_cleared`) can name the same notification.
    None when the event has nothing stable to key on: the client then falls back to
    its generic tag, as every push did before tags existed."""
    fields = kind_fields or {}
    if event_class == "permission_needed" and fields.get("permId"):
        return permission_tag(str(fields["permId"]))
    if event_class == "decision_needed":
        if fields.get("proposalId"):
            return f"decision:{fields['proposalId']}"
        if fields.get("product"):
            # The daily owner digest is its own notification: a same-tick digest
            # must never replace decision escalation's urgent per-product alert.
            suffix = ":digest" if fields.get("digest") else ""
            return f"decision:product:{fields['product']}{suffix}"
        return None
    if not session_id:
        return None
    if event_class == "needs_input":
        return f"session:{session_id}:needs"
    if event_class == "session_ended":
        return f"session:{session_id}:done"
    if event_class == "pr_broke":
        return f"pr:{session_id}"
    return None


def permission_tag(perm_id: str) -> str:
    return f"perm:{perm_id}"


#: Payload keys only :func:`_structured_fields` sets: a ``kind_fields`` entry of the
#: same name is dropped, so a caller can never retag or re-kind a notification
#: (``kind: "clear"`` would turn an alert into a dismissal on the client).
_RESERVED_FIELDS = frozenset({"kind", "sessionId", "tag"})


def _structured_fields(event_class: str, session_id: str | None,
                       kind_fields: dict | None) -> dict:
    """The structured keys a push payload carries beyond title/body/url (Android Plan
    2): ``kind`` (= the event class), ``sessionId``, ``tag`` and the per-kind
    ``kind_fields``. The web service worker ignores the keys it does not use."""
    fields: dict = {"handBack": False} if event_class == "needs_input" else {}
    fields.update({k: v for k, v in (kind_fields or {}).items()
                   if k not in _RESERVED_FIELDS})
    fields["kind"] = event_class
    if session_id:
        fields["sessionId"] = session_id
    tag = notification_tag(event_class, session_id, kind_fields)
    if tag:
        fields["tag"] = tag
    return fields


def _webpush_payload(title: str, body: str, url: str | None,
                     fields: dict | None) -> dict:
    """The one Web Push payload shape: the structured ``fields`` plus title, a bounded
    body and the in-app deep-link. title/body/url always win over a same-named field."""
    payload = {**(fields or {}), "title": title, "body": _bounded_body(body)}
    if url:
        payload["url"] = url
    return payload


def attention_frame(event_class: str, title: str, body: str, *, url: str | None,
                    session_id: str | None, kind_fields: dict | None) -> dict:
    """The lifecycle-bus twin of a Web Push (Android Plan 3): ``{"type": "attention"}``
    plus exactly the push payload :func:`notify_event` sends for the same event — the
    same keys, tag and 140-character body bound, so there is no second shape. Like
    the push, it never carries a tool input."""
    return {"type": "attention",
            **_webpush_payload(title, body, url,
                               _structured_fields(event_class, session_id, kind_fields))}


def _clear_payload(tag: str) -> dict:
    """The one "drop the notification with ``tag``" shape (push and live feed)."""
    return {"kind": "clear", "tag": tag}


def attention_clear_frame(tag: str) -> dict:
    """The lifecycle-bus twin of :func:`notify_cleared`'s payload."""
    return {"type": "attention", **_clear_payload(tag)}


async def notify(title: str, body: str, *, url: str | None = None,
                 fields: dict | None = None) -> None:
    """Fan a notification out to all sinks (webhook + web-push). Fire-and-forget; never raises.

    ``fields`` are the structured push keys (:func:`_structured_fields`); the
    webhook keeps its plain {title, body, url} shape."""
    try:
        # ``url`` is the in-app deep-link, not the webhook endpoint — pass it as
        # the payload link so the webhook target stays config.PUSH_WEBHOOK_URL.
        await push(title, body, link=url)
    except Exception:
        log.warning("notify.webhook_failed", exc_info=True)
    try:
        await _webpush_sink(_webpush_payload(title, body, url, fields))
    except Exception:
        log.warning("notify.webpush_failed", exc_info=True)


async def notify_cleared(tag: str) -> None:
    """Tell every subscription to drop the notification with ``tag`` (a permission
    card answered, here or on another device). Bypasses the notification rules: a
    clear is never noise, and a rule that let the original through must not be able
    to strand it. Fire-and-forget; never raises."""
    try:
        await _webpush_sink(_clear_payload(tag))
    except Exception:
        log.warning("notify_cleared.webpush_failed", exc_info=True)


def _deliver_channel(url: str, headers: dict | None, payload: dict, opener) -> None:
    """POST a notification payload to a user webhook channel with optional headers."""
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=hdrs, method="POST")
    with opener(req, timeout=5):
        pass


async def notify_event(
    event_class: str,
    title: str,
    body: str,
    *,
    repo: str | None = None,
    account: str | None = None,
    automation: str | None = None,
    session_id: str | None = None,
    url: str | None = None,
    critical: bool = False,
    fanout_when_unconfigured: bool = True,
    orch: "SessionOrchestrator | None" = None,
    kind_fields: dict | None = None,
) -> bool:
    """Route a *classified* event through the user's notification rules (#602).

    ``fanout_when_unconfigured`` controls the no-rules-configured case: True
    preserves the legacy push+webhook fanout (used by needs-input / PR-broke,
    which always alerted); False stays silent unless a rule explicitly matches
    (used by automation error/warn, which never alerted before rules existed —
    so enabling rules must not suddenly spam every automation warning).

    ``orch`` is the calling daemon's SessionOrchestrator, needed only to reach
    ``post_notice`` when the winning rule's channel is an assistant watch (Task
    8.4, spec v2 §4.7 Pack N). Every call site inside orchestrator.py passes
    ``self``. AutomationContext.emit (server/automations/context.py) has no
    orchestrator reference at all and passes None — fine, since that path is
    already narrow (fanout_when_unconfigured=False) and this whole branch fails
    open to the unconditional web push either way; a worker daemon's local
    notify_event call similarly finds no assistant record for an identity whose
    thread lives on the primary and just fails open the same way.

    ``kind_fields`` are the per-kind structured push keys (Android Plan 2:
    ``permId``/``tool``/``dangerous``, ``proposalId``, ``handBack``), merged with
    ``kind``/``sessionId``/``tag`` into every Web Push payload this event sends.
    Never put a secret or a tool input here: the payload leaves the host.

    Loads rules/channels/quiet-hours from the DB, evaluates the pure routing
    engine, and delivers to web-push or a webhook channel accordingly. Fails
    OPEN to the legacy fanout (:func:`notify`) on any routing error, so a bug in
    the rules layer can never silence an alert. Fire-and-forget; never raises.

    Returns whether a Web Push was sent (attempted) for the event — False when a
    rule ignored it, quiet hours held it, or it went only to a webhook channel — so
    a caller that later clears the notification (:func:`notify_cleared`) clears
    only one that was shown."""
    from server.sessions.notify_rules import Event, plan, plan_watches

    fields = _structured_fields(event_class, session_id, kind_fields)
    try:
        routing = await _load_routing()
        rules = routing.rules
        channels = routing.channels
        # owner_session_id lives on the RULE, not the channel (a watch's
        # NotificationChannel(kind="assistant") is one per IDENTITY, shared by
        # every watch that identity creates — see server/assistant/api.py's
        # _get_or_create_assistant_channel). The decision only carries back
        # rule_id, so the assistant-delivery branch below looks the owner
        # session up from these already-loaded rules rather than re-querying.
        owner_session_by_rule = {r.id: r.owner_session_id for r in rules}
        ev = Event(event_class=event_class, title=title, body=body,
                   repo=repo, account=account, automation=automation, url=url,
                   session_id=session_id)
        decision = plan(ev, rules, routing.quiet_start, routing.quiet_end, routing.now_local)
        watch_decisions = plan_watches(ev, rules, routing.quiet_start, routing.quiet_end,
                                       routing.now_local)
    except Exception:
        log.warning("notify_event.routing_failed", exc_info=True)
        await notify(title, body, url=url, fields=fields)  # fail open to legacy fanout
        return True

    # Watches are additive (#3181): routing delivers as if no watch existed, then
    # every armed matching watch gets its drawer notice. One web push per event, not
    # one per sink — a watch only pushes when routing did not already.
    pushed = await _deliver_routed(decision, channels, title, body, url,
                                   fanout_when_unconfigured, fields)
    for wd in watch_decisions:
        if not wd.deliver:
            continue
        chan = channels.get(wd.channel_id) if wd.channel_id else None
        if chan is None or not chan.enabled:
            continue
        owner_session_id = (owner_session_by_rule.get(wd.rule_id)
                            if wd.rule_id is not None else None)
        await _deliver_assistant_notice(
            wd, event_class, title, body, url, orch, owner_session_id, push=not pushed,
            fields=fields)
        pushed = True
    return pushed


@dataclass(frozen=True)
class _Routing:
    """Everything the pure routing engine (``notify_rules.plan``) reads from the DB."""
    rules: list
    channels: dict
    quiet_start: str | None
    quiet_end: str | None
    now_local: datetime


async def _load_routing() -> _Routing:
    """Load rules, channels and the quiet-hours window — the one loader shared by
    :func:`notify_event` and :func:`routes_event_class`. Raises on a DB error; each
    caller fails open its own way."""
    from sqlalchemy import select

    from server.db.models import AppSettings, NotificationChannel, NotificationRule
    from server.sessions.notify_rules import is_watch_rule, localize_now, rule_view_from_row

    async with db_session() as db:
        rows = (await db.execute(select(NotificationRule))).scalars().all()
        channels = {c.id: c for c in (await db.execute(
            select(NotificationChannel))).scalars().all()}
        rules = [rule_view_from_row(r, watch=is_watch_rule(r, channels)) for r in rows]
        settings = (await db.execute(select(AppSettings).where(
            AppSettings.id == "singleton"))).scalar_one_or_none()
    q_tz = settings.quiet_hours_timezone if settings else None
    return _Routing(
        rules=rules, channels=channels,
        quiet_start=settings.quiet_hours_start if settings else None,
        quiet_end=settings.quiet_hours_end if settings else None,
        now_local=localize_now(datetime.now(timezone.utc), q_tz))


async def routes_event_class(event_class: str, *, repo: str | None = None,
                             account: str | None = None, automation: str | None = None,
                             session_id: str | None = None) -> bool:
    """Whether the user's routing rules *handle* ``event_class`` in this scope: no
    rules configured (the legacy fanout), or some rule matches it — push, channel or
    an explicit ignore (P2-R4). False when rules exist but none names the class: a
    class the rules never mention is unrouted, not ignored. Quiet hours do not count
    (a held alert is still routed). False on a routing error, so a caller falls back
    to an alert it controls rather than going silent."""
    from server.sessions.notify_rules import Event, plan
    try:
        routing = await _load_routing()
    except Exception:
        log.warning("notify_event.routing_failed", exc_info=True)
        return False
    ev = Event(event_class=event_class, title="", body="", repo=repo, account=account,
               automation=automation, session_id=session_id)
    decision = plan(ev, routing.rules, routing.quiet_start, routing.quiet_end,
                    routing.now_local)
    return decision.action != "ignore" or decision.rule_id is not None


async def _deliver_routed(decision, channels: dict, title: str, body: str,
                          url: str | None, fanout_when_unconfigured: bool,
                          fields: dict | None = None) -> bool:
    """Deliver the routing half of notify_event. Returns whether a web push was
    attempted, so the watch half does not push the same event a second time."""
    if not decision.deliver:
        return False
    if decision.action == "default":
        if fanout_when_unconfigured:
            await notify(title, body, url=url, fields=fields)  # no rules → legacy fanout
            return True
        return False
    if decision.action == "push":
        await _push_payload(title, body, url, fields)
        return True
    if decision.action == "channel" and decision.channel_id:
        chan = channels.get(decision.channel_id)
        if chan is None or not chan.enabled:
            return False
        payload = {"title": title, "message": body, "body": body}
        if url:
            payload["url"] = url
        try:
            await asyncio.to_thread(
                _deliver_channel, chan.url, chan.headers, payload, urllib.request.urlopen)
        except Exception:
            log.warning("notify_event.channel_failed", exc_info=True)
    return False


async def _push_payload(title: str, body: str, url: str | None,
                        fields: dict | None = None) -> None:
    try:
        await _webpush_sink(_webpush_payload(title, body, url, fields))
    except Exception:
        log.warning("notify_event.webpush_failed", exc_info=True)


async def _assistant_identity(owner_session_id: str,
                              orch: "SessionOrchestrator | None") -> str | None:
    """The identity owning the assistant thread that armed a watch. Read from the
    sessions row, which both primary and worker daemons can see; the in-memory
    record is only a fallback for a row not yet written."""
    from sqlalchemy import select

    from server.db.models import Session as DbSession
    async with db_session() as db:
        identity = (await db.execute(select(DbSession.owner_identity).where(
            DbSession.id == owner_session_id))).scalar_one_or_none()
    if identity or orch is None:
        return identity
    rec = orch.get_session(owner_session_id)
    return getattr(rec, "owner_identity", None) if rec is not None else None


async def _deliver_assistant_notice(
    decision, event_class: str, title: str, body: str, url: str | None,
    orch: "SessionOrchestrator | None", owner_session_id: str | None,
    *, push: bool = True, fields: dict | None = None,
) -> None:
    """Deliver one fired watch (Task 8.4, spec v2 §4.7 Pack N): web push unless
    the event already pushed (``push=False``; the spec's "Web push is sent
    regardless" — once per event), then the notice into the owner's drawer via
    ``orch.post_notice``, then a once-rule is disabled so it never fires again.
    Never raises — every step is independently best-effort, matching the rest of
    this module."""
    if push:
        await _push_payload(title, body, url, fields)

    if owner_session_id is not None:
        try:
            identity = await _assistant_identity(owner_session_id, orch)
            if identity:
                from server.assistant import notices as assistant_notices
                notice = {"kind": event_class, "title": title, "body": body,
                          "url": url, "watchId": decision.rule_id}
                # Durable first (#3183): the row is the delivery, so it must land
                # even when this daemon is a worker that cannot see the primary's
                # assistant thread, or the drawer is closed.
                notice["noticeId"] = await assistant_notices.record_notice(identity, notice)
                if orch is not None:
                    await orch.post_notice(identity, notice)
        except Exception:
            log.warning("notify_event.assistant_notice_failed", exc_info=True)

    if decision.once and decision.rule_id:
        try:
            from sqlalchemy import update as sa_update

            from server.db.models import NotificationRule
            async with db_session() as db:
                await db.execute(
                    sa_update(NotificationRule)
                    .where(NotificationRule.id == decision.rule_id)
                    .values(enabled=False)
                )
                await db.commit()
        except Exception:
            log.warning("notify_event.once_disable_failed", exc_info=True)


def generate_vapid_keys() -> tuple[str, str]:
    """Generate a VAPID keypair. Returns (private_key_b64url, application_server_key_b64url).

    The private key is the raw 32-byte P-256 scalar, unpadded base64url — the form
    pywebpush signs with (``py_vapid.Vapid01.from_string`` takes raw or DER; a PEM key
    is rejected, failing every send). The application server key is the
    unpadded-base64url uncompressed P-256 point the browser passes as
    applicationServerKey. Run once: `python -m server.sessions.push --keygen`, paste
    the output into the env file.
    """
    priv = ec.generate_private_key(ec.SECP256R1())
    scalar = priv.private_numbers().private_value.to_bytes(32, "big")
    point = priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url(scalar), _b64url(point)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def keygen_env_lines() -> list[str]:
    """What `--keygen` prints: a comment, then the two env lines, values bare."""
    from server import hostpaths
    priv, pub = generate_vapid_keys()
    return [f"# Paste into {hostpaths.ENV_FILE}, then restart the services:",
            f"VIBERPIT_VAPID_PRIVATE_KEY={priv}",
            f"VIBERPIT_VAPID_PUBLIC_KEY={pub}"]


if __name__ == "__main__":  # pragma: no cover
    import sys
    if "--keygen" in sys.argv:
        print("\n".join(keygen_env_lines()))
