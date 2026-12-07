from tests.helpers import temp_env


def test_diff_journals_only_worker_fields_and_refuses_the_rest():
    from viberpit import ledger_journal as lj
    before = {"a": {"status": "ok", "enabled": True, "usage": {"fetched_at": "t0"}}}
    after = {"a": {"status": "needs-reauth", "enabled": False, "usage": {"fetched_at": "t1"},
                   "reservationUntil": 5.0}}
    recs, refused = lj.diff_accounts(before, after, now=1.0, generation_for=lambda a: 7)
    assert refused == [("a", "enabled")]
    by_field = {r["field"]: r for r in recs}
    assert set(by_field) == {"status", "usage", "reservationUntil"}
    assert by_field["status"]["generation"] == 7 and by_field["status"]["value"] == "needs-reauth"
    assert "generation" not in by_field["usage"]


def test_diff_refuses_a_non_worker_status_value():
    from viberpit import ledger_journal as lj
    _, refused = lj.diff_accounts({"a": {}}, {"a": {"status": "disabled"}}, now=1.0, generation_for=lambda a: None)
    assert refused == [("a", "status")]


def test_diff_handles_appearing_and_disappearing_accounts():
    from viberpit import ledger_journal as lj
    recs, refused = lj.diff_accounts({}, {"n": {"status": "ok", "enabled": True}}, now=1.0,
                                     generation_for=lambda a: None)
    assert [r["field"] for r in recs] == ["status"] and refused == [("n", "enabled")]
    recs, refused = lj.diff_accounts({"g": {"reservationUntil": 1.0, "enabled": True}}, {}, now=1.0,
                                     generation_for=lambda a: None)
    assert refused == [("g", "enabled")]
    assert [(r["field"], r["value"]) for r in recs] == [("reservationUntil", None)]


def test_journal_seq_ack_and_replay(tmp_path):
    from viberpit import ledger_journal as lj
    j = lj.LedgerJournal(tmp_path)
    j.append([{"ts": 1.0, "account": "a", "field": "reservationUntil", "value": 9.0}])
    j.append([{"ts": 2.0, "account": "a", "field": "status", "value": "ok", "generation": 1}])
    assert [r["seq"] for r in j.pending()] == [1, 2]
    assert lj.LedgerJournal(tmp_path).pending() == j.pending()     # restart-safe
    led = {"accounts": {"a": {"status": "needs-reauth"}}}
    j.replay(led)
    assert led["accounts"]["a"] == {"status": "ok", "reservationUntil": 9.0}
    assert j.ack(1) == 1 and [r["seq"] for r in j.pending()] == [2]
    j.append([{"ts": 3.0, "account": "b", "field": "status", "value": "ok"}])
    assert j.pending()[-1]["seq"] == 3                              # seq never reused after ack


def test_replay_none_deletes_the_field(tmp_path):
    from viberpit import ledger_journal as lj
    j = lj.LedgerJournal(tmp_path)
    j.append([{"ts": 1.0, "account": "a", "field": "reservationUntil", "value": None}])
    led = {"accounts": {"a": {"reservationUntil": 3.0, "status": "ok"}}}
    j.replay(led)
    assert led["accounts"]["a"] == {"status": "ok"}


def test_journal_file_is_private(tmp_path):
    import os
    import stat
    from viberpit import ledger_journal as lj
    lj.LedgerJournal(tmp_path / "d").append([{"ts": 1.0, "account": "a", "field": "status", "value": "ok"}])
    assert stat.S_IMODE(os.stat(tmp_path / "d" / "ledger-journal.json").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "d").st_mode) == 0o700


def test_locked_ledger_on_a_worker_journals_and_reverts_refused_fields(monkeypatch, caplog, tmp_path):
    with temp_env():
        monkeypatch.setenv("VIBERPIT_DAEMON_ROLE", "worker")
        monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))   # journal + envelope caches
        from viberpit import ledger, ledger_journal as lj, credential_envelope as ce
        lj.reset_runner_journal(); ce.reset_runner_store()
        with ledger.locked_ledger() as led:
            ledger.set_status(led, "a", "ok")
            ledger.set_account_enabled(led, "a", False)
        assert [(r["field"], r["value"]) for r in lj.runner_journal().pending()] == [("status", "ok")]
        assert "enabled" not in ledger.read_ledger()["accounts"]["a"]
        assert "ledger journal field refused" in caplog.text


def test_locked_ledger_on_the_primary_journals_nothing(monkeypatch, tmp_path):
    with temp_env():
        monkeypatch.delenv("VIBERPIT_DAEMON_ROLE", raising=False)
        monkeypatch.setenv("VIBERPIT_CLAUDE_CREDS_DIR", str(tmp_path))
        from viberpit import ledger, ledger_journal as lj
        lj.reset_runner_journal()
        with ledger.locked_ledger() as led:
            ledger.set_status(led, "a", "ok")
        assert lj.runner_journal().pending() == []


def test_two_instances_share_one_journal_without_losing_records_or_reusing_seq(tmp_path):
    from viberpit import ledger_journal as lj
    a, b = lj.LedgerJournal(tmp_path), lj.LedgerJournal(tmp_path)
    a.append([{"ts": 1.0, "account": "x", "field": "status", "value": "ok"}])
    b.append([{"ts": 2.0, "account": "y", "field": "status", "value": "ok"}])
    assert [(r["seq"], r["account"]) for r in lj.LedgerJournal(tmp_path).pending()] == [(1, "x"), (2, "y")]
    assert a.ack(1) == 1
    assert [r["seq"] for r in b.pending()] == [2]
    b.append([{"ts": 3.0, "account": "z", "field": "status", "value": "ok"}])
    assert [r["seq"] for r in a.pending()] == [2, 3]


def test_a_corrupt_journal_raises_instead_of_dropping_pending_records(tmp_path):
    """Only a missing file is an empty journal: a corrupt one must fail ``append``/``ack``
    loudly, never be overwritten with an empty journal that loses the pending records."""
    import pytest

    from viberpit import ledger_journal as lj
    j = lj.LedgerJournal(tmp_path)
    assert j.pending() == []                                    # missing file: empty
    path = tmp_path / "ledger-journal.json"
    path.write_text("{not json")
    for call in (j.pending, lambda: j.ack(1),
                 lambda: j.append([{"ts": 1.0, "account": "a", "field": "status",
                                    "value": "ok"}])):
        with pytest.raises(ValueError, match="corrupt"):
            call()
    assert path.read_text() == "{not json"                      # never overwritten
