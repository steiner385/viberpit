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


def test_malformed_records_are_skipped_and_counted_never_raise():
    led = {"accounts": {"a": {"status": "ok", "reservationUntil": 5.0}}}
    snapshot = {"accounts": {"a": {"status": "ok", "reservationUntil": 5.0}}}
    bad = [
        {"ts": 1.0, "account": "a", "field": "status", "value": "ok"},            # no seq
        "not-a-dict",
        {"seq": True, "ts": 1.0, "account": "a", "field": "status", "value": "ok"},
        {"seq": 11, "ts": 1.0, "account": "a", "value": "ok"},                    # no field
        {"seq": 12, "ts": 1.0, "field": "status", "value": "ok"},                 # no account
        {"seq": 13, "ts": 1.0, "account": "", "field": "status", "value": "ok"},
        {"seq": 14, "ts": 1.0, "account": "a", "field": "status"},                # no value
        {"seq": 15, "account": "a", "field": "reservationUntil", "value": 1.0, "ts": None},
        rec(16, "reservationUntil", "soon"),
        rec(17, "status", ["ok"]),
        rec(18, "status", "ok", ts=None),
        rec(19, "status", "ok", ts="late"),
        rec(20, "usage", "blob"),
        rec(21, "usageFetchFails", "many"),
        rec(22, "usageFetchFails", 1, ts="x"),
        rec(23, "usage", {"fetched_at": 5}),
    ]
    hi, stats = ledger.apply_runner_deltas(led, bad, current_generations={}, after_seq=10, now_ts=0)
    assert led == snapshot
    # reservationUntil with ts=None is well-formed (ts unused), but 1.0 < 5.0 so it is a no-op
    assert stats == {"applied": 0, "skipped_seq": 0, "ignored_field": 15, "stale_generation": 0}
    assert hi == 23


def test_old_seq_wins_over_malformed_body():
    led = {"accounts": {}}
    hi, stats = ledger.apply_runner_deltas(led, [{"seq": 1, "field": 7}], current_generations={},
                                           after_seq=5, now_ts=0)
    assert hi == 5 and stats["skipped_seq"] == 1 and stats["ignored_field"] == 0
