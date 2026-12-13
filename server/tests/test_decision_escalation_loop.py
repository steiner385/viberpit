"""Loop tests for decision-escalation (spec 2026-09-30 §5, decisions 3-5)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from server.automations.context import AutomationContext
from server.automations.decision_escalation import DecisionEscalationLoop
from server.pm.escalation import ProductEscalation
from server.tests.test_decision_escalation_policy import _item  # the HeldItem builder

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=3)


def _esc(slug, *, dispatchable=0, held=(), starving=True, oldest=None):
    return ProductEscalation(slug=slug, dispatchable=dispatchable, skipped={},
                             held=tuple(held), starving=starving, oldest_hold_hours=oldest)


class Fakes:
    def __init__(self, escs, *, mode="notify", quiet=(None, None, None), last=None):
        self.escs, self.mode, self.quiet = escs, mode, quiet
        self.last = dict(last or {})
        self.sent: list[tuple[str, str, dict]] = []
        self.recorded: list[tuple[str, dict]] = []
        self.now = NOW

    async def read_config(self):
        return self.mode, {"starving_max_dispatchable": 1, "hold_age_hours": 48,
                           "downstream_threshold": 3, "repeat_hours": 24, "products": []}

    async def load_escalations(self, config):
        return list(self.escs)

    async def quiet_window(self):
        return self.quiet

    async def last_digests(self):
        return dict(self.last)

    async def record_digest(self, slug, detail):
        self.recorded.append((slug, detail))
        self.last[slug] = (detail, self.now.replace(tzinfo=None))

    async def notify(self, title, body, *, slug, url):
        self.sent.append((title, body, {"slug": slug, "url": url}))

    def loop(self):
        return DecisionEscalationLoop(AutomationContext("decision-escalation"),
                                      read_config=self.read_config,
                                      load_escalations=self.load_escalations,
                                      quiet_window=self.quiet_window,
                                      last_digests=self.last_digests,
                                      record_digest=self.record_digest,
                                      notify=self.notify, now=lambda: self.now)


def test_one_digest_per_escalating_product_with_audit_row():
    f = Fakes([_esc("kindash", held=[_item("o/k#1")]),
               _esc("viberpit", dispatchable=9, held=[_item("o/r#1")], starving=False)])
    asyncio.run(f.loop().tick())
    assert [s[0] for s in f.sent] == ["kindash: 1 held (1 decision), 0 dispatchable"]
    assert f.sent[0][2]["url"] == "/roadmap?scope=inbox&product=kindash"
    (slug, detail), = f.recorded
    assert slug == "kindash" and detail["heldCount"] == 1 and detail["starving"] is True
    assert detail["reasons"] == ["starving"] and detail["topRefs"] == ["o/k#1"]
    assert set(detail) >= {"slug", "fingerprint", "heldCount", "dispatchable", "starving",
                           "reasons", "topRefs", "heldRefs", "maxDownstream"}
    assert detail["heldRefs"] == ["o/k#1"] and detail["maxDownstream"] == 0


def test_unchanged_situation_is_silent_until_repeat_hours():
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])])
    asyncio.run(f.loop().tick())
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 1, "same fingerprint inside repeat_hours: silent (survives a restart — the row is the memory)"
    f.now = NOW + timedelta(hours=25)
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 2


def test_quiet_hours_defer_without_recording():
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])], quiet=("00:00", "23:59", None))
    asyncio.run(f.loop().tick())
    assert f.sent == [] and f.recorded == []
    f.quiet = (None, None, None)
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 1


def test_quiet_hours_localizes_against_stored_timezone():
    """#2562: a window that is quiet in UTC at NOW must NOT defer once a timezone
    many hours off UTC is stored, if NOW converted to that zone falls outside it."""
    # NOW is 2026-01-04T00:00:00Z. A window quiet only 00:00-00:01 UTC covers it in
    # UTC (no timezone stored) but +12h shifts local time to noon, well outside it.
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])], quiet=("00:00", "00:01", None))
    asyncio.run(f.loop().tick())
    assert f.sent == [] and f.recorded == [], "no stored timezone: window applies to bare UTC now"

    f.quiet = ("00:00", "00:01", "Etc/GMT-12")  # Etc/GMT-12 is UTC+12
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 1, "stored timezone: local now (noon) falls outside the quiet window"


def test_off_mode_does_nothing_and_status_reports_counts():
    from server.automations.decision_escalation import DecisionEscalation
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])], mode="off")
    loop = f.loop()
    asyncio.run(loop.tick())
    assert f.sent == []
    f.mode = "notify"
    asyncio.run(loop.tick())
    status = DecisionEscalation().status(loop._ctx)
    assert status.level == "warn" and status.counts["held"] == 1
    assert status.counts["starving_products"] == 1
    assert status.products == [{"slug": "kindash", "dispatchable": 0, "held": 1,
                                "starving": True, "oldestHoldHours": None}]
    assert "1 product" in status.text and "1 held" in status.text and "1 starving" in status.text


def test_actionable_items_are_the_ranked_held_list_with_one_step_actions():
    f = Fakes([_esc("kindash", held=[_item("o/k#1", downstream=4),
                                     _item("o/k#2", kind="owner_action")])])
    loop = f.loop()
    asyncio.run(loop.tick())
    items = asyncio.run(loop.actionable_items())
    assert [i.id for i in items] == ["o/k#1", "o/k#2"]
    assert [a.kind for a in items[0].actions] == ["accept_recommended"]
    assert items[0].actions[0].label == "Accept recommendation"
    assert [a.kind for a in items[1].actions] == ["retry"]
    assert items[0].url == "/roadmap?scope=inbox&proposal=dp-1"
    assert "blocks 4" in (items[0].subtitle or "")


def test_one_products_failed_notify_does_not_abort_the_tick():
    """Per-product isolation: a notify that raises for the first product still
    lets the second product's digest send and still publishes the counts."""
    f = Fakes([_esc("kindash", held=[_item("o/k#1")]),
               _esc("viberpit", held=[_item("o/r#1")])])
    real_notify = f.notify

    async def flaky(title, body, *, slug, url):
        if slug == "kindash":
            raise RuntimeError("push backend down")
        await real_notify(title, body, slug=slug, url=url)
    f.notify = flaky
    loop = f.loop()
    asyncio.run(loop.tick())
    assert [r[0] for r in f.recorded] == ["viberpit"], "a failed notify records no digest"
    assert len(f.sent) == 1 and "viberpit" in f.sent[0][0]
    assert getattr(loop._ctx, "decision_escalation_counts")["held"] == 2


