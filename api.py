#!/usr/bin/env python3
"""
FastAPI web server (read side).

Serves /healthz, /history.json, /api/feed, /api/projects, /api/favorites and /api/sync from the
db.py cache, plus the static frontend in local development. It does no chain scanning; that is
worker.py's job.
"""

from contextlib import asynccontextmanager
import bisect
import gzip
import json
import math
import os
import re
import secrets
import threading
import time
import traceback
from collections import OrderedDict
from typing import Dict, Optional
from fastapi import FastAPI, Query, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

import filters
import holders
import monitor
from common.runtime import run_memory_guard_loop
from compact import CompactRecord
from db import db
from filters import (
    BOGUS_SCAM_CONTRACTS,
    BOGUS_SET,
    EXCLUDED_PEGS_CONTRACTS,
    EXCLUDED_PEGS_SYMBOLS,
    SYNTHETIC_EQUITY_SYMBOLS,
)

def sanitize_non_finite(obj):
    """Deep copy of `obj` with NaN / +-Infinity floats replaced by None. A non-finite float is not valid JSON:
    one of them in one record used to make /api/feed answer HTTP 500 for the whole page."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_non_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_non_finite(v) for v in obj]
    return obj


class SafeJSONResponse(JSONResponse):
    """JSONResponse that turns non-finite floats into null instead of raising (allow_nan=False makes the stock
    class fail with ValueError). The fast path costs nothing extra: the clean payload is encoded once."""

    def render(self, content) -> bytes:
        try:
            return super().render(content)
        except ValueError:
            return super().render(sanitize_non_finite(content))


_sanitized_history_cache = {"etag": None, "bytes": None}


def sanitize_history_bytes(data: bytes, etag: str) -> bytes:
    """/history.json is pre-encoded by db.py with json.dumps, which writes NaN / Infinity as bare tokens that
    JSON.parse in the browser rejects. Re-encode only when such a token is present (cached per ETag)."""
    if b"NaN" not in data and b"Infinity" not in data:
        return data
    if _sanitized_history_cache["etag"] == etag and _sanitized_history_cache["bytes"] is not None:
        return _sanitized_history_cache["bytes"]
    cleaned = json.dumps(sanitize_non_finite(json.loads(data)), separators=(",", ":"), allow_nan=False).encode("utf-8")
    _sanitized_history_cache.update(etag=etag, bytes=cleaned)
    return cleaned



@asynccontextmanager
async def lifespan(_app):
    """Starts the API's background threads once the server is up (this replaces the deprecated @app.on_event("startup"))."""
    start_background_work()
    yield


app = FastAPI(
    title="Agent ID Monitor Backend",
    version="2.0.0",
    description="High-performance async FastAPI backend powered by Supabase / SQLite WAL",
    default_response_class=SafeJSONResponse,
    lifespan=lifespan,
)

# Compress responses to keep the API's bandwidth small.
GZIP_MIN_SIZE = 500
app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN_SIZE)

# Finished responses (/api/feed, /api/stats, /api/market-data) are encoded and compressed once and reused until their
# inputs change, instead of for every visitor (see _BodyCache). API_BODY_CACHE=0 switches it off (the code then
# answers exactly as it did before); tests use that to compare the two.
BODY_CACHE_ENABLED = os.environ.get("API_BODY_CACHE", "1") != "0"
BODY_CACHE_MAX_BYTES = 6 * 1024 * 1024     # compressed bytes held per snapshot (one snapshot is current at a time)
BODY_CACHE_GZIP_LEVEL = 6                  # the middleware used 9; 6 is ~3x cheaper for ~2% more bytes
# A background thread rebuilds the heavy per-version lists right after the data changes, so the first visitor does not
# wait for them. It only runs while the data endpoints have been used recently.
SNAPSHOT_WARMER_ENABLED = os.environ.get("API_SNAPSHOT_WARMER", "1") != "0"
SNAPSHOT_WARM_INTERVAL_SEC = float(os.environ.get("API_WARM_INTERVAL_SEC", "15"))
SNAPSHOT_WARM_IDLE_AFTER_SEC = 300.0

# In-memory rate limiting: fixed 60s window per client IP.
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 120
RATE_LIMIT_MAX_TRACKED_IPS = 50000
RATE_LIMIT_EXEMPT = {"/healthz", "/health"}
_rate_window_id = 0
_rate_counts: Dict[str, int] = {}


# Which address is "the client" depends on what stands in front of the API, and a header the client can set itself
# must never decide it. Proxies APPEND to X-Forwarded-For, so everything the client wrote is on the LEFT and the entries a
# trusted proxy added are on the RIGHT. RATE_LIMIT_PROXY_HOPS is how many entries the trusted proxies add: the client is
# the one that many places from the right. Measured on Railway (2026-11-24): there are TWO, the client's address and then
# one that varies between a few edge nodes. With 1 the limiter keyed on those few nodes, so every visitor shared about
# 3 buckets of 120 requests a minute; with 2 each visitor has their own, whatever they put in the header.
# CF-Connecting-IP is only believed when Cloudflare really is in front (set RATE_LIMIT_TRUST_CF=1): behind Railway any
# client can send that header itself.
RATE_LIMIT_PROXY_HOPS = int(os.environ.get("RATE_LIMIT_PROXY_HOPS", "2"))
RATE_LIMIT_TRUST_CF = os.environ.get("RATE_LIMIT_TRUST_CF", "0").strip().lower() in ("1", "true", "yes", "on")


def _client_ip(request: Request) -> str:
    if RATE_LIMIT_TRUST_CF:
        cf = request.headers.get("cf-connecting-ip", "").strip()
        if cf:
            return cf
    entries = [e.strip() for e in request.headers.get("x-forwarded-for", "").split(",") if e.strip()]
    if RATE_LIMIT_PROXY_HOPS > 0 and len(entries) >= RATE_LIMIT_PROXY_HOPS:
        return entries[-RATE_LIMIT_PROXY_HOPS]
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    global _rate_window_id
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in RATE_LIMIT_EXEMPT:
        return await call_next(request)

    now = time.time()
    window_id = int(now // RATE_LIMIT_WINDOW)
    if window_id != _rate_window_id:
        # New window: drop every old counter so the dict stays bounded.
        _rate_counts.clear()
        _rate_window_id = window_id
    ip = _client_ip(request)
    if ip not in _rate_counts and len(_rate_counts) >= RATE_LIMIT_MAX_TRACKED_IPS:
        _rate_counts.clear()  # hard cap against key-flooding; fails open for this window
    count = _rate_counts.get(ip, 0) + 1
    _rate_counts[ip] = count
    if count > RATE_LIMIT_MAX:
        retry_after = max(1, int((window_id + 1) * RATE_LIMIT_WINDOW - now) + 1)
        return SafeJSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            content={"success": False, "error": "rate_limited"},
        )
    return await call_next(request)


# The Vercel-hosted frontend calls this API cross-origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,  # public read-mostly API; admin uses bearer tokens, not cookies
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_admin(request: Request) -> None:
    """Gate for write/delete endpoints. Requires `Authorization: Bearer <ADMIN_TOKEN>`.

    If ADMIN_TOKEN is unset/empty the endpoints are disabled (503), never open.
    """
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503, detail="admin disabled")
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="unauthorized")
    if not secrets.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    print(f"[🔥 API Unhandled Error] {request.method} {request.url.path}: {exc}\n{tb}", flush=True)
    return SafeJSONResponse(
        status_code=500,
        content={"success": False, "error": "internal_error"}
    )


ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
MAX_FAVORITES = 500

# POSTs accepted per wallet per minute. The browser sends one per change after a 600 ms pause, so a person never gets
# near this; it stops one caller hammering a single wallet's row.
FAVORITES_WRITES_PER_MIN = 20
_FAVORITES_MAX_TRACKED_WALLETS = 50000
_favorites_writes: Dict[str, list] = {}      # wallet -> [window id, writes in that window]


def _favorites_write_wait(wallet: str, now: float) -> int:
    """0 if this wallet may be written now (and counts the attempt), else the seconds until its minute is over."""
    window_id = int(now // 60)
    entry = _favorites_writes.get(wallet)
    if entry is None or entry[0] != window_id:
        if entry is None and len(_favorites_writes) >= _FAVORITES_MAX_TRACKED_WALLETS:
            _favorites_writes.clear()        # hard cap against key-flooding; fails open for this window
        entry = _favorites_writes[wallet] = [window_id, 0]
    entry[1] += 1
    if entry[1] > FAVORITES_WRITES_PER_MIN:
        return max(1, int((window_id + 1) * 60 - now) + 1)
    return 0


def start_background_work():
    t = threading.Thread(target=run_memory_guard_loop, daemon=True, name="ApiMemoryGuard")
    t.start()
    if SNAPSHOT_WARMER_ENABLED:
        threading.Thread(target=_snapshot_warmer_loop, daemon=True, name="SnapshotWarmer").start()
    threading.Thread(target=_load_saved_holder_counts, daemon=True, name="HolderCountsLoad").start()


@app.post("/api/admin/purge-bogus", dependencies=[Depends(require_admin)])
@app.delete("/api/projects/{contract}", dependencies=[Depends(require_admin)])
def purge_bogus_endpoint(contract: Optional[str] = None):
    targets = [contract.lower()] if contract else BOGUS_SCAM_CONTRACTS
    cnt = db.delete_projects(targets)
    return {"success": True, "purged": cnt, "targets": targets}


@app.get("/healthz")
@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "service": "agent-id-backend",
        "db_mode": db.mode,
        "project_count": db.get_project_count()
    }


@app.get("/history.json")
def get_virtual_history_json(request: Request):
    """Full project list as pre-encoded JSON bytes, with ETag/304 support."""
    data, etag = db.get_history_json()
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304)
    return Response(
        content=sanitize_history_bytes(data, etag),
        media_type="application/json",
        headers={
            "Cache-Control": "public, max-age=120, stale-while-revalidate=300",
            "ETag": etag
        }
    )


def _etag_matches(client_etag: Optional[str], target_etag: str) -> bool:
    """Matches weak (W/...) and strong ETags across Cloudflare and browsers."""
    if not client_etag or not target_etag:
        return False
    def normalize(tag: str) -> str:
        tag = tag.strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        return tag.strip('"')
    return normalize(client_etag) == normalize(target_etag)


def is_bogus_or_synthetic_asset(d: dict) -> bool:
    return filters.is_excluded_asset(d)


def get_sanitized_mcap(d: dict):
    """Market cap to show, or None (unknown / excluded / implausible). The one rule shared with app.js."""
    return filters.sanitized_mcap(d)


def is_secondary_market_asset(d: dict) -> bool:
    return filters.is_secondary_market(d)


