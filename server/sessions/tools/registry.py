from __future__ import annotations

from viberpit import brand
from server.mcp_spec import ToolClass, ToolSpec, register_surface

# READ for both: neither changes anything a user can see. `report_feedback` writes a
# row + audit + counter, exactly the assistant's `report_gap` precedent, so it raises
# no permission card in any mode (spec §3.2, §12).
SESSION_TOOL_SPECS: dict[str, ToolSpec] = {s.name: s for s in [
    ToolSpec("roadmap_needs_you", ToolClass.READ, "Read roadmap items needing attention"),
    ToolSpec("roadmap_item", ToolClass.READ, "Read roadmap item detail"),
    ToolSpec("roadmap_resolve", ToolClass.MUTATION, "Resolve a roadmap proposal", idempotent=False),
    ToolSpec("roadmap_hold", ToolClass.MUTATION, "Hold or release a roadmap item"),
    ToolSpec("roadmap_advance", ToolClass.MUTATION, "Approve an initiative stage", idempotent=False),
    # Release milestones (spec 2026-11-05 M8–M11). The read is unconditional like the
    # other roadmap reads; a tick and an advance are owner-delegated MUTATIONs with a
    # card (an advance is also never-ruled, R3).
    ToolSpec("roadmap_milestones", ToolClass.READ, "Read product milestones"),
    ToolSpec("roadmap_milestone_tick", ToolClass.MUTATION, "Tick a manual milestone condition",
             idempotent=False),
    ToolSpec("roadmap_milestone_advance", ToolClass.MUTATION, "Advance the current milestone",
             idempotent=False),
    # SIGNAL, the propose_decision precedent (R2): it writes a milestone note, the status
    # line or a refresh request as the SESSION itself (``session:<id>``, R1), and the
    # write rules let a session change only notes it created — so an unattended session
    # records an ask with no card nobody is there to answer. Not a turn signal.
    ToolSpec("roadmap_milestone_note", ToolClass.SIGNAL, "Record a milestone note",
             idempotent=False),
    ToolSpec("session_context", ToolClass.READ, "Read this session's context"),
    ToolSpec("report_feedback", ToolClass.READ, f"Report a problem with {brand.NAME}"),
    # SIGNAL, not READ: each moves something the user sees (a status badge, a
    # completion-bar verdict, a pending model approval). They are declared here
    # UNCONDITIONALLY even though `build_session_tools` filters them per engine —
    # the permission layer resolves a tool by name across every surface, and a name
    # missing from this table fails open into the mutation branch.
    ToolSpec("mark_complete", ToolClass.SIGNAL, "Mark this session complete"),
    ToolSpec("mark_no_pr", ToolClass.SIGNAL, "Finish without a pull request"),
    ToolSpec("hand_back", ToolClass.SIGNAL, "Hand this session back to the user"),
    ToolSpec("request_model", ToolClass.SIGNAL, "Request a different model"),
    # SIGNAL for the same reason as request_model: it moves a roadmap chip, never a
    # card — an unattended runner session must be able to say "this needs evidence"
    # or "this needs a stronger model" (spec 2026-09-18 §8) without a prompt nobody
    # is there to answer. Agents may only set the two auto-exiting kinds; holds.py
    # enforces that, not this table.
    ToolSpec("set_hold", ToolClass.SIGNAL, "Hold or release this session's issue"),
    # SIGNAL, like set_hold and for the same reason (spec 2026-09-18 §6): it parks
    # the issue on a `decision` hold the person answers in the inbox — a roadmap
    # chip and an inbox card, never a permission card an unattended runner session
    # would have nobody to answer. It is NOT a turn signal (see TURN_SIGNAL_NAMES):
    # the turn ends afterwards with `mark_no_pr("awaiting-decision")`, and the
    # proposal itself deserves the ordinary ToolCall card as the transcript's only
    # record of it.
    # ``idempotent=False``: the first SIGNAL whose second call is a hard conflict
    # rather than a no-op (one pending proposal per item, enforced by a partial
    # unique index), so the class default would tell the model exactly the wrong
    # thing about retrying (review R1 nit).
    ToolSpec("propose_decision", ToolClass.SIGNAL, "Propose a decision on this issue",
             idempotent=False),
    # SIGNAL: it moves something the user sees — an always-visible artifact card in
    # the transcript — and an unattended session must be able to hand over a PR link
    # or a screenshot without a permission card nobody is there to answer. It is
    # deliberately ABSENT from TURN_SIGNAL_NAMES: the card is the whole feature, so
    # both transcript builders must render the call, live and on replay.
    ToolSpec("share_artifact", ToolClass.SIGNAL, "Share a link, path or image with the user"),
    # SIGNAL: it moves the title the user sees on the board and nothing else — the same
    # write as the user's own PATCH rename — so an unattended session whose scope has
    # drifted can retitle itself without a card nobody is there to answer (#3214). Absent
    # from TURN_SIGNAL_NAMES: the ordinary ToolCall card is the transcript's record.
    ToolSpec("rename_self", ToolClass.SIGNAL, "Rename this session"),
    # SIGNAL: it moves the session into the Snoozed section and arms its wake — a
    # state the user sees, set without a card so an unattended session waiting on a
    # distant event can sleep instead of handing back (session-snooze design). Absent
    # from TURN_SIGNAL_NAMES: the ordinary ToolCall card is the transcript's record;
    # the turn then ends with no finishing signal and lands at `waiting_external`.
    ToolSpec("snooze", ToolClass.SIGNAL, "Snooze this session until a time",
             idempotent=False),
    # SIGNAL: it picks the browser Claude in Chrome drives and may schedule an after-turn
    # move to the account that browser is signed into — no card, because the ask (when
    # there is one) is the session's own AskUserQuestion to the user. Mounted only for a
    # `browser_eligible` session (server/browsers/policy.py). Absent from
    # TURN_SIGNAL_NAMES: the ordinary ToolCall card is the transcript's record.
    ToolSpec("use_browser", ToolClass.SIGNAL, "Choose a browser for Claude in Chrome"),
    # MUTATION, the request_draft_ready precedent: moving this session to the account of a
    # browser that is NOT the owner's preferred one needs the user's approval, and the
    # permission layer's card (every mode, never a standing rule — NEVER_RULED_TOOLS) is
    # that approval. Mounted exactly when `use_browser` is.
    ToolSpec("confirm_browser_switch", ToolClass.MUTATION, "Switch accounts to use a browser",
             idempotent=False),
    # MUTATION: it creates a session the user sees on the board. Gated on its
    # annotation by the permission layer, exactly like the assistant drawer's
    # create_session: our own MUTATION tools raise a card in EVERY session mode
    # (full-auto included) until the user grants "always allow" — see
    # PermissionRegistry.request's is_mcp_tool branch. Mounted only on the durable
    # surface with the kill switch on (child-session spec §4.2).
    ToolSpec("dispatch_session", ToolClass.MUTATION, "Start a child session"),
    # SIGNAL, not MUTATION (#2911): it prompts a session this one already created,
    # owned by the same user and never wider in mode — the reverse of the
    # <child-session-notification> the harness sends the parent uncarded. A card
    # would park the parent behind a prompt nobody is there to answer, which is
    # exactly the stall it exists to remove. Absent from TURN_SIGNAL_NAMES: the
    # ordinary ToolCall card is the parent transcript's record of what it said.
    # ``idempotent=False``: a second call sends a second message.
    ToolSpec("reply_to_child", ToolClass.SIGNAL, "Reply to a child session", idempotent=False),
    # DESTRUCTIVE, the only session tool that is: its card IS the feature. The class
    # makes PermissionRegistry.request raise a card in EVERY mode (full-auto included);
    # NEVER_RULED_TOOLS makes it skip standing rules and never offer "Always allow"
    # (permission_rules/patterns.py); the registry records the
    # grant when a human allows it, and `draft_hold_guard` honors it for that one PR
    # (cairnea/KinDash#15268).
    ToolSpec("request_draft_ready", ToolClass.DESTRUCTIVE,
             "Ask the user to approve marking one draft PR ready", idempotent=False),
    # DESTRUCTIVE for the same reason: the card is the owner's approval of one unverified
    # KinDash production deploy; `railway_deploy_guard` honors the grant once (#3403).
    ToolSpec("request_unverified_deploy", ToolClass.DESTRUCTIVE,
             "Ask the user to approve one unverified KinDash production deploy",
             idempotent=False),
]}

