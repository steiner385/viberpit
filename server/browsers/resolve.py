"""Which browser a session's ``use_browser`` call lands on (Claude in Chrome spec §4).

Pure: the orchestrator gathers the directory snapshot, the stored preference and a
``switch_block`` answer per account, and this module decides. A requested id (the user's
answer to an earlier ask) wins; else the preferred browser if online; else ask, or
``none`` when nothing is connected. The preferred browser is the only one ever used
without asking: a requested browser on another account is ``confirm`` — the move needs
the user's approval on the ``confirm_browser_switch`` card, because the requested id is
only the session's word for what the user chose."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from server.browsers.probe import Browser

ASK_MESSAGE = ("Ask the user with AskUserQuestion which browser to use: one option per "
               "candidate below (label, platform, account, connected since), then call "
               "use_browser with the chosen deviceId.")
NONE_MESSAGE = ("No browser is connected. Ask the user to open Chrome with the Claude "
                "extension signed in to one of their accounts.")


@dataclass(frozen=True)
class Resolution:
    kind: Literal["select", "switch", "confirm", "ask", "none", "error"]
    target: Browser | None
    candidates: tuple[tuple[Browser, str | None], ...]
    message: str


def browser_label(b: Browser) -> str:
    return b.name or b.device_id


def candidate_json(b: Browser, reason: str | None) -> dict:
    """One ask option as the session sees it; ``unavailable`` names why picking it
    cannot move this session to that browser's account."""
    out = {"deviceId": b.device_id, "label": browser_label(b), "platform": b.os_platform,
           "account": b.account,
           "connectedSince": datetime.fromtimestamp(b.connected_at_ms / 1000,
                                                    tz=timezone.utc).isoformat()}
    if reason is not None:
        out["unavailable"] = reason
    return out


def switch_message(target: Browser) -> str:
    return (f"Switching this session to account {target.account} so it can reach "
            f"{browser_label(target)}. End your turn now; you will be resumed with browser "
            "access.")


def confirm_message(target: Browser) -> str:
    return (f'Call confirm_browser_switch with deviceId "{target.device_id}". The user '
            f"approves switching this session to account {target.account} on a card.")


def browser_ready_prompt(account: str) -> str:
    """Sent after a switch that happened. Never names a device: the browser may have
    left the bridge meanwhile, so the session re-resolves (review focus 1)."""
    return (f"<browser-ready>You are now on account {account}. Call use_browser again to "
            "select the browser, then continue the task.</browser-ready>")


def switch_failed_prompt(account: str, result: str) -> str:
    return (f"<browser-ready>The switch to account {account} did not happen ({result}). "
            "Call use_browser again and ask the user which browser to use.</browser-ready>")


def resolve_target(*, browsers: list[Browser], preferred_device_id: str | None,
                   requested_device_id: str | None, session_account: str,
                   switch_block: Callable[[str], str | None],
                   error: str | None = None) -> Resolution:
    """``switch_block(account)`` → a human reason the session cannot move to *account*,
    or None. *error*: the probe failure to report when nothing could be listed."""
    if not browsers:
        if error is not None:
            return Resolution("error", None, (), f"Could not check for browsers: {error}")
        return Resolution("none", None, (), NONE_MESSAGE)

    def reason(b: Browser) -> str | None:
        return None if b.account == session_account else switch_block(b.account)

    def ask() -> Resolution:
        return Resolution("ask", None, tuple((b, reason(b)) for b in browsers), ASK_MESSAGE)

    wanted = requested_device_id or preferred_device_id
    target = next((b for b in browsers if b.device_id == wanted), None) if wanted else None
    if target is None:
        return ask()
    if target.account == session_account:
        return Resolution("select", target, (),
                          f'Call select_browser with deviceId "{target.device_id}", then continue.')
    if reason(target) is not None:
        return ask()
    if target.device_id != preferred_device_id:
        return Resolution("confirm", target, (), confirm_message(target))
    return Resolution("switch", target, (), switch_message(target))