# Predicates behind /api/feed?filter=<name>; also used for the per-filter counts in the overview stats.
FEED_FILTERS = {
    "secondary": is_secondary_market_asset,
    "smart": lambda d: d.get("smart_wallets") or d.get("smart_minters"),
    "sniper_ready": lambda d: d.get("sniper_ready"),
    "proxy": lambda d: d.get("is_proxy_clone"),
    "nft_surge": lambda d: d.get("is_nft_surge"),
    "free_mintable": filters.is_free_mintable_now,
    "agent_id": filters.is_agent_id_scope,
}


PULSE_WINDOW_SEC = 24 * 3600

# Pulse cards 2 and 4 (top lists). Card 2 ranks NEW tokens (first seen in the window) by 24h volume: card 1
# ("Top 24h Runners") already ranks every live token by % change, so this one shows where new trading is. Card 4
# ranks new NFT collections by how many were minted. Both use data the worker has for nearly every record; the
# old "ATH from mint" / "NFT surge" cards needed a mint cost AND a market price, which almost no record has.
PULSE_LAUNCH_MIN_LP_USD = 1000.0
PULSE_LAUNCH_MAX_PAIR_AGE_SEC = 3 * 86400   # a token whose DEX pair is older than this is not a new launch
PULSE_LAUNCH_MIN_VOLUME_USD = 1000.0
PULSE_TOP_LAUNCHES = 6        # the browser shows 3, skipping any that card 1 already shows
PULSE_TOP_NFT_MINTS = 3
UNCAPPED_SUPPLY = 1e20        # max_supply at or above this means "no cap" (same sentinel as app.js)


def _is_nft_record(d: dict) -> bool:
    std = str(d.get("standard") or "")
    return any(k in std for k in ("721", "1155", "NFT")) or "element.market" in str(d.get("market_url") or "")


def _is_flagged_risky(d: dict) -> bool:
    level = str(d.get("risk_level") or "").upper()
    badge = str(d.get("risk_badge") or "").upper()
    return level == "RUG" or "HONEYPOT" in badge


def _smart_count(d: dict) -> int:
    return len(d.get("smart_wallets") or d.get("smart_minters") or [])


# Pulse card 1 ("Top 24h Runners"): every live token ranked by a quality guard, then in TWO tiers: the tokens that are
# up over 24h first (biggest gain, with volume as a tie-breaker), then everything else by market cap and volume. The
# tiers are compared first, not folded into one number: a single score let a $126M token that was DOWN 1% outrank
# every gainer, because its market cap beat the fixed bonus gainers got. Over the FULL dataset.
PULSE_RUNNER_MIN_MCAP = 500.0
PULSE_RUNNER_MIN_LP_USD = 500.0
PULSE_RUNNER_MIN_VOLUME_USD = 200.0
PULSE_RUNNER_MIN_PRICE = 1e-8
PULSE_TOP_RUNNERS = 3

# DEX volume in the Pulse: what counts as trading, not churn. The headline used to add up volume_24h of every record
# first seen in the window; 95% of it sat on tokens already flagged RUG / honeypot, and most of that on pools worth a
# few thousand dollars turning over their whole size hundreds of times (wash trading). Volume of a flagged token, or on
# a pool with no real liquidity, or beyond PULSE_VOLUME_MAX_TURNOVER x its pool, is reported on its own and left out
# of dex_volume_usd. (Measured 2026-11-24: the turnover limit alone removes 68% of the flagged volume, and it changes
# nothing for unflagged tokens, so it is not what decides the headline.)
PULSE_VOLUME_MIN_LP_USD = 500.0
PULSE_VOLUME_MAX_TURNOVER = 50.0


def _has_established_pair(d: dict, now: float) -> bool:
    """True when the worker knows the token's DEX pair is older than PULSE_LAUNCH_MAX_PAIR_AGE_SEC: it is an old token
    the worker only just saw (detected_at is when the worker first saw it, not when the token launched)."""
    created = filters._num(d.get("pair_created_at"))
    return created > 0 and now - created > PULSE_LAUNCH_MAX_PAIR_AGE_SEC


def _is_mint_record(d: dict) -> bool:
    """A project people could mint from: a capped mint that is not a pre-minted token, an NFT collection, or a fair-mint
    contract. A pre-minted token that only trades on a DEX is not a mint."""
    if filters.mint_progress_bucket(d) is not None:
        return True
    return _is_nft_record(d) or "FAIR-MINT" in str(d.get("standard") or "").upper()


def pulse_runner_row(d: dict) -> Optional[tuple]:
    """((tier, score), row) for a token that qualifies for card 1, or None: live (not cleared as stale), a real market cap,
    price, liquidity and volume, not flagged as a rug / honeypot."""
    if d.get("market_stale") or _is_flagged_risky(d):
        return None
    mcap = get_sanitized_mcap(d) or 0.0
    px = filters._num(d.get("token_price_usd") or d.get("market_price_usd"))
    lp = filters._num(d.get("lp_usd"))
    vol = filters._num(d.get("volume_24h"))
    if (mcap < PULSE_RUNNER_MIN_MCAP or px <= PULSE_RUNNER_MIN_PRICE or lp < PULSE_RUNNER_MIN_LP_USD
            or vol < PULSE_RUNNER_MIN_VOLUME_USD):
        return None
    chg = filters._num(d.get("price_change_24h"))
    score = (1, chg * 1e4 + min(vol, 500000.0)) if chg > 0 else (0, mcap + vol * 2.0)    # (tier, rank inside the tier)
    return score, {
        "contract": d.get("contract"), "name": d.get("name") or "Unknown", "symbol": d.get("symbol") or "",
        "standard": d.get("standard") or "", "token_price_usd": px,
        "price_change_24h": chg if d.get("price_change_24h") is not None else None,
        "market_cap": mcap, "fdv": filters._num(d.get("fdv")) or None, "lp_usd": lp, "volume_24h": vol,
        "pair_url": d.get("pair_url") or "", "market_url": d.get("market_url") or "",
        "risk_level": d.get("risk_level") or "", "risk_badge": d.get("risk_badge") or "", "_slim": True,
    }


def is_bonding_curve_launch(d: dict) -> bool:
    """A four.meme / Flap token still on its launchpad's bonding curve: it trades against the curve, not a DEX pool, so it
    has no pool liquidity (lp_usd 0) and the liquidity and turnover checks of card 2 cannot apply. Once it graduates to
    PancakeSwap its pool has liquidity and the usual checks apply again. Mirrors app.js isBondingCurveLaunch."""
    return bool(d.get("launchpad")) and filters._num(d.get("lp_usd")) <= 0


def pulse_launch_row(d: dict, now: Optional[float] = None) -> Optional[dict]:
    """A new token for card 2, or None if it does not qualify: live (not cleared as stale), real liquidity and
    volume, a price, not flagged as a rug / honeypot, and, when the worker knows it (`pair_created_at`), a DEX pair
    created within PULSE_LAUNCH_MAX_PAIR_AGE_SEC. `detected_at` is only when the worker first saw the token: an
    established one it just touched (Tether Gold, EVAA) looked new until the pair age was checked."""
    if _is_nft_record(d) or d.get("market_stale") or _is_flagged_risky(d):
        return None
    created = filters._num(d.get("pair_created_at"))
    if created > 0 and (time.time() if now is None else now) - created > PULSE_LAUNCH_MAX_PAIR_AGE_SEC:
        return None
    lp = filters._num(d.get("lp_usd"))
    vol = filters._num(d.get("volume_24h"))
    px = filters._num(d.get("token_price_usd"))
    if vol < PULSE_LAUNCH_MIN_VOLUME_USD or px <= 0:
        return None
    if not is_bonding_curve_launch(d):
        if lp < PULSE_LAUNCH_MIN_LP_USD:
            return None
        if vol / lp > PULSE_VOLUME_MAX_TURNOVER:
            return None   # a pool turning over its whole size dozens of times: wash trading, the same rule as the DEX volume headline
    chg = d.get("price_change_24h")
    return {
        "contract": d.get("contract"), "name": d.get("name") or "Unknown", "symbol": d.get("symbol") or "",
        "standard": d.get("standard") or "", "token_price_usd": px, "volume_24h": vol, "lp_usd": lp,
        "price_change_24h": None if chg is None else filters._num(chg),
        "market_cap": get_sanitized_mcap(d), "smart_count": _smart_count(d),
        "pair_url": d.get("pair_url") or "", "detected_at": d.get("detected_at"), "_slim": True,
    }


def pulse_launch_rank(row: dict) -> tuple:
    """Card 2 shows the new launches that are performing: the ones up over 24h first (biggest gain, volume as the tie-breaker),
    then the rest by volume. Ranking by volume alone put the busiest tokens first, and those are mostly crashed ones."""
    chg = filters._num(row.get("price_change_24h"))
    vol = filters._num(row.get("volume_24h"))
    return (1, chg * 1e4 + min(vol, 500000.0)) if chg > 0 else (0, vol)


def pulse_nft_mint_row(d: dict) -> Optional[dict]:
    """A new NFT collection for card 4, or None: an NFT with at least one mint, not flagged as risky."""
    if not _is_nft_record(d) or _is_flagged_risky(d):
        return None
    minted = filters._num(d.get("total_minted"))
    if minted < 1:
        return None
    cap = filters._num(d.get("max_supply"))
    cap = cap if 0 < cap < UNCAPPED_SUPPLY else None
    return {
        "contract": d.get("contract"), "name": d.get("name") or "NFT Collection", "symbol": d.get("symbol") or "",
        "standard": d.get("standard") or "", "total_minted": int(minted), "max_supply": int(cap) if cap else None,
        "fill_pct": round(min(100.0, minted / cap * 100.0), 1) if cap else None,
        "mint_price_str": d.get("mint_price_str") or "", "smart_count": _smart_count(d),
        "market_url": d.get("market_url") or "", "detected_at": d.get("detected_at"), "_slim": True,
    }