def test_accepting_one_of_five_is_silent_but_a_sixth_re_pages():
    five = [_item(f"o/k#{i}") for i in range(1, 6)]
    f = Fakes([_esc("kindash", held=five)])
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 1
    f.escs = [_esc("kindash", held=five[1:])]  # the operator accepted #1
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 1, "a shrink is the operator's own progress: no re-page"
    f.escs = [_esc("kindash", held=[*five[1:], _item("o/k#6")])]
    asyncio.run(f.loop().tick())
    assert len(f.sent) == 2


# --- the one daily owner digest (automation-jobs spec §9.1) -----------------------------------

class _OwnerDigest:
    """The shared owner-digest seams (``digest.OwnerDigestSeams``)."""

    def __init__(self, view, *, quiet=False, now=NOW) -> None:
        self.view, self.quiet, self.now = view, quiet, now
        self.last: dict = {}
        self.sent: list[tuple[str, str, str]] = []
        self.senders: list[str] = []
        self.lock = asyncio.Lock()

    async def in_quiet_hours(self, now):
        return self.quiet

    async def load(self):
        return self.view

    async def last_sent(self):
        return dict(self.last)

    async def notify(self, title, body, *, slug, url, automation):
        self.sent.append((title, body, slug))
        self.senders.append(automation)

    async def record_sent(self, slug, detail):
        self.last[slug] = self.now

    async def escalation_lines(self):
        return {}


_VIEW = {"products": [{"slug": "kindash", "items": [{"id": "hold:wi1", "recommendation": None}]},
                      {"slug": "other", "items": [{"id": "hold:wi2", "recommendation": None}]}]}


def _with_digest(f: Fakes, digest: _OwnerDigest) -> DecisionEscalationLoop:
    return DecisionEscalationLoop(AutomationContext("decision-escalation"),
                                  read_config=f.read_config, load_escalations=f.load_escalations,
                                  quiet_window=f.quiet_window, last_digests=f.last_digests,
                                  record_digest=f.record_digest, notify=f.notify,
                                  owner_digest=digest, now=lambda: f.now)


