def test_seqs_round_trip_and_are_private(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    from server.sessions import runner_ledger_seqs as s
    assert s.load() == {}
    s.save({"rocky": 12})
    assert s.load() == {"rocky": 12}
    import os
    assert oct(os.stat(tmp_path / "store" / "runner-ledger-seqs.json").st_mode)[-3:] == "600"