def compute_pulse_24h(projects, now=None) -> dict:
    """24h Pulse aggregates over the FULL dataset (not whatever page the browser has loaded).

    The window is time based: records whose `detected_at` ("YYYY-MM-DD HH:MM:SS", UTC, as the worker writes it) is
    within the last 24 hours. `since` is that cutoff in the same format, so clients
    can filter their own lists with a plain string comparison and no timezone guessing."""
    now = time.time() if now is None else now
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - PULSE_WINDOW_SEC))
    new_drops = on_dex = smart_entries = clusters = clean = refunds = flagged = 0
    dex_volume = dex_flagged = dex_unbacked = 0.0
    hunters: Dict[str, int] = {}
    launches, nft_mints, runners = [], [], []
    for d in projects:
        if not isinstance(d, dict) or is_bogus_or_synthetic_asset(d):
            continue
        runner = pulse_runner_row(d)      # any live token, whatever its age
        if runner:
            runners.append(runner)
        if str(d.get("detected_at") or "") < since:
            continue
        if _has_established_pair(d, now):
            continue                      # first seen today, but the token itself is old: not a new drop
        new_drops += 1
        row = pulse_launch_row(d, now)
        if row:
            launches.append(row)
        row = pulse_nft_mint_row(d)
        if row:
            nft_mints.append(row)
        if is_secondary_market_asset(d):
            on_dex += 1                   # `is_graduated` is never set by the worker: this is "trades on a DEX / Element"
        vol = filters._num(d.get("volume_24h"))
        if vol > 0:
            lp = filters._num(d.get("lp_usd"))
            if _is_flagged_risky(d):
                dex_flagged += vol
            elif lp < PULSE_VOLUME_MIN_LP_USD or vol / lp > PULSE_VOLUME_MAX_TURNOVER:
                dex_unbacked += vol
            else:
                dex_volume += vol

        wallets = d.get("smart_wallets") or d.get("smart_minters") or []
        if wallets:
            smart_entries += len(wallets)
            if len(wallets) >= 3:
                clusters += 1
            for w in wallets:
                key = str(w).lower()
                hunters[key] = hunters.get(key, 0) + 1

        level = str(d.get("risk_level") or "SAFE").upper()
        badge = str(d.get("risk_badge") or "").upper()
        if any(k in badge for k in ("HONEYPOT", "SERIAL", "DRAIN")) or level in ("RUG", "HIGH"):
            flagged += 1
        elif _is_mint_record(d):
            clean += 1
        if isinstance(d.get("security"), dict) and d["security"].get("has_refund"):
            refunds += 1

    top_hunter, top_count = None, 0
    for w, cnt in hunters.items():
        if cnt > top_count:
            top_hunter, top_count = w, cnt
    return {
        "window_hours": 24,
        "since": since,
        "as_of": int(now),
        "new_drops": new_drops,
        "trading_on_dex": on_dex,
        "dex_volume_usd": dex_volume,
        "dex_volume_flagged_usd": dex_flagged,       # volume of tokens flagged RUG / honeypot, left out of dex_volume_usd
        "dex_volume_unbacked_usd": dex_unbacked,     # volume on a pool with no real liquidity or wash-like turnover
        "smart_wallet_entries": smart_entries,
        "smart_clusters": clusters,
        "top_hunter": top_hunter,
        "top_hunter_count": top_count,
        "clean_mints": clean,                        # mints that no risk check flagged
        "refunds": refunds,
        "flagged_risky": flagged,
        "top_runners": [row for _, row in sorted(runners, key=lambda x: x[0], reverse=True)[:PULSE_TOP_RUNNERS]],
        "top_launches": sorted(launches, key=pulse_launch_rank, reverse=True)[:PULSE_TOP_LAUNCHES],
        "top_nft_mints": sorted(nft_mints, key=lambda r: (r["total_minted"], r["smart_count"]),
                                reverse=True)[:PULSE_TOP_NFT_MINTS],
    }


def _filter_counts(projects) -> dict:
    return {name: sum(1 for d in projects if pred(d)) for name, pred in FEED_FILTERS.items()}


MOMENTUM_TOP_NAMES = 3     # the stats bar names this many momentum drops
# Part of every feed / stats ETag. Bump it when the response bodies gain or change fields: a browser holding a body
# from before (same content version and totals, e.g. right after a restart) must not get a 304 and keep the old shape.
RESPONSE_SHAPE = 6     # 6: stats carry `agent_id` (count of the default view); 5: records may carry `launchpad` ("four.meme" | "flap")


def compute_mint_progress_stats(projects, now: Optional[float] = None) -> dict:
    """The stats bar's mint numbers over EVERY record (the browser only holds the newest few hundred): fill rate of
    capped mints, near cap and momentum, each with how many are still being minted (filters.is_minting_recently).
    Tokens whose whole supply was minted up front are not mints and are left out (filters.mint_progress_bucket)."""
    now = time.time() if now is None else now
    capped = sold_out = near = near_active = momentum = momentum_active = 0
    top = []
    for d in projects:
        bucket = filters.mint_progress_bucket(d)
        if bucket is None:
            continue
        capped += 1
        if bucket == "sold_out":
            sold_out += 1
            continue
        if bucket == "open":
            continue
        active = filters.is_minting_recently(d, now)
        if bucket == "near_cap":
            near += 1
            near_active += active
        else:
            momentum += 1
            momentum_active += active
        if active:
            pct = filters._js_number(filters._js_or0(d.get("total_minted"))) / filters._max_supply(d) * 100.0
            top.append({"name": d.get("name") or "", "symbol": d.get("symbol") or "",
                        "contract": d.get("contract") or "", "pct": round(pct, 1), "near_cap": bucket == "near_cap"})
    top.sort(key=lambda r: (-r["pct"], r["name"]))
    return {
        "capped": capped,
        "sold_out": sold_out,
        "fill_pct": round(sold_out / capped * 100.0, 1) if capped else None,
        "near_cap": near,
        "near_cap_active": int(near_active),
        "momentum": momentum,
        "momentum_active": int(momentum_active),
        "active_top": [r for r in top if not r["near_cap"]][:MOMENTUM_TOP_NAMES],
        "active_window_hours": filters.MINT_ACTIVE_WINDOW_SEC // 3600,
    }


# The agent-wallet counter is shown as a fact, so it must come from a real count. monitor.DEFAULT_AGENT_WALLET_COUNT
# (178,001) is only the worker's starting value for counting forward; served as `agent_wallets` it passed for a live
# number (the real count was ~264,000 when the file the API ships with said 182,449). No source, or only a source
# counted more than AGENT_WALLETS_MAX_AGE_SEC ago, means "unknown" (None), not a made-up number.
AGENT_WALLETS_MAX_AGE_SEC = 7 * 86400
AGENT_WALLETS_LIVE_SEC = 30 * 60       # counted within this long ago: `agent_wallets_live`


def _usable_agent_stats(stats):
    """`stats` if it is a real count counted at most AGENT_WALLETS_MAX_AGE_SEC ago (a record without a timestamp is
    given the benefit of the doubt), else {}."""
    if not isinstance(stats, dict) or stats.get("is_default") or int(stats.get("total_created_wallets") or 0) <= 0:
        return {}
    counted_at = filters._num(stats.get("last_updated"))
    if counted_at > 0 and time.time() - counted_at > AGENT_WALLETS_MAX_AGE_SEC:
        return {}
    return stats


def _best_agent_stats():
    """The agent-wallet counter record from whichever of the local file and the database is ahead, or None when neither
    has a usable one (see _usable_agent_stats). Each source is checked first, so a stale record can never hide a fresh
    one. Read on every request, never cached here: the counter moves without the project data (and its content
    version) changing."""
    local_stats = {}
    try:
        local_stats = _usable_agent_stats(monitor.load_agent_id_stats())
    except Exception as e:
        print(f"[⚠️ Overview Stats] local agent-id stats unavailable: {e}", flush=True)
    cloud_stats = {}
    try:
        cloud_stats = _usable_agent_stats(db.get_agent_id_stats())
    except Exception as e:
        print(f"[⚠️ Overview Stats] cloud agent-id stats unavailable: {e}", flush=True)

    local_count = int(local_stats.get("total_created_wallets") or 0)
    cloud_count = int(cloud_stats.get("total_created_wallets") or 0)
    if cloud_count > local_count:
        return cloud_stats
    if cloud_count == local_count and int(cloud_stats.get("last_block") or 0) > int(local_stats.get("last_block") or 0):
        return cloud_stats
    return local_stats or None


def _agent_wallet_stats():
    """(total agent wallets or None, block of that count, counted within AGENT_WALLETS_LIVE_SEC)."""
    best = _best_agent_stats()
    if best is None:
        return None, 0, False
    counted_at = filters._num(best.get("last_updated"))
    live = counted_at > 0 and time.time() - counted_at <= AGENT_WALLETS_LIVE_SEC
    return int(best["total_created_wallets"]), int(best.get("last_block") or 0), live


def _overview_stats(all_projs, counts, pulse, mint_progress=None) -> dict:
    total_agent_wallets, agent_wallets_block, agent_wallets_live = _agent_wallet_stats()
    return {
        "total": len(all_projs),
        "smart": counts["smart"],
        "sniper_ready": counts["sniper_ready"],
        "proxy": counts["proxy"],
        "nft_surge": counts["nft_surge"],
        "secondary": counts["secondary"],
        "free_mintable": counts["free_mintable"],
        "agent_id": counts["agent_id"],
        "latest_block": all_projs[0].get("block") if all_projs else None,
        "agent_wallets": total_agent_wallets,
        "total_created_wallets": total_agent_wallets,
        "agent_wallets_block": agent_wallets_block,
        "agent_wallets_live": agent_wallets_live,
        "pulse_24h": pulse,
        "mint_progress": mint_progress,
    }


def _overview_stats_fallback(all_projs) -> dict:
    return {
        "total": len(all_projs) if all_projs else 0,
        "smart": 0,
        "sniper_ready": 0,
        "proxy": 0,
        "nft_surge": 0,
        "secondary": 0,
        "free_mintable": 0,
        "agent_id": 0,
        "latest_block": None,
        "agent_wallets": None,
        "total_created_wallets": None,
        "agent_wallets_block": 0,
        "agent_wallets_live": False,
        "pulse_24h": None,
        "mint_progress": None,
    }


def compute_global_overview_stats(all_projs=None) -> dict:
    """Overview stats computed from scratch (no caching). The request handlers use the cached `_FeedSnapshot.stats`."""
    try:
        if all_projs is None:
            raw_projs = db.get_all_projects()
            all_projs = [p for p in raw_projs if isinstance(p, dict) and not is_bogus_or_synthetic_asset(p)]
        else:
            all_projs = [p for p in all_projs if isinstance(p, dict) and not is_bogus_or_synthetic_asset(p)]
        return _overview_stats(all_projs, _filter_counts(all_projs), compute_pulse_24h(all_projs),
                               compute_mint_progress_stats(all_projs))
    except Exception as e:
        print(f"[⚠️ Overview Stats Fallback Error] {e}", flush=True)
        return _overview_stats_fallback(all_projs)


