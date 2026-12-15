#!/usr/bin/env python3
"""
Ingestion worker (write side). Runs as its own process, separate from api.py, and persists
what it finds through db.py. Background threads:
1. Discovery: scans new BSC blocks for smart-wallet calls and Agent ID registry deployments
2. Fast-track progress sweeper (every 15s): on-chain minted/supply for active drops
3. Market dynamics updater (every 120s): DexScreener / Pancake liquidity, price, volume
4. Element Market sweeper: NFT floor price and secondary volume
5. Proxy / factory watcher: clone-style drops
6. Agent ID counter: .ai wallet mint count
7. Flap gated launches: Agent ID-gated token launches from the Flap Portal (FlapNFTGated logs)
"""

import os
import time
import json
import re
import threading
import concurrent.futures
import urllib.error
import urllib.request

import filters
import monitor
from chain import flap, launchpads
from chain.activity import ChainActivity
from common.runtime import run_memory_guard_loop
from db import db
from typing import Optional, List, Dict, Any, Tuple

history_lock = threading.RLock()

# token -> launchpad, fed by run_launchpad_index_loop from the launchpads' own creation events (chain/launchpads.py).
LAUNCHPAD_INDEX = launchpads.LaunchpadIndex()
LAUNCHPAD_INDEX_MODE = os.environ.get("LAUNCHPAD_INDEX", "on").strip().lower()      # "off" keeps the loop from starting
LAUNCHPAD_CATCHUP_BLOCKS = 1200      # blocks read at start-up so tokens created just before a restart are still labelled


def stamp_launchpad(entry: dict) -> None:
    """Sets entry["launchpad"] ("four.meme" / "flap") when the creation event of entry["contract"] has been indexed. No RPC: a miss
    leaves the record untouched, and run_launchpad_index_loop labels it when the event is read. Never overwrites a label."""
    if entry.get("launchpad"):
        return
    lp = LAUNCHPAD_INDEX.lookup(entry.get("contract"))
    if lp:
        entry["launchpad"] = lp

# In-process copy of the drop list, refreshed from the DB at most every 15s.
SHARED_HISTORY = None
_last_shared_history_time = 0.0

def get_shared_history(force_refresh: bool = False) -> List[Dict[str, Any]]:
    global SHARED_HISTORY, _last_shared_history_time
    now = time.time()
    with history_lock:
        if force_refresh or SHARED_HISTORY is None or (now - _last_shared_history_time > 15.0):
            SHARED_HISTORY = monitor.load_history()
            _last_shared_history_time = now
        return SHARED_HISTORY

enrichment_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="AlphaEnricher")
discovery_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="CandidateAnalyzer")
fast_sweep_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="FastSweeper")


def _enrich_contract_background(rpc: monitor.BscRpcClient, contract_addr: str, deployer_addr: Optional[str], det: dict):
    """Adds GoPlus security and DexScreener market data to a newly discovered drop."""
    try:
        mkt = monitor.analyze_market_interest(rpc, contract_addr, deployer_addr, det)
        with history_lock:
            history = get_shared_history()
            for item in history:
                if item.get("contract", "").lower() == contract_addr.lower():
                    item["score"] = mkt.get("score", item.get("score", 0))
                    item["rating"] = mkt.get("rating", item.get("rating", "🌱 EARLY"))
                    item["lp_usd"] = mkt.get("lp_usd", 0)
                    item["lp_wbnb"] = mkt.get("lp_wbnb", 0)
                    if mkt.get("token_symbol"):
                        item["token_symbol"] = mkt["token_symbol"]
                    item["token_price_usd"] = mkt.get("token_price_usd", 0)
                    # counts the sources did not report (None) are left as they were; never replaced by a guess
                    for k in ("holders", "buys_24h", "buys_1h"):
                        if mkt.get(k) is not None:
                            item[k] = max(item.get(k) or 0, mkt[k])
                    if mkt.get("sells_24h") is not None:
                        item["sells_24h"] = mkt["sells_24h"]
                    item["volume_24h"] = mkt.get("volume_24h", 0.0)
                    item["market_cap"] = mkt.get("market_cap", 0.0)
                    item["fdv"] = mkt.get("fdv", 0.0)
                    item["price_change_24h"] = mkt.get("price_change_24h", 0.0)
                    item.update(monitor.linked_market_fields(mkt))
                    if mkt.get("pair_url"):
                        item["pair_url"] = mkt["pair_url"]
                    if mkt.get("security"):
                        item["security"] = mkt["security"]
                    item["risk_level"] = mkt.get("risk_level", "SAFE")
                    item["risk_badge"] = mkt.get("risk_badge", "🟢 Clean")
                    item["risk_flags"] = mkt.get("risk_flags", [])
                    item["sniper_ready"] = mkt.get("sniper_ready", False)
                    item["sniper_status"] = mkt.get("sniper_status", "TRACKING")
                    item["sniper_badge"] = mkt.get("sniper_badge", "⏳ Tracking")
                    item["sniper_checklist"] = mkt.get("sniper_checklist", [])
                    if mkt.get("dev_root"):
                        item["dev_root"] = mkt["dev_root"]
                    if mkt.get("cluster_devs"):
                        item["cluster_devs"] = mkt["cluster_devs"]
                    if mkt.get("cluster_n"):
                        item["cluster_n"] = mkt["cluster_n"]
                    if mkt.get("hold"):
                        item["hold"] = mkt["hold"]
                        item["holder_distribution"] = mkt["hold"]
                    monitor.save_history(history, delta=item)
                    print(f"[🧠 Alpha Drop Enriched] {item.get('name')} ({contract_addr}) Score: {item['score']} | {item['risk_badge']}", flush=True)
                    break
    except Exception as e:
        print(f"[⚠️ Background Enrichment Notice {contract_addr}] {e}", flush=True)


def _apply_mint_terms(item: dict, terms: dict) -> None:
    """Stores the terms; when the stored mint call gave no verdict and one of the contract's own public mint
    functions went through instead (terms["working_call"]), that call replaces the stored one, so the site's Mint
    button and CLI command use a call that works (the stored one was often the deployment bytecode).

    A gate proven earlier is kept when a re-check can't decide: once a mint is paused or closed, a test mint never
    reaches the Agent ID check again (seen: House answered NoAgent(), then Paused()), but the requirement stands."""
    prev = item.get("mint_terms") if isinstance(item.get("mint_terms"), dict) else {}
    if terms.get("gate") == "unknown" and prev.get("gate") in ("agent_id", "whitelist", "open"):
        terms["gate"] = prev["gate"]
        terms["gate_from"] = "earlier_check"
    working = terms.get("working_call")
    if working and terms.get("alt_call"):
        item["mint_calldata"] = working
        terms["mint_call"] = "repaired"
    item["mint_terms"] = terms


def _attach_mint_terms(rpc, entry: dict, det: dict, holder: Optional[str] = None) -> None:
    """Sets entry["mint_terms"] (per-wallet limit, start/end, gate, cap status; see monitor.probe_mint_terms).
    A failure leaves the field out: the backfill loop retries it later."""
    if not _has_mint(entry):
        return
    try:
        _apply_mint_terms(entry, monitor.probe_mint_terms(
            rpc, entry["contract"], entry.get("mint_calldata"), entry.get("mint_value_wei"),
            code=det.get("_code"), cap_status=det.get("cap_status"),
            holder_wallets=[holder] if holder else (),
        ))
    except Exception as exc:
        print(f"[⚠️ Mint Terms] probe failed for {entry.get('contract')}: {exc}", flush=True)


def _process_smart_money_candidate(rpc, rcv, snd, aid, tx_h, b, tx_val, inp, wallet):
    """Analyzes a contract that a tracked smart wallet called, and records it as a new drop."""
    with history_lock:
        history = get_shared_history()
        if any(item.get("contract", "").lower() == rcv.lower() for item in history):
            return
    try:
        # A tracked wallet approving or transferring an existing token (USD1, SOON, Tether Gold, ...) says nothing about
        # a new drop. Calls that can mint, and plain value sends to payable mint contracts, still go through.
        if monitor.is_non_mint_call(inp):
            return

        det = monitor.analyze_contract(rpc, rcv, wallet)
        cls = det.get("classification", {})
        if monitor.is_system_infra({"contract": rcv, "classification": cls, "name": det.get("name"), "symbol": det.get("symbol"), "max_supply": det.get("max_supply"), "total_minted": det.get("total_minted")}):
            return

        if monitor.is_synthetic_stock_or_peg(det.get("name"), det.get("symbol"), rcv):
            return

        if len(inp) < 10 or inp in ("", "0x"):
            mint_cd = "0x"
            val_str = str(tx_val)
            p_str = f"{tx_val/1e18:.4f} BNB" if tx_val > 0 else "⭐ FREE"
            bnb_val = tx_val / 1e18
            free_m = (tx_val == 0)
        else:
            base_cd = det.get("mint_calldata") if det.get("has_mint") else inp
            mint_cd = monitor.replace_calldata_recipient(base_cd, wallet, original_sender=snd)
            val_str = det.get("mint_value_wei") or str(tx_val)
            p_str = det.get("mint_price_str") or (f"{tx_val/1e18:.4f} BNB" if tx_val > 0 else "⭐ FREE")
            bnb_val = det.get("mint_price_bnb", 0.0) or (tx_val / 1e18)
            free_m = det.get("has_free_mint", False)

        new_entry = {
            "block": b,
            "contract": rcv,
            "deployer": "",
            "tx_hash": tx_h,
            "name": det.get("name") or "New Drop",
            "symbol": det.get("symbol") or "",
            "standard": cls.get("standard", ""),
            "icon": cls.get("icon", ""),
            "is_paused": det.get("is_paused"),
            "has_free_mint": free_m,
            "mint_price_str": p_str,
            "mint_price_bnb": bnb_val,
            "mint_value_wei": val_str,
            "max_supply": det.get("max_supply"),
            **_mint_slots_field(det),
            "total_minted": det.get("total_minted", 0),
            "score": 10,
            "rating": "🌱 EARLY",
            "lp_usd": 0,
            "lp_wbnb": 0,
            "token_symbol": det.get("symbol") or "",
            "token_price_usd": 0,
            "holders": None,   # unknown until a market source or an on-chain count says otherwise
            "buys_24h": None,
            "buys_1h": None,
            "sells_24h": 0,
            "volume_24h": 0.0,
            "market_url": det.get("market_url", ""),
            "pair_url": "",
            "mint_calldata": mint_cd,
            "signals": [f"Discovered via smart wallet {aid}"],
            "detected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "smart_wallets": [aid],
            "smart_minters": [aid],
            "has_refund": det.get("has_refund", False),
            "security": {},
            "risk_level": "SAFE",
            "risk_badge": "🟢 Clean",
            "risk_flags": [],
            "sniper_ready": False,
            "sniper_status": "TRACKING",
            "sniper_badge": "⏳ Tracking",
            "sniper_checklist": []
        }
        _attach_mint_terms(rpc, new_entry, det, holder=snd)
        with history_lock:
            history = get_shared_history()
            if not any(item.get("contract", "").lower() == rcv.lower() for item in history):
                history.insert(0, new_entry)
                monitor.save_history(history, delta=new_entry)
                print(f"[🔥 NEW ALPHA DROP DISCOVERED] {det.get('name')} ({rcv}) via {aid}!", flush=True)

        _enrich_contract_background(rpc, rcv, None, det)
    except Exception as ex:
        print(f"[⚠️ Smart Money Analysis Notice {rcv}] {ex}", flush=True)


def _process_registry_candidate(rpc, tx_h, b, snd, tx_val, inp, wallet, known_infra):
    """Analyzes a transaction that references the Agent ID registry and records the contract it deployed."""
    try:
        rcpt = rpc.get_receipt(tx_h)
        if not rcpt or int(rcpt.get("status", "0"), 16) != 1:
            return
        dep_addr = rcpt.get("contractAddress")
        if not dep_addr:
            for log in rcpt.get("logs", []):
                log_addr = log.get("address")
                if log_addr and len(log_addr) == 42 and log_addr.lower() not in known_infra:
                    code = rpc.get_code(log_addr)
                    if code and len(code) > 2 and monitor.matches_tracked_registry(code):
                        dep_addr = log_addr
                        break

        if not dep_addr:
            return
        dep_addr = dep_addr.lower()
        with history_lock:
            history = get_shared_history()
            if any(x.get("contract", "").lower() == dep_addr for x in history):
                return

        det = monitor.analyze_contract(rpc, dep_addr, wallet)
        cls = det.get("classification", {})
        if monitor.is_system_infra({"contract": dep_addr, "classification": cls, "name": det.get("name"), "symbol": det.get("symbol"), "max_supply": det.get("max_supply"), "total_minted": det.get("total_minted")}):
            return

        if len(inp) < 10 or inp in ("", "0x"):
            mint_cd = "0x"
            val_str = str(tx_val)
            p_str = f"{tx_val/1e18:.4f} BNB" if tx_val > 0 else "⭐ FREE"
            bnb_val = tx_val / 1e18
            free_m = (tx_val == 0)
        else:
            base_cd = det.get("mint_calldata") if det.get("has_mint") else inp
            mint_cd = monitor.replace_calldata_recipient(base_cd, wallet, original_sender=snd)
            val_str = det.get("mint_value_wei") or str(tx_val)
            p_str = det.get("mint_price_str") or (f"{tx_val/1e18:.4f} BNB" if tx_val > 0 else "⭐ FREE")
            bnb_val = det.get("mint_price_bnb", 0.0) or (tx_val / 1e18)
            free_m = det.get("has_free_mint", False)

        new_entry = {
            "block": b,
            "contract": dep_addr,
            "deployer": snd,
            "tx_hash": tx_h,
            "name": det.get("name") or "New Drop",
            "symbol": det.get("symbol") or "",
            "standard": cls.get("standard", ""),
            "icon": cls.get("icon", ""),
            "is_paused": det.get("is_paused"),
            "has_free_mint": free_m,
            "mint_price_str": p_str,
            "mint_price_bnb": bnb_val,
            "mint_value_wei": val_str,
            "max_supply": det.get("max_supply"),
            **_mint_slots_field(det),
            "total_minted": det.get("total_minted", 0),
            "score": 10,
            "rating": "🌱 EARLY",
            "lp_usd": 0,
            "lp_wbnb": 0,
            "token_symbol": det.get("symbol") or "",
            "token_price_usd": 0,
            "holders": None,
            "buys_24h": None,
            "buys_1h": None,
            "sells_24h": 0,
            "volume_24h": 0.0,
            "market_url": det.get("market_url", ""),
            "pair_url": "",
            "mint_calldata": mint_cd,
            "signals": ["Block-0 Agent ID Registry Drop"],
            "detected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "has_refund": det.get("has_refund", False),
            "security": {},
            "risk_level": "SAFE",
            "risk_badge": "🟢 Clean",
            "risk_flags": [],
            "sniper_ready": False,
            "sniper_status": "TRACKING",
            "sniper_badge": "⏳ Tracking",
            "sniper_checklist": []
        }
        _attach_mint_terms(rpc, new_entry, det)
        stamp_launchpad(new_entry)
        with history_lock:
            history = get_shared_history()
            if not any(x.get("contract", "").lower() == dep_addr for x in history):
                history.insert(0, new_entry)
                monitor.save_history(history, delta=new_entry)
                print(f"[🚨 BLOCK-0 AGENT ID DROP] {det.get('name')} ({dep_addr}) deployed by {snd}!", flush=True)

        _enrich_contract_background(rpc, dep_addr, snd, det)
    except Exception as e:
        print(f"[⚠️ Registry Candidate Notice {tx_h}] {e}", flush=True)


