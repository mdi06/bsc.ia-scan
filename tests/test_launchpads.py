"""chain/launchpads.py against real BSC logs (tests/fixtures/launchpad_creations.json, see its _note)."""
import json
import os

import pytest
from Crypto.Hash import keccak

from chain import launchpads as L

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "launchpad_creations.json")))
ALL = FIX["four_meme"] + FIX["flap"] + FIX["other"]


def test_four_meme_topic_matches_the_documented_signature():
    k = keccak.new(digest_bits=256)
    k.update(b"TokenCreate(address,address,uint256,string,string,uint256,uint256,uint256)")
    assert "0x" + k.hexdigest() == L.FOUR_MEME_TOKEN_CREATE_TOPIC


def test_decodes_both_launchpads_and_ignores_other_logs():
    got = L.creations_from_logs(ALL)
    assert len(got) == 6
    assert {c["launchpad"] for c in got} == {"four.meme", "flap"}
    for c in got:
        assert c["token"].startswith("0x") and len(c["token"]) == 42 and c["token"] != c["creator"]
        assert c["tx_hash"] and c["block"]
    assert L.decode_creation(FIX["other"][0]) is None


def test_token_is_the_right_data_word():
    lg = FIX["four_meme"][0]
    assert L.decode_creation(lg)["token"] == "0x" + lg["data"][2 + 64 + 24:2 + 128]
    lg = FIX["flap"][0]
    assert L.decode_creation(lg)["token"] == "0x" + lg["data"][2 + 3 * 64 + 24:2 + 4 * 64]


def test_wrong_emitter_does_not_count():
    fake = dict(FIX["four_meme"][0], address="0x" + "11" * 20)
    assert L.decode_creation(fake) is None
    swapped = dict(FIX["flap"][0], address=L.FOUR_MEME_FACTORY)      # right emitter, wrong event for it
    assert L.decode_creation(swapped) is None


class FakeRpc:
    def __init__(self, logs, fail_wide=False, fail_first=0):
        self.logs, self.fail_wide, self.fail_first, self.calls = logs, fail_wide, fail_first, []

    def get_block_number(self):
        return FIX["range"][1]

    def get_logs_strict(self, p):
        lo, hi = int(p["fromBlock"], 16), int(p["toBlock"], 16)
        self.calls.append((lo, hi, p))
        if self.fail_first:
            self.fail_first -= 1
            raise RuntimeError("down")
        if self.fail_wide and hi - lo + 1 > 1000:
            raise RuntimeError("-32005 range too large")
        return [l for l in self.logs if lo <= int(l["blockNumber"], 16) <= hi and l["topics"][0] in p["topics"][0]]


def test_query_is_narrow_and_halves_a_refused_window(monkeypatch):
    rpc = FakeRpc(ALL, fail_wide=True)
    lo, hi = FIX["range"]
    idx = L.LaunchpadIndex()
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    idx.scan(rpc, lo, hi, window=5000)
    assert len(idx) == 6
    for _, _, p in rpc.calls:
        assert set(a.lower() for a in p["address"]) == set(L.CREATION_EVENTS) and len(p["topics"][0]) == 2


def test_retry_with_backoff_then_raise():
    sleeps = []
    rpc = FakeRpc(ALL, fail_first=2)
    assert L.get_logs_with_retry(rpc, {"fromBlock": "0x1", "toBlock": "0x2", "topics": [[]]}, sleep=sleeps.append) == []
    assert sleeps == [1.0, 2.0]
    with pytest.raises(RuntimeError):
        L.get_logs_with_retry(FakeRpc(ALL, fail_first=9), {"fromBlock": "0x1", "toBlock": "0x2"}, sleep=lambda s: None)


def test_launchpad_of_lookup_and_lookback():
    lo, hi = FIX["range"]
    fm = L.decode_creation(FIX["four_meme"][0])["token"]
    fl = L.decode_creation(FIX["flap"][0])["token"]
    idx = L.LaunchpadIndex()
    assert L.launchpad_of(fm, idx) is None                    # no rpc, empty index
    rpc = FakeRpc(ALL)
    assert L.launchpad_of(fm, idx, rpc, lookback_blocks=hi - lo) == "four.meme"
    n = len(rpc.calls)
    assert L.launchpad_of(fl.upper().replace("0X", "0x"), idx, rpc, lookback_blocks=hi - lo) == "flap"
    assert len(rpc.calls) == n                                # hit: no extra RPC
    assert L.launchpad_of("0x" + "ab" * 20, idx, rpc, lookback_blocks=hi - lo) is None
    assert len(rpc.calls) == n                                # range already covered: miss costs nothing


def test_index_is_bounded():
    idx = L.LaunchpadIndex(max_entries=2)
    idx.add_logs(ALL)
    assert len(idx) == 2


def test_graduation_decoding_and_report():
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
    import launchpad_stats as S
    tok = "0x" + "12" * 20
    lg = {"address": L.FLAP_PORTAL, "topics": [S.FLAP_LAUNCHED_TO_DEX_TOPIC], "data": "0x" + "0" * 24 + "12" * 20 + "0" * 64}
    assert S.decode_graduation(lg) == {"launchpad": "flap", "token": tok}
    assert S.decode_graduation(dict(lg, address=L.FOUR_MEME_FACTORY)) is None      # right topic, wrong emitter
    cr = L.creations_from_logs(FIX["four_meme"] + FIX["flap"])
    fm = [c["token"] for c in cr if c["launchpad"] == "four.meme"]
    feed = {fm[0]: {"volume_24h": 100, "risk_level": "RUG", "pair_url": "x", "symbol": "A"},
            fm[1]: {"volume_24h": 300, "risk_level": "SAFE", "pair_url": "", "symbol": "B"}}
    rep = S.build_report(cr, {fm[0]: "four.meme"}, feed)
    r = rep["four.meme"]
    assert (r["launches"], r["reached_dex"], r["in_radar"], r["missing_from_radar"]) == (3, 1, 2, 1)
    assert r["volume_24h_total_usd"] == 400 and r["volume_24h_median_usd"] == 200 and r["high_risk_share"] == 0.5
    assert r["top5_by_volume"][0]["symbol"] == "B"
    assert rep["flap"]["in_radar"] == 0 and rep["flap"]["missing_from_radar"] == 3
