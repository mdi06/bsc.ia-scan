"""Flap Portal launches that are gated by an Agent ID collection. Flap's own indexer docs
(docs.flap.sh/en/flap/v2/developers/bonding-curve/build-an-indexer) say: the Portal emits TokenCreated for every launch and
FlapNFTGated(token, nft) once, in the same transaction, for a launch only holders of an NFT of `nft` can trade on the curve.
Radar does not claim any tie to Flap: this only reads public logs."""

from typing import Any, Dict, List, Optional

from chain.addresses import AGENT_ID_REGISTRY, FLAP_PORTAL

# keccak256 of the event signatures in the docs (checked against Portal logs on BSC)
TOKEN_CREATED_TOPIC = "0x504e7f360b2e5fe33cbaaae4c593bc55305328341bf79009e43e0e3b7f699603"  # TokenCreated(uint256,address,uint256,address,string,string,string)
NFT_GATED_TOPIC = "0x2179156b3d2ade0f0de96eff28a7c29d924002784e113e69108d91a02cbf9098"      # FlapNFTGated(address,address)
LAUNCHED_TO_DEX_TOPIC = "0x6e4f47630b8745b8cacbd44f42a8a33e7eea7cc08ef22fc7630f4f385784ff7d"  # LaunchedToDEX(address,address,uint256,uint256)

# Collections Radar counts as "the Agent ID". Flap lets any whitelisted ERC-721 collection gate a launch, so a gated launch
# is a Radar Agent ID launch only when its collection is the Binance .ai Agent ID registry Radar already tracks.
AGENT_ID_GATE_COLLECTIONS = {AGENT_ID_REGISTRY.lower()}


def _words(data: str) -> List[str]:
    d = (data or "0x")[2:]
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def _addr(word: str) -> str:
    return "0x" + word[-40:].lower()


def _string_at(data: str, head_word: int) -> str:
    """ABI dynamic string whose offset sits in head word `head_word`."""
    d = (data or "0x")[2:]
    off = int(d[head_word * 64:(head_word + 1) * 64], 16) * 2
    n = int(d[off:off + 64], 16) * 2
    return bytes.fromhex(d[off + 64:off + 64 + n]).decode("utf-8", "replace")


def decode_nft_gated(log: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """FlapNFTGated(address token, address nft) -> {token, nft}; None for any other log."""
    topics = log.get("topics") or []
    w = _words(log.get("data"))
    if not topics or topics[0].lower() != NFT_GATED_TOPIC or len(w) < 2:
        return None
    return {"token": _addr(w[0]), "nft": _addr(w[1])}


def decode_token_created(log: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """TokenCreated(ts, creator, nonce, token, name, symbol, meta); None for any other log."""
    topics = log.get("topics") or []
    w = _words(log.get("data"))
    if not topics or topics[0].lower() != TOKEN_CREATED_TOPIC or len(w) < 7:
        return None
    return {
        "ts": int(w[0], 16), "creator": _addr(w[1]), "nonce": int(w[2], 16), "token": _addr(w[3]),
        "name": _string_at(log["data"], 4), "symbol": _string_at(log["data"], 5), "meta": _string_at(log["data"], 6),
    }


def gated_launches_from_logs(logs: List[Dict[str, Any]], portal: str = FLAP_PORTAL) -> List[Dict[str, Any]]:
    """Pairs every FlapNFTGated with the TokenCreated of the same transaction and token. `logs` are Portal logs (a receipt's
    logs, or eth_getLogs output). A gate without its TokenCreated is skipped: Flap documents TokenCreated as required."""
    portal = portal.lower()
    created = {}
    for lg in logs:
        if (lg.get("address") or "").lower() != portal:
            continue
        tc = decode_token_created(lg)
        if tc:
            created[(lg.get("transactionHash"), tc["token"])] = tc
    out = []
    for lg in logs:
        if (lg.get("address") or "").lower() != portal:
            continue
        g = decode_nft_gated(lg)
        tc = created.get((lg.get("transactionHash"), g["token"])) if g else None
        if not tc:
            continue
        out.append({
            **tc,
            "nft": g["nft"],
            "agent_id_gate": g["nft"] in AGENT_ID_GATE_COLLECTIONS,
            "tx_hash": lg.get("transactionHash"),
            "block": int(lg["blockNumber"], 16) if isinstance(lg.get("blockNumber"), str) else lg.get("blockNumber"),
        })
    return out


def find_gated_launches(rpc, from_block: int, to_block: int, chunk: int = 10000) -> List[Dict[str, Any]]:
    """Gated launches in a block range: the (rare) FlapNFTGated logs first, then the receipt of each launch transaction for its
    TokenCreated. Raises if a log range cannot be read, so the caller does not move past blocks it never saw."""
    found, start = [], from_block
    while start <= to_block:
        end = min(start + chunk - 1, to_block)
        gates = rpc.get_logs_strict({"fromBlock": hex(start), "toBlock": hex(end), "address": FLAP_PORTAL,
                                     "topics": [NFT_GATED_TOPIC]})
        for tx_hash in dict.fromkeys(g["transactionHash"] for g in gates):
            rcpt = rpc.get_receipt(tx_hash)
            if not rcpt:
                raise RuntimeError(f"no receipt for Flap gated launch {tx_hash}")
            found += gated_launches_from_logs(rcpt.get("logs", []))
        start = end + 1
    return found
