"""RPC traffic counting (chain.rpc.RPC_STATS): every attempt is counted per (worker loop, method), failed ones and
batches included, so the worker's log can show which loop sends the most outbound traffic."""
import threading

import pytest

from chain import rpc as rpc_mod
from chain.rpc import BscRpcClient, RpcTrafficStats


class _Resp:
    def __init__(self, data, status=200, size=100):
        self._data, self.status_code, self.num_bytes_downloaded = data, status, size

    def json(self):
        return self._data


class _Http:
    def __init__(self, handler):
        self.handler = handler

    def post(self, url, json=None, headers=None):
        return self.handler(url, json)


@pytest.fixture
def stats(monkeypatch):
    s = RpcTrafficStats(interval=3600)
    s._reporter = object()            # no background thread in tests
    monkeypatch.setattr(rpc_mod, "RPC_STATS", s)
    return s


def _client(handler):
    c = BscRpcClient(["https://a.example", "https://b.example"])
    c._http_client = _Http(handler)
    return c


def _rows(stats):
    return stats.snapshot()[1]


def test_calls_are_counted_per_loop_and_method(stats):
    c = _client(lambda url, p: _Resp({"jsonrpc": "2.0", "id": 1, "result": "0x10"}))

    def run():
        c.get_block_number()
        c.get_block_number()
        c.get_code("0x" + "1" * 40)

    t = threading.Thread(target=run, name="DiscoveryLoop")
    t.start(); t.join()
    rows = _rows(stats)
    assert rows[("DiscoveryLoop", "eth_blockNumber")][:3] == [2, 2, 0]
    assert rows[("DiscoveryLoop", "eth_getCode")][:3] == [1, 1, 0]
    sent = rows[("DiscoveryLoop", "eth_getCode")][3]
    assert sent > RpcTrafficStats.HEADER_OVERHEAD          # body + header overhead
    assert rows[("DiscoveryLoop", "eth_getCode")][4] == 100


def test_a_failed_endpoint_counts_as_its_own_request(stats):
    def handler(url, p):
        if "a.example" in url:
            raise TimeoutError("slow")
        return _Resp({"jsonrpc": "2.0", "id": 1, "result": "0x1"})

    c = _client(handler)
    t = threading.Thread(target=lambda: c.get_block_number(), name="ProxyWatcher")
    t.start(); t.join()
    http_reqs, calls, failed = _rows(stats)[("ProxyWatcher", "eth_blockNumber")][:3]
    assert (http_reqs, calls, failed) == (2, 2, 1)


def test_a_revert_is_a_successful_request(stats):
    c = _client(lambda url, p: _Resp({"jsonrpc": "2.0", "id": 1, "error": {"message": "execution reverted"}}))
    assert c.call_contract("0x" + "1" * 40, "0x12345678") is None
    row = next(v for (loop, m), v in _rows(stats).items() if m == "eth_call")
    assert row[2] == 0


def test_a_batch_is_one_request_carrying_many_calls(stats):
    def handler(url, payload):
        return _Resp([{"jsonrpc": "2.0", "id": x["id"], "result": "0x1"} for x in payload])

    c = _client(handler)
    t = threading.Thread(target=lambda: c.call_batch([("eth_call", [{"to": "0x1"}, "latest"])] * 7),
                         name="FastSweeper_2")      # a pool thread: the _N suffix is dropped
    t.start(); t.join()
    assert _rows(stats)[("FastSweeper", "batch:eth_call")][:2] == [1, 7]


def test_summary_names_the_biggest_sender_first(stats):
    stats.record("eth_getBlockByNumber", 1, 200, 50_000, True)
    for _ in range(50):
        stats.record("eth_call", 1, 5_000, 300, True)
    secs, rows = stats.snapshot(reset=True)
    text = stats.format(secs, rows)
    first_row = text.splitlines()[2]
    assert "eth_call" in first_row and "GB/day sent" in first_row
    assert stats.snapshot()[1] == {}                  # reset


def test_interval_zero_turns_counting_off(monkeypatch):
    s = RpcTrafficStats(interval=0)
    s.record("eth_call", 1, 100, 100, True)
    assert s.snapshot()[1] == {} and s._reporter is None