#: THE set of signalling tool names — the permission class: a SIGNAL tool moves
#: something the user sees and raises no permission card in any mode. Derived from the
#: table above rather than re-typed, so a new ``ToolClass.SIGNAL`` spec is picked up
#: everywhere at once.
#:
#: This is NOT the set either transcript builder suppresses — see
#: ``TURN_SIGNAL_NAMES`` below. Being a signal to the permission layer says nothing
#: about whether the call is worth a card.
SIGNAL_TOOL_NAMES: frozenset[str] = frozenset(
    name for name, spec in SESSION_TOOL_SPECS.items() if spec.tool_class is ToolClass.SIGNAL)

#: THE set of names that END or STEER THE TURN, and are therefore read as a turn
#: signal and never rendered: both transcript builders — the live
#: ``sessions/translator.py`` and the JSONL ``sessions/replay.py`` — key on THIS set to
#: suppress the ToolCall card for a top-level call, and ``Translator._record_signal``
#: has a branch for each of exactly these four. A card for them would be noise on top
#: of the status change they cause.
#:
#: A SIGNAL tool absent from here (``set_hold``, ``propose_decision``) has a lasting
#: effect the transcript is the only record of, so it falls through to an ordinary
#: ToolCall card — and neither ends the turn: the session keeps working after a hold,
#: and ends a proposal's turn with ``mark_no_pr``, which IS here. Keeping the
#: two sets distinct is what stops a session mutating roadmap state invisibly, live and
#: on replay (final-review F2). Hand-written rather than derived because "does the
#: Translator read this as a turn outcome" is a property of ``_record_signal``, not of
#: the permission class — adding a name here without a branch there suppresses the card
#: and records nothing.
TURN_SIGNAL_NAMES: frozenset[str] = frozenset(
    {"mark_complete", "mark_no_pr", "hand_back", "request_model"})

