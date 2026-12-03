"""Fast-sweeper traffic: batches stay at a size every public endpoint accepts, and hot-lane contracts whose minted
count stopped moving are read once a minute instead of every 15 s."""
import pytest

import worker
from chain.rpc import BscRpcClient


def test_batch_sizes_stay_within_what_public_endpoints_accept():
    # bsc-dataseed.bnbchain.org, defibit and ninicoin rate-limit every item of a 40-call batch (30 is accepted)
    assert BscRpcClient.BATCH_CHUNK <= 30
    assert worker.SWEEP_BATCH_SIZE <= BscRpcClient.BATCH_CHUNK


@pytest.fixture(autouse=True)
def fresh_memory(monkeypatch):
    monkeypatch.setattr(worker, "_sweep_last_change", {})


def _item(c):
    return {"contract": c}


def test_new_contract_is_hot_until_quiet_long_enough():
    a = _item("0xAA")
    hot, quiet = worker._split_by_activity([a], 1000.0)
    assert hot == [a] and quiet == []
    hot, quiet = worker._split_by_activity([a], 1000.0 + worker.SWEEP_QUIET_AFTER_SEC - 1)
    assert hot == [a]
    hot, quiet = worker._split_by_activity([a], 1000.0 + worker.SWEEP_QUIET_AFTER_SEC)
    assert quiet == [a] and hot == []


def test_a_change_makes_a_quiet_contract_hot_again():
    a, b = _item("0xAA"), _item("0xBB")
    worker._split_by_activity([a, b], 0.0)
    later = worker.SWEEP_QUIET_AFTER_SEC + 10
    worker._note_sweep_changes([("0xaa", 5, 10, None, True), ("0xBB", 3, 10, None, False)], later)
    hot, quiet = worker._split_by_activity([a, b], later + 1)
    assert hot == [a] and quiet == [b]


def test_memory_of_inactive_contracts_is_pruned():
    worker._sweep_last_change.update({f"0x{i}": 0.0 for i in range(2500)})
    worker._note_sweep_changes([], 1.0, active={"0x1"})
    assert set(worker._sweep_last_change) == {"0x1"}