# ---------------------------------------------------------------------------------------------------------------
# Per-version cache of what the read endpoints derive from the project list.
#
# /api/feed, /api/stats and /api/market-data used to rebuild the exclusion-filtered list, every filter count and
# the 24h pulse on EVERY request, including the ones that end in a 304. All of it is a pure function of the
# project list, which only changes when db.content_version() changes, so one `_FeedSnapshot` is kept per version
# and requests in between reuse it. Only the current snapshot is held (a new version replaces it), so memory does
# not grow.
#
# Two inputs do not move with the content version and are therefore NOT frozen into the snapshot:
#   * the agent-ID wallet counter (local file + database) is read on every request, exactly as before; it is
#     two small reads and is what makes the stats ETag follow the counter;
#   * the 24h pulse also depends on the clock (records age out of the window), so it is recomputed once its
#     cached value is PULSE_CACHE_TTL_SEC old. That is the same 5 s the stats/feed responses already allow
#     browsers to cache (Cache-Control max-age=5), so the pulse can lag by at most what a client could already see.
# ---------------------------------------------------------------------------------------------------------------
PULSE_CACHE_TTL_SEC = 5.0


class _Encoded:
    """One finished JSON response body. Bodies the middleware would compress (>= GZIP_MIN_SIZE) are held only as gzip
    bytes (about 1/9 of the plain size); a client that does not accept gzip gets them decompressed, which is cheap
    and rare. Small bodies are held plain, as the middleware never compresses them."""
    __slots__ = ("gz", "plain")

    def __init__(self, plain: bytes):
        if len(plain) >= GZIP_MIN_SIZE:
            self.gz, self.plain = gzip.compress(plain, BODY_CACHE_GZIP_LEVEL), None
        else:
            self.gz, self.plain = None, plain

    def size(self) -> int:
        return len(self.gz if self.gz is not None else self.plain)

    def plain_bytes(self) -> bytes:
        return self.plain if self.plain is not None else gzip.decompress(self.gz)