#: THE ordered set of READ tool names, derived the same way as ``SIGNAL_TOOL_NAMES``
#: rather than hand-typed at each call site. A fourth READ tool added to the table
#: above is picked up here — and therefore by ``mounted_names`` below — automatically.
READ_TOOL_NAMES: tuple[str, ...] = tuple(
    name for name, spec in SESSION_TOOL_SPECS.items() if spec.tool_class is ToolClass.READ)


def mounted_signal_names(*, signalling_tools: bool, self_model_switch: bool) -> tuple[str, ...]:
    """Which SIGNAL tool names are mounted, in declaration order — the signalling half
    of ``mounted_names`` below. ``hand_back`` rides with the two finishing signals: it
    is the third way a turn ends, and a session told about completion but not about
    hand-back is exactly the session that misuses ``mark_complete``. ``set_hold`` rides
    with them unconditionally too — it needs no engine capability beyond the tool
    surface itself, unlike ``request_model`` below. ``propose_decision`` rides with
    ``set_hold`` for the same reason, and beside it on purpose: the two are the pair
    a session chooses between when it cannot proceed (evidence is missing vs. the
    question is a product choice), and mounting one without the other leaves only
    ``hand_back`` for the half that is missing. ``share_artifact`` rides
    unconditionally too: every session that can finish has deliverables to show.
    ``rename_self`` rides with it: any session whose scope drifts can retitle itself.
    ``snooze`` rides with them too: any session can be left waiting on a distant event.
    ``roadmap_milestone_note`` rides unconditionally too: it acts as the session, so it
    needs no owner and no engine capability.

    ``request_model`` is named only when ``self_model_switch`` — declaring it otherwise
    offers a call whose result is silently dropped (no engine capability to honour it).
    """
    if not signalling_tools:
        return ()
    names = ["mark_complete", "mark_no_pr", "hand_back", "set_hold", "propose_decision",
             "share_artifact", "rename_self", "snooze", "roadmap_milestone_note"]
    if self_model_switch:
        names.append("request_model")
    return tuple(names)


def mounted_names(*, signalling_tools: bool, self_model_switch: bool,
                  child_sessions: bool = False, browser: bool = False) -> tuple[str, ...]:
    """THE full predicate for which tool names a session gets, in declaration order —
    READ_TOOL_NAMES (unconditional) followed by the SIGNAL half. ``tools.mounted_tool_names``
    (the ctx-unpacking adapter used by ``build_session_tools``) and ``tools/instruction.py``'s
    system-prompt paragraph both call this SAME function rather than each re-deriving "which
    tools does this session get": two copies of that condition is how a session ends up
    told about a tool it does not have, or declared one it was never told about.
    """
    names = READ_TOOL_NAMES + mounted_signal_names(
        signalling_tools=signalling_tools, self_model_switch=self_model_switch)
    # `dispatch_session` and its answer half `reply_to_child` ride only on a durable surface — there is no marker for a
    # dispatch — and only while the kill switch (``child_sessions``) is on.
    if signalling_tools:
        names += ("roadmap_resolve", "roadmap_hold", "roadmap_advance", "roadmap_milestone_tick",
                  "roadmap_milestone_advance", "request_draft_ready",
                  "request_unverified_deploy")
    if signalling_tools and child_sessions:
        names = names + ("dispatch_session", "reply_to_child")
    # `use_browser` rides only for a session `browser_eligible` says gets Claude in Chrome
    # (``browser``) — the same answer that put `--chrome` on its spawn.
    if signalling_tools and browser:
        names = names + ("use_browser", "confirm_browser_switch")
    return names


register_surface("session", SESSION_TOOL_SPECS)
