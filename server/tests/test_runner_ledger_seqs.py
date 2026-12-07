def test_seqs_round_trip_and_are_private(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    from server.sessions import runner_ledger_seqs as s
    assert s.load() == {}
    s.save({"rocky": 12})
    assert s.load() == {"rocky": 12}
    import os
    assert oct(os.stat(tmp_path / "store" / "runner-ledger-seqs.json").st_mode)[-3:] == "600"


def test_a_corrupt_seqs_file_is_a_warning_and_starts_over(tmp_path, monkeypatch, caplog):
    import logging
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    from server.sessions import runner_ledger_seqs as s
    path = tmp_path / "store" / "runner-ledger-seqs.json"
    path.parent.mkdir(parents=True)
    for body in ("{not json", "[1, 2]", '{"rocky": "twelve"}'):
        path.write_text(body)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=s.log.name):
            assert s.load() == {}
        assert [r.levelno for r in caplog.records] == [logging.WARNING]
        assert str(path) in caplog.records[0].getMessage()
