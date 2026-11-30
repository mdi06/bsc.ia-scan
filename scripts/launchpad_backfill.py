#!/usr/bin/env python3
"""Plan the `launchpad` label for records that were stored before the worker started labelling. READ-ONLY.

The creation events of Four.meme (TokenCreate) and Flap (TokenCreated) are read for the last --days days (same scan as
scripts/launchpad_stats.py, on an archive-capable endpoint) and matched to the unlabelled records of the public feed by token address.
A match is exact: the launchpad's own contract emitted the creation event for that token. No heuristic.

A stored `tx_hash` is NOT used: checked 2026-11-30, for 74 of 80 Four.meme-style records it is not the creation transaction (the
record was discovered later, from a swap or transfer), so its receipt holds no creation event.

Coverage is limited to the scanned window: a record older than --days stays unlabelled (listed as `unmatched`, which is not the
same as "not a launchpad token"). A longer window costs time: about 1-1.5 h per 7 days on public-bsc.nownodes.io.

Nothing is written to any database or to the API. The result is a plan file (JSON: {contract: launchpad}) plus a printed summary.
Applying it is a separate step that needs the owner's approval; the worker's `label_history_from_creations` is the intended write
path (it never overwrites an existing label).

    python3 scripts/launchpad_backfill.py --days 7 --cache scan_cache.json
    python3 scripts/launchpad_backfill.py --days 2 --out plan.json
"""

import argparse
import json
import os
import sys
import urllib.request
from typing import Any, Dict, Iterable, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chain import launchpads  # noqa: E402

DEFAULT_API = "https://agent-id-backend-production.up.railway.app"
DEFAULT_RPC = "https://bsc-rpc.publicnode.com"


def build_plan(records: Iterable[Dict[str, Any]], creations: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """records: feed records; creations: launchpads.decode_creation output. Existing labels are never touched."""
    by_token = {c["token"]: c["launchpad"] for c in creations}
    labels: Dict[str, str] = {}
    already = unmatched = 0
    for r in records:
        contract = str(r.get("contract") or "").lower()
        if not contract.startswith("0x"):
            continue
        if r.get("launchpad"):
            already += 1
        elif contract in by_token:
            labels[contract] = by_token[contract]
        else:
            unmatched += 1
    by_launchpad: Dict[str, int] = {}
    for lp in labels.values():
        by_launchpad[lp] = by_launchpad.get(lp, 0) + 1
    return {"labels": labels, "by_launchpad": by_launchpad, "counts": {"labelled": len(labels), "already": already, "unmatched": unmatched}}


def fetch_history(base: str, page: int = 500, pause: float = 0.3) -> List[Dict[str, Any]]:
    """Every record the public feed serves, paged with GET /api/feed (the feed carries `contract`, `tx_hash` and `launchpad`)."""
    import time
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        req = urllib.request.Request(f"{base.rstrip('/')}/api/feed?limit={page}&offset={offset}", headers={"User-Agent": "launchpad-backfill/1"})
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
        rows = data.get("projects") or []
        out += rows
        if not rows or not data.get("has_more"):
            return out
        offset += len(rows)
        time.sleep(pause)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=DEFAULT_API, help="backend to read /api/feed from (GET only)")
    ap.add_argument("--rpc", default=DEFAULT_RPC, help="archive-capable endpoint (publicnode keeps only ~50k blocks of logs)")
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--window", type=int, default=2000)
    ap.add_argument("--cache", help="local JSON file keeping finished 50k-block pieces so a failed scan resumes")
    ap.add_argument("--out", default=os.path.join(ROOT, "launchpad_backfill_plan.json"))
    args = ap.parse_args(argv)

    import launchpad_stats as S
    import monitor
    rpc = monitor.BscRpcClient([args.rpc])
    if rpc._http_client is not None:
        rpc._http_client.timeout = 90.0
    head = rpc.get_block_number()
    if not head:
        print("no RPC endpoint answered eth_blockNumber", file=sys.stderr)
        return 1
    lo = head - int(args.days * 86400 * S.blocks_per_second(rpc, head))
    print(f"scanning blocks {lo}-{head} ...", file=sys.stderr)
    creations = launchpads.creations_from_logs(S.fetch_logs_resumable(rpc, lo, head, args.window, args.cache))
    records = fetch_history(args.api)
    plan = build_plan(records, creations)
    with open(args.out, "w") as f:
        json.dump(plan, f, indent=1, sort_keys=True)
    c = plan["counts"]
    print(f"{len(creations)} creations in the window; {len(records)} feed records")
    print(f"  to label     : {c['labelled']}  {plan['by_launchpad']}")
    print(f"  already set  : {c['already']}")
    print(f"  unmatched    : {c['unmatched']}  (older than the window or not from these launchpads; NOT proof either way)")
    print(f"plan written to {args.out} (nothing was written to any database)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