class SharedBlockSource:
    """One full-block download (eth_getBlockByNumber with transactions, ~140 KB raw / ~30 KB gzipped on BSC) shared
    by the loops that read every block: the discovery loop and the proxy-factory watcher used to download each block
    twice. A block is kept until every reader has taken it, at most `max_blocks` of them (the loops skip ahead
    when more than 30 blocks behind, so older ones would never be read). Two readers asking for the same block at
    once share one request. Empty / failed answers are not kept, so each caller's retry logic still applies."""

    def __init__(self, readers: int = 2, max_blocks: int = 32, wait_sec: float = 10.0):
        self.readers = readers
        self.max_blocks = max_blocks
        self.wait_sec = wait_sec
        self._lock = threading.Lock()
        self._blocks: Dict[int, tuple] = {}        # number -> (block, set of reader names that took it)
        self._inflight: Dict[int, threading.Event] = {}
        self.fetches = 0                             # RPC block downloads (for logs / tests)

    def _take(self, num: int, reader: str):
        """The cached block for `reader`, dropped once every reader has it. Call with the lock held."""
        ent = self._blocks.get(num)
        if ent is None:
            return None
        block, took = ent
        took.add(reader)
        if len(took) >= self.readers:
            del self._blocks[num]
        return block

    def get(self, rpc, num: int, reader: str) -> Dict[str, Any]:
        with self._lock:
            block = self._take(num, reader)
            if block is not None:
                return block
            ev = self._inflight.get(num)
            owner = ev is None
            if owner:
                ev = self._inflight[num] = threading.Event()
        if not owner:
            ev.wait(self.wait_sec)
            with self._lock:
                block = self._take(num, reader)
            if block is not None:
                return block
            return self._fetch(rpc, num)       # the other reader's download failed: try ourselves
        block = None
        try:
            block = self._fetch(rpc, num)
            return block
        finally:
            with self._lock:
                self._inflight.pop(num, None)
                if block and "transactions" in block:
                    self._blocks[num] = (block, {reader})
                    while len(self._blocks) > self.max_blocks:
                        del self._blocks[min(self._blocks)]
            ev.set()

    def _fetch(self, rpc, num: int) -> Dict[str, Any]:
        self.fetches += 1
        return rpc.get_block(num, full_tx=True)


SHARED_BLOCKS = SharedBlockSource()
# Contracts the discovery loop saw transactions to; the fast sweeper re-reads only drops that show up here.
ACTIVITY = ChainActivity()


def run_discovery_loop():
    """Scans each new BSC block for smart-wallet calls and Agent ID registry references."""
    print("[🚀 Worker Engine] Initializing 24/7 Autonomous Scanner...", flush=True)
    time.sleep(2)

    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)
    wallet = monitor.DEFAULT_WALLET
    history = get_shared_history()
    smart_wallets = monitor.load_smart_wallets()

    known_infra = monitor.known_infra_addresses()

    cur = rpc.get_block_number()
    while cur is None:
        print("[⚠️ Worker Engine] Waiting for valid BSC block from RPC...", flush=True)
        time.sleep(2.0)
        cur = rpc.get_block_number()
    last_block = cur - 1
    processed_txs = set()
    queued_candidates = set()

    print(f"[🚀 Worker Engine] Loaded {len(history)} historical drops and {len(smart_wallets)} smart wallets.", flush=True)
    print(f"[📡 Worker Engine] Starting live listener from block #{last_block}...", flush=True)

    while True:
        try:
            curr_block = rpc.get_block_number()
            if curr_block is None:
                time.sleep(1.0)
                continue

            if curr_block <= last_block:
                time.sleep(1.0)
                continue

            # Fast catch-up if scanner was lagging behind real-time
            if curr_block - last_block > 30:
                print(f"[📡 Fast Catch-Up] Scanner was {curr_block - last_block} blocks behind. Jumping to #{curr_block - 10}...", flush=True)
                last_block = curr_block - 10

            # At most 10 blocks per tick, so one slow tick can't starve the rest of the loop.
            blocks_to_process = min(curr_block - last_block, 10)
            end_block = last_block + blocks_to_process

            for b in range(last_block + 1, end_block + 1):
                try:
                    block = SHARED_BLOCKS.get(rpc, b, "discovery")
                except Exception as e:
                    print(f"[⚠️ Block Fetch Notice #{b}] {e}", flush=True)
                    last_block = b
                    continue

                if not block or "transactions" not in block:
                    # Retry once before skipping
                    time.sleep(0.3)
                    try:
                        block = SHARED_BLOCKS.get(rpc, b, "discovery")
                    except Exception as e:
                        print(f"[⚠️ Block Retry Notice #{b}] {e}", flush=True)
                    if not block or "transactions" not in block:
                        last_block = b
                        continue

                txs = block.get("transactions", [])
                print(f"[📡 BSC Block #{b}] {len(txs)} txs", flush=True)
                ACTIVITY.note_block(b, txs)

                for tx in txs:
                    tx_h = tx.get("hash")
                    if not tx_h or tx_h in processed_txs:
                        continue
                    processed_txs.add(tx_h)

                    snd = (tx.get("from") or "").lower()
                    rcv = (tx.get("to") or "").lower()
                    inp = (tx.get("input") or "").lower()
                    tx_val = int(tx.get("value") or "0", 16)

                    # Smart-wallet call into a contract we don't track yet, or a new smart wallet on a tracked one
                    if snd in smart_wallets and rcv and rcv not in known_infra and (len(inp) >= 10 or tx_val > 0):
                        aid = smart_wallets[snd]
                        with history_lock:
                            history = get_shared_history()
                            matching = [item for item in history if item.get("contract", "").lower() == rcv]
                            if matching:
                                item = matching[0]
                                cur_sm = set(item.get("smart_wallets") or [])
                                if aid not in cur_sm:
                                    cur_sm.add(aid)
                                    item["smart_wallets"] = list(cur_sm)
                                    item["smart_minters"] = list(cur_sm)
                                    if (not item.get("mint_calldata") or item.get("mint_calldata") in ("0x", "0x1249c58b")) and len(inp) >= 10:
                                        item["mint_calldata"] = monitor.replace_calldata_recipient(inp, wallet, original_sender=snd)
                                    monitor.save_history(history, delta=item)
                                    print(f"[🧠 Smart Money Inflow] {aid} called {item.get('name')} ({rcv})", flush=True)
                        if not matching and rcv not in queued_candidates:
                            queued_candidates.add(rcv)
                            # Analysis runs in the pool so the block loop never waits on it.
                            discovery_pool.submit(_process_smart_money_candidate, rpc, rcv, snd, aid, tx_h, b, tx_val, inp, wallet)

                    # Transaction data references the Agent ID registry
                    if monitor.matches_tracked_registry(inp) and tx_h not in queued_candidates:
                        queued_candidates.add(tx_h)
                        discovery_pool.submit(_process_registry_candidate, rpc, tx_h, b, snd, tx_val, inp, wallet, known_infra)

                last_block = b

                # Keep the dedupe sets bounded.
                if len(processed_txs) > 10000:
                    processed_txs.clear()
                if len(queued_candidates) > 5000:
                    queued_candidates.clear()

        except Exception as e:
            print(f"[⚠️ Engine Loop Error] {e}", flush=True)

        time.sleep(1.0)


def _sweep_kind(item: dict) -> Optional[str]:
    """Which kind of contract the fast sweeper is looking at, from the stored standard:
    "nft" (ERC-721), "token" (BEP-20) or "fair" (fair-mint dispenser); None for anything else
    (ERC-1155 supply is per id, custom contracts have no known supply getters)."""
    std = str(item.get("standard") or "")
    if "1155" in std:
        return None
    if "721" in std or "NFT" in std or item.get("is_nft"):
        return "nft"
    if "BEP-20" in std:
        return "token"
    if "Fair-Mint" in std:
        return "fair"
    return None


def _token_decimals(item: dict) -> Optional[int]:
    """Decimals of the token, from the stored `token_decimals` (set from decimals() of the token itself, or of the
    token a Fair-Mint dispenser hands out), else from a BEP-20 standard string like 'BEP-20 Token (18 decimals)'."""
    stored = item.get("token_decimals")
    if isinstance(stored, int) and 0 <= stored <= 36:
        return stored
    m = re.search(r"\((\d+) decimals\)", str(item.get("standard") or ""))
    return int(m.group(1)) if m else None


def _cap_of(item: dict) -> Optional[float]:
    """The mint cap in the units total_minted is in, or None when unknown. A fair-mint dispenser's cap getter answers with a
    COUNT of mint slots (220), which read_supply used to scale as a token amount (2.2e-16): every such token then looked
    sold out and the sweeper dropped it. filters.corrected_max_supply converts it (slots x tokens_per_mint)."""
    return filters.corrected_max_supply(item) or None


def _slots_pending(item: dict) -> bool:
    """Mint slots are on record but the cap in tokens is not known yet (it waits for tokens_per_mint)."""
    return not _cap_of(item) and bool(filters.mint_slot_count(item))


def _mint_is_live_signal(item: dict, old_minted: float, minted: float) -> bool:
    """True when a higher minted total means "somebody just minted". Not on the catch-up pass of a record that still has a slot-count
    cap: its stored total was frozen (the sweeper had dropped it), so the rise may be days old and stamping last_mint_at = now would
    make hundreds of old drops look like they are minting right now (the stats bar's "active" counts)."""
    return minted > old_minted and not filters.is_mint_count_cap(item)


def _mint_slots_field(det: dict) -> dict:
    """`mint_slots` for a new record, only when analyze_contract found a slot-count cap (no empty key on other records)."""
    return {"mint_slots": det["mint_slots"]} if det.get("mint_slots") else {}


def repair_mint_count_cap(item: dict) -> bool:
    """Puts a dispenser record into the stored shape the rest of the code expects: the slot count in `mint_slots`, and in
    `max_supply` the cap in tokens, or None while that is unknown (never the slot count scaled as tokens). True if it
    changed anything. Safe on any record: one without slots is left alone."""
    slots = filters.mint_slot_count(item)
    if not slots:
        return False
    changed = False
    if item.get("mint_slots") != slots:
        item["mint_slots"] = slots
        changed = True
    cap = filters.corrected_max_supply(item)
    if filters.is_mint_count_cap(item):
        item["max_supply"] = cap if cap > 0 else None
        changed = True
    elif cap > 0 and not item.get("max_supply"):
        item["max_supply"] = cap
        changed = True
    return changed


def heal_slot_caps(history: list) -> list:
    """Repairs every record that still stores a slot count as its cap, with no chain read at all: slots x tokens_per_mint is
    arithmetic on data the record already holds. Without this the repair waited for each record's turn in the sweeper's cold lane
    (50 contracts per 4th cycle out of ~8,000): 508 records were fixed in the first ten minutes after a restart and then only
    ~7 per ten minutes. The totals still refresh in that rotation; the wrong "sold out" does not wait for it.
    Returns the records it changed."""
    return [x for x in history if filters.is_mint_count_cap(x) and repair_mint_count_cap(x)]


def reevaluate_ready_flags(history: list) -> list:
    """Re-runs the snipe-ready rule on every record stored as ready and keeps the verdicts that changed. The rule changed (a
    "crowd surge" is now a live uncapped mint, no longer any token with 100+ holders), and a stored flag is only refreshed when its
    drop is swept again. Only demotes: a record that became ready is found by the normal sweep, which also raises the alert.
    Returns the records it changed."""
    changed = []
    for x in history:
        if not x.get("sniper_ready") or monitor.is_system_infra(x):
            continue
        eva = monitor.evaluate_sniper_readiness(x)
        if eva.get("sniper_ready", False):
            continue
        x["sniper_ready"] = False
        x["sniper_status"] = eva.get("sniper_status", "TRACKING")
        x["sniper_badge"] = eva.get("sniper_badge", "⏳ Tracking")
        x["sniper_checklist"] = eva.get("sniper_checklist", [])
        changed.append(x)
    return changed