class _BodyCache:
    """Finished response bodies of one snapshot (one content version), by key.

    An entry also remembers the volatile inputs it was built from (BNB price, the agent-wallet counter, the pulse...):
    it is served only while the caller's inputs compare equal, otherwise it is rebuilt and replaced, so a cached body
    is always byte-for-byte what the uncached code would have produced from the same inputs. Total size is bounded
    (least recently used entries go first) and the whole cache dies with its snapshot when the data changes. Builds
    are serialised: concurrent first requests for a page wait for one build instead of each doing it."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._entries: "OrderedDict" = OrderedDict()   # key -> (inputs, _Encoded)
        self._bytes = 0

    def _get(self, key, inputs):
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0] == inputs:
                self._entries.move_to_end(key)
                return hit[1]
        return None

    def _put(self, key, inputs, enc: _Encoded) -> None:
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1].size()
            self._entries[key] = (inputs, enc)
            self._bytes += enc.size()
            while self._bytes > self.max_bytes and len(self._entries) > 1:
                _, (_, dropped) = self._entries.popitem(last=False)
                self._bytes -= dropped.size()

    def get_or_build(self, key, inputs, build) -> _Encoded:
        """The cached body for `key` if it was built from equal `inputs`, else `build()` (plain bytes) encoded and stored."""
        hit = self._get(key, inputs)
        if hit is not None:
            return hit
        with self._build_lock:
            hit = self._get(key, inputs)       # another thread may have built it while this one waited
            if hit is not None:
                return hit
            enc = _Encoded(build())
            self._put(key, inputs, enc)
            return enc

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._bytes}


def _accepts_gzip(request: Request) -> bool:
    return "gzip" in request.headers.get("accept-encoding", "")      # the same test GZipMiddleware makes


def _encoded_response(request: Request, enc: _Encoded, headers: Optional[dict] = None) -> Response:
    """The response for a cached body. A gzip-accepting client gets the stored compressed bytes with Content-Encoding
    set, which makes GZipMiddleware pass them through untouched."""
    headers = dict(headers or {})
    if enc.gz is not None and _accepts_gzip(request):
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=enc.gz, status_code=200, headers=headers, media_type="application/json")
    return Response(content=enc.plain_bytes(), status_code=200, headers=headers, media_type="application/json")


def _cached_json(request: Request, snapshot, key, inputs, headers: dict, content_fn) -> Response:
    """A 200 JSON response whose body is `content_fn()` encoded as SafeJSONResponse does, cached on the snapshot."""
    if not BODY_CACHE_ENABLED:
        return SafeJSONResponse(status_code=200, headers=headers, content=content_fn())
    enc = snapshot.bodies.get_or_build(key, inputs, lambda: SafeJSONResponse(content=content_fn()).body)
    return _encoded_response(request, enc, headers)


# Sort keys of /api/projects (`sort_by`); anything that is not holders / score / progress sorts by block.
_PROJECT_SORT_KEYS = {
    "holders": lambda p: int(filters._num(p.get("holders"))),
    "score": lambda p: filters._num(p.get("score")),
    "block": lambda p: int(filters._num(p.get("block"))),
}


class _FeedSnapshot:
    """Everything derived from one project list (one content version). Treat the lists it hands out as read-only."""

    def __init__(self, database, version: int, raw: list):
        self.database = database          # strong reference: the key compares identity, so an id can never be reused
        self.version = version
        self.raw_len = len(raw)
        self.raw = raw                    # unfiltered, for /api/market-data
        self.projects = [p for p in raw if not is_bogus_or_synthetic_asset(p)]
        try:
            self.counts = _filter_counts(self.projects)
        except Exception as e:             # same outcome as compute_global_overview_stats: the stats fall back
            print(f"[⚠️ Overview Stats Fallback Error] {e}", flush=True)
            self.counts = None
        try:
            self.mint_progress = compute_mint_progress_stats(self.projects)
        except Exception as e:
            print(f"[⚠️ Mint Progress Stats Error] {e}", flush=True)
            self.mint_progress = None
        self._lock = threading.Lock()
        self._filter_lock = threading.Lock()   # one filter list is built at a time, outside self._lock
        self._pulse_lock = threading.Lock()    # one pulse recomputation at a time, outside self._lock
        self._by_filter: Dict[str, list] = {}
        self._int_blocks = None           # (-block for each project) when the list is block-descending, else False
        self._pulse = None
        self._pulse_at = 0.0
        self._market_body = None
        self._top_gainers = None          # (bnb price it was computed with, rows)
        self.bodies = _BodyCache(BODY_CACHE_MAX_BYTES)
        self._index_lock = threading.Lock()    # one build of the /api/projects structures at a time, outside self._lock
        self._search_index = None         # (names, symbols, contracts lowercased, {contract: [positions]}), see search_index()
        self._rows = None                 # [(record, progress, status)] parallel to self.projects, see project_rows()
        self._sort_keys: Dict[str, list] = {}

    def matches(self, database, version: int, raw_len: int) -> bool:
        # raw_len is a cheap guard for callers (tests, stubs) that swap the list without bumping the version
        return self.database is database and self.version == version and self.raw_len == raw_len

    def filtered(self, name):
        """Projects for `?filter=name`, built on first use; the unfiltered list for no / an unknown filter."""
        predicate = FEED_FILTERS.get(name)
        if not predicate:
            return self.projects
        with self._lock:
            out = self._by_filter.get(name)
        if out is not None:
            return out
        # Built outside self._lock (the secondary list takes ~100 ms locally, ~1 s on the hosted API): feed pages, the delta
        # poll and the pulse must not wait behind it. Concurrent requests for the same list wait for the one build.
        with self._filter_lock:
            with self._lock:
                out = self._by_filter.get(name)
            if out is None:
                out = [d for d in self.projects if predicate(d)]
                if name == "secondary":
                    out.sort(key=lambda x: get_sanitized_mcap(x) or 0.0, reverse=True)
                with self._lock:
                    self._by_filter[name] = out
            return out

    def newer_than(self, since_block: int) -> list:
        """Projects with int(block) > since_block, in list order."""
        with self._lock:
            if self._int_blocks is None:
                blocks = [-int(p.get("block") or 0) for p in self.projects]
                ascending = all(blocks[i] <= blocks[i + 1] for i in range(len(blocks) - 1))
                self._int_blocks = blocks if ascending else False
            neg_blocks = self._int_blocks
        if neg_blocks is False:           # not sorted by block (should not happen): the plain scan
            return [p for p in self.projects if int(p.get("block") or 0) > since_block]
        return self.projects[:bisect.bisect_left(neg_blocks, -since_block)]

    def pulse(self):
        """The 24h pulse, recomputed when its cached value is PULSE_CACHE_TTL_SEC old. The recomputation (~85 ms locally,
        ~1 s on the hosted API) runs outside self._lock and in one thread only: while it runs, other requests get the previous
        value (at most one recomputation older than the TTL already allows); only the very first call waits for it."""
        with self._lock:
            if self._pulse is not None and time.monotonic() - self._pulse_at < PULSE_CACHE_TTL_SEC:
                return self._pulse
            previous = self._pulse
        if previous is not None:
            if not self._pulse_lock.acquire(blocking=False):
                return previous               # another thread is recomputing it
        else:
            self._pulse_lock.acquire()        # nothing to serve yet: wait for the first computation
            with self._lock:
                if self._pulse is not None:   # the thread we waited for finished it
                    self._pulse_lock.release()
                    return self._pulse
        try:
            pulse = compute_pulse_24h(self.projects)
            with self._lock:
                self._pulse, self._pulse_at = pulse, time.monotonic()
            return pulse
        finally:
            self._pulse_lock.release()

    def stats(self) -> dict:
        """Same dict compute_global_overview_stats builds, from the cached counts; a new dict on every call."""
        try:
            return _overview_stats(self.projects, self.counts, self.pulse(), self.mint_progress)
        except Exception as e:
            print(f"[⚠️ Overview Stats Fallback Error] {e}", flush=True)
            return _overview_stats_fallback(self.projects)

    def top_gainers(self, bnb_price_usd: float) -> list:
        """compute_live_top_gainers(raw) for this content version, recomputed only when the BNB/USD price it
        depends on has changed (the price itself refreshes at most once per monitor.BNB_PRICE_TTL_SEC)."""
        with self._lock:
            cached = self._top_gainers
        if cached is not None and cached[0] == bnb_price_usd:
            return cached[1]
        rows = compute_live_top_gainers(self.raw)   # ~30 ms on ~3k records: done outside the lock
        with self._lock:
            self._top_gainers = (bnb_price_usd, rows)
        return rows

    def warm(self, bnb_price_usd: float) -> None:
        """Builds the heavy per-version parts now (counts are built with the snapshot): the pulse, the secondary list,
        the top gainers, the market-data body and the search index. Called from a background thread right after the data changed, so
        the first visitor does not wait for all of it."""
        self.stats()
        self.filtered("secondary")
        self.top_gainers(bnb_price_usd)
        self.market_body()
        self.search_index()      # what /api/projects?search=<address> (every modal that needs a full record) looks up

    # --- what /api/projects needs, built once per content version (it used to derive every record on every call) ---

    def search_index(self):
        """(names, symbols, contracts, {contract: [positions]}): the lowercased search fields of every project, parallel
        to self.projects. About 2-3 MB; built on the first search of a version."""
        with self._lock:
            index = self._search_index
        if index is not None:
            return index
        with self._index_lock:
            with self._lock:
                index = self._search_index
            if index is None:
                names = [(p.get("name") or "").lower() for p in self.projects]
                symbols = [(p.get("symbol") or "").lower() for p in self.projects]
                contracts = [(p.get("contract") or "").lower() for p in self.projects]
                positions: Dict[str, list] = {}
                for i, c in enumerate(contracts):
                    positions.setdefault(c, []).append(i)
                index = (names, symbols, contracts, positions)
                with self._lock:
                    self._search_index = index
            return index

    def project_rows(self) -> list:
        """[(record, progress, status)] parallel to self.projects: the derived fields (derive_progress / derive_status)
        for every project, without copying the records. About 1 MB; built once per version."""
        with self._lock:
            rows = self._rows
        if rows is not None:
            return rows
        with self._index_lock:
            with self._lock:
                rows = self._rows
            if rows is None:
                rows = []
                for p in self.projects:
                    progress = derive_progress(p)
                    rows.append((p, progress, derive_status(p, progress)))
                with self._lock:
                    self._rows = rows
            return rows

    def project_row(self, i: int):
        """project_rows()[i], derived on the spot when the full list has not been built (a lookup by address needs
        only the one or two records it matches)."""
        with self._lock:
            rows = self._rows
        if rows is not None:
            return rows[i]
        p = self.projects[i]
        progress = derive_progress(p)
        return (p, progress, derive_status(p, progress))

    def sort_keys(self, key_name: str) -> list:
        """Sort keys of every project for `block`, `holders` or `score` (see _PROJECT_SORT_KEYS), parallel to self.projects."""
        with self._lock:
            keys = self._sort_keys.get(key_name)
        if keys is not None:
            return keys
        fn = _PROJECT_SORT_KEYS[key_name]
        with self._index_lock:
            with self._lock:
                keys = self._sort_keys.get(key_name)
            if keys is None:
                keys = [fn(p) for p in self.projects]
                with self._lock:
                    self._sort_keys[key_name] = keys
            return keys

    def market_body(self) -> bytes:
        """Encoded /api/market-data body (identical to what SafeJSONResponse renders): the live numbers of the contracts
        in seeded_smart_drops.json (the only ones the page overlays them on), keyed by address with only the fields
        that have a value, and `_stale`: those contracts whose market data the worker cleared as stale. Only a few
        hundred of the ~9,000 tracked contracts are in the seed file, and the page ignored every other entry (the
        unfiltered response was 62 KB compressed, about 8 KB now)."""
        with self._lock:
            if self._market_body is None:
                seed, _ = _load_seed("seeded_smart_drops.json")
                wanted = None
                if isinstance(seed, list):
                    wanted = {str(d.get("contract") or "").lower() for d in seed if isinstance(d, dict)}
                out: dict = {}
                stale = []
                for p in self.raw:
                    c = (p.get("contract") or "").lower()
                    if not c or (wanted is not None and c not in wanted):
                        continue
                    if p.get("market_stale"):
                        stale.append(c)
                    elif p.get("token_price_usd") or p.get("lp_usd"):
                        out[c] = {k: p[k] for k in MARKET_FIELDS + MARKET_FRESHNESS_FIELDS if p.get(k) is not None}
                out["_stale"] = sorted(stale)
                self._market_body = SafeJSONResponse(content=out).body
            return self._market_body


_snapshot_lock = threading.Lock()
_current_snapshot: Optional[_FeedSnapshot] = None


_last_data_request = 0.0     # time.monotonic() of the last data-endpoint request (the warmer only runs after one)


def _load_snapshot(touch: bool = True):
    """(snapshot, content_version) for the project list the database serves right now.

    The version is read before and after get_all_projects(): if it moved in between (the call refreshed the cache,
    or a write landed), the list may belong to either version, so the snapshot is built for this request only and
    not kept. The next request then caches normally."""
    global _current_snapshot, _last_data_request
    if touch:
        _last_data_request = time.monotonic()
    database = db
    v_before = database.content_version()
    raw = database.get_all_projects()
    version = database.content_version()   # read after the (possibly refreshing) load: the ETag follows the data served
    with _snapshot_lock:
        snap = _current_snapshot
        if snap is not None and snap.matches(database, version, len(raw)):
            return snap, version
        snap = _FeedSnapshot(database, version, raw)
        if v_before == version:
            _current_snapshot = snap
        return snap, version


def _snapshot_warmer_loop() -> None:
    """Refreshes the project list and builds the heavy per-version parts in the background, so a visitor rarely
    triggers it. Idle (no Supabase reads, no work) until a data endpoint was used in the last few minutes."""
    warmed = None
    while True:
        time.sleep(SNAPSHOT_WARM_INTERVAL_SEC)
        if time.monotonic() - _last_data_request > SNAPSHOT_WARM_IDLE_AFTER_SEC:
            continue
        try:
            snap, _ = _load_snapshot(touch=False)
            if snap is not warmed:
                snap.warm(monitor.cached_bnb_price())
                warmed = snap
        except Exception as e:
            print(f"[⚠️ Snapshot Warmer] {e}", flush=True)


# Main route: /api/stats. /api/overview and /api/summary are aliases kept for external clients.
@app.get("/api/stats")
@app.get("/api/overview")
@app.get("/api/summary")
def get_overview_stats(request: Request):
    """Summary counts for the overview header, with ETag/304 support."""
    snapshot, content_version = _load_snapshot()
    stats = snapshot.stats()
    pulse = stats.get("pulse_24h") or {}
    pulse_tag = f'{pulse.get("new_drops")}.{pulse.get("trading_on_dex")}.{round(pulse.get("dex_volume_usd") or 0)}.{pulse.get("smart_wallet_entries")}.{pulse.get("flagged_risky")}.{pulse.get("clean_mints")}'
    mp = stats.get("mint_progress") or {}
    mp_tag = f'm{mp.get("sold_out")}.{mp.get("near_cap_active")}.{mp.get("momentum_active")}'
    stats_etag = f'"v{content_version}-{stats["total"]}-{stats["agent_wallets"]}-{stats.get("agent_wallets_block")}-{stats.get("latest_block")}-{pulse_tag}-{mp_tag}-s{RESPONSE_SHAPE}"'
    client_etag = request.headers.get("if-none-match")
    if _etag_matches(client_etag, stats_etag):
        return Response(status_code=304, headers={"ETag": stats_etag, "Cache-Control": "public, max-age=5"})
    return _cached_json(
        request, snapshot, ("stats",), stats,
        {"ETag": stats_etag, "Cache-Control": "public, max-age=5"},
        lambda: {
            "success": True,
            "mode": "stats",
            "stats": stats,
            "agent_wallets": stats["agent_wallets"],
            "total_created_wallets": stats["total_created_wallets"],
            "agent_wallets_block": stats.get("agent_wallets_block", 0),
            "latest_block": stats.get("latest_block")
        })


@app.get("/api/bnb-price")
def get_bnb_price():
    """Live BNB/USD from the Pancake WBNB/USDT pool (cached 60s). `live` is false until a lookup has succeeded."""
    price = monitor.refresh_bnb_price()
    return SafeJSONResponse(
        content={"success": True, "bnb_price_usd": price, "live": monitor.bnb_price_is_live(),
                 "as_of": monitor.bnb_price_as_of()},
        headers={"Cache-Control": "public, max-age=30"},
    )


MARKET_FIELDS = ("token_price_usd", "market_cap", "fdv", "lp_usd", "volume_24h", "price_change_24h",
                 "buys_24h", "sells_24h", "buys_1h")
# When the worker last confirmed those numbers (the page shows it as "· 2h ago" next to old data).
MARKET_FRESHNESS_FIELDS = ("market_updated_at",)


@app.get("/api/market-data")
def get_market_data(request: Request):
    """Latest market numbers for the contracts in seeded_smart_drops.json, keyed by address, plus `_stale`: the ones
    whose market data the worker cleared as stale.

    Not filtered by the feed's exclusion lists on purpose: the frontend uses this to refresh the static
    seeded file, which contains drops that /api/feed never returns. Stale contracts are listed so a seeded drop
    does not keep its frozen numbers once the live record is cleared."""
    snapshot, _ = _load_snapshot()
    headers = {"Cache-Control": "public, max-age=60"}
    if not BODY_CACHE_ENABLED:
        return Response(content=snapshot.market_body(), media_type="application/json", headers=headers)
    enc = snapshot.bodies.get_or_build(("market",), None, snapshot.market_body)
    return _encoded_response(request, enc, headers)


@app.get("/agent_id_stats.json")
@app.get("/data/agent_id_stats.json")
def get_agent_id_stats_json():
    """Agent ID counter, served at the paths the static frontend falls back to."""
    stats = _best_agent_stats() or {"total_created_wallets": None, "last_block": 0, "last_updated": None}
    return SafeJSONResponse(
        content=stats,
        headers={"Cache-Control": "public, max-age=15", "Access-Control-Allow-Origin": "*"}
    )


@app.get("/api/feed")
def get_feed(
    request: Request,
    limit: int = Query(150, ge=1, le=500),
    offset: int = Query(0, ge=0),
    since_block: Optional[int] = Query(None),
    filter: Optional[str] = Query(None),
    view: Optional[str] = Query(None)
):
    """Paged feed for the UI, or only the drops newer than `since_block` (delta mode).

    Returns 304 / empty payloads when the client is up to date, to save bandwidth.
    """
    snapshot, content_version = _load_snapshot()
    all_projs = snapshot.projects
    total = len(all_projs)
    latest_block = all_projs[0].get("block") if all_projs else None

    # Filter counts are computed once per content version so the frontend doesn't need every drop just to show them.
    stats = snapshot.stats()
    total_agent_wallets = stats["agent_wallets"]
    agent_wallets_block = stats.get("agent_wallets_block", 0)

    client_etag = request.headers.get("if-none-match")
    # What a cached body also depends on besides the data (which the snapshot / content version stands for): the
    # BNB price and its liveness (server metrics of every record), and the stats dict (agent-wallet counter, pulse).
    # They are read once here and passed down, so the body, its cache key and the check on a hit all use the same values.
    bnb_price, bnb_live = monitor.cached_bnb_price(), monitor.bnb_price_is_live()
    # ...and the holder counts (a new count changes the served records: holders_onchain)
    holders_v = HOLDER_COUNTS.version
    volatile = (bnb_price, bnb_live, stats, holders_v)

    if since_block is not None:
        delta = snapshot.newer_than(since_block)

        if not delta:
            delta_etag = f'"v{content_version}-{total}-{total_agent_wallets}-delta-{since_block}-s{RESPONSE_SHAPE}"'
            if _etag_matches(client_etag, delta_etag):
                return Response(status_code=304, headers={"ETag": delta_etag, "Cache-Control": "public, max-age=5"})
            # No new drops: send a minimal payload without the nested stats.
            return _cached_json(
                request, snapshot, ("delta-empty",), (total_agent_wallets, agent_wallets_block),
                {"ETag": delta_etag, "Cache-Control": "public, max-age=5"},
                lambda: {
                    "success": True,
                    "mode": "delta",
                    "total": total,
                    "count": 0,
                    "latest_block": latest_block,
                    "agent_wallets": total_agent_wallets,
                    "agent_wallets_block": agent_wallets_block,
                    "projects": []
                })

        delta_etag = f'"v{content_version}-{latest_block}-{total}-{total_agent_wallets}-delta-{since_block}-h{holders_v}-s{RESPONSE_SHAPE}"'
        return _cached_json(
            request, snapshot, ("delta", since_block), volatile,
            {"ETag": delta_etag, "Cache-Control": "public, max-age=5"},
            lambda: {
                "success": True,
                "mode": "delta",
                "total": total,
                "count": len(delta),
                "latest_block": latest_block,
                "agent_wallets": total_agent_wallets,
                "agent_wallets_block": agent_wallets_block,
                "projects": serve_records(delta, price=bnb_price, live=bnb_live),
                "stats": stats
            })

    target_list = snapshot.filtered(filter)

    target_total = len(target_list)
    paginated = target_list[offset : offset + limit]

    list_view = view == "list"      # any other value (or none) is the full shape
    feed_etag = (f'"v{content_version}-{latest_block}-{total}-{total_agent_wallets}-{offset}-{limit}-{filter or ""}-h{holders_v}-s{RESPONSE_SHAPE}'
                 f'{"-list" if list_view else ""}"')
    if _etag_matches(client_etag, feed_etag):
        return Response(status_code=304, headers={"ETag": feed_etag, "Cache-Control": "public, max-age=5"})

    def feed_records():
        records = serve_records(paginated, price=bnb_price, live=bnb_live)
        return [slim_for_list_view(p) for p in records] if list_view else records

    # an unknown filter name gives the whole list, so it shares the unfiltered entry instead of making its own
    return _cached_json(
        request, snapshot, ("feed", filter if filter in FEED_FILTERS else None, offset, limit, list_view), volatile,
        {"ETag": feed_etag, "Cache-Control": "public, max-age=5"},
        lambda: {
            "success": True,
            "mode": "feed",
            "total": total,
            "filter_total": target_total,
            "count": len(paginated),
            "offset": offset,
            "limit": limit,
            "has_more": (offset + limit) < target_total,
            "latest_block": latest_block,
            "projects": feed_records(),
            "stats": stats,
            **({"view": "list"} if list_view else {}),
        })


# `view=list` (used for the Secondary tab's list): a slimmer record for list views. It leaves out what only the token modal
# reads or what no code reads at all, which is ~40% of a record (the secondary list went from 137 KB to 89 KB gzipped for
# 300 records). A record is marked `_slim`; the page upgrades it with the full record (/api/projects) when its modal opens.
# Dropped: sniper_checklist, tx_hash, token_price_bnb, sniper_status (nothing reads them), risk_flags, hold,
# holder_distribution, dev_root (modal only), mint_calldata (replaced by has_mint_calldata), and from `security` every key
# except the ones read outside the modal. Everything else, including every field a table row, a filter or a Pulse card
# reads, stays. A request without `view=list` gets the unchanged shape.
LIST_VIEW_DROP = frozenset({
    "sniper_checklist", "tx_hash", "token_price_bnb", "sniper_status",
    "risk_flags", "hold", "holder_distribution", "dev_root",
})
LIST_VIEW_SECURITY_KEEP = frozenset({"has_refund", "refund_methods", "is_serial_dev", "is_fund_drain", "is_fresh_dev", "serial_count",
                                     "is_honeypot", "cannot_sell_all", "sell_tax"})   # the last three: profit per mint (canSellItem, sellTaxPct)


def slim_for_list_view(p: dict) -> dict:
    """The `view=list` shape of a served record (a copy; the stored record is never changed)."""
    out = {k: v for k, v in p.items() if k not in LIST_VIEW_DROP}
    calldata = out.get("mint_calldata")
    if isinstance(calldata, str) and calldata not in ("", "0x"):
        del out["mint_calldata"]
        out["has_mint_calldata"] = True
    security = out.get("security")
    if isinstance(security, dict):
        out["security"] = {k: v for k, v in security.items() if k in LIST_VIEW_SECURITY_KEEP}
    out["_slim"] = True
    return out


# Calldata longer than this is left out of list responses (feed, top gainers): a few contracts carry up to ~98 KB
# of it and it was ~70% of a compressed feed page. Such records get has_mint_calldata=true; the browser loads the
# full record (/api/projects?search=<contract>) when the mint flow needs it.
LIST_CALLDATA_MAX_CHARS = 512


def slim_for_list(p: dict) -> dict:
    """The record as sent in list responses: unchanged, or a copy without an oversized mint_calldata."""
    cd = p.get("mint_calldata") if isinstance(p, dict) else None
    if not isinstance(cd, str) or len(cd) <= LIST_CALLDATA_MAX_CHARS:
        return p
    out = {k: v for k, v in p.items() if k != "mint_calldata"}
    out["has_mint_calldata"] = True
    return out


# --------------------------------------------------------------------------------- server-computed metrics
# Several figures were computed here AND again in app.js (profit / mint cost / multiplier, sanitised market cap, the
# secondary-market test, the excluded-asset test) and the copies drifted. The rules now live in one place per
# language (filters.py + monitor.update_post_mint_profit_metrics, mirrored line by line by app.js; the parity test
# keeps them equal), and list / detail responses carry the server's answer so the browser can display it:
#
#   server_metrics = {
#     "excluded":   bool,          filters.is_excluded_asset
#     "market_cap": float | None,  filters.sanitized_mcap (None = unknown / implausible, shown as "-")
#     "secondary":  bool,          filters.is_secondary_market
#     "profit":     {...},         monitor.update_post_mint_profit_metrics' return value (sec_usd, mint_usd, profit,
#                                  ath_price_usd, ath_profit_usd, ath_multiplier, current_multiplier, is_sold,
#                                  is_free); left out while the server's BNB/USD price is not live, because the
#                                  USD amounts need it
#   }
#
# The profit fields that already exist on a record (current_profit_usd, current_multiplier, ath_price_usd,
# ath_profit_usd, ath_multiplier, mint_cost_usd, secondary_price_usd) are refreshed in the served copy with the
# same values, as the browser's own calculation would write into the record. The stored record is never changed.
# app.js uses server_metrics when the record carries it and calculates by itself when it does not (old cached
# responses, the static seeded_*.json / feed_snapshot.json files, records the browser has changed).
SERVER_METRICS_KEY = "server_metrics"


def _plain_copy(p: dict) -> dict:
    """A new plain dict with every field of the record, in its key order (a CompactRecord is expanded)."""
    return p.full() if isinstance(p, CompactRecord) else dict(p)


# Real NFT holder counts, counted when a token card is opened (/api/holders, see holders.py). Served records carry the
# last count as `holders_onchain` (+ `holders_counted_at`), or `holders_uncountable` when the contract cannot be counted.
class _HolderCountStore:
    """holder_counts in the database (`db` is looked up at call time, so tests can swap it)."""

    def save_holder_count(self, contract, holders_n, counted_at):
        return db.save_holder_count(contract, holders_n, counted_at)

    def load_holder_counts(self):
        return db.load_holder_counts()


HOLDER_COUNTS = holders.HolderCounts(lambda: monitor.BscRpcClient(monitor.RPC_ENDPOINTS), store=_HolderCountStore())


def _load_saved_holder_counts():
    n = HOLDER_COUNTS.load_saved()
    print(f"[holders] {n} saved NFT holder counts loaded", flush=True)


def _with_holder_count(out: dict) -> None:
    hc = HOLDER_COUNTS.overlay(out.get("contract"))
    if not hc:
        return
    if hc.get("unsupported"):
        out["holders_uncountable"] = True
    else:
        out["holders_onchain"] = hc["holders"]
        out["holders_counted_at"] = hc["at"]


def with_server_metrics(p: dict, bnb_price=None, bnb_live=None) -> dict:
    """A copy of the record with `server_metrics` and the refreshed profit fields. `bnb_price` / `bnb_live` default to
    the server's cached BNB/USD (pass them once per response so every record uses the same price)."""
    if not isinstance(p, dict):
        return p
    if bnb_live is None:
        bnb_live = monitor.bnb_price_is_live()
    if bnb_price is None:
        bnb_price = monitor.cached_bnb_price()
    out = _plain_copy(p)
    if filters.is_mint_count_cap(out) or (out.get("mint_slots") and not out.get("max_supply")):
        # the stored cap is a slot count scaled as token amounts (2.2e-16): serve the cap in the units total_minted is in,
        # or no cap when it cannot be worked out yet, so the page never shows "SOLD 100% 1.0M/0" for an open mint
        cap = filters.corrected_max_supply(out)
        out["max_supply"] = cap if cap > 0 else None
        out["max_supply_corrected"] = True
    excluded = filters.is_excluded_asset(p)
    metrics = {
        "excluded": excluded,
        "market_cap": filters.sanitized_mcap(p),
        "secondary": filters.is_secondary_market(p),
    }
    if bnb_live and bnb_price and bnb_price > 0:
        try:
            info = monitor.update_post_mint_profit_metrics(out, bnb_price)
        except Exception:
            info = None
        if info is not None:
            # the unix time of a new ATH is bookkeeping for the worker, not part of what is served
            if "ath_timestamp" in p:
                out["ath_timestamp"] = p["ath_timestamp"]
            else:
                out.pop("ath_timestamp", None)
            metrics["profit"] = {k: info[k] for k in (
                "sec_usd", "mint_usd", "profit", "ath_price_usd", "ath_profit_usd", "ath_multiplier",
                "current_multiplier", "is_sold", "is_free")}
    out[SERVER_METRICS_KEY] = metrics
    _with_holder_count(out)
    return out


