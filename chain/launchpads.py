"""Which launchpad created a token, read from the launchpad's own creation event (no heuristics).

How a token is recognised (verified against live BSC logs on 2026-11-30, see tests/fixtures/launchpad_creations.json):

* four.meme: the TokenManager2 contract 0x5c95...762b emits `TokenCreate(address creator, address token, uint256 requestId,
  string name, string symbol, uint256 totalSupply, uint256 launchTime, uint256 launchFee)`, topic0 0x396d5e90...ad20. Nothing is
  indexed: data word 0 is the creator, word 1 the token. The transaction `to` is that contract (a direct create call).
* flap: the Portal 0xe2cE...9De0 emits `TokenCreated(uint256 ts, address creator, uint256 nonce, address token, string name,
  string symbol, string meta)`, topic0 0x504e7f36...9603. Nothing is indexed: data word 1 is the creator, word 3 the token. The
  emitter is always the Portal, but the transaction `to` is often a router or aggregator, so only the emitter counts.

Neither event indexes the token, so "which launchpad made token X" cannot be asked of the node directly. LaunchpadIndex reads the
creation logs of a block range (one eth_getLogs for both emitters, filtered by emitter address and topic0) and answers lookups from
memory. `launchpad_of` fills the index on a miss by scanning a bounded window of recent blocks."""

import time
from typing import Any, Dict, Iterable, List, Optional

from chain import flap
from chain.addresses import FLAP_PORTAL, FOUR_MEME_FACTORY

FOUR_MEME = "four.meme"
FLAP = "flap"

# keccak256("TokenCreate(address,address,uint256,string,string,uint256,uint256,uint256)"); tests recompute it
FOUR_MEME_TOKEN_CREATE_TOPIC = "0x396d5e902b675b032348d3d2e9517ee8f0c4a926603fbc075d3d282ff00cad20"
FLAP_TOKEN_CREATED_TOPIC = flap.TOKEN_CREATED_TOPIC

# THE REGISTRY. To add a launchpad: add one entry here (emitter address, topic0 of its creation event, which data words hold the
# creator and the token, how many words the event has at least) and a fixture + test; the worker, the report script and the UI badge
# pick the label up (the UI shows an unknown label as plain text, app.js LAUNCHPAD_BADGES gives it a name and colour).
# emitter (lowercase) -> spec
CREATION_EVENTS = {
    FOUR_MEME_FACTORY.lower(): {"label": FOUR_MEME, "topic": FOUR_MEME_TOKEN_CREATE_TOPIC, "creator_word": 0, "token_word": 1, "min_words": 8},
    FLAP_PORTAL.lower(): {"label": FLAP, "topic": FLAP_TOKEN_CREATED_TOPIC, "creator_word": 1, "token_word": 3, "min_words": 7},
}
LABELS = tuple(spec["label"] for spec in CREATION_EVENTS.values())

DEFAULT_WINDOW = 5000            # public endpoints answered up to 10,000 blocks; ranges above that were rejected
MAX_ENTRIES = 60000              # ~ 6 days of both launchpads together; oldest entries are dropped first


def _words(data: str) -> List[str]:
    d = (data or "0x")[2:]
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def _addr(word: str) -> str:
    return "0x" + word[-40:].lower()


