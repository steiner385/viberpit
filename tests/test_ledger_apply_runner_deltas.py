from viberpit import ledger


def rec(seq, field, value, account="a", ts=10.0, **kw):
    return {"seq": seq, "ts": ts, "account": account, "field": field, "value": value, **kw}


def test_reservation_takes_the_max():
    led = {"accounts": {"a": {"reservationUntil": 50.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "reservationUntil", 40.0)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["reservationUntil"] == 50.0
    ledger.apply_runner_deltas(led, [rec(2, "reservationUntil", 60.0)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["reservationUntil"] == 60.0


def test_usage_newer_fetched_at_wins():
    led = {"accounts": {"a": {"usage": {"fetched_at": "2026-12-07T10:00:00+00:00"}}}}
    older = {"fetched_at": "2026-12-07T09:00:00+00:00"}
    newer = {"fetched_at": "2026-12-07T11:00:00+00:00"}
    ledger.apply_runner_deltas(led, [rec(1, "usage", older)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["usage"]["fetched_at"].endswith("10:00:00+00:00")
    ledger.apply_runner_deltas(led, [rec(2, "usage", newer)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["usage"] == newer


def test_usage_applies_when_local_missing():
    led = {"accounts": {}}
    u = {"fetched_at": "2026-12-07T11:00:00+00:00"}
    ledger.apply_runner_deltas(led, [rec(1, "usage", u)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["usage"] == u


def test_needs_reauth_requires_the_current_generation():
    led = {"accounts": {"a": {"status": "ok"}}}
    _, stats = ledger.apply_runner_deltas(led, [rec(1, "status", "needs-reauth", generation=3)],
                                          current_generations={"a": 4}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["status"] == "ok" and stats["stale_generation"] == 1
    ledger.apply_runner_deltas(led, [rec(2, "status", "needs-reauth", generation=4)],
                               current_generations={"a": 4}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["status"] == "needs-reauth"


def test_ok_status_needs_no_generation_and_is_last_writer_by_ts():
    led = {"accounts": {"a": {"status": "needs-reauth", "statusTs": 20.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "status", "ok", ts=15.0)], current_generations={}, after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["status"] == "needs-reauth"
    ledger.apply_runner_deltas(led, [rec(2, "status", "ok", ts=25.0)], current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["status"] == "ok"


def test_unknown_status_value_is_ignored():
    led = {"accounts": {"a": {"status": "ok"}}}
    _, stats = ledger.apply_runner_deltas(led, [rec(1, "status", "weird")], current_generations={},
                                          after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["status"] == "ok" and stats["ignored_field"] == 1


def test_backoff_fields_newer_ts_wins():
    led = {"accounts": {"a": {"usageFetchFails": 3, "backoffTs": 20.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "usageFetchFails", 1, ts=15.0)], current_generations={},
                               after_seq=0, now_ts=0)
    assert led["accounts"]["a"]["usageFetchFails"] == 3
    ledger.apply_runner_deltas(led, [rec(2, "usageFetchFails", 1, ts=25.0),
                                     rec(3, "usageFetchCooldownUntil", 99.0, ts=26.0)],
                               current_generations={}, after_seq=1, now_ts=0)
    assert led["accounts"]["a"]["usageFetchFails"] == 1
    assert led["accounts"]["a"]["usageFetchCooldownUntil"] == 99.0


def test_none_value_deletes_a_writable_field():
    led = {"accounts": {"a": {"usageFetchFails": 3, "backoffTs": 5.0}}}
    ledger.apply_runner_deltas(led, [rec(1, "usageFetchFails", None, ts=9.0)], current_generations={},
                               after_seq=0, now_ts=0)
    assert "usageFetchFails" not in led["accounts"]["a"]


def test_edge_only_fields_and_old_seqs_are_ignored():
    led = {"accounts": {"a": {"enabled": True}}}
    hi, stats = ledger.apply_runner_deltas(
        led, [rec(1, "enabled", False), rec(3, "reservationUntil", 1.0), rec(2, "nickname", "x")],
        current_generations={}, after_seq=2, now_ts=0)
    assert led["accounts"]["a"]["enabled"] is True and "nickname" not in led["accounts"]["a"]
    assert hi == 3 and stats == {"applied": 1, "skipped_seq": 2, "ignored_field": 0, "stale_generation": 0}


def test_ignored_field_counted_above_after_seq():
    led = {"accounts": {"a": {}}}
    _, stats = ledger.apply_runner_deltas(led, [rec(5, "nickname", "x")], current_generations={},
                                          after_seq=0, now_ts=0)
    assert stats["ignored_field"] == 1 and "nickname" not in led["accounts"]["a"]