def serve_records(projects, slim: bool = True, price=None, live=None) -> list:
    """Records as sent in responses: server-computed metrics added (the BNB/USD price is read once for the whole
    batch, or passed in by a caller that also keys a cache on it) and, for list responses (`slim`), oversized calldata
    left out. /api/projects keeps the full record."""
    live = monitor.bnb_price_is_live() if live is None else live
    price = monitor.cached_bnb_price() if price is None else price
    out = [with_server_metrics(p, price, live) for p in projects]
    return [slim_for_list(p) for p in out] if slim else out


TOP_GAINERS_LIMIT = 50
# Record fields the frontend's leaderboard code reads from `item` (isValidTopMarketItem, modals, links).
TOP_GAINER_ITEM_FIELDS = (
    "contract", "name", "symbol", "standard", "market_url", "pair_url", "token_price_usd", "floor_price_usd",
    "floor_price_bnb", "ath_price_usd", "ath_profit_usd", "ath_multiplier", "mint_price_str", "mint_price_bnb",
    "mint_value_wei", "has_free_mint", "mint_calldata", "total_minted", "max_supply", "lp_usd", "holders",
    "block", "detected_at", "market_stale", "market_updated_at", "tokens_per_mint", "ath_lp_usd", "mint_slots",
)


def _with_corrected_cap(item: dict) -> dict:
    """`item` with a slot-count max_supply replaced by the cap in token units (or None), see filters.corrected_max_supply."""
    if filters.is_mint_count_cap(item) or (item.get("mint_slots") and not item.get("max_supply")):
        cap = filters.corrected_max_supply(item)
        item["max_supply"] = cap if cap > 0 else None
    return item