def test_escalation_on_sends_the_daily_owner_digest_with_its_line():
    """Hygiene off, escalation on: the digest still goes out, carrying escalation's
    line — and only for the products escalation watches."""
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])])
    d = _OwnerDigest(_VIEW)
    loop = _with_digest(f, d)
    asyncio.run(loop.tick())
    ((title, body, slug),) = d.sent
    assert (title, slug) == ("kindash: today's digest", "kindash")
    assert d.senders == ["decision-escalation"], "attributed to the loop that sent it"
    assert body == ("1 item needs you — 0 have a recommendation\n"
                    "1 held (1 decision), 0 dispatchable — why: starving")


def test_the_threshold_push_fires_independently_of_the_daily_digest():
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])])
    d = _OwnerDigest(_VIEW)
    d.last["kindash"] = NOW - timedelta(hours=1)        # today's digest already went out
    asyncio.run(_with_digest(f, d).tick())
    assert d.sent == [] and [s[0] for s in f.sent] == ["kindash: 1 held (1 decision), 0 dispatchable"]
    f.escs = [_esc("kindash", held=[_item("o/k#1"), _item("o/k#2")])]   # worse: a new hold
    asyncio.run(_with_digest(f, d).tick())
    assert len(f.sent) == 2 and d.sent == [], "repeat_hours governs the alert, not the digest"


def test_quiet_hours_hold_both_the_alert_and_the_digest():
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])], quiet=("00:00", "23:59", None))
    d = _OwnerDigest(_VIEW)
    loop = _with_digest(f, d)
    asyncio.run(loop.tick())
    assert f.sent == [] and d.sent == []


def test_both_loops_on_one_day_send_one_digest_per_product():
    """Hygiene and escalation share one seam set: whichever ticks first sends, the
    other finds it sent — exactly one notify per product. Hygiene ticks first on a
    fresh seam (no escalation tick yet, as after a restart): the line is computed
    live from escalation's read model, so the digest still carries it."""
    from server.automations.decision_escalation import digest_lines, thresholds_from
    from server.automations.needs_you_hygiene import NeedsYouHygieneLoop
    from server.pm import hygiene as h
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])])
    d = _OwnerDigest(_VIEW)
    esc_loop = _with_digest(f, d)

    async def lines():   # the orchestrator's live seam, in miniature
        mode, config = await f.read_config()
        return {} if mode == "off" else digest_lines(await f.load_escalations(config),
                                                     thresholds_from(config))
    d.escalation_lines = lines  # type: ignore[method-assign]

    async def hygiene_config():
        return "on", {}

    async def hygiene_load():
        return [h.ProductInputs(slug=s, project_id=f"pid-{s}",
                                policy={"needs_you_automation": "on"}, rows=[],
                                board_updated_at={}, stale_edges=[])
                for s in ("kindash", "other")]

    async def nothing(*a, **k):
        return 0
    hygiene = NeedsYouHygieneLoop(AutomationContext("needs-you-hygiene"),
                                  read_config=hygiene_config, load=hygiene_load,
                                  apply_action=nothing, record_recommendation=nothing,
                                  supersede_recommendations=nothing, record_samples=nothing,
                                  digest=d, now=lambda: f.now)

    async def both():
        await hygiene.tick()
        await asyncio.gather(hygiene.tick(), esc_loop.tick())
    asyncio.run(both())
    assert sorted(slug for _t, _b, slug in d.sent) == ["kindash", "other"]
    kindash = next(b for _t, b, s in d.sent if s == "kindash")
    assert kindash.endswith("why: starving")


def test_a_failed_digest_view_is_warned_once_not_again_by_the_loop(caplog):
    """The shared sender owns the WARNING for a failed composition; the loop around it
    does not file the same cause a second time."""
    import logging
    f = Fakes([_esc("kindash", held=[_item("o/k#1")])])
    d = _OwnerDigest(_VIEW)

    async def boom():
        raise RuntimeError("map read failed")
    d.load = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        asyncio.run(_with_digest(f, d).tick())
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == ["owner_digest.view_load_failed"]
