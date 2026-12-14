from server.github.merge_queue import QueueEntry
from server.pipeline.queue_watchdog import HeadFacts, classify_head, head_entry, priority_inversion


def _e(n, pos, state="AWAITING_CHECKS", group="pending", eta=600):
    return QueueEntry(n, pos, state, 0, "oid", group, 10, 5, eta)


def test_unknown_while_queued_is_not_unmergeable():
    v = classify_head(_e(1, 1, state="UNMERGEABLE"), HeadFacts(mergeable="UNKNOWN"))
    assert v.verdict == "healthy"


def test_dirty_is_unmergeable():
    assert classify_head(_e(1, 1), HeadFacts(merge_state_status="DIRTY")).verdict == "unmergeable"


def test_no_progress_is_wedged():
    v = classify_head(_e(1, 1), HeadFacts(seconds_since_check_progress=3600))
    assert v.verdict == "wedged"


def test_failing_group():
    assert classify_head(_e(1, 1, group="failing"), HeadFacts()).verdict == "failing"


def test_overdue_eta_is_slow():
    v = classify_head(_e(1, 1, eta=60), HeadFacts(seconds_since_check_progress=10, seconds_in_queue=7200))
    assert v.verdict == "slow"


def test_priority_inversion_and_head():
    es = [_e(1, 1), _e(2, 2), _e(3, 3)]
    assert head_entry(es).pr_number == 1
    assert priority_inversion(es, {3}) == 3
    assert priority_inversion(es, {1}) is None