# contract -> time of the last supply-cap probe, so NFTs without a cap getter aren't re-probed every sweep
_supply_probe_at: Dict[str, float] = {}
SUPPLY_PROBE_INTERVAL_SEC = 3600.0
# contracts per batched RPC request in fast_sweep_batch (BscRpcClient falls back to single calls if refused).
# Not above BscRpcClient.BATCH_CHUNK: three of the public endpoints refuse batches larger than ~30.
SWEEP_BATCH_SIZE = 30
# The sweeper runs every SWEEP_INTERVAL_SEC but re-reads only the drops that had on-chain activity since the last
# cycle (chain.activity: a transaction to the drop or to its core() companion). Polling every live drop every 15 s,
# changed or not, was ~75% of the worker's outbound (billed) traffic.
SWEEP_INTERVAL_SEC = 15
# Safety net for what that misses (blocks the discovery loop skipped while catching up, a drop minted through another
# contract such as a launchpad): every live drop is still re-read once per SWEEP_FULL_ROTATION_SEC, a slice per cycle,
# so the load stays even.
SWEEP_FULL_ROTATION_SEC = float(os.environ.get("SWEEP_FULL_ROTATION_SEC", 1800))
# A drop whose count moved without any transaction to it is minted through another contract. Once the rotation finds
# one, it is re-read every cycle until INDIRECT_WATCH_SEC have passed without such a change.
INDIRECT_WATCH_SEC = 3600.0
# contract (lowercase) -> re-read it every cycle until this time
_indirect_until: Dict[str, float] = {}
# contract -> its core() companion address (or None); analyze_contract reads supply from both
_core_addr_cache: Dict[str, Optional[str]] = {}


def _supply_targets(rpc: monitor.BscRpcClient, c: str) -> List[str]:
    """The contract plus its core() companion, the same addresses analyze_contract reads supply from."""
    if c not in _core_addr_cache:
        res = rpc.call_contract(c, monitor.keccak_selector("core()"))
        core = "0x" + res[-40:].lower() if res and len(res) >= 66 else None
        _core_addr_cache[c] = core if core and int(core, 16) != 0 else None
    core = _core_addr_cache[c]
    return [c, core] if core else [c]


def fast_sweep_contract(rpc: monitor.BscRpcClient, item: dict) -> tuple:
    """Reads minted/supply for one contract straight from the chain (no third-party APIs), the same
    way analyze_contract does, so fresh values stay comparable with what is already stored:
    - NFTs: raw counts; the cap is probed (at most hourly) when it isn't known yet.
    - BEP-20 tokens: supply scaled by the decimals in the standard string.
    - fair-mint dispensers: raw counts.
    Tokens and fair-mint contracts are swept only once they have a known cap, since "progress" means
    nothing without one. The holder estimate is NFT-only (a token's supply isn't a holder count).
    Returns (contract, minted, supply, holders_estimate, changed); anything else is reported unchanged."""
    c = item.get("contract")
    kind = _sweep_kind(item)
    if not c or not c.startswith("0x") or len(c) != 42 or kind is None:
        return c, None, None, None, False

    try:
        cur_minted = item.get("total_minted", 0)
        cur_supply = _cap_of(item)
        has_cap = bool(cur_supply)
        slots_known = _slots_pending(item)

        decimals = None
        if kind == "token":
            decimals = _token_decimals(item)
            if decimals is None:
                return c, None, None, None, False  # can't scale without decimals
        if kind != "nft" and not has_cap and not slots_known:
            return c, None, None, None, False

        probe_cap = False
        if not has_cap and not slots_known:
            now = time.time()
            if now - _supply_probe_at.get(c, 0.0) >= SUPPLY_PROBE_INTERVAL_SEC:
                _supply_probe_at[c] = now
                probe_cap = True

        found_cap, minted = monitor.read_supply(rpc, _supply_targets(rpc, c), decimals, need_max=probe_cap)
        supply = cur_supply if has_cap else found_cap

        changed = False
        if minted is not None and minted != cur_minted:
            changed = True
        if supply is not None and supply != item.get("max_supply"):
            changed = True
        if filters.is_mint_count_cap(item):
            changed = True      # the stored cap is a slot count: the apply step rewrites it (repair_mint_count_cap)

        # An NFT collection's holder count is only an estimate here (about 85% of the minted items). It is
        # returned for holders_estimate; it is never written to `holders`, which is a measured number.
        holders_estimate = None
        if kind == "nft" and minted is not None and minted > 0:
            holders_estimate = min(minted, int(minted * 0.85) + 1)

        return c, minted, supply, holders_estimate, changed
    except Exception:
        return c, None, None, None, False


def fast_sweep_batch(rpc: monitor.BscRpcClient, items: list) -> list:
    """fast_sweep_contract for many contracts at once; returns the same result tuples (in no particular order).

    The common case, a capped contract whose minted getter is already remembered and which has no core() companion,
    is read with batched requests (monitor.read_minted_batch: one HTTP request per SWEEP_BATCH_SIZE contracts instead
    of one per contract). Everything else goes through fast_sweep_contract, which also teaches the memo the getter:
    first sightings, contracts without a known cap, ones with a companion, and any contract whose batched read
    came back empty. So a result never differs from the one-by-one path, only the number of requests does."""
    results = []
    eligible = []      # (item, kind, decimals)
    singles = []
    for item in items:
        c = item.get("contract")
        kind = _sweep_kind(item)
        if not c or not c.startswith("0x") or len(c) != 42 or kind is None:
            results.append((c, None, None, None, False))
            continue
        if not _cap_of(item) or (c in _core_addr_cache and _core_addr_cache[c]) or c not in _core_addr_cache:
            singles.append(item)        # no cap yet (probe path), a companion to ask, or core() not looked up yet
            continue
        decimals = None
        if kind == "token":
            decimals = _token_decimals(item)
            if decimals is None:
                results.append((c, None, None, None, False))
                continue
        eligible.append((item, kind, decimals))

    def run_batch(chunk):
        return monitor.read_minted_batch(rpc, [([it["contract"]], dec) for it, _k, dec in chunk])

    batch_futs = []
    for i in range(0, len(eligible), SWEEP_BATCH_SIZE):
        chunk = eligible[i:i + SWEEP_BATCH_SIZE]
        batch_futs.append((chunk, fast_sweep_pool.submit(run_batch, chunk)))
    single_futs = [fast_sweep_pool.submit(fast_sweep_contract, rpc, it) for it in singles]

    retry = []
    for chunk, fut in batch_futs:
        try:
            minted_list = fut.result()
        except Exception as e:
            print(f"[⚠️ Fast-Track Sweeper Batch Error] {e}", flush=True)
            minted_list = [None] * len(chunk)
        for (item, kind, _dec), minted in zip(chunk, minted_list):
            if minted is None:
                retry.append(item)          # not answered from the memo: the one-by-one path reads and relearns it
                continue
            cur_minted = item.get("total_minted", 0)
            cur_supply = _cap_of(item)
            holders_estimate = None
            if kind == "nft" and minted > 0:
                holders_estimate = min(minted, int(minted * 0.85) + 1)
            results.append((item["contract"], minted, cur_supply, holders_estimate,
                            minted != cur_minted or filters.is_mint_count_cap(item)))

    single_futs += [fast_sweep_pool.submit(fast_sweep_contract, rpc, it) for it in retry]
    for fut in single_futs:
        try:
            results.append(fut.result())
        except Exception as e:
            print(f"[⚠️ Fast-Track Sweeper Result Error] {e}", flush=True)
    return results


