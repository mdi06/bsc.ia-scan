"""Fast-sweeper traffic: batches stay at a size every public endpoint accepts, and the sweeper re-reads only drops with
on-chain activity (a transaction to the drop or its core() companion), drops it caught being minted through another
contract, and a slow rotation that still covers every live drop once per SWEEP_FULL_ROTATION_SEC."""
import pytest

import worker
from chain.activity import ChainActivity
from chain.rpc import BscRpcClient


def test_batch_sizes_stay_within_what_public_endpoints_accept():
    # bsc-dataseed.bnbchain.org, defibit and ninicoin rate-limit every item of a 40-call batch (30 is accepted)
    assert BscRpcClient.BATCH_CHUNK <= 30
    assert worker.SWEEP_BATCH_SIZE <= BscRpcClient.BATCH_CHUNK


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(worker, "ACTIVITY", ChainActivity())
    monkeypatch.setattr(worker, "_core_addr_cache", {})
    monkeypatch.setattr(worker, "_indirect_until", {})


def _addr(n):
    return "0x" + format(n, "040x")


# --- ChainActivity ---------------------------------------------------------------------------------------------------

def test_activity_collects_transaction_targets_lowercase_and_take_resets():
    act = ChainActivity()
    act.note_block(10, [{"to": "0xAbC"}, {"to": None}, {"to": "0xdef"}, {}])   # to=None: a contract creation
    act.note_block(11, [{"to": "0xabc"}])
    assert act.take() == {"0xabc", "0xdef"}
    assert act.take() == set()


def test_activity_overflow_means_sweep_everything_once():
    act = ChainActivity(max_pending=3)
    act.note_block(1, [{"to": _addr(i)} for i in range(5)])
    assert act.take() is None, "too much to track: the sweeper reads every live drop"
    act.note_block(2, [{"to": "0x1"}])
    assert act.take() == {"0x1"}, "tracking resumes after the overflow was reported"


# --- target selection ------------------------------------------------------------------------------------------------

def _drops(n):
    return [{"contract": _addr(i)} for i in range(1, n + 1)]


def test_only_touched_drops_and_a_rotation_slice_are_swept():
    drops = _drops(1200)
    size = worker._rotation_size(len(drops))
    assert size == 10                                      # 1,200 drops over 120 cycles of 15 s = 30 min
    targets, _off = worker._sweep_targets(drops, {drops[700]["contract"]}, 0)
    assert drops[700] in targets
    assert len(targets) == 1 + size


def test_a_transaction_to_the_core_companion_counts_for_the_drop():
    drops = _drops(1200)
    worker._core_addr_cache[drops[50]["contract"]] = "0x" + "c" * 40
    targets, _off = worker._sweep_targets(drops, {"0x" + "c" * 40}, 600)
    assert drops[50] in targets


def test_unknown_activity_sweeps_every_drop():
    drops = _drops(40)
    targets, off = worker._sweep_targets(drops, None, 7)
    assert targets == drops and off == 7


def test_rotation_reaches_every_drop_within_the_full_rotation_period():
    drops = _drops(1234)
    seen, off = set(), 0
    for _ in range(int(worker.SWEEP_FULL_ROTATION_SEC / worker.SWEEP_INTERVAL_SEC)):
        targets, off = worker._sweep_targets(drops, set(), off)
        seen.update(t["contract"] for t in targets)
    assert seen == {d["contract"] for d in drops}


def test_a_drop_minted_through_another_contract_is_watched_every_cycle_for_an_hour():
    drops = _drops(1200)
    c = drops[300]["contract"]
    # the rotation read it and its count moved, but no transaction went to it
    worker._note_indirect_changes([(c, 12, 100, None, True)], set(), 1000.0)
    targets, _off = worker._sweep_targets(drops, set(), 0)
    assert drops[300] in targets
    # still watched just before the hour is up, dropped after it
    worker._note_indirect_changes([], set(), 1000.0 + worker.INDIRECT_WATCH_SEC - 1)
    assert c.lower() in worker._indirect_until
    worker._note_indirect_changes([], set(), 1000.0 + worker.INDIRECT_WATCH_SEC)
    assert c.lower() not in worker._indirect_until


def test_changes_explained_by_a_transaction_or_unknown_activity_are_not_indirect():
    c, d = _addr(1), _addr(2)
    worker._core_addr_cache[d] = "0x" + "c" * 40
    worker._note_indirect_changes([(c, 5, 10, None, True), (d, 5, 10, None, True)], {c, "0x" + "c" * 40}, 0.0)
    assert worker._indirect_until == {}, "a transaction to the drop (or its companion) explains the change"
    worker._note_indirect_changes([(c, 5, 10, None, True)], None, 0.0)
    assert worker._indirect_until == {}, "after a start every drop is read: a change says nothing"
    worker._note_indirect_changes([(c, 5, 10, None, False)], set(), 0.0)
    assert worker._indirect_until == {}, "unchanged drops are not watched"


def test_a_drop_is_not_swept_twice_in_one_cycle():
    drops = _drops(3)
    targets, _off = worker._sweep_targets(drops, {d["contract"] for d in drops}, 0)
    assert len(targets) == len({id(t) for t in targets}) == 3


# --- the loop --------------------------------------------------------------------------------------------------------

def test_loop_reads_everything_first_then_only_activity(monkeypatch):
    from unittest.mock import MagicMock
    history = [{"contract": _addr(i), "standard": "ERC-721 (NFT Collection)", "name": f"Drop {i}",
                "max_supply": 1000.0, "total_minted": 5} for i in range(1, 301)]
    swept = []
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:                       # between cycle 1 and 2: a transaction to drop #42 (mixed case)
            worker.ACTIVITY.note_block(1, [{"to": "0x" + _addr(42)[2:].upper()}])
        if len(sleeps) >= 3:                       # the start-up pause, then the end of two cycles
            raise KeyboardInterrupt

    monkeypatch.setattr(worker, "get_shared_history", lambda force_refresh=False: history)
    monkeypatch.setattr(worker.monitor, "BscRpcClient", lambda eps: MagicMock())
    monkeypatch.setattr(worker.monitor, "save_history", lambda h, delta=None: None)
    monkeypatch.setattr(worker.monitor, "is_system_infra", lambda x: False)
    monkeypatch.setattr(worker.time, "sleep", fake_sleep)
    monkeypatch.setattr(worker, "fast_sweep_batch", lambda rpc, items: swept.append(list(items)) or [])
    with pytest.raises(KeyboardInterrupt):
        worker.run_fast_track_progress_sweeper_loop()

    assert len(swept) == 2
    assert len(swept[0]) == 300, "the first cycle after a start reads every live drop"
    assert history[41] in swept[1], "the drop with a transaction is read on the next cycle"
    assert len(swept[1]) <= 1 + worker._rotation_size(300), "plus only a slice of the rotation"
