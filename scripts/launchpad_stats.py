#!/usr/bin/env python3
"""Read-only report: launches per launchpad over the last N days, from the launchpads' own creation events, joined with Radar's
/api/feed for performance. Writes nothing to any database (it reads BSC logs and GET /api/feed, and prints; --json writes a local file).

    python scripts/launchpad_stats.py [--days 7] [--api URL] [--json out.json] [--window 10000]

Definitions (all stated again in the printed report):
  launch         a creation log in the window: Four.meme TokenManager2 `TokenCreate`, Flap Portal `TokenCreated`.
  reached a DEX  the launchpad's own graduation event for that token in the window: Four.meme `LiquidityAdded` (data word 0 = token,
                 emitted by TokenManager2) or Flap `LaunchedToDEX` (data word 0 = token, emitted by the Portal). A token created
                 before the window that graduates inside it is not counted (its creation is not in the window).
  in Radar       the token's address is a `contract` in /api/feed (all pages down to the window start).
  24h volume     `volume_24h` of Radar's record (USD, DexScreener-derived, as fresh as the record's last market refresh; a record
                 with no market data counts as 0). Launches missing from Radar have no volume and are excluded from volume figures.
  high risk      Radar's `risk_level` is HIGH or RUG.
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chain import launchpads as L  # noqa: E402
from chain.addresses import FLAP_PORTAL, FOUR_MEME_FACTORY  # noqa: E402

API = "https://agent-id-backend-production.up.railway.app"
FOUR_MEME_LIQUIDITY_ADDED_TOPIC = "0xc18aa71171b358b706fe3dd345299685ba21a5316c66ffa9e319268b033c44b0"   # LiquidityAdded(address,uint256,address,uint256)
FLAP_LAUNCHED_TO_DEX_TOPIC = "0x6e4f47630b8745b8cacbd44f42a8a33e7eea7cc08ef22fc7630f4f385784ff7d"        # LaunchedToDEX(address,address,uint256,uint256)
HIGH_RISK = {"HIGH", "RUG"}


def decode_graduation(log: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """{launchpad, token} of a graduation log; None for any other log. The token is data word 0 in both events."""
    emitter = (log.get("address") or "").lower()
    topics = log.get("topics") or []
    if not topics:
        return None
    t = topics[0].lower()
    if emitter == FOUR_MEME_FACTORY.lower() and t == FOUR_MEME_LIQUIDITY_ADDED_TOPIC:
        label = L.FOUR_MEME
    elif emitter == FLAP_PORTAL.lower() and t == FLAP_LAUNCHED_TO_DEX_TOPIC:
        label = L.FLAP
    else:
        return None
    data = (log.get("data") or "0x")[2:]
    if len(data) < 64:
        return None
    return {"launchpad": label, "token": "0x" + data[24:64].lower()}


def fetch_logs_resumable(rpc, lo: int, hi: int, window: int, cache: Optional[str], chunk: int = 50000, outer_tries: int = 5, threads: int = 4) -> List[Dict[str, Any]]:
    """fetch_creation_logs (plus the graduation topics) in `chunk`-block pieces. With `cache` (a local JSON file) finished pieces are
    kept, so a run that dies on a flaky endpoint resumes instead of starting over. A piece is retried with long pauses before giving up."""
    done: Dict[str, Any] = {}
    if cache and os.path.exists(cache):
        done = json.load(open(cache))
    pieces, start = [], lo
    while start <= hi:
        end = min((start // chunk + 1) * chunk - 1, hi)      # pieces aligned to multiples of `chunk`, so a rerun reuses them
        pieces.append((start, end))
        start = end + 1

    def fetch(piece):
        s0, e0 = piece
        for attempt in range(outer_tries):
            try:
                return L.fetch_creation_logs(rpc, s0, e0, window, extra_topics=(FOUR_MEME_LIQUIDITY_ADDED_TOPIC, FLAP_LAUNCHED_TO_DEX_TOPIC))
            except RuntimeError as e:
                if attempt == outer_tries - 1:
                    raise
                print(f"  {s0}-{e0}: {e}; waiting {30 * (attempt + 1)}s", file=sys.stderr, flush=True)
                time.sleep(30 * (attempt + 1))

    todo = [p for p in pieces if f"{p[0]}-{p[1]}" not in done]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=threads) as ex:
        for piece, logs in zip(todo, ex.map(fetch, todo)):
            done[f"{piece[0]}-{piece[1]}"] = logs
            if cache:
                json.dump(done, open(cache, "w"))
            print(f"  blocks {piece[0]}-{piece[1]}: {len(logs)} logs", file=sys.stderr, flush=True)
    out: List[Dict[str, Any]] = []
    for s0, e0 in pieces:
        out += done[f"{s0}-{e0}"]
    return out


def per_day(creations: Iterable[Dict[str, Any]], head: int, bps: float) -> Dict[int, int]:
    """Creations per day-ago bucket (0 = last 24h). A bucket of 0 inside the window means the endpoint lost logs, not a quiet day."""
    out: Dict[int, int] = {}
    for c in creations:
        d = int((head - c["block"]) / bps // 86400)
        out[d] = out.get(d, 0) + 1
    return out


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def build_report(creations: Iterable[Dict[str, Any]], graduated: Dict[str, str], feed: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Pure function: creations (launchpads.decode_creation dicts), graduated {token: launchpad}, feed {contract: record}."""
    report: Dict[str, Any] = {}
    seen = set()
    for c in creations:
        if c["token"] in seen:
            continue
        seen.add(c["token"])
        r = report.setdefault(c["launchpad"], {"tokens": []})
        r["tokens"].append(c["token"])
    for label, r in report.items():
        toks = r.pop("tokens")
        in_feed = [t for t in toks if t in feed]
        vols = [_num(feed[t].get("volume_24h")) for t in in_feed]
        ranked = sorted(in_feed, key=lambda t: _num(feed[t].get("volume_24h")), reverse=True)[:5]
        flagged = [t for t in in_feed if str(feed[t].get("risk_level") or "").upper() in HIGH_RISK]
        r.update({
            "launches": len(toks),
            "reached_dex": sum(1 for t in toks if graduated.get(t) == label),
            "in_radar": len(in_feed),
            "missing_from_radar": len(toks) - len(in_feed),
            "with_dex_pair_in_radar": sum(1 for t in in_feed if feed[t].get("pair_url")),
            "volume_24h_total_usd": round(sum(vols), 2),
            "volume_24h_median_usd": round(statistics.median(vols), 2) if vols else None,
            "with_volume": sum(1 for v in vols if v > 0),
            "high_risk_in_radar": len(flagged),
            "high_risk_share": round(len(flagged) / len(in_feed), 4) if in_feed else None,
            "top5_by_volume": [{"token": t, "symbol": feed[t].get("symbol"), "name": feed[t].get("name"),
                                "volume_24h_usd": _num(feed[t].get("volume_24h"))} for t in ranked],
            "missing_tokens": [t for t in toks if t not in feed],
        })
    return report