def _rotation_size(active_count: int) -> int:
    """Drops per cycle so the full rotation covers every live drop once per SWEEP_FULL_ROTATION_SEC."""
    cycles = max(SWEEP_FULL_ROTATION_SEC / SWEEP_INTERVAL_SEC, 1.0)
    return max(1, -(-active_count // int(cycles)))


def _was_touched(contract: str, touched: set) -> bool:
    """True if a transaction went to the drop or to its core() companion (`touched` holds lowercase addresses)."""
    core = _core_addr_cache.get(contract)
    return contract.lower() in touched or bool(core and core.lower() in touched)


def _sweep_targets(active: list, touched: Optional[set], offset: int) -> Tuple[list, int]:
    """The drops to re-read this cycle and the rotation offset to continue from.

    Every drop that was touched (see _was_touched) or is on the indirect-mint watch, plus the next slice of the full
    rotation. touched=None means the activity is unknown (the first cycle after a start, or the tracker overflowed):
    then every live drop is read once."""
    if touched is None:
        return list(active), offset
    targets, picked = [], set()
    for it in active:
        c = it.get("contract") or ""
        if _was_touched(c, touched) or c.lower() in _indirect_until:
            targets.append(it)
            picked.add(id(it))
    batch, offset = _next_cold_batch(active, offset, _rotation_size(len(active)))
    for it in batch:
        if id(it) not in picked:
            targets.append(it)
            picked.add(id(it))
    return targets, offset


def _note_indirect_changes(results: list, touched: Optional[set], now: float) -> None:
    """Puts drops whose count moved without a transaction to them on the every-cycle watch (or extends it), and drops
    expired entries. Skipped when the activity is unknown: then a change says nothing about how the drop is minted."""
    if touched is not None:
        for c, _minted, _supply, _holders, changed in results:
            if c and changed and not _was_touched(c, touched):
                _indirect_until[c.lower()] = now + INDIRECT_WATCH_SEC
    for c in [c for c, until in _indirect_until.items() if until <= now]:
        del _indirect_until[c]


def _next_cold_batch(items: list, offset: int, size: int = 50):
    """The next `size` items, wrapping around the list, and the offset to continue from."""
    if len(items) <= size:
        return list(items), 0
    start = offset % len(items)
    return (items + items)[start:start + size], start + size


MAX_SNIPER_ALERT_LINES = 5


def _format_sniper_alert(item: Dict[str, Any]) -> str:
    """One log line for a drop that just became sniper-ready."""
    return (f"[🎯 HIGH-PRIORITY SNIPER ALERT] {item.get('name')} ({item.get('contract')}) | "
            f"Progress: {item.get('total_minted')}/{item.get('max_supply')} | "
            f"Status: {item.get('sniper_badge')} | Rating: {item.get('rating')}")


def _print_sniper_alerts(alerts: List[Dict[str, Any]], max_lines: int = MAX_SNIPER_ALERT_LINES) -> None:
    """Prints each alert on one line, and a summary for the rest. A drop is alerted once (sniper_ready_alerted),
    so the first sweep after a restart can find hundreds of drops that were ready long before; listing them all
    flooded the log."""
    for item in alerts[:max_lines]:
        print(_format_sniper_alert(item), flush=True)
    if len(alerts) > max_lines:
        print(f"[🎯 Sniper] +{len(alerts) - max_lines} more drops are now sniper-ready (alerts shown for the first {max_lines}).", flush=True)


def run_fast_track_progress_sweeper_loop():
    """Every 15 s, refreshes on-chain minted/supply for the live drops that had on-chain activity since the last cycle
    (see chain.activity), plus a slice of a slow rotation that re-reads every live drop once per
    SWEEP_FULL_ROTATION_SEC. The first cycle after a start reads every live drop."""
    print("[⚡ Fast-Track Sweeper] Initializing 15-second activity-driven progress sweeper...", flush=True)
    time.sleep(3)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)

    rotation_offset = 0
    first_cycle = True

    while True:
        try:
            # Taken every cycle, even when nothing is swept, so activity never piles up.
            touched = ACTIVITY.take()
            if first_cycle:
                touched = None

            with history_lock:
                history = get_shared_history()
                healed = heal_slot_caps(history)
                if healed:
                    monitor.save_history(history, delta=healed)
            if healed:
                print(f"[🔧 Cap Repair] {len(healed)} records stored a mint-slot count as their cap: rewritten", flush=True)
            with history_lock:
                demoted = reevaluate_ready_flags(history)
                cleared = clear_placeholder_counts(history)
                if demoted or cleared:
                    monitor.save_history(history, delta=demoted + [x for x in cleared if x not in demoted])
            if cleared:
                print(f"[🧹 Counts] {len(cleared)} records stored a placeholder holder count of 1: cleared to unknown", flush=True)
            if demoted:
                print(f"[🎯 Snipe Ready] {len(demoted)} stored 'ready' flags no longer pass the rule: cleared", flush=True)

            if not history:
                time.sleep(SWEEP_INTERVAL_SEC)
                continue

            active_contracts = [
                x for x in history
                if not monitor.is_system_infra(x)
                and (_sweep_kind(x) == "nft" or _cap_of(x) or _slots_pending(x))  # tokens/fair-mint need a known cap
                and (not _cap_of(x) or (x.get("total_minted") or 0) < _cap_of(x))
            ]

            if not active_contracts:
                time.sleep(SWEEP_INTERVAL_SEC)
                continue

            sweep_targets, rotation_offset = _sweep_targets(active_contracts, touched, rotation_offset)
            first_cycle = False

            if sweep_targets:
                updates_count = 0
                sniper_alerts = []
                changed_items = []

                sweep_results = fast_sweep_batch(rpc, sweep_targets)
                _note_indirect_changes(sweep_results, touched, time.time())

                # Apply under the lock: other threads read and mutate the same history items.
                with history_lock:
                    for c_addr, minted, supply, holders, changed in sweep_results:
                        if not c_addr or not changed:
                            continue
                        for it in history:
                            if it.get("contract", "").lower() != c_addr.lower():
                                continue
                            old_minted = it.get("total_minted", 0) or 0
                            old_sup = _cap_of(it) or 0
                            old_prog = (old_minted / old_sup * 100.0) if old_sup > 0 else 0.0

                            if minted is not None:
                                if _mint_is_live_signal(it, old_minted, minted):
                                    # When minting last moved: the stats bar's "momentum" / "active near cap"
                                    # count only drops that are still being minted, not ones stalled at 60%.
                                    it["last_mint_at"] = int(time.time())
                                it["total_minted"] = minted
                            if supply is not None:
                                it["max_supply"] = supply
                            repair_mint_count_cap(it)       # a stored slot-count cap becomes the cap in tokens (or None)
                            if holders is not None:
                                it["holders_estimate"] = max(it.get("holders_estimate") or 0, holders)

                            new_sup = _cap_of(it) or 0
                            new_minted = it.get("total_minted", 0) or 0
                            new_prog = (new_minted / new_sup * 100.0) if new_sup > 0 else 0.0

                            if old_prog < 45.0 and new_prog >= 45.0:
                                it["signals"] = list(set((it.get("signals") or []) + ["⚡ Surging: 45%+ Minted"]))
                            if old_prog < 60.0 and new_prog >= 60.0:
                                it["signals"] = list(set((it.get("signals") or []) + ["🎯 SNIPER ALERT: 60%+ Sold Out!"]))

                            eva = monitor.evaluate_sniper_readiness(it)
                            it["sniper_ready"] = eva.get("sniper_ready", False)
                            it["sniper_status"] = eva.get("sniper_status", "TRACKING")
                            it["sniper_badge"] = eva.get("sniper_badge", "⏳ Tracking")
                            it["sniper_checklist"] = eva.get("sniper_checklist", [])

                            if not it.get("sniper_ready_alerted") and it["sniper_ready"]:
                                it["sniper_ready_alerted"] = True
                                sniper_alerts.append(it)

                            updates_count += 1
                            changed_items.append(it)
                            break

                if updates_count > 0:
                    with history_lock:
                        monitor.save_history(history, delta=changed_items)
                    print(f"[⚡ Fast-Track Sweeper] Updated on-chain progress for {updates_count} contracts.", flush=True)

                _print_sniper_alerts(sniper_alerts)

        except Exception as e:
            print(f"[⚠️ Fast-Track Sweeper Error] {e}", flush=True)

        time.sleep(SWEEP_INTERVAL_SEC)


# One request covers up to 30 token addresses and returns the most liquid pair for each. The older
# /latest/dex/tokens/ endpoint returns at most 30 pairs *in total*, so a token with many pairs
# (e.g. FIST) used up the whole response and most of the other 29 tokens got no update at all.
DEXSCREENER_TOKENS_URL = "https://api.dexscreener.com/tokens/v1/bsc/"
DEXSCREENER_PAIRS_URL = "https://api.dexscreener.com/latest/dex/pairs/bsc/"


def _fetch_dexscreener_pairs(url: str, attempts: int = 3) -> List[Dict[str, Any]]:
    """GET a DexScreener URL and return its list of pair objects (the API answers with either a bare list
    or {"pairs": [...]}). On HTTP 429 it waits (the server's Retry-After, else 5s, 10s, ...) and retries."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == attempts:
                raise
            try:
                wait = float(e.headers.get("Retry-After")) if e.headers else 5.0 * attempt
            except (TypeError, ValueError):
                wait = 5.0 * attempt
            time.sleep(min(max(wait, 1.0), 30.0))
    if isinstance(data, list):
        return data
    return data.get("pairs") or []


def _collect_dex_pairs(pairs: List[Dict[str, Any]], wanted_tokens: set, dex_updates: Dict[str, Dict[str, Any]]) -> None:
    """Records pairs in `dex_updates`, keyed by pair address and by base-token address. Only pairs where one
    of our tokens is the BASE token count for the token key (otherwise e.g. GEN's metrics would be assigned
    to ANTFUN in a GEN/ANTFUN pair); the most liquid such pair wins."""
    for pair in pairs:
        b_addr = ((pair.get("baseToken") or {}).get("address") or "").lower()
        p_addr = (pair.get("pairAddress") or "").lower()
        if b_addr and b_addr in wanted_tokens:
            pair_liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
            existing = dex_updates.get(b_addr)
            if not existing or pair_liq > float((existing.get("liquidity") or {}).get("usd") or 0.0):
                dex_updates[b_addr] = pair
        if p_addr:
            dex_updates[p_addr] = pair


# ---- Market data freshness -------------------------------------------------------------------------------
# Every record that carries market numbers also carries when they were last confirmed
# (market_updated_at, unix seconds), where they came from (market_source: "dexscreener" | "pancake") and
# market_stale. A record nobody has confirmed for longer than MARKET_STALE_AFTER_SEC gets its market fields
# cleared to None ("unknown") rather than shown as if they were current.
MARKET_STALE_AFTER_SEC = float(os.environ.get("MARKET_STALE_AFTER_SEC", 6 * 3600))
# Cleared (set to None) when a record goes stale. Counts and prices are unknown, not zero.
STALE_CLEARED_FIELDS = (
    "lp_usd", "lp_wbnb", "volume_24h", "token_price_usd", "token_price_bnb", "market_cap", "fdv",
    "price_change_24h", "buys_24h", "sells_24h", "buys_1h",
)


STALE_RECHECK_PER_SWEEP = 60
_stale_recheck_offset = 0


def _next_stale_slice(stale_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The next STALE_RECHECK_PER_SWEEP records of the stale list, wrapping around, advancing each call."""
    global _stale_recheck_offset
    if not stale_items:
        return []
    start = _stale_recheck_offset % len(stale_items)
    doubled = stale_items + stale_items
    n = min(STALE_RECHECK_PER_SWEEP, len(stale_items))
    _stale_recheck_offset = (start + n) % len(stale_items)
    return doubled[start:start + n]


STALE_COUNT_FIELDS = ("buys_24h", "sells_24h", "buys_1h")
# Fields only a market source (DexScreener / the Pancake pool) can have set.
MARKET_VALUE_FIELDS = tuple(f for f in STALE_CLEARED_FIELDS if f not in STALE_COUNT_FIELDS)


def _has_market_data(item: Dict[str, Any]) -> bool:
    """True if the record shows numbers that came from a market source. Counts alone do not count unless a
    market source wrote them: discovery seeds a fresh drop with holders/buys_24h/buys_1h = 1 and no
    market_updated_at, which must not make a just-found, pre-market drop look stale on its first sweep."""
    if any(item.get(f) for f in MARKET_VALUE_FIELDS):
        return True
    return bool(item.get("market_source")) and any(item.get(f) for f in STALE_COUNT_FIELDS)


def _mark_market_fresh(item: Dict[str, Any], source: str, now: Optional[float] = None) -> None:
    item["market_updated_at"] = time.time() if now is None else now
    item["market_stale"] = False
    item["market_source"] = source


def _refresh_profit_fields(item: Dict[str, Any]) -> None:
    """Recomputes the served profit / ATH fields (current_profit_usd, ath_*, secondary_price_usd, ...) from the
    record's current market data. Called wherever market data changes; before this only the terminal UI did, so
    served values were days old. Never raises."""
    try:
        monitor.update_post_mint_profit_metrics(item)
    except Exception as e:
        print(f"[⚠️ Market Engine] profit refresh failed for {item.get('contract')}: {e}", flush=True)


def _market_source(item: Dict[str, Any]) -> Optional[str]:
    src = item.get("market_source")
    if src:
        return src
    # records written before market_source existed: a Pancake info link means the Pancake estimate
    return "pancake" if "pancakeswap.finance" in str(item.get("pair_url") or "") else None


def _expire_stale_market(item: Dict[str, Any], now: float, max_age: Optional[float] = None) -> bool:
    """Clears the market fields of a record whose market data nobody confirmed for longer than `max_age`
    (default MARKET_STALE_AFTER_SEC) and flags it market_stale. A record with market data but no
    market_updated_at (written before this existed) counts as infinitely old. True if the item changed."""
    if not _has_market_data(item):
        return False
    max_age = MARKET_STALE_AFTER_SEC if max_age is None else max_age
    ts = item.get("market_updated_at")
    if ts and now - float(ts) <= max_age:
        return False
    for f in STALE_CLEARED_FIELDS:
        item[f] = None
    item["market_stale"] = True
    return True


def _needs_pancake_fallback(item: Dict[str, Any]) -> bool:
    """The Pancake WBNB-pool estimate is for drops DexScreener doesn't know. It counts one pool only
    (FIST: $88K from that pool vs $7.1M real liquidity), so it must never overwrite liquidity or a DexScreener
    pair we already have, or a single missed DexScreener answer would corrupt good data.
    Records whose current numbers *are* a Pancake estimate are re-checked too (the caller rate-limits that):
    their reserves go stale, and once DexScreener indexes the pair the dex path takes over by itself."""
    if _sweep_kind(item) not in ("token", "fair"):
        return False  # NFTs and custom contracts have no WBNB pool to find
    if _market_source(item) == "pancake":
        return True
    active = (item.get("total_minted") or 0) > 0 or item.get("smart_wallets") or (item.get("score") or 0) > 0
    known_pair = "dexscreener.com" in str(item.get("pair_url") or "")
    return bool(active) and not (item.get("lp_usd") or 0) > 0 and not known_pair


SUPPLY_DISAGREEMENT_FACTOR = 100.0


def _correct_supply_from_market(item: Dict[str, Any], mcap: float, fdv: float, price: float) -> None:
    """Sanity check for a BEP-20 token's stored supply. DexScreener's marketCap / priceUsd (or fdv / priceUsd)
    is the supply the market uses; when our stored supply is off from it by more than SUPPLY_DISAGREEMENT_FACTOR
    (a wrong decimals scale, a counter getter that answered instead of totalSupply) the market-implied supply
    wins. A stored cap is rescaled by the same factor so progress is unchanged. Logged. Only BEP-20 tokens."""
    if monitor.supply_for_market_cap(item.get("standard"), item.get("total_minted")) is None:
        return
    implied_cap = mcap if mcap > 0 else fdv
    if implied_cap <= 0 or price <= 0:
        return
    implied = implied_cap / price
    stored = float(item["total_minted"])
    ratio = implied / stored
    if 1.0 / SUPPLY_DISAGREEMENT_FACTOR <= ratio <= SUPPLY_DISAGREEMENT_FACTOR:
        return
    print(f"[⚠️ Market Engine] {item.get('contract')} stored supply {stored:g} disagrees with DexScreener "
          f"(marketCap/price = {implied:g}); using the market-implied supply", flush=True)
    item["supply_corrected_from"] = stored
    item["total_minted"] = implied
    if item.get("max_supply"):
        item["max_supply"] = float(item["max_supply"]) * ratio


def _price_bnb_from_pair(pair: Dict[str, Any], price_usd: float) -> Optional[float]:
    """Token price in BNB: DexScreener's priceNative only when the pair is quoted in WBNB (otherwise it is in the
    quote token, e.g. USDT), else priceUsd / the live BNB price. None when neither is available."""
    quote = ((pair.get("quoteToken") or {}).get("address") or "").lower()
    if quote == monitor.WBNB_ADDRESS.lower() and pair.get("priceNative"):
        return float(pair["priceNative"])
    if price_usd > 0 and monitor.bnb_price_is_live():
        return price_usd / monitor.cached_bnb_price()
    return None


def _apply_dex_pair(item: Dict[str, Any], pair: Dict[str, Any], now: Optional[float] = None) -> None:
    """Copies a DexScreener pair's price, liquidity, volume, market cap and trade counts onto a drop and
    stamps it fresh (market_updated_at). Raises if the pair has malformed numbers."""
    lp_info = pair.get("liquidity", {})
    item["lp_usd"] = float(lp_info.get("usd") or 0.0)
    price = float(pair.get("priceUsd") or 0.0)
    if price:
        item["token_price_usd"] = price
        px_bnb = _price_bnb_from_pair(pair, price)
        if px_bnb:
            item["token_price_bnb"] = px_bnb
    if pair.get("baseToken", {}).get("symbol"):
        item["token_symbol"] = pair["baseToken"]["symbol"]
    if pair.get("url"):
        item["pair_url"] = pair["url"]

    item["volume_24h"] = float((pair.get("volume", {}) or {}).get("h24") or 0.0)
    # When the pair was created (unix seconds): the age of the market, which `detected_at` (when WE first saw the
    # token) cannot tell. An established token the worker only just touched has a year-old pair (api.pulse_launch_row).
    try:
        created_s = int(float(pair.get("pairCreatedAt") or 0) / 1000)
    except (TypeError, ValueError):
        created_s = 0
    if created_s > 0:
        item["pair_created_at"] = created_s

    mcap = float(pair.get("marketCap") or 0.0)
    fdv = float(pair.get("fdv") or 0.0)
    _correct_supply_from_market(item, mcap, fdv, float(item.get("token_price_usd") or 0.0))
    if mcap == 0 and fdv == 0:
        # DexScreener gave no market cap: estimate from our supply, but only where its unit is certain
        # (a BEP-20 token's whole-token supply). Otherwise the market cap is unknown, not a guess.
        est = monitor.market_cap_from_supply(item.get("standard"), item.get("total_minted"),
                                             item.get("max_supply"), item.get("token_price_usd"))
        mcap = est or 0.0
    item["market_cap"] = (mcap if mcap > 0 else fdv) or None
    item["fdv"] = fdv or None

    item["price_change_24h"] = float((pair.get("priceChange", {}) or {}).get("h24") or 0.0)

    txns = pair.get("txns", {}) or {}
    item["buys_24h"] = int((txns.get("h24", {}) or {}).get("buys") or 0)
    item["sells_24h"] = int((txns.get("h24", {}) or {}).get("sells") or 0)
    item["buys_1h"] = int((txns.get("h1", {}) or {}).get("buys") or 0)
    _mark_market_fresh(item, "dexscreener", now)
    _refresh_profit_fields(item)


def _recompute_interest(item: Dict[str, Any]) -> None:
    """Interest score, rating and sniper readiness from the drop's current metrics (monitor.compute_interest)."""
    item["score"], item["rating"] = monitor.compute_interest(item)

    eva = monitor.evaluate_sniper_readiness(item)
    item["sniper_ready"] = eva.get("sniper_ready", False)
    item["sniper_status"] = eva.get("sniper_status", "TRACKING")
    item["sniper_badge"] = eva.get("sniper_badge", "⏳ Tracking")
    item["sniper_checklist"] = eva.get("sniper_checklist", [])


# contract -> time of its last Pancake pool lookup, and how many unlisted drops to look up per sweep
_pancake_checked_at: Dict[str, float] = {}
PANCAKE_RECHECK_SEC = 3600.0
PANCAKE_FALLBACK_PER_SWEEP = 25
# A record waiting for its Pancake lookup is not expired for this long at most. Thousands of legacy records
# queue for those 25 lookups per sweep, so without a bound a record whose pair is long gone kept showing its
# old liquidity for hours (seen in a preview run: AVESAKE).
PANCAKE_DEFER_MAX_SEC = 1800.0
_pancake_defer_since: Dict[str, float] = {}


def _pancake_token_decimals(rpc, item: Dict[str, Any], c: str) -> int:
    """Decimals of the token in the pool: from the stored standard string, else decimals() on the contract,
    else 18."""
    dec = _token_decimals(item)
    if dec is not None:
        return dec
    try:
        res = rpc.call_contract(c, "0x313ce567")
        if res and len(res) >= 66:
            val = int(res[:66], 16)
            if 0 <= val <= 36:
                return val
    except Exception:
        pass
    return 18


def _apply_pancake_estimate(rpc, item: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Sets pair_url, lp_wbnb, lp_usd and token price from the token's PancakeSwap V2 WBNB pool and stamps the
    numbers fresh. Liquidity is two-sided (2 x the WBNB reserve), like DexScreener's. True if it changed the item."""
    c = (item.get("contract") or "").lower()
    pair_addr = monitor.get_pair_address(rpc, monitor.PANCAKE_FACTORY_V2, c, monitor.WBNB_ADDRESS)
    if not pair_addr:
        return False
    pair_url = f"https://pancakeswap.finance/info/v2/pairs/{pair_addr}"
    url_changed = item.get("pair_url") != pair_url
    item["pair_url"] = pair_url
    reserves = monitor.get_reserves(rpc, pair_addr)
    if not reserves:
        return True  # the pair link alone is still new information
    r0, r1 = reserves
    # token0 is the lower address: WBNB's reserve is r1 when our token sorts below it
    token_is_t0 = c < monitor.WBNB_ADDRESS.lower()
    wbnb_reserve = (r1 if token_is_t0 else r0) / 1e18
    token_reserve = (r0 if token_is_t0 else r1) / (10 ** _pancake_token_decimals(rpc, item, c))
    bnb_usd = monitor.refresh_bnb_price(rpc)
    if not monitor.bnb_price_is_live():
        return url_changed            # no USD numbers from the placeholder price (the link is kept): tried again next sweep
    item["lp_wbnb"] = wbnb_reserve * 2
    item["lp_usd"] = wbnb_reserve * bnb_usd * 2
    if token_reserve > 0 and wbnb_reserve > 0:
        item["token_price_bnb"] = wbnb_reserve / token_reserve
        item["token_price_usd"] = item["token_price_bnb"] * bnb_usd
    _mark_market_fresh(item, "pancake", now)
    _refresh_profit_fields(item)
    return True


def _apply_market_sweep(history: List[Dict[str, Any]], dex_updates: Dict[str, Dict[str, Any]],
                        now: float) -> tuple:
    """Applies one DexScreener sweep to `history`. Returns (changed_items, pancake_candidates, no_pair_items,
    updated_count). changed_items includes records whose interest score changed even when no pair was found,
    so those get saved too."""
    changed_items: List[Dict[str, Any]] = []
    pancake_candidates: List[Dict[str, Any]] = []
    no_pair_items: List[Dict[str, Any]] = []
    updated_count = 0
    for item in history:
        c = (item.get("contract") or "").lower()
        pair_addr = ""
        m = re.search(r'dexscreener\.com/bsc/(0x[a-fA-F0-9]{40})', item.get("pair_url") or "")
        if m:
            pair_addr = m.group(1).lower()

        # Guard: Candidate pool must have item contract as baseToken
        pair = dex_updates.get(c)
        if not pair and pair_addr:
            cand_p = dex_updates.get(pair_addr)
            if cand_p and (cand_p.get("baseToken", {}).get("address") or "").lower() == c:
                pair = cand_p
        item_changed = False

        if pair:
            try:
                _apply_dex_pair(item, pair, now)
                updated_count += 1
                item_changed = True
            except Exception as e:
                print(f"[⚠️ Market Engine] bad DexScreener data for {c}: {e}", flush=True)
        else:
            no_pair_items.append(item)
            if _needs_pancake_fallback(item) and now - _pancake_checked_at.get(c, 0.0) >= PANCAKE_RECHECK_SEC:
                pancake_candidates.append(item)

        before = (item.get("score"), item.get("rating"), item.get("sniper_ready"), item.get("sniper_status"))
        try:
            _recompute_interest(item)
        except Exception as e:
            print(f"[⚠️ Market Engine] score update failed for {c}: {e}", flush=True)
        after = (item.get("score"), item.get("rating"), item.get("sniper_ready"), item.get("sniper_status"))
        if before[0] is not None and before != after:
            item_changed = True  # a rescored record must be saved even when DexScreener had nothing new

        if item_changed:
            changed_items.append(item)
    return changed_items, pancake_candidates, no_pair_items, updated_count


def find_foreign_pair_records(history: List[Dict[str, Any]], fetch_pairs=None) -> List[Dict[str, Any]]:
    """Records whose pair_url points at a DexScreener pair whose BASE token is not the record's own contract
    (an NFT / Fair-Mint record that picked up its dispensed token's pair, see H2). Looks the pairs up in batches
    of 30; a pair DexScreener doesn't return is left alone (unknown is not wrong)."""
    fetch_pairs = fetch_pairs or _fetch_dexscreener_pairs
    by_pair: Dict[str, List[Dict[str, Any]]] = {}
    for item in history:
        m = re.search(r'dexscreener\.com/bsc/(0x[a-fA-F0-9]{40})', item.get("pair_url") or "")
        if m and item.get("contract"):
            by_pair.setdefault(m.group(1).lower(), []).append(item)
    pair_addrs = list(by_pair)
    bad: List[Dict[str, Any]] = []
    for i in range(0, len(pair_addrs), 30):
        chunk = pair_addrs[i:i + 30]
        for pair in fetch_pairs(DEXSCREENER_PAIRS_URL + ",".join(chunk)):
            p_addr = (pair.get("pairAddress") or "").lower()
            base = ((pair.get("baseToken") or {}).get("address") or "").lower()
            for item in by_pair.get(p_addr, []):
                if base and base != item["contract"].lower():
                    bad.append(item)
    return bad


def clear_foreign_pair_market(item: Dict[str, Any]) -> None:
    """Drops the market numbers and pair link a record picked up from another token's pair. The next market
    sweep re-fills them if the contract has a pair of its own."""
    for f in STALE_CLEARED_FIELDS:
        item[f] = None
    item["pair_url"] = ""
    item["lp_pool"] = None
    item["market_stale"] = True
    item.pop("market_updated_at", None)
    item.pop("market_source", None)


def clear_placeholder_counts(history: list) -> list:
    """Discovery used to seed every new record with holders = 1 (and buys 0 or 1), so about half of the tokens stored a "holder
    count" nobody measured. A record with no market source, no pair and no liquidity has no real count: unknown is None, which
    the page already shows as a dash. Returns the records it changed."""
    changed = []
    for x in history:
        if x.get("holders") != 1 or x.get("market_source") or x.get("market_updated_at") or x.get("pair_url"):
            continue
        if float(x.get("lp_usd") or 0) > 0 or x.get("holders_counted_at"):
            continue
        x["holders"] = None
        for f in ("buys_24h", "buys_1h"):
            if x.get(f) in (0, 1):
                x[f] = None
        changed.append(x)
    return changed


def clean_count_junk(item: Dict[str, Any]) -> List[str]:
    """Resets the count fields an old fallback filled with total_minted (H3) to None, in place. Returns what it
    changed. Rules:
    - buys_24h above 1e6 that equals total_minted, or ANY buys_24h equal to total_minted on a record without a
      DexScreener pair (a real buy count never mirrors the mint count there);
    - holders equal to total_minted (above 1) on a record without a DexScreener pair;
    - on ANY record, holders above 1e6 that equal total_minted, and buys_24h above 1e6 within 10% of total_minted
      (the supply kept growing after the fallback copied it, so "equal" drifts): no BSC token has a million
      holders or a million buys a day that happen to match its mint count;
    - a non-integer holders value (e.g. 74574586.24)."""
    changed: List[str] = []
    tm = item.get("total_minted")
    has_dex = "dexscreener.com" in str(item.get("pair_url") or "") or item.get("market_source") == "dexscreener"

    def same(a, b) -> bool:
        try:
            return a is not None and b is not None and float(b) > 0 and abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))
        except (TypeError, ValueError):
            return False

    def near(a, b, tol=0.10) -> bool:
        try:
            return a is not None and b is not None and float(b) > 0 and abs(float(a) - float(b)) <= tol * float(b)
        except (TypeError, ValueError):
            return False

    b24 = item.get("buys_24h")
    if b24 is not None and ((same(b24, tm) and (float(b24) > 1e6 or not has_dex)) or (near(b24, tm) and float(b24) > 1e6)):
        item["buys_24h"] = None
        changed.append("buys_24h")
    h = item.get("holders")
    if h is not None:
        try:
            frac = float(h) != int(float(h))
        except (TypeError, ValueError, OverflowError):
            frac = True
        if frac or (same(h, tm) and float(h) > 1 and (not has_dex or float(h) > 1e6)):
            item["holders"] = None
            changed.append("holders")
    return changed


