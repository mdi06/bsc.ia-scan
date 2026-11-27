"""Flap Portal detection (chain/flap.py). The fixture holds real Portal logs from BSC (see its _note). The "Agent ID collection"
case is hand-built: the one real gated launch found used another collection, so its FlapNFTGated nft is swapped for the registry."""
import copy
import json
import os

import monitor
import worker
from chain import flap

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flap_portal_logs.json")))
GATED_TX = "0x1ccb439074e86fa5ec886121511e4c6153ae5a8edacb9f3f7edf8b1b0995aaa2"
TOKEN = "0x4ccbb56cd8866ad1260ad2c2ff8f97b8d16b7777"
AORP = "0x92b7258e3fa477cd7f8d806746793fa043f9500b"
REG = monitor.AGENT_ID_REGISTRY.lower()


def _agent_id_logs():
    logs = copy.deepcopy(FIX["gated_launch"])
    for lg in logs:
        if lg["topics"][0] == flap.NFT_GATED_TOPIC:
            lg["data"] = lg["data"][:-40] + REG[2:]
    return logs


def test_topics_match_the_documented_signatures():
    from Crypto.Hash import keccak
    for sig, topic in [("TokenCreated(uint256,address,uint256,address,string,string,string)", flap.TOKEN_CREATED_TOPIC),
                       ("FlapNFTGated(address,address)", flap.NFT_GATED_TOPIC),
                       ("LaunchedToDEX(address,address,uint256,uint256)", flap.LAUNCHED_TO_DEX_TOPIC)]:
        k = keccak.new(digest_bits=256)
        k.update(sig.encode())
        assert "0x" + k.hexdigest() == topic


def test_real_gated_launch_is_decoded_and_paired():
    [launch] = flap.gated_launches_from_logs(FIX["gated_launch"])
    assert launch["token"] == TOKEN and launch["symbol"] == "JAGENT" and launch["name"] == "JAGENT"
    assert launch["nft"] == AORP and launch["tx_hash"] == GATED_TX
    assert launch["creator"].startswith("0x") and launch["block"] == 0x81b0371
    # AgentOrRealPerson is whitelisted on the Portal but is not the Agent ID collection Radar tracks
    assert launch["agent_id_gate"] is False


def test_gate_on_the_agent_id_registry_counts():
    [launch] = flap.gated_launches_from_logs(_agent_id_logs())
    assert launch["nft"] == REG and launch["agent_id_gate"] is True


def test_plain_launch_and_foreign_logs_are_ignored():
    assert flap.gated_launches_from_logs(FIX["plain_launch"]) == []
    assert flap.decode_nft_gated(FIX["plain_launch"][0]) is None
    foreign = [dict(lg, address="0x" + "11" * 20) for lg in FIX["gated_launch"]]
    assert flap.gated_launches_from_logs(foreign) == []
    # a gate whose TokenCreated is missing is skipped, never half-recorded
    gate_only = [lg for lg in FIX["gated_launch"] if lg["topics"][0] == flap.NFT_GATED_TOPIC]
    assert flap.gated_launches_from_logs(gate_only) == []


def test_find_gated_launches_reads_gates_then_the_receipt():
    class Rpc:
        def __init__(self):
            self.ranges = []

        def get_logs_strict(self, params):
            self.ranges.append((params["fromBlock"], params["toBlock"]))
            assert params["address"] == monitor.FLAP_PORTAL and params["topics"] == [flap.NFT_GATED_TOPIC]
            return [lg for lg in _agent_id_logs() if lg["topics"][0] == flap.NFT_GATED_TOPIC] if len(self.ranges) == 1 else []

        def get_receipt(self, h):
            assert h == GATED_TX
            return {"logs": _agent_id_logs()}
    rpc = Rpc()
    found = flap.find_gated_launches(rpc, 100, 20150, chunk=10000)
    assert [f["token"] for f in found] == [TOKEN] and found[0]["agent_id_gate"]
    assert len(rpc.ranges) == 3


def test_portal_is_known_infrastructure_but_not_a_registry_reference():
    assert monitor.FLAP_PORTAL.lower() in monitor.known_infra_addresses()
    assert monitor.FLAP_VAULT_PORTAL.lower() in monitor.launchpad_addresses()
    assert monitor.FLAP_PORTAL.lower() in monitor.launchpad_addresses()
    # every Flap token's code mentions the Portal: it must not make them all look like Agent ID mints
    assert not monitor.matches_tracked_registry("0x6080" + monitor.FLAP_PORTAL.lower()[2:])
    assert monitor.is_launchpad_factory("", monitor.FLAP_PORTAL) == (True, "Flap Portal")


def test_worker_records_agent_id_launch_and_skips_other_gates(monkeypatch):
    saved, history = [], []
    monkeypatch.setattr(worker, "get_shared_history", lambda force_refresh=False: history)
    monkeypatch.setattr(monitor, "save_history", lambda h, delta=None: saved.append(delta))
    monkeypatch.setattr(monitor, "analyze_contract", lambda rpc, a, w: {"classification": {"standard": "BEP-20 Token (18 decimals)", "icon": "🪙"}, "max_supply": None, "total_minted": 0})
    monkeypatch.setattr(worker, "_enrich_contract_background", lambda *a, **k: None)

    [other] = flap.gated_launches_from_logs(FIX["gated_launch"])
    worker._process_flap_gated_launch(None, other, "0xwallet")
    assert saved == []

    [launch] = flap.gated_launches_from_logs(_agent_id_logs())
    worker._process_flap_gated_launch(None, launch, "0xwallet")
    worker._process_flap_gated_launch(None, launch, "0xwallet")           # seen twice: recorded once
    [rec] = saved
    assert rec["contract"] == TOKEN and rec["symbol"] == "JAGENT" and rec["tx_hash"] == GATED_TX
    assert rec["deployer"] == launch["creator"] and rec["launchpad"] == "Flap" and rec["flap_gate_nft"] == REG
    assert rec["mint_price_str"] == "DEX Traded" and not worker._has_mint(rec)