def decode_creation(log: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One creation log -> {launchpad, token, creator, tx_hash, block, log_index}; None when the log is not a creation event of
    its emitter (wrong emitter, wrong topic0, or data too short). The emitter is checked, so a copy of the event signature on
    another contract never counts."""
    spec = CREATION_EVENTS.get((log.get("address") or "").lower())
    topics = log.get("topics") or []
    if not spec or not topics or topics[0].lower() != spec["topic"]:
        return None
    w = _words(log.get("data"))
    if len(w) < spec["min_words"]:
        return None
    label = spec["label"]
    creator, token = _addr(w[spec["creator_word"]]), _addr(w[spec["token_word"]])
    blk = log.get("blockNumber")
    li = log.get("logIndex")
    return {
        "launchpad": label, "token": token, "creator": creator, "tx_hash": log.get("transactionHash"),
        "block": int(blk, 16) if isinstance(blk, str) else blk,
        "log_index": int(li, 16) if isinstance(li, str) else li,
    }


def creations_from_logs(logs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [c for c in (decode_creation(lg) for lg in logs) if c]


def get_logs_with_retry(rpc, params: Dict[str, Any], attempts: int = 6, base_delay: float = 1.0, sleep=time.sleep) -> List[Dict[str, Any]]:
    """eth_getLogs that raises only after `attempts` tries with growing pauses. An endpoint answering nothing is an error, not
    "no logs": a caller that treated it as empty would silently report a launchpad as having no launches."""
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            return rpc.get_logs_strict(params)
        except Exception as e:  # noqa: BLE001 - any transport failure is retried the same way
            last = e
            if i < attempts - 1:
                sleep(base_delay * (2 ** i))
    raise RuntimeError(f"eth_getLogs {params.get('fromBlock')}-{params.get('toBlock')} failed after {attempts} tries: {last}")


def fetch_creation_logs(rpc, from_block: int, to_block: int, window: int = DEFAULT_WINDOW, sleep=time.sleep,
                        extra_topics: Iterable[str] = (), progress=None) -> List[Dict[str, Any]]:
    """Raw creation logs of both launchpads for [from_block, to_block], in windows. A window the node refuses is halved (the public
    nodes answer -32005 for a range that is too wide) down to 500 blocks, then the error is raised. `extra_topics` adds more topic0
    values to the same query (still only the two emitters); callers filter what they get back with decode_creation.

    RETENTION WARNING: an endpoint that has pruned a range answers [] instead of an error. bsc-rpc.publicnode.com serves only about the
    last 50,000 blocks (~6 h) of logs (checked 2026-11-30: 17 creations per 1,000 blocks inside, 0 beyond), so an old range read from
    it looks like "no launches". Check the per-day counts of any long scan; public-bsc.nownodes.io answered back to 1M blocks (5000-block cap)."""
    out: List[Dict[str, Any]] = []
    start = from_block
    emitters = list(CREATION_EVENTS)
    topics = [list(dict.fromkeys([spec["topic"] for spec in CREATION_EVENTS.values()] + list(extra_topics)))]
    size = max(1, window)
    while start <= to_block:
        end = min(start + size - 1, to_block)
        try:
            out += get_logs_with_retry(rpc, {"fromBlock": hex(start), "toBlock": hex(end), "address": emitters, "topics": topics},
                                       attempts=2 if size > 1000 else 6, sleep=sleep)      # a big window that fails is usually a node-side timeout: shrink first
        except RuntimeError:
            if size <= 500:
                raise
            size = max(500, size // 2)
            continue
        start = end + 1
        if progress:
            progress(end, to_block, len(out))
    return out


class LaunchpadIndex:
    """token address -> (launchpad, creation block), fed from creation logs. Safe to share between threads (dict operations only)."""

    def __init__(self, max_entries: int = MAX_ENTRIES):
        self.max_entries = max_entries
        self._by_token: Dict[str, Dict[str, Any]] = {}
        self.scanned_from: Optional[int] = None      # lowest block whose creations are in the index
        self.scanned_to: Optional[int] = None        # highest block whose creations are in the index

    def __len__(self) -> int:
        return len(self._by_token)

    def add_logs(self, logs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        added = creations_from_logs(logs)
        for c in added:
            self._by_token[c["token"]] = c
        if len(self._by_token) > self.max_entries:
            for k in sorted(self._by_token, key=lambda t: self._by_token[t]["block"] or 0)[:len(self._by_token) - self.max_entries]:
                del self._by_token[k]
        return added

    def scan(self, rpc, from_block: int, to_block: int, window: int = DEFAULT_WINDOW) -> List[Dict[str, Any]]:
        """Reads the creations of a block range into the index and returns them. Raises if a range cannot be read, and then the
        covered range is not extended, so the caller never believes it has seen blocks it has not."""
        added = self.add_logs(fetch_creation_logs(rpc, from_block, to_block, window))
        self.scanned_from = from_block if self.scanned_from is None else min(self.scanned_from, from_block)
        self.scanned_to = to_block if self.scanned_to is None else max(self.scanned_to, to_block)
        return added

    def get(self, token: str) -> Optional[Dict[str, Any]]:
        return self._by_token.get((token or "").lower())

    def lookup(self, token: str) -> Optional[str]:
        c = self.get(token)
        return c["launchpad"] if c else None


def launchpad_of(token: str, index: LaunchpadIndex, rpc=None, lookback_blocks: int = 0, head: Optional[int] = None) -> Optional[str]:
    """"four.meme", "flap" or None for a token address.

    Answers from `index`. On a miss, and only when `rpc` and `lookback_blocks` are given, the `lookback_blocks` blocks before `head`
    (default: the chain head) that the index has not covered yet are scanned once, then the lookup is repeated. None means: not
    created by either launchpad within what has been scanned, which is a statement about the scanned blocks, not about all time."""
    hit = index.lookup(token)
    if hit or rpc is None or lookback_blocks <= 0:
        return hit
    head = head if head is not None else rpc.get_block_number()
    if not head:
        return None
    lo = head - lookback_blocks
    if index.scanned_from is None or index.scanned_to is None:
        index.scan(rpc, lo, head)
    else:
        if lo < index.scanned_from:
            index.scan(rpc, lo, index.scanned_from - 1)
        if head > index.scanned_to:
            index.scan(rpc, index.scanned_to + 1, head)
    return index.lookup(token)