def migrate_zero_decimal_supply(item: Dict[str, Any]) -> bool:
    """A 0-decimal BEP-20 token's supply was stored as raw / 1e18 (H5). Multiplies total_minted and max_supply
    back by 1e18 when the record is a 0-decimal token and total_minted looks scaled (below 1e-3)."""
    m = re.search(r"\(0 decimals\)", str(item.get("standard") or ""))
    tm = item.get("total_minted")
    if not m or "BEP-20" not in str(item.get("standard")) or not tm or not (0 < float(tm) < 1e-3):
        return False
    item["total_minted"] = round(float(tm) * 1e18)
    if item.get("max_supply"):
        item["max_supply"] = round(float(item["max_supply"]) * 1e18)
    item["token_decimals"] = 0
    return True


def _unrequested_contracts(contracts_to_check: List[Dict[str, Any]], start: int) -> set:
    """Lower-cased contracts of the records from index `start` on: the batches a sweep never requested."""
    return {x["contract"].lower() for x in contracts_to_check[start:] if x.get("contract")}


def run_market_dynamics_updater_loop():
    """Every 120s, refreshes liquidity, price and volume for recent drops from DexScreener (Pancake reserves as fallback)."""
    print("[📈 Market Engine] Initializing 24/7 Market Dynamics Updater...", flush=True)
    time.sleep(5)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)

    while True:
        try:
            with history_lock:
                history = get_shared_history()

            if not history:
                time.sleep(20)
                continue

            # Only the newest 150 drops plus older ones that already have liquidity or a price:
            # polling every dead contract would waste DexScreener calls.
            recent_drops = [
                x for x in history[:150]
                if not monitor.is_system_infra(x) and x.get("contract") and x["contract"].startswith("0x") and len(x["contract"]) == 42
            ]
            active_old = [
                x for x in history[150:]
                if not monitor.is_system_infra(x) and ((x.get("lp_usd") or 0) > 0 or (x.get("token_price_usd") or 0) > 0)
            ]
            # Records whose market data was cleared as stale are looked up again a few per sweep (round robin),
            # so one that DexScreener starts listing later recovers without ~all of them being polled every sweep.
            stale_old = [x for x in history[150:] if x.get("market_stale") and x.get("contract")
                         and not monitor.is_system_infra(x) and x not in active_old]
            contracts_to_check = recent_drops + active_old + _next_stale_slice(stale_old)

            batch_size = 30
            dex_updates = {}
            dex_failures = 0
            failed_contracts = set()  # records whose DexScreener batch failed: "no pair" there means "unknown"
            for i in range(0, len(contracts_to_check), batch_size):
                chunk = contracts_to_check[i:i + batch_size]
                chunk_addrs = [x["contract"] for x in chunk if x.get("contract")]
                chunk_addrs_set = {x.lower() for x in chunk_addrs}
                # Also collect any known pair addresses from pair_url
                chunk_pairs = []
                for x in chunk:
                    p_url = x.get("pair_url") or ""
                    m = re.search(r'dexscreener\.com/bsc/(0x[a-fA-F0-9]{40})', p_url)
                    if m:
                        chunk_pairs.append(m.group(1).lower())
                try:
                    if chunk_addrs:
                        _collect_dex_pairs(_fetch_dexscreener_pairs(DEXSCREENER_TOKENS_URL + ",".join(chunk_addrs)),
                                           chunk_addrs_set, dex_updates)
                    if chunk_pairs:
                        _collect_dex_pairs(_fetch_dexscreener_pairs(DEXSCREENER_PAIRS_URL + ",".join(chunk_pairs)),
                                           chunk_addrs_set, dex_updates)
                except Exception as e:
                    dex_failures += 1  # best-effort: the next sweep retries
                    last_dex_error = e
                    failed_contracts.update(chunk_addrs_set)
                    if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                        # still rate limited after retries: stop and keep what we already have. The batches
                        # never requested are unknown too, so their records must not expire as "no pair".
                        failed_contracts.update(_unrequested_contracts(contracts_to_check, i + batch_size))
                        break
                time.sleep(1.0)
            if dex_failures:
                print(f"[⚠️ Market Engine] DexScreener failed for {dex_failures} batch(es): {last_dex_error}", flush=True)

            monitor.refresh_bnb_price(rpc)  # cached 60s; _apply_dex_pair needs a live rate for token_price_bnb
            now = time.time()
            changed_items, pancake_candidates, no_pair_items, updated_count = _apply_market_sweep(
                history, dex_updates, now)

            # Save the DexScreener results before the slow RPC pass below.
            if changed_items:
                with history_lock:
                    monitor.save_history(history, delta=changed_items)
                print(f"[📈 Market Engine] Synced live market & mint metrics for {updated_count} contracts.", flush=True)

            # Pancake pool estimate for drops DexScreener doesn't list: a few per sweep, each re-checked at most
            # hourly. One RPC round trip per item, so doing every unlisted drop each sweep took minutes.
            pancake_changed = []
            this_sweep = pancake_candidates[:PANCAKE_FALLBACK_PER_SWEEP]
            for item in this_sweep:
                c = (item.get("contract") or "").lower()
                _pancake_checked_at[c] = time.time()
                _pancake_defer_since.pop(c, None)
                try:
                    if _apply_pancake_estimate(rpc, item):
                        _recompute_interest(item)
                        pancake_changed.append(item)
                except Exception as e:
                    print(f"[⚠️ Market Engine] Pancake lookup failed for {c}: {e}", flush=True)
            if pancake_changed:
                with history_lock:
                    monitor.save_history(history, delta=pancake_changed)
                print(f"[📈 Market Engine] Estimated Pancake liquidity for {len(pancake_changed)} unlisted contracts.", flush=True)

            # Records nobody confirmed for too long: clear their market fields (unknown, not a stale number) and
            # rescore. Skipped for records whose DexScreener batch failed (we don't know that there is no pair)
            # and for Pancake candidates still waiting for their turn (they haven't had their chance yet).
            now_def = time.time()
            deferred = set()
            for x in pancake_candidates[PANCAKE_FALLBACK_PER_SWEEP:]:
                cx = (x.get("contract") or "").lower()
                first_seen = _pancake_defer_since.setdefault(cx, now_def)
                if now_def - first_seen < PANCAKE_DEFER_MAX_SEC:
                    deferred.add(id(x))      # still inside its chance window; past it the record may expire
            expired = []
            for item in no_pair_items:
                if id(item) in deferred or (item.get("contract") or "").lower() in failed_contracts:
                    continue
                try:
                    if _expire_stale_market(item, time.time()):
                        _recompute_interest(item)
                        _refresh_profit_fields(item)  # the cleared price must not leave a served profit behind
                        expired.append(item)
                except Exception as e:
                    print(f"[⚠️ Market Engine] stale-market expiry failed for {item.get('contract')}: {e}", flush=True)
            if expired:
                with history_lock:
                    monitor.save_history(history, delta=expired)
                print(f"[📈 Market Engine] Cleared stale market data for {len(expired)} contracts "
                      f"(no DexScreener/Pancake update for over {MARKET_STALE_AFTER_SEC / 3600:.0f}h).", flush=True)

        except Exception as e:
            print(f"[⚠️ Market Engine Error] {e}", flush=True)

        # 120s between sweeps keeps database egress within budget.
        time.sleep(120)