def fetch_feed(api: str, min_detected: str, limit: int = 500, pause: float = 0.3) -> Dict[str, Dict[str, Any]]:
    """Pages /api/feed (newest first) until a page's oldest record is older than `min_detected` ('YYYY-MM-DD HH:MM:SS' UTC). GET only."""
    out: Dict[str, Dict[str, Any]] = {}
    offset = 0
    while True:
        req = urllib.request.Request(f"{api}/api/feed?limit={limit}&offset={offset}", headers={"User-Agent": "launchpad-stats/1"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            page = json.loads(resp.read().decode("utf-8"))
        rows = page.get("projects") or []
        for p in rows:
            c = str(p.get("contract") or "").lower()
            if c:
                out[c] = p
        if not rows or not page.get("has_more") or min(str(p.get("detected_at") or "9") for p in rows) < min_detected:
            return out
        offset += limit
        time.sleep(pause)


def blocks_per_second(rpc, head: int, span: int = 100000) -> float:
    a, b = rpc.get_block(head, False), rpc.get_block(head - span, False)
    return span / (int(a["timestamp"], 16) - int(b["timestamp"], 16))


def render(report: Dict[str, Any], days: float, head: int, lo: int) -> str:
    lines = [f"Launchpad coverage, last {days:g} days (blocks {lo}-{head})", ""]
    for label in L.LABELS:
        r = report.get(label)
        if not r:
            lines.append(f"{label}: no launches found\n")
            continue
        share = "n/a" if r["high_risk_share"] is None else f"{r['high_risk_share'] * 100:.1f}% ({r['high_risk_in_radar']}/{r['in_radar']})"
        med = "n/a" if r["volume_24h_median_usd"] is None else f"${r['volume_24h_median_usd']:,.2f}"
        lines += [
            f"{label}",
            f"  launches (creation events):        {r['launches']}",
            f"  reached a DEX (graduation event):  {r['reached_dex']}",
            f"  in Radar's feed:                   {r['in_radar']}   missing from Radar: {r['missing_from_radar']}"
            f" ({r['missing_from_radar'] / r['launches'] * 100:.1f}%)",
            f"  Radar shows a DEX pair for:        {r['with_dex_pair_in_radar']} of the {r['in_radar']} in Radar",
            f"  24h volume, in-Radar launches:     total ${r['volume_24h_total_usd']:,.2f}, median {med}, {r['with_volume']} with volume > 0",
            f"  high risk (HIGH/RUG) in Radar:     {share}",
            "  top 5 by 24h volume:",
        ]
        lines += [f"    {i}. {t['symbol'] or t['name'] or '?'}  {t['token']}  ${t['volume_24h_usd']:,.2f}" for i, t in enumerate(r["top5_by_volume"], 1)]
        lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--api", default=API)
    ap.add_argument("--rpc", default="https://public-bsc.nownodes.io",
                    help="archive-capable endpoint for the log scan. The default repo endpoint (publicnode) only keeps ~50k blocks of logs "
                         "and answers [] beyond that, so it cannot be used for days")
    ap.add_argument("--window", type=int, default=2000, help="blocks per eth_getLogs call (halved automatically when refused; the default endpoint caps at 5000 and times out on dense 5000-block ranges)")
    ap.add_argument("--cache", help="local JSON file where finished 50k-block pieces are kept, so a failed run can be resumed (the head moves, so pieces are keyed by block range: reuse only within the same hour or so)")
    ap.add_argument("--json", help="also write the full report (with missing token lists) to this local file")
    args = ap.parse_args(argv)

    import monitor
    rpc = monitor.BscRpcClient([args.rpc])
    if rpc._http_client is not None:
        rpc._http_client.timeout = 90.0       # BscRpcClient's 5 s is for live polling; old ranges on a public node can take 20 s
    head = rpc.get_block_number()
    if not head:
        print("no RPC endpoint answered eth_blockNumber", file=sys.stderr)
        return 1
    bps = blocks_per_second(rpc, head)
    lo = head - int(args.days * 86400 * bps)
    print(f"scanning blocks {lo}-{head} for creation and graduation events (one query per {args.window} blocks)...", file=sys.stderr)
    logs = fetch_logs_resumable(rpc, lo, head, args.window, args.cache)
    creations = L.creations_from_logs(logs)
    graduated = {g["token"]: g["launchpad"] for g in filter(None, map(decode_graduation, logs))}
    days = per_day(creations, head, bps)
    print("creations per day-ago (0 = last 24h): " + ", ".join(f"{d}:{days.get(d, 0)}" for d in range(int(args.days))), file=sys.stderr)
    if any(days.get(d, 0) == 0 for d in range(int(args.days))):
        print("WARNING: a day with 0 creations: this endpoint lost logs, the numbers below are NOT complete", file=sys.stderr)
    start_ts = int(rpc.get_block(lo, False)["timestamp"], 16)
    min_detected = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(start_ts))
    feed = fetch_feed(args.api, min_detected)
    report = build_report(creations, graduated, feed)
    print(render(report, args.days, head, lo))
    print(f"(window starts {min_detected} UTC; feed records read: {len(feed)})")
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"head": head, "from_block": lo, "days": args.days, "report": report}, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