def compute_live_top_gainers(projects, limit: int = TOP_GAINERS_LIMIT) -> list:
    """Top post-mint gainers from the CURRENT records, ranked by peak (ATH) profit per mint; the multiplier breaks ties.

    Only records whose mint cost is known (a paid mint, or a verified free one) and whose ATH profit is positive
    qualify (monitor.update_post_mint_profit_metrics decides, the same rules app.js uses). Profit is per mint (one NFT,
    or the tokens one mint gave), so it compares across drops; app.js compareGainers uses the same order."""
    rows = []
    for p in projects:
        if not isinstance(p, dict) or is_bogus_or_synthetic_asset(p):
            continue
        # Only drops whose profit can be stated per mint: an NFT (one mint, one item) or a token whose tokens per mint
        # was read from the chain (worker.run_tokens_per_mint_loop). update_post_mint_profit_metrics returns no profit
        # for any other drop, and none for a token that cannot be sold.
        if monitor.mint_units(p) is None:
            continue                                     # a token whose tokens per mint is not known: no per-mint profit
        d = p.hot() if isinstance(p, CompactRecord) else dict(p)    # the maths reads hot fields only: no blob is decoded
        if not _is_nft_record(d):
            d["security"] = p.get("security")             # sell tax / honeypot (cold): tokens only, a few dozen records
        try:
            info = monitor.update_post_mint_profit_metrics(d)
        except Exception:
            continue
        ath_profit = d.get("ath_profit_usd")
        ath_price = d.get("ath_price_usd")
        if info["mint_usd"] is None or ath_profit is None or ath_profit <= 0 or not ath_price or ath_price <= 0:
            continue
        mult = d.get("ath_multiplier")
        rows.append({
            "name": d.get("name") or "Unknown",
            "symbol": d.get("symbol") or "",
            "contract": d.get("contract") or "",
            "standard": d.get("standard") or "",
            "secUsd": info["sec_usd"],
            "mintUsd": info["mint_usd"],
            "profit": info["profit"],
            "athPrice": ath_price,
            "athProfit": ath_profit,
            "multiplier": mult,
            "isSold": bool(info["is_sold"]),
            "isFree": bool(info["is_free"]),
            "holders": int(filters._num(d.get("holders"))),
            "units": info.get("units"),
            "tokensPerMint": None if _is_nft_record(d) else info.get("units"),
            "sellTaxPct": info.get("sell_tax_pct") or 0.0,
            "athLpUsd": info.get("ath_lp_usd"),
            "item": slim_for_list(_with_corrected_cap({k: (d[k] if k in d else p[k]) for k in TOP_GAINER_ITEM_FIELDS if k in d or k in p})),
        })
    rows.sort(key=lambda r: (r["athProfit"], r["multiplier"] or 0.0), reverse=True)
    return rows[:limit]