ELEMENT_SURGE_FIELDS = (
    "secondary_sales_count", "secondary_vol_bnb", "floor_price_bnb", "high_price_bnb",
    "secondary_transfers", "is_nft_surge", "nft_surge_badge",
)


# Element fills already read, kept between sweeps so each one only fetches the new blocks (see monitor._element_fills).
_element_fill_cache: Dict[str, Any] = {}


def _sweep_element_nft_once(rpc, history) -> List[Dict[str, Any]]:
    """Updates NFT drops in `history` with Element secondary-market stats (sales, volume, floor, surge flag)
    read from on-chain Element fills. Returns the items that changed.

    monitor.scan_element_nft_volume works on copies, so the network scan runs without the lock and the
    results are applied to the shared items under history_lock."""
    nft_contracts = [
        x for x in history
        if not monitor.is_system_infra(x) and (
            "721" in str(x.get("standard", ""))
            or "NFT" in str(x.get("standard", ""))
            or x.get("is_nft")
        ) and x.get("contract") and x["contract"].startswith("0x") and len(x["contract"]) == 42
    ]
    if not nft_contracts:
        return []

    work = [dict(x) for x in nft_contracts]
    results = monitor.scan_element_nft_volume(rpc, work, fill_cache=_element_fill_cache)

    changed_items = []
    with history_lock:
        for item, scanned in zip(nft_contracts, work):
            before = tuple(item.get(k) or 0 for k in ELEMENT_SURGE_FIELDS)  # absent, 0, "" and False all count as "nothing"
            for k in ELEMENT_SURGE_FIELDS:
                if k in scanned:
                    item[k] = scanned[k]
            if tuple(item.get(k) or 0 for k in ELEMENT_SURGE_FIELDS) == before:
                continue
            floor = float(item.get("floor_price_bnb") or 0.0)
            _refresh_profit_fields(item)  # a new floor changes the NFT's profit / ATH
            if floor > 0:
                item["floor_price_str"] = f"{floor:.3f} BNB"
            signal = (results.get(item["contract"].lower()) or {}).get("badge_plain")
            if item.get("is_nft_surge") and signal:
                item["nft_surge_signal"] = signal
                kept = [s for s in (item.get("signals") or []) if not s.startswith("🦋 SURGE")]
                item["signals"] = kept + [signal]
            changed_items.append(item)
    return changed_items


def run_element_nft_volume_sweeper_loop():
    """Every 60s, refreshes Element Market secondary stats (24h sales, volume, floor, surge) for NFT drops."""
    print("[💎 Element NFT Sweeper] Initializing 24/7 Element Market Sweeper...", flush=True)
    time.sleep(7)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)

    while True:
        try:
            with history_lock:
                history = get_shared_history()

            if not history:
                time.sleep(60)
                continue

            changed_items = _sweep_element_nft_once(rpc, history)
            if changed_items:
                with history_lock:
                    monitor.save_history(history, delta=changed_items)
                print(f"[💎 Element NFT Sweeper] Synced secondary volume/floor for {len(changed_items)} NFT drops.", flush=True)

        except Exception as e:
            print(f"[⚠️ Element NFT Sweeper Error] {e}", flush=True)

        time.sleep(60)


def _next_scan_range(last_block: int, curr_block: int, max_blocks: int = 10, max_lag: int = 30):
    """Next (first, last) block numbers to scan. At most `max_blocks` per tick; if the scanner is more
    than `max_lag` blocks behind it skips ahead to the newest `max_blocks`, like run_discovery_loop does."""
    if curr_block - last_block > max_lag:
        last_block = curr_block - max_blocks
    return last_block + 1, last_block + min(curr_block - last_block, max_blocks)


def run_proxy_factory_watcher_loop():
    """Watches new blocks for calls into proxy/factory contracts and records clone-style drops."""
    print("[🧩 Proxy Factory Watcher] Initializing Stealth Factory & Proxy Clone Watcher...", flush=True)
    time.sleep(4)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)
    curr_b = rpc.get_block_number()
    while curr_b is None:
        time.sleep(2.0)
        curr_b = rpc.get_block_number()
    last_block = curr_b - 1

    known_infra = monitor.known_infra_addresses()

    while True:
        try:
            curr_block = rpc.get_block_number()
            if curr_block is None or curr_block <= last_block:
                time.sleep(2.0)
                continue
            if curr_block > last_block:
                first_block, end_block = _next_scan_range(last_block, curr_block)
                if first_block > last_block + 1:
                    print(f"[🧩 Proxy Factory Watcher] {curr_block - last_block} blocks behind; jumping to #{first_block}", flush=True)
                for b in range(first_block, end_block + 1):
                    try:
                        blk = SHARED_BLOCKS.get(rpc, b, "proxy")
                    except Exception:
                        continue
                    txs = blk.get("transactions", [])
                    for tx in txs:
                        snd = (tx.get("from") or "").lower()
                        rcv = (tx.get("to") or "").lower()
                        inp = (tx.get("input") or "").lower()
                        tx_h = tx.get("hash")

                        if rcv in known_infra:
                            continue

                        # Selectors/registry references that suggest a proxy deploy or clone
                        is_proxy_call = any(sig in inp for sig in ["0x5c19a95c", "0x3644e515", "0x5824c65a", "0x485cc955"])
                        is_proxy_ref = monitor.matches_tracked_registry(inp)

                        if (is_proxy_call or is_proxy_ref) and rcv:
                            cand = rcv
                            is_proxy, proxy_type, impl_addr = monitor.is_proxy_contract(rpc, cand)
                            is_fac, fac_badge = monitor.detect_factory_pattern(rpc, cand)

                            if is_proxy or is_fac:
                                with history_lock:
                                    history = get_shared_history()
                                    existing = [x for x in history if x.get("contract", "").lower() == cand.lower()]
                                    if existing:
                                        ex_item = existing[0]
                                        changed = False
                                        if is_proxy and not ex_item.get("is_proxy_clone"):
                                            ex_item["is_proxy_clone"] = True
                                            ex_item["proxy_type"] = proxy_type
                                            ex_item["master_implementation"] = impl_addr
                                            changed = True
                                        if is_fac and not ex_item.get("is_factory"):
                                            ex_item["is_factory"] = True
                                            ex_item["factory_badge"] = fac_badge
                                            changed = True
                                        if changed:
                                            monitor.save_history(history, delta=ex_item)
                                            print(f"[🧩 PROXY / FACTORY UPDATED] {ex_item.get('name')} ({cand}) Proxy: {proxy_type} | Factory: {fac_badge}", flush=True)
                                        continue

                                det = monitor.analyze_contract(rpc, cand, monitor.DEFAULT_WALLET)
                                cls = det.get("classification", {})
                                if not monitor.is_system_infra({"contract": cand, "classification": cls, "name": det.get("name"), "symbol": det.get("symbol"), "max_supply": det.get("max_supply"), "total_minted": det.get("total_minted")}):
                                    new_entry = {
                                        "block": b,
                                        "contract": cand,
                                        # NOT the sender: this record is created when the worker first sees a CALL to the
                                        # contract, so `snd` is whoever made that call (often a trading bot), not the
                                        # creator. The real creator is the factory that made the clone.
                                        "deployer": "",
                                        "tx_hash": tx_h,
                                        "name": det.get("name") or ("Proxy Clone Drop" if is_proxy else "Factory Drop"),
                                        "symbol": det.get("symbol") or "",
                                        "standard": cls.get("standard", "Proxy Contract" if is_proxy else "Custom Contract"),
                                        "icon": cls.get("icon", "🧩" if is_proxy else "🏭"),
                                        "is_paused": det.get("is_paused"),
                                        "has_free_mint": det.get("has_free_mint", False),
                                        "mint_price_str": det.get("mint_price_str", "⭐ FREE"),
                                        "mint_price_bnb": det.get("mint_price_bnb", 0.0),
                                        "mint_value_wei": det.get("mint_value_wei", "0"),
                                        "max_supply": det.get("max_supply"),
                                        **_mint_slots_field(det),
                                        "total_minted": det.get("total_minted", 0),
                                        "score": 10,
                                        "rating": "🌱 EARLY",
                                        "lp_usd": 0,
                                        "lp_wbnb": 0,
                                        "token_symbol": det.get("symbol") or "",
                                        "token_price_usd": 0,
                                        "holders": None,
                                        "buys_24h": None,
                                        "buys_1h": None,
                                        "sells_24h": 0,
                                        "volume_24h": 0.0,
                                        "market_url": det.get("market_url", ""),
                                        "pair_url": "",
                                        "mint_calldata": det.get("mint_calldata", "0x1249c58b"),
                                        "signals": [f"Factory Clone: {proxy_type or 'Proxy'} via {fac_badge or 'Factory'}"],
                                        "detected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                                        "has_refund": det.get("has_refund", False),
                                        "security": {},
                                        "risk_level": "SAFE",
                                        "risk_badge": "🟢 Clean",
                                        "risk_flags": [],
                                        "sniper_ready": False,
                                        "sniper_status": "TRACKING",
                                        "sniper_badge": "⏳ Tracking",
                                        "sniper_checklist": [],
                                        "is_proxy_clone": proxy_type is not None,
                                        "proxy_type": proxy_type,
                                        "master_implementation": impl_addr,
                                        "is_factory": is_fac,
                                        "factory_badge": fac_badge
                                    }
                                    _attach_mint_terms(rpc, new_entry, det)
                                    stamp_launchpad(new_entry)
                                    with history_lock:
                                        history = get_shared_history()
                                        if not any(x.get("contract", "").lower() == cand.lower() for x in history):
                                            history.insert(0, new_entry)
                                            monitor.save_history(history, delta=new_entry)
                                            print(f"[🧩 NEW PROXY CLONE DETECTED] {new_entry['name']} ({cand}) [{proxy_type}] Master: {impl_addr}", flush=True)

                                            enrichment_pool.submit(_enrich_contract_background, rpc, cand, None, det)

                last_block = end_block
        except Exception as e:
            print(f"[⚠️ Proxy Factory Watcher Error] {e}", flush=True)

        time.sleep(1.0)


def _process_flap_gated_launch(rpc, launch: dict, wallet: str) -> None:
    """Records one Agent ID-gated Flap launch (flap.gated_launches_from_logs). A gate on any other collection is logged and skipped."""
    token = launch["token"]
    try:
        if not launch["agent_id_gate"]:
            print(f"[🦋 Flap] {launch['symbol']} ({token}) is gated by another collection ({launch['nft']}), not the Agent ID: skipped", flush=True)
            return
        with history_lock:
            if any(x.get("contract", "").lower() == token for x in get_shared_history()):
                return
        det = monitor.analyze_contract(rpc, token, wallet)
        cls = det.get("classification", {})
        new_entry = {
            "block": launch["block"],
            "contract": token,
            "deployer": launch["creator"],
            "tx_hash": launch["tx_hash"],
            "name": launch["name"] or det.get("name") or "Flap Launch",
            "symbol": launch["symbol"] or det.get("symbol") or "",
            "standard": cls.get("standard", ""),
            "icon": cls.get("icon", ""),
            "is_paused": det.get("is_paused"),
            "has_free_mint": False,
            "mint_price_str": "DEX Traded",        # no mint: bought on the Flap curve, only by Agent ID holders (2% per-wallet cap)
            "mint_price_bnb": 0.0,
            "mint_value_wei": "0",
            "max_supply": det.get("max_supply"),
            "total_minted": det.get("total_minted", 0),
            "score": 10,
            "rating": "🌱 EARLY",
            "lp_usd": 0,
            "lp_wbnb": 0,
            "token_symbol": launch["symbol"] or det.get("symbol") or "",
            "token_price_usd": 0,
            "holders": None,
            "buys_24h": None,
            "buys_1h": None,
            "sells_24h": 0,
            "volume_24h": 0.0,
            "market_url": det.get("market_url", ""),
            "pair_url": "",
            "mint_calldata": "0x",
            "signals": ["Flap Agent ID-gated launch (bonding curve, 2% buy cap)"],
            "detected_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "has_refund": False,
            "security": {},
            "risk_level": "SAFE",
            "risk_badge": "🟢 Clean",
            "risk_flags": [],
            "sniper_ready": False,
            "sniper_status": "TRACKING",
            "sniper_badge": "⏳ Tracking",
            "sniper_checklist": [],
            "launchpad": launchpads.FLAP,          # the Portal's own TokenCreated event: verified by construction
            "flap_gate_nft": launch["nft"],
        }
        with history_lock:
            history = get_shared_history()
            if not any(x.get("contract", "").lower() == token for x in history):
                history.insert(0, new_entry)
                monitor.save_history(history, delta=new_entry)
                print(f"[🦋 FLAP AGENT ID LAUNCH] {new_entry['name']} ({token}) created by {launch['creator']}", flush=True)
        _enrich_contract_background(rpc, token, launch["creator"], det)
    except Exception as e:
        print(f"[⚠️ Flap Launch Notice {token}] {e}", flush=True)


def run_flap_gated_loop():
    """Follows FlapNFTGated logs of the Flap Portal and records launches gated by the Agent ID collection."""
    print("[🦋 Flap] Watching the Flap Portal for Agent ID-gated launches...", flush=True)
    rpc = monitor.BscRpcClient(monitor.LOG_RPC_ENDPOINTS)
    last_block = rpc.get_block_number()
    while last_block is None:
        time.sleep(2.0)
        last_block = rpc.get_block_number()
    while True:
        try:
            curr = rpc.get_block_number()
            if curr and curr > last_block:
                # a failed read raises before last_block moves, so the same range is read again next round
                for launch in flap.find_gated_launches(rpc, last_block + 1, curr):
                    _process_flap_gated_launch(rpc, launch, monitor.DEFAULT_WALLET)
                last_block = curr
        except Exception as e:
            print(f"[⚠️ Flap Watcher Error] {e}", flush=True)
        time.sleep(12)


def label_history_from_creations(creations: list) -> int:
    """Gives every history record whose token appears in `creations` (launchpads.decode_creation output) its launchpad. Existing
    labels are kept. Returns how many records changed."""
    by_token = {c["token"]: c["launchpad"] for c in creations}
    if not by_token:
        return 0
    changed = 0
    with history_lock:
        history = get_shared_history()
        for item in history:
            if item.get("launchpad"):
                continue
            lp = by_token.get(str(item.get("contract") or "").lower())
            if lp:
                item["launchpad"] = lp
                monitor.save_history(history, delta=item)
                changed += 1
    return changed


def run_launchpad_index_loop():
    """Follows the creation events of Four.meme's TokenManager2 and the Flap Portal (one eth_getLogs per round, both emitters,
    filtered by address and topic0), keeps token -> launchpad in memory and labels records already in history."""
    if LAUNCHPAD_INDEX_MODE == "off":
        print("[🏷️ Launchpad] off (LAUNCHPAD_INDEX=off)", flush=True)
        while True:
            time.sleep(3600)
    print("[🏷️ Launchpad] Indexing Four.meme / Flap creation events...", flush=True)
    rpc = monitor.BscRpcClient(monitor.LOG_RPC_ENDPOINTS)
    head = rpc.get_block_number()
    while head is None:
        time.sleep(2.0)
        head = rpc.get_block_number()
    last_block = head - LAUNCHPAD_CATCHUP_BLOCKS
    while True:
        try:
            curr = rpc.get_block_number()
            if curr and curr > last_block:
                # a failed read raises before last_block moves, so the same range is read again next round
                added = LAUNCHPAD_INDEX.scan(rpc, last_block + 1, curr)
                last_block = curr
                n = label_history_from_creations(added)
                if n:
                    print(f"[🏷️ Launchpad] labelled {n} record(s)", flush=True)
        except Exception as e:
            print(f"[⚠️ Launchpad Index Error] {e}", flush=True)
        time.sleep(6)


def run_agent_id_counter_loop():
    """Counts new Binance .ai Agent ID mints (registry Transfer-from-zero logs) and persists the total."""
    print("[🤖 Agent ID Tracker] Starting live SPACE ID (.ai) mint counter loop...", flush=True)
    # publicnode allows eth_getLogs over up to 50k blocks per call. A keyed BSC_RPC_URL goes first when set.
    logs_rpc = monitor.BscRpcClient(monitor.LOG_RPC_ENDPOINTS)
    transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    zero_from_topic = "0x0000000000000000000000000000000000000000000000000000000000000000"
    registry_addr = monitor.AGENT_ID_REGISTRY

    # Start from whichever baseline is further along: local JSON or cloud DB (the local file is lost when the host restarts).
    local_st = monitor.load_agent_id_stats() or {}
    try:
        cloud_st = db.get_agent_id_stats(max_age_sec=0.0) or {}
    except Exception as e:
        # A failed baseline lookup must not kill the counter thread (the supervisor would restart it forever).
        print(f"[🤖 Agent ID Tracker] Could not load cloud baseline, using local only: {e}", flush=True)
        cloud_st = {}
    if int(cloud_st.get("total_created_wallets") or 0) > int(local_st.get("total_created_wallets") or 0):
        cur_st = dict(cloud_st)
    elif int(cloud_st.get("total_created_wallets") or 0) == int(local_st.get("total_created_wallets") or 0) and int(cloud_st.get("last_block") or 0) > int(local_st.get("last_block") or 0):
        cur_st = dict(cloud_st)
    else:
        cur_st = dict(local_st)

    total_wallets = int(cur_st.get("total_created_wallets") or monitor.DEFAULT_AGENT_WALLET_COUNT)
    last_block = int(cur_st.get("last_block") or 0)
    startup_synced = False

    while True:
        try:
            curr_block = logs_rpc.get_block_number()
            if curr_block:
                if last_block <= 0:
                    last_block = curr_block - 1

                # Guard against stale baselines exceeding publicnode log retention (~250k blocks)
                start_block = max(last_block + 1, curr_block - 200000)
                if start_block <= curr_block:
                    chunk_size = 40000
                    f_blk = start_block
                    total_added = 0
                    failed_chunk = False
                    while f_blk <= curr_block:
                        t_blk = min(f_blk + chunk_size - 1, curr_block)
                        res = logs_rpc.call("eth_getLogs", [{
                            "fromBlock": hex(f_blk),
                            "toBlock": hex(t_blk),
                            "address": registry_addr,
                            "topics": [transfer_topic, zero_from_topic]
                        }])
                        if res is None:
                            failed_chunk = True
                            break
                        total_added += len(res)
                        last_block = t_blk
                        f_blk = t_blk + 1

                    if total_added > 0 or not startup_synced or not failed_chunk:
                        if total_added > 0:
                            total_wallets += total_added
                            print(f"[🤖 Agent IDs] +{total_added} new .ai wallets! Total: {total_wallets:,} (Block #{last_block})", flush=True)
                        cur_st = {
                            "total_created_wallets": total_wallets,
                            "last_block": last_block,
                            "last_updated": time.time(),
                            "source": "SPACE ID / Binance Agent ID Registry (0x60B9262456dE011F7d15a54CdD8c48bAaa8B022F)"
                        }
                        monitor.save_agent_id_stats(cur_st)
                        db.save_agent_id_stats(cur_st, force_cloud=(not startup_synced))
                        startup_synced = True
        except Exception as e:
            print(f"[⚠️ Agent ID Tracker Error] {e}", flush=True)

        time.sleep(12)


MINT_TERMS_BACKFILL_INTERVAL_SEC = 60.0
MINT_TERMS_BACKFILL_BATCH = 20              # drops probed per cycle (~3 eth_calls + 1 getCode each): ~3,000 drops in ~2.5 h
MINT_TERMS_RETRY_SEC = 6 * 3600
# Creators often set the mint window / switch after deploying (seen: saleStart() set minutes after discovery), so
# drops from the last 3 days are re-read every 2 hours. Terms from an older probe version are re-read once.
MINT_TERMS_REFRESH_SEC = 2 * 3600
MINT_TERMS_REFRESH_MAX_AGE_DAYS = 3
_mint_terms_tried: Dict[str, float] = {}


def _has_mint(item: dict) -> bool:
    """Any drop with a mint (not a DEX-only token), sold out or not: who may mint (the Agent ID badge) is shown
    on every row, so every such drop gets its terms."""
    return not str(item.get("mint_price_str") or "").upper().startswith("DEX")


def _mint_terms_backfill_candidates(history: list, now: float, batch: int = MINT_TERMS_BACKFILL_BATCH) -> list:
    """Drops with a mint, of any age, whose mint_terms are missing or from an older probe version; and drops from
    the last 3 days whose terms are older than 2 hours (windows are often set after deploying). Newest first,
    whether missing or stale: the rows people see are the newest, so they must not wait behind thousands of old
    drops with no terms (after the v3 rollout the newest page waited ~2.5 h). Nothing tried in the last 6 hours
    (2 hours for a refresh)."""
    recent = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - MINT_TERMS_REFRESH_MAX_AGE_DAYS * 86400))
    missing, stale = [], []
    for it in history:
        c = (it.get("contract") or "").lower()
        if not c or not _has_mint(it) or monitor.is_system_infra(it):
            continue
        detected = str(it.get("detected_at") or "")
        terms = it.get("mint_terms") if isinstance(it.get("mint_terms"), dict) else None
        if terms is None:
            bucket = missing
        elif int(terms.get("v") or 1) < monitor.MINT_TERMS_VERSION:
            bucket = stale
        elif detected >= recent and now - float(terms.get("checked_at") or 0) >= MINT_TERMS_REFRESH_SEC:
            bucket = stale
        else:
            continue
        retry_after = MINT_TERMS_RETRY_SEC if bucket is missing else MINT_TERMS_REFRESH_SEC
        if now - _mint_terms_tried.get(c, 0.0) < retry_after:
            continue
        bucket.append(it)
    return sorted(missing + stale, key=lambda x: int(x.get("block") or 0), reverse=True)[:batch]


def run_mint_terms_backfill_loop():
    """Fills mint_terms for drops discovered before the probe existed (or whose probe failed), a few per minute."""
    time.sleep(20)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)
    while True:
        try:
            now = time.time()
            with history_lock:
                todo = [dict(x) for x in _mint_terms_backfill_candidates(get_shared_history(), now)]
            for item in todo:
                c = item["contract"]
                _mint_terms_tried[c.lower()] = now
                prev = item.get("mint_terms") if isinstance(item.get("mint_terms"), dict) else {}
                cap_status = "capped" if (item.get("max_supply") or item.get("mint_slots")) else prev.get("cap")
                if cap_status is None:
                    meta: Dict[str, Any] = {}
                    monitor.read_supply(rpc, _supply_targets(rpc, c), None, meta=meta)
                    cap_status = meta.get("cap_status")
                try:
                    terms = monitor.probe_mint_terms(rpc, c, item.get("mint_calldata"), item.get("mint_value_wei"),
                                                     cap_status=cap_status)
                except Exception as exc:
                    print(f"[⚠️ Mint Terms Backfill] {c}: {exc}", flush=True)
                    continue
                with history_lock:
                    history = get_shared_history()
                    for it in history:
                        if (it.get("contract") or "").lower() == c.lower():
                            _apply_mint_terms(it, terms)
                            monitor.save_history(history, delta=it)
                            break
        except Exception as exc:
            print(f"[⚠️ Mint Terms Backfill] cycle failed: {exc}", flush=True)
        time.sleep(MINT_TERMS_BACKFILL_INTERVAL_SEC)