def _seed_file(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def _seed_as_of(path: str):
    """When the seed file was last written (unix seconds), the best "as of" the file itself offers."""
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return None


# Parsed seed files and their encoded responses, cached by (mtime_ns, size): seeded_smart_drops.json alone is
# 2.4 MB and was re-read and re-parsed on every request (~120 ms for /api/smart-drops). Replacing the file on
# disk changes its mtime/size, so the next request picks it up.
_seed_cache: Dict[str, tuple] = {}         # name -> (stat key, data, as_of)
_seed_body_cache: Dict[tuple, tuple] = {}  # (name, variant) -> (stat key, encoded body)
_seed_cache_lock = threading.Lock()


def _seed_stat_key(path: str):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _load_seed(name: str):
    """(parsed JSON, as_of) for a seed file, or (None, None) if it does not exist. Treat the data as read-only."""
    path = _seed_file(name)
    key = _seed_stat_key(path)
    if key is None:
        return None, None
    with _seed_cache_lock:
        hit = _seed_cache.get(name)
    if hit is not None and hit[0] == key:
        return hit[1], hit[2]
    with open(path, "r") as f:
        data = json.load(f)
    as_of = _seed_as_of(path)
    with _seed_cache_lock:
        _seed_cache[name] = (key, data, as_of)
    return data, as_of


def _seed_body(name: str, variant: str, build) -> bytes:
    """Encoded JSON body of build(data, as_of) for a seed file, cached until the file changes."""
    key = _seed_stat_key(_seed_file(name))
    with _seed_cache_lock:
        hit = _seed_body_cache.get((name, variant))
    if key is not None and hit is not None and hit[0] == key:
        return hit[1]
    data, as_of = _load_seed(name)
    body = SafeJSONResponse(content=build(data or [], as_of)).body
    if key is not None:
        with _seed_cache_lock:
            _seed_body_cache[(name, variant)] = (key, body)
    return body


@app.get("/api/top-gainers")
def get_top_gainers():
    """Top post-mint gainers (Hall of Fame), computed live from the current records.

    Falls back to seeded_top_gainers.json only when no record qualifies yet; that response says so
    (`seeded: true`, `as_of` = the file's date) so the UI can label it."""
    try:
        price = monitor.refresh_bnb_price()   # rate-limited: at most one RPC lookup per BNB_PRICE_TTL_SEC
        snapshot, _ = _load_snapshot()
        live = snapshot.top_gainers(price)    # cached per content version and BNB price
    except Exception as e:
        print(f"[⚠️ Top Gainers] live computation failed: {e}", flush=True)
        live = []
    if live:
        return {"success": True, "count": len(live), "gainers": live, "seeded": False,
                "as_of": int(time.time()), "bnb_price_live": monitor.bnb_price_is_live()}
    try:
        data, as_of = _load_seed("seeded_top_gainers.json")
    except Exception as e:
        return {"success": False, "error": str(e), "gainers": [], "seeded": True, "as_of": None}
    data = data or []
    return {"success": True, "count": len(data), "gainers": data, "seeded": True, "as_of": as_of}


@app.get("/api/smart-hunters")
def get_smart_hunters():
    """Smart-wallet hunters and win rates. Not computed live yet: served from seeded_smart_hunters.json and
    labelled as a seed (`seeded: true`, `as_of`). `items` and the older `hunters` key carry the same list."""
    try:
        body = _seed_body("seeded_smart_hunters.json", "wrapped", lambda data, as_of: {
            "success": True, "count": len(data), "seeded": True, "as_of": as_of, "items": data, "hunters": data})
    except Exception as e:
        return {"success": False, "error": str(e), "hunters": [], "items": [], "seeded": True, "as_of": None}
    return Response(content=body, media_type="application/json")


@app.get("/api/smart-drops")
def get_smart_drops(shape: Optional[str] = Query(None)):
    """Historical smart-money drops. Not computed live yet: served from seeded_smart_drops.json, wrapped as
    {seeded: true, as_of, items}. `?shape=array` returns the old bare JSON array (compatibility path)."""
    try:
        if shape == "array":
            body = _seed_body("seeded_smart_drops.json", "array", lambda data, as_of: data)
        else:
            body = _seed_body("seeded_smart_drops.json", "wrapped", lambda data, as_of: {
                "success": True, "count": len(data), "seeded": True, "as_of": as_of, "items": data, "drops": data})
    except Exception as e:
        return SafeJSONResponse({"success": False, "error": str(e), "items": [], "drops": [], "seeded": True}, status_code=500)
    return Response(content=body, media_type="application/json", headers={"Cache-Control": "public, max-age=300"})


# ----------------------------------------------------------------------------------------- /api/projects
SOLD_OUT_PCT = 99.9


def derive_progress(p: dict):
    """Mint progress in percent: total_minted / max_supply when the cap is real (not the 1e20+ "uncapped"
    sentinel), else a stored `progress`, else None. The worker never wrote `progress` into the record, so
    `?min_progress=` used to match nothing."""
    try:
        ms = filters.corrected_max_supply(p)
        tm = p.get("total_minted")
        if tm is not None and 0.0 < ms < 1e20:
            return max(0.0, min(100.0, float(tm) / ms * 100.0))
    except (TypeError, ValueError):
        pass
    stored = p.get("progress")
    if isinstance(stored, (int, float)) and not isinstance(stored, bool) and math.isfinite(stored) and stored > 0:
        return float(stored)
    return None


def derive_status(p: dict, progress=None) -> str:
    """SOLD_OUT (the real cap is reached), TRADING (it trades on a DEX / Element), MINTING (progress below the
    cap), else TRACKING. An explicit non-default `status` stored on the record is kept."""
    stored = str(p.get("status") or "")
    if stored and stored.upper() != "TRACKING":
        return stored
    if progress is None:
        progress = derive_progress(p)
    if progress is not None and progress >= SOLD_OUT_PCT:
        return "SOLD_OUT"
    if is_secondary_market_asset(p):
        return "TRADING"
    if progress is not None and progress > 0:
        return "MINTING"
    return "TRACKING"


def with_derived_fields(p: dict) -> dict:
    """A copy of the record with `progress` and `status` filled in from its own data."""
    progress = derive_progress(p)
    out = _plain_copy(p)
    out["progress"] = progress
    out["status"] = derive_status(p, progress)
    return out


@app.get("/api/projects")
def get_projects(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    sniper_ready: Optional[bool] = Query(None),
    min_progress: Optional[float] = Query(None),
    sort_by: str = Query("block"),
    order: str = Query("desc")
):
    """Project list with search, status/sniper/progress filters, sorting and pagination.

    Bogus / pegged / synthetic assets are removed FIRST, so `total` and `count` describe the list that is
    actually returned. `status` and `progress` are derived from each record (see derive_status)."""
    snapshot, _ = _load_snapshot()
    n = len(snapshot.projects)
    q = search.lower().strip() if search else None

    # Positions (in snapshot order, newest block first) of the projects that match the search. A full contract address
    # is looked up directly: no scan over every record, and no derived fields for the records that do not match.
    exact_address = bool(q) and ADDRESS_RE.fullmatch(q) is not None
    if q:
        names, symbols, contracts, by_contract = snapshot.search_index()
        if exact_address:
            hits = set(by_contract.get(q, ()))
            hits.update(i for i, (a, b) in enumerate(zip(names, symbols)) if q in a or q in b)
            idxs = sorted(hits)
        else:
            idxs = [i for i in range(n) if q in names[i] or q in symbols[i] or q in contracts[i]]
        row_of = snapshot.project_row if exact_address else snapshot.project_rows().__getitem__
    else:
        idxs = list(range(n))
        row_of = snapshot.project_rows().__getitem__

    if status:
        st = status.lower().strip()
        idxs = [i for i in idxs if str(row_of(i)[2] or "").lower() == st]
    if sniper_ready is not None:
        idxs = [i for i in idxs if bool(row_of(i)[0].get("sniper_ready")) == sniper_ready]
    if min_progress is not None:
        idxs = [i for i in idxs if row_of(i)[1] is not None and row_of(i)[1] >= min_progress]

    reverse = order.lower() == "desc"
    if sort_by == "progress":
        known = sorted([i for i in idxs if row_of(i)[1] is not None], key=lambda i: row_of(i)[1], reverse=reverse)
        idxs = known + [i for i in idxs if row_of(i)[1] is None]          # unknown progress always last
    else:
        key_name = sort_by if sort_by in ("holders", "score") else "block"
        if exact_address:                       # a handful of matches: compute their keys directly
            fn = _PROJECT_SORT_KEYS[key_name]
            idxs.sort(key=lambda i: fn(snapshot.projects[i]), reverse=reverse)
        else:
            keys = snapshot.sort_keys(key_name)
            idxs.sort(key=keys.__getitem__, reverse=reverse)

    total = len(idxs)
    records = []
    for i in idxs[offset: offset + limit]:     # the copies with progress / status filled in (with_derived_fields) are made for the page only
        p, progress, derived_status = row_of(i)
        d = _plain_copy(p)
        d["progress"] = progress
        d["status"] = derived_status
        records.append(d)
    page = serve_records(records, slim=False)
    return {"success": True, "total": total, "count": len(page), "offset": offset, "limit": limit, "projects": page}


@app.get("/api/holders")
def get_holders(contract: str = Query(..., description="0x... NFT collection address")):
    """The real holder count of an NFT collection, counted on demand (the token card asks when it opens; see
    holders.py for the request budget). status: ok (holders), unsupported (not countable here), busy (every counting
    slot taken: ask again later) or error (the RPC did not answer; holders = the last good count, if any)."""
    c = (contract or "").lower().strip()
    if not ADDRESS_RE.fullmatch(c):
        raise HTTPException(status_code=400, detail="Valid 0x... contract address required in ?contract=")
    snapshot, _ = _load_snapshot()
    _, _, _, by_contract = snapshot.search_index()
    positions = by_contract.get(c)
    if not positions:
        raise HTTPException(status_code=404, detail="Unknown contract")
    minted = holders.countable_minted(snapshot.projects[positions[0]])
    result = {"status": "unsupported"} if minted is None else HOLDER_COUNTS.get(c, minted)
    headers = {"Cache-Control": "no-store" if result["status"] in ("busy", "error") else "public, max-age=30"}
    return JSONResponse(content={"success": True, "contract": c, **result}, headers=headers)


# Main route: /api/favorites. /favorites is an alias kept for older clients.
@app.get("/api/favorites")
@app.get("/favorites")
def get_favorites(wallet: str = Query(..., description="0x... BSC wallet address")):
    w = (wallet or "").lower().strip()
    if not ADDRESS_RE.fullmatch(w):
        raise HTTPException(
            status_code=400,
            detail="Valid 0x... BSC wallet address required in ?wallet= parameter"
        )
    record = db.get_favorites(w)
    return {
        "success": True,
        "wallet": w,
        "favorites": record.get("favorites", []),
        "updated_at": record.get("updated_at", 0)
    }


# Main route: /api/favorites. /favorites is an alias kept for older clients.
@app.post("/api/favorites")
@app.post("/favorites")
async def post_favorites(request: Request):
    try:
        incoming = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    if not isinstance(incoming, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")

    wallet = str(incoming.get("wallet") or "").lower().strip()
    if not ADDRESS_RE.fullmatch(wallet):
        raise HTTPException(status_code=400, detail="Valid 0x... BSC wallet address required")

    raw_favs = incoming.get("favorites", [])
    if not isinstance(raw_favs, list):
        raw_favs = []
    if len(raw_favs) > MAX_FAVORITES:
        raise HTTPException(status_code=413, detail=f"Too many favorites (max {MAX_FAVORITES})")
    clean_favs = [c.lower() for c in raw_favs if isinstance(c, str) and ADDRESS_RE.fullmatch(c)]
    clean_favs = list(dict.fromkeys(clean_favs))

    # Anyone can POST any wallet's address (a list is public data, not proven to belong to the caller), so a write
    # is limited per wallet as well as per IP, and the client's `timestamp` is ignored: it let a caller stamp a list
    # with any time. updated_at is the server's clock.
    now = time.time()
    wait = _favorites_write_wait(wallet, now)
    if wait:
        return SafeJSONResponse(status_code=429, headers={"Retry-After": str(wait)},
                                content={"success": False, "error": "rate_limited"})

    existing = db.get_favorites(wallet)
    if existing.get("favorites") == clean_favs:
        # nothing changed (the browser pushes after every pull): no database write
        return {"success": True, "wallet": wallet, "favorites": clean_favs, "updated_at": existing.get("updated_at", 0)}
    ts = int(now)
    db.save_favorites(wallet, clean_favs, ts)

    return {
        "success": True,
        "wallet": wallet,
        "favorites": clean_favs,
        "updated_at": ts
    }


# Main route: /api/sync. /sync is an alias kept for older clients.
@app.post("/api/sync", dependencies=[Depends(require_admin)])
@app.post("/sync", dependencies=[Depends(require_admin)])
async def post_sync(request: Request):
    try:
        incoming = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")

    if isinstance(incoming, list):
        current = monitor.load_history()
        merged_dict = {x["contract"].lower(): x for x in current if x.get("contract")}
        for item in incoming:
            c = (item.get("contract") or "").lower()
            if c:
                if c not in merged_dict:
                    merged_dict[c] = item
                else:
                    for k, v in item.items():
                        if v is not None and (k not in merged_dict[c] or merged_dict[c][k] is None or k == "user_balance"):
                            merged_dict[c][k] = v
        new_history = list(merged_dict.values())
        new_history.sort(key=lambda x: x.get("block", 0) or 0, reverse=True)
        monitor.save_history(new_history)
        return {"success": True, "count": len(new_history)}
    raise HTTPException(status_code=400, detail="Expected JSON array of projects")


def running_hosted(env=None) -> bool:
    """True on a hosting platform (Railway, Render): the frontend is on Vercel there, and the API must not serve files.
    Railway sets several RAILWAY_* variables (RAILWAY_ENVIRONMENT_NAME, RAILWAY_SERVICE_ID, ...), Render sets RENDER."""
    env = os.environ if env is None else env
    return bool(env.get("RENDER")) or any(k.startswith("RAILWAY_") and env.get(k) for k in env)


@app.get("/")
def root_handler(request: Request):
    """On the hosted API (Render or Railway), send browsers and crawlers to the Vercel frontend so page loads don't use the API host's bandwidth."""
    accept = request.headers.get("accept", "")
    host = request.headers.get("host", "")
    if running_hosted() or "onrender.com" in host or "railway.app" in host:
        if "application/json" in accept and "text/html" not in accept:
            return {"status": "ok", "service": "agent-id-backend", "frontend": "https://agent-id-monitor.vercel.app"}
        return RedirectResponse(url="https://agent-id-monitor.vercel.app", status_code=302)

    workspace_dir = os.path.dirname(os.path.abspath(__file__))
    index_path = os.path.join(workspace_dir, "index.html")
    if os.path.exists(index_path):
        # no-cache, like the assets next to it: without it a browser reuses an old copy of the page for hours
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})
    return {"status": "ok", "service": "agent-id-backend"}


# Local development only: serve the frontend files from this directory.
workspace_dir = os.path.dirname(os.path.abspath(__file__))

# The frontend files index.html asks for by relative URL (<script src="app.js">, fetch('seeded_smart_drops.json'), ...).
# "/" serves index.html here, so these must also answer at the root, the way Vercel serves them. An explicit list, not
# a mount of the whole directory: nothing else in the workspace (source, databases, history.json) is exposed by it.
LOCAL_FRONTEND_FILES = (
    "app.js", "style.css", "icon.svg", "og-preview.png", "thumbnail-square.png", "feed_snapshot.json",
    "seeded_smart_drops.json", "seeded_smart_hunters.json", "seeded_top_gainers.json",
)


def _local_frontend_route(filename: str):
    path = os.path.join(workspace_dir, filename)

    def serve():
        if not os.path.isfile(path):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        # no-cache: always revalidate, so edits show up on reload during development
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    serve.__name__ = "local_frontend_" + filename.replace(".", "_").replace("-", "_")
    return serve


# Never a mount of the whole workspace: one at /static (checked only for RENDER) served the source, history.json and
# smart_wallets.json from the Railway API to anyone who asked.
if not running_hosted() and os.path.exists(os.path.join(workspace_dir, "index.html")):
    # Lazy feature modules app.js imports by URL when there is no build (loadFeature in app.js).
    _features_dir = os.path.join(workspace_dir, "features")
    if os.path.isdir(_features_dir):
        app.mount("/features", StaticFiles(directory=_features_dir, html=False), name="features")
    for _name in LOCAL_FRONTEND_FILES:
        app.add_api_route("/" + _name, _local_frontend_route(_name), methods=["GET"], include_in_schema=False)


def start_api(port=8080):
    """Runs the API under uvicorn."""
    print(f"[🌐 FastAPI & Uvicorn API Server] Serving on http://0.0.0.0:{port}...", flush=True)
    if os.getenv("DB_COMPACT_CACHE", "1").strip().lower() not in ("0", "false", "no", "off"):
        db.enable_compact_cache()      # the API keeps every record in RAM: cold fields stay compressed (compact.py)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    start_api(port=port)