# --- Tokens per mint: what one mint of a BEP-20 drop gives (monitor.read_tokens_per_mint), so its profit can be stated
# per mint. Read once per token; a failed read is retried after a day. Tokens with a price come first (they are the
# ones whose profit is shown), then the newest.
TOKENS_PER_MINT_INTERVAL_SEC = 60.0
TOKENS_PER_MINT_BATCH = 20                  # ~2-3 RPC calls each
TOKENS_PER_MINT_RETRY_SEC = 24 * 3600


def _tokens_per_mint_candidates(history: list, now: float, batch: int = TOKENS_PER_MINT_BATCH) -> list:
    out = []
    for it in history:
        c = (it.get("contract") or "").lower()
        if not c or monitor.is_system_infra(it) or not _has_mint(it) or monitor.mint_units(it) is not None:
            continue
        if monitor.mint_units({"standard": it.get("standard")}) == 1.0:      # an NFT: one mint, one item
            continue
        if _token_decimals(it) is None:
            continue
        p_str = str(it.get("mint_price_str") or "").upper()
        paid = int(float(it.get("mint_value_wei") or 0)) > 0
        if not (paid or it.get("has_free_mint") or "FREE" in p_str):
            continue                                                          # mint cost unknown: nothing to compare
        if now - float(it.get("tokens_per_mint_at") or 0) < TOKENS_PER_MINT_RETRY_SEC:
            continue
        out.append(it)
    priced = lambda x: 1 if (float(x.get("ath_price_usd") or 0) > 0 or float(x.get("token_price_usd") or 0) > 0) else 0
    return sorted(out, key=lambda x: (priced(x), int(x.get("block") or 0)), reverse=True)[:batch]


def run_tokens_per_mint_loop():
    time.sleep(30)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)
    while True:
        try:
            now = time.time()
            with history_lock:
                todo = [dict(x) for x in _tokens_per_mint_candidates(get_shared_history(), now)]
            found = 0
            for item in todo:
                c = item["contract"]
                try:
                    targets = _supply_targets(rpc, c) + [item.get("linked_token") or ""]
                    tokens, src = monitor.read_tokens_per_mint(
                        rpc, c, item.get("tx_hash"), int(float(item.get("mint_value_wei") or 0)),
                        _token_decimals(item), targets)
                except Exception as exc:
                    print(f"[⚠️ Tokens per Mint] {c}: {exc}", flush=True)
                    tokens, src = None, None
                with history_lock:
                    history = get_shared_history()
                    for it in history:
                        if (it.get("contract") or "").lower() == c.lower():
                            it["tokens_per_mint_at"] = int(now)
                            if tokens:
                                it["tokens_per_mint"] = float(f"{tokens:.10g}")
                                it["tokens_per_mint_src"] = src
                                repair_mint_count_cap(it)       # slots on record + tokens per mint = the cap in tokens
                                _refresh_profit_fields(it)
                                found += 1
                            monitor.save_history(history, delta=it)
                            break
            if todo:
                print(f"[🪙 Tokens per Mint] read {found} of {len(todo)} tokens", flush=True)
        except Exception as exc:
            print(f"[⚠️ Tokens per Mint] cycle failed: {exc}", flush=True)
        time.sleep(TOKENS_PER_MINT_INTERVAL_SEC)


# --- Risk re-score. The Serial Dev / Fund Drain rules were wrong (see test_risk_rules.py): 22% of records were RUG, and a
# record's risk is only computed once, at discovery, so the stored flags stay wrong for good. This loop re-checks the records
# those rules flagged, a few at a time, through the worker's OWN copy of the list (a separate script would be overwritten by the
# worker, which rewrites a record from its own memory on every save). It touches risk fields and the sniper flags only, never
# prices or liquidity.
#   RISK_RESCORE=dry-run (default)  checks and LOGS old -> new, writes nothing
#   RISK_RESCORE=apply              writes the new verdict and stamps risk_rules_v
#   RISK_RESCORE=off                the loop does not run
RISK_RULES_VERSION = 1
RISK_RESCORE_MODE = os.environ.get("RISK_RESCORE", "dry-run").strip().lower()
RISK_RESCORE_INTERVAL_SEC = float(os.environ.get("RISK_RESCORE_INTERVAL_SEC", "30"))
RISK_RESCORE_BATCH = int(os.environ.get("RISK_RESCORE_BATCH", "8"))
RISK_RESCORE_RETRY_SEC = 6 * 3600           # a record that could not be re-checked (no GoPlus answer, an error) waits this long
_risk_rescore_tried: Dict[str, float] = {}
RISK_RESCORE_STATS: Dict[str, int] = {}     # "RUG->SAFE": 12, "skipped: GoPlus unavailable": 3, ...
_RULE_BADGES = ("🚨 Serial Dev", "🚨 Fund Drain")


def _flagged_by_the_old_rules(item: dict) -> bool:
    sec = item.get("security") if isinstance(item.get("security"), dict) else {}
    return (item.get("risk_badge") in _RULE_BADGES or bool(sec.get("is_serial_dev")) or bool(sec.get("is_fund_drain")))


def _risk_rescore_candidates(history: list, now: float, batch: int = RISK_RESCORE_BATCH) -> list:
    """Records the old rules flagged and no re-check has covered yet, newest first (the rows people see)."""
    out = []
    for it in history:
        c = (it.get("contract") or "").lower()
        if not c or monitor.is_system_infra(it) or not _flagged_by_the_old_rules(it):
            continue
        if int(it.get("risk_rules_v") or 0) >= RISK_RULES_VERSION:
            continue
        if now - _risk_rescore_tried.get(c, 0.0) < RISK_RESCORE_RETRY_SEC:
            continue
        out.append(it)
    return sorted(out, key=lambda x: int(x.get("block") or 0), reverse=True)[:batch]


def rescore_record(rpc, item: dict, history: list, apply: bool) -> str:
    """Re-checks one record with the current rules. Returns what happened ("RUG->SAFE", "unchanged", "skipped: ...").
    With apply=False nothing is written. Prices, liquidity and volume are never touched."""
    c = item["contract"]
    proxy_like = bool(item.get("is_proxy_clone") or item.get("is_factory"))
    deployer = None if proxy_like else (item.get("deployer") or None)      # a proxy's stored deployer is its first CALLER
    det = monitor.analyze_contract(rpc, c, monitor.DEFAULT_WALLET)
    mkt = monitor.analyze_market_interest(rpc, c, deployer, det, history=history)
    old_sec = item.get("security") if isinstance(item.get("security"), dict) else {}
    new_sec = mkt.get("security") if isinstance(mkt.get("security"), dict) else {}
    if old_sec.get("audited") and not new_sec.get("audited"):
        return "skipped: GoPlus unavailable"       # never lower a risk because a lookup failed
    old, new = item.get("risk_level") or "SAFE", mkt.get("risk_level") or "SAFE"
    old_badge, new_badge = item.get("risk_badge"), mkt.get("risk_badge")
    if old != new:
        verdict = f"{old}->{new} ({new_badge})"
    elif old_badge != new_badge:
        verdict = f"{old} stays, badge {old_badge} -> {new_badge}"      # e.g. a real serial deployer: Fund Drain -> Serial Dev
    else:
        verdict = "unchanged"
    if not apply:
        return verdict
    item["security"] = new_sec                     # replaced as a whole: a flag the new rules dropped must not linger in the old dict
    item["risk_level"] = mkt.get("risk_level", "SAFE")
    item["risk_badge"] = mkt.get("risk_badge", "🟢 Clean")
    item["risk_flags"] = mkt.get("risk_flags", [])
    for k in ("dev_root", "cluster_devs", "cluster_n"):
        if mkt.get(k):
            item[k] = mkt[k]
    if proxy_like:
        item["deployer"] = ""                      # not the creator: stop it counting as a deployer anywhere
    item["risk_rules_v"] = RISK_RULES_VERSION
    eva = monitor.evaluate_sniper_readiness(item)  # RUG blocks "sniper ready": recompute with the new verdict
    item["sniper_ready"] = eva.get("sniper_ready", False)
    item["sniper_status"] = eva.get("sniper_status", "TRACKING")
    item["sniper_badge"] = eva.get("sniper_badge", "⏳ Tracking")
    item["sniper_checklist"] = eva.get("sniper_checklist", [])
    return verdict


def run_risk_rescore_loop():
    if RISK_RESCORE_MODE not in ("dry-run", "apply"):
        print(f"[🔎 Risk Rescore] off (RISK_RESCORE={RISK_RESCORE_MODE!r})", flush=True)
        return
    apply = RISK_RESCORE_MODE == "apply"
    print(f"[🔎 Risk Rescore] {'APPLYING' if apply else 'dry run: logging only, nothing is written'} "
          f"({RISK_RESCORE_BATCH} records every {RISK_RESCORE_INTERVAL_SEC:.0f}s)", flush=True)
    time.sleep(45)
    rpc = monitor.BscRpcClient(monitor.RPC_ENDPOINTS)
    while True:
        try:
            now = time.time()
            with history_lock:
                history = get_shared_history()
                todo = [dict(x) for x in _risk_rescore_candidates(history, now)]
                snapshot = list(history)
            if todo:
                batch_counts: Dict[str, int] = {}
                for item in todo:
                    c = item["contract"]
                    _risk_rescore_tried[c.lower()] = now
                    try:
                        if apply:
                            with history_lock:
                                live = next((x for x in get_shared_history() if (x.get("contract") or "").lower() == c.lower()), None)
                            if live is None:
                                continue
                            # analysis runs outside the lock (it is slow); the write happens inside it
                            work = dict(live)
                            verdict = rescore_record(rpc, work, snapshot, apply=True)
                            if not verdict.startswith("skipped"):
                                with history_lock:
                                    history2 = get_shared_history()
                                    for it in history2:
                                        if (it.get("contract") or "").lower() == c.lower():
                                            for k in ("security", "risk_level", "risk_badge", "risk_flags", "dev_root", "cluster_devs",
                                                      "cluster_n", "deployer", "risk_rules_v", "sniper_ready", "sniper_status",
                                                      "sniper_badge", "sniper_checklist"):
                                                if k in work:
                                                    it[k] = work[k]
                                            monitor.save_history(history2, delta=it)
                                            break
                        else:
                            verdict = rescore_record(rpc, dict(item), snapshot, apply=False)
                    except Exception as exc:
                        verdict = "skipped: error"
                        print(f"[⚠️ Risk Rescore] {c}: {exc}", flush=True)
                    batch_counts[verdict] = batch_counts.get(verdict, 0) + 1
                    RISK_RESCORE_STATS[verdict] = RISK_RESCORE_STATS.get(verdict, 0) + 1
                    if verdict not in ("unchanged",) and not verdict.startswith("skipped"):
                        print(f"[🔎 Risk Rescore{'' if apply else ' dry-run'}] {item.get('name')} ({c}): was {item.get('risk_level')} {item.get('risk_badge')}: {verdict}", flush=True)
                print(f"[🔎 Risk Rescore{'' if apply else ' dry-run'}] {len(todo)} checked {batch_counts} | total so far {RISK_RESCORE_STATS}", flush=True)
        except Exception as exc:
            print(f"[⚠️ Risk Rescore] cycle failed: {exc}", flush=True)
        time.sleep(RISK_RESCORE_INTERVAL_SEC)


def start_worker():
    """Starts every worker loop in its own thread and restarts any thread that dies."""
    print("[⚙️ Worker Process] Starting all autonomous discovery & sweeper loops...", flush=True)
    task_specs = [
        (run_discovery_loop, "DiscoveryLoop"),
        (run_market_dynamics_updater_loop, "MarketUpdater"),
        (run_fast_track_progress_sweeper_loop, "FastSweeper"),
        (run_element_nft_volume_sweeper_loop, "ElementSweeper"),
        (run_proxy_factory_watcher_loop, "ProxyWatcher"),
        (run_agent_id_counter_loop, "AgentIdCounter"),
        (run_flap_gated_loop, "FlapGated"),
        (run_launchpad_index_loop, "LaunchpadIndex"),
        (run_mint_terms_backfill_loop, "MintTermsBackfill"),
        (run_tokens_per_mint_loop, "TokensPerMint"),
        (run_memory_guard_loop, "MemoryGuard")
    ]
    if RISK_RESCORE_MODE in ("dry-run", "apply"):
        # only registered when it will run: the supervisor below restarts any thread that returns
        task_specs.insert(-1, (run_risk_rescore_loop, "RiskRescore"))
    else:
        print(f"[🔎 Risk Rescore] off (RISK_RESCORE={RISK_RESCORE_MODE!r})", flush=True)
    threads = []
    for fn, name in task_specs:
        t = threading.Thread(target=fn, name=name, daemon=True)
        t.start()
        threads.append(t)

    try:
        while True:
            time.sleep(5.0)
            for idx, (fn, name) in enumerate(task_specs):
                if not threads[idx].is_alive():
                    print(f"[⚠️ Worker Supervisor] Thread '{name}' died! Auto-restarting...", flush=True)
                    new_t = threading.Thread(target=fn, name=name, daemon=True)
                    new_t.start()
                    threads[idx] = new_t
    except (KeyboardInterrupt, SystemExit):
        print("[⚙️ Worker Process] Stopping worker...", flush=True)


if __name__ == "__main__":
    start_worker()

