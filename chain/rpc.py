"""BSC JSON-RPC access: a client that rotates between endpoints and batches calls, plus the small helpers every other module
uses to talk to the chain (function selectors, string decoding, text cleaning). Moved out of monitor.py unchanged; monitor.py
re-exports these names, so `monitor.BscRpcClient` and friends keep working."""

import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

try:
    import httpx
    HAS_HTTPX = True
except ImportError:
    HAS_HTTPX = False



def build_rpc_endpoints(public: List[str], env: Optional[Dict[str, str]] = None) -> List[str]:
    """Public endpoints, with the keyed provider from BSC_RPC_URL (.env.worker) placed first when set.

    The value is used only if it is one https URL with no whitespace. Anything else is ignored, so a
    half-pasted line cannot break the worker. The URL is never logged: the endpoint list is never printed.
    """
    env = os.environ if env is None else env
    keyed = (env.get("BSC_RPC_URL") or "").strip()
    endpoints: List[str] = []
    if keyed.startswith("https://") and not any(ch.isspace() for ch in keyed):
        endpoints.append(keyed)
    for url in public:
        if url not in endpoints:
            endpoints.append(url)
    return endpoints


class RpcTrafficStats:
    """Counts RPC traffic per (loop, method) and prints a summary every RPC_STATS_LOG_SEC (default 600; 0 = off).

    Outbound traffic is what a cloud host bills, and it is mostly request overhead: every HTTP request carries headers,
    TLS and TCP framing on top of its JSON body. So each attempt, failed ones included, counts its body plus
    HEADER_OVERHEAD. "loop" is the worker thread's name (pool threads lose their _N suffix)."""

    HEADER_OVERHEAD = 300   # request line + headers + TLS/TCP framing of one small POST, roughly

    def __init__(self, interval: Optional[float] = None):
        if interval is None:
            try:
                interval = float(os.environ.get("RPC_STATS_LOG_SEC", "600"))
            except ValueError:
                interval = 600.0
        self.interval = interval
        self._lock = threading.Lock()
        self._rows: Dict[Tuple[str, str], List[int]] = {}   # (loop, method) -> [http requests, calls, failed, sent, received]
        self._since = time.time()
        self._reporter: Optional[threading.Thread] = None

    @staticmethod
    def _loop_name() -> str:
        return re.sub(r"_\d+$", "", threading.current_thread().name)

    def record(self, method: str, calls: int, sent: int, received: int, ok: bool) -> None:
        if self.interval <= 0:
            return
        key = (self._loop_name(), method)
        with self._lock:
            row = self._rows.setdefault(key, [0, 0, 0, 0, 0])
            row[0] += 1
            row[1] += calls
            row[2] += 0 if ok else 1
            row[3] += sent + self.HEADER_OVERHEAD
            row[4] += received
            if self._reporter is None:
                self._reporter = threading.Thread(target=self._report_loop, name="RpcStats", daemon=True)
                self._reporter.start()

    def snapshot(self, reset: bool = False) -> Tuple[float, Dict[Tuple[str, str], List[int]]]:
        with self._lock:
            secs = max(time.time() - self._since, 1e-6)
            rows = {k: list(v) for k, v in self._rows.items()}
            if reset:
                self._rows.clear()
                self._since = time.time()
        return secs, rows

    def format(self, secs: float, rows: Dict[Tuple[str, str], List[int]], top: int = 15) -> str:
        sent = sum(r[3] for r in rows.values())
        per_day = 86400.0 / secs
        lines = [f"[📊 RPC traffic] last {secs / 60:.0f} min: {sum(r[0] for r in rows.values())} HTTP requests, "
                 f"~{sent / 1e6:.1f} MB sent (~{sent * per_day / 1e9:.2f} GB/day)"]
        by_loop: Dict[str, int] = {}
        for (loop, _), r in rows.items():
            by_loop[loop] = by_loop.get(loop, 0) + r[3]
        lines.append("    by loop: " + ", ".join(f"{loop} {b * per_day / 1e9:.2f}"
                                                for loop, b in sorted(by_loop.items(), key=lambda kv: -kv[1])) + " GB/day")
        for (loop, method), r in sorted(rows.items(), key=lambda kv: -kv[1][3])[:top]:
            lines.append(f"    {r[3] * per_day / 1e9:5.2f} GB/day sent  {r[0] / secs:6.2f} req/s  {r[1] / secs:6.2f} calls/s"
                         f"  {r[2]:5d} failed  {r[4] * per_day / 1e9:6.2f} GB/day recv  {loop} {method}")
        return "\n".join(lines)

    def _report_loop(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                secs, rows = self.snapshot(reset=True)
                if rows:
                    print(self.format(secs, rows), flush=True)
            except Exception as exc:   # a reporting bug must never take the RPC client down
                print(f"[📊 RPC traffic] report failed: {exc}", flush=True)


RPC_STATS = RpcTrafficStats()


class BscRpcClient:
    def __init__(self, endpoints: List[str]):
        self.endpoints = endpoints
        self.current_idx = 0
        self._http_client = None
        if HAS_HTTPX:
            try:
                self._http_client = httpx.Client(
                    timeout=5.0,
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20)
                )
            except Exception:
                self._http_client = None

    def call(self, method: str, params: list) -> Any:
        payload_dict = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}

        sent = len(json.dumps(payload_dict))
        for _ in range(len(self.endpoints)):
            rpc_url = self.endpoints[self.current_idx]
            ok, received = False, 0
            try:
                if self._http_client is not None:
                    resp = self._http_client.post(rpc_url, json=payload_dict, headers=headers)
                    received = getattr(resp, "num_bytes_downloaded", 0) or 0
                    data = resp.json()
                else:
                    payload = json.dumps(payload_dict).encode("utf-8")
                    req = urllib.request.Request(rpc_url, data=payload, headers=headers)
                    with urllib.request.urlopen(req, timeout=4) as resp:
                        raw = resp.read()
                        received = len(raw)
                        data = json.loads(raw.decode("utf-8"))
                ok = True

                if "error" in data:
                    err = data["error"]
                    err_msg = str(err).lower()
                    # Normal EVM reverts (e.g. function doesn't exist on contract)
                    if "revert" in err_msg or "execution reverted" in err_msg:
                        return None
                    raise RuntimeError(data["error"])
                return data.get("result")
            except Exception:
                ok = False
                self.current_idx = (self.current_idx + 1) % len(self.endpoints)
                continue
            finally:
                RPC_STATS.record(method, 1, sent, received, ok)
        return None

    def call_with_revert(self, method: str, params: list) -> Tuple[Optional[bool], Any]:
        """Like call(), but tells a revert apart from "no endpoint answered":
        (True, result) on success, (False, {"message": ..., "data": ...}) on a revert, (None, None) if every
        endpoint failed. Used to read why a simulated mint is refused (an Error(string) or a custom error)."""
        payload_dict = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        sent = len(json.dumps(payload_dict))
        for _ in range(len(self.endpoints)):
            rpc_url = self.endpoints[self.current_idx]
            ok, received = False, 0
            try:
                if self._http_client is not None:
                    resp = self._http_client.post(rpc_url, json=payload_dict, headers=headers)
                    received = getattr(resp, "num_bytes_downloaded", 0) or 0
                    data = resp.json()
                else:
                    req = urllib.request.Request(rpc_url, data=json.dumps(payload_dict).encode("utf-8"), headers=headers)
                    with urllib.request.urlopen(req, timeout=4) as resp:
                        raw = resp.read()
                        received = len(raw)
                        data = json.loads(raw.decode("utf-8"))
                ok = True
                if "error" in data:
                    err = data["error"] if isinstance(data["error"], dict) else {"message": str(data["error"])}
                    msg = str(err.get("message") or "")
                    if "revert" in msg.lower():
                        return False, {"message": msg, "data": err.get("data")}
                    raise RuntimeError(msg)
                return True, data.get("result")
            except Exception:
                ok = False
                self.current_idx = (self.current_idx + 1) % len(self.endpoints)
            finally:
                RPC_STATS.record(method, 1, sent, received, ok)
        return None, None

    def get_block_number(self) -> Optional[int]:
        res = self.call("eth_blockNumber", [])
        if res:
            try:
                return int(res, 16)
            except Exception:
                return None
        return None

    def get_block(self, block_num: int, full_tx: bool = True) -> Dict[str, Any]:
        return self.call("eth_getBlockByNumber", [hex(block_num), full_tx]) or {}

    def get_code(self, address: str) -> str:
        return (self.call("eth_getCode", [address, "latest"]) or "").lower()

    def get_receipt(self, tx_hash: str) -> Optional[Dict[str, Any]]:
        return self.call("eth_getTransactionReceipt", [tx_hash])

    def get_balance(self, address: str) -> int:
        res = self.call("eth_getBalance", [address, "latest"])
        return int(res, 16) if res else 0

    def get_tx_count(self, address: str) -> int:
        res = self.call("eth_getTransactionCount", [address, "latest"])
        return int(res, 16) if res else 0

    def get_logs(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.call("eth_getLogs", [params]) or []

    def get_logs_strict(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Like get_logs, but raises when no endpoint answered. get_logs returns [] in that case, which a
        caller cannot tell apart from "no logs" (several public endpoints reject eth_getLogs outright)."""
        res = self.call("eth_getLogs", [params])
        if res is None:
            raise RuntimeError("eth_getLogs failed on every RPC endpoint")
        return res

    def get_storage_at(self, address: str, position: str) -> Optional[str]:
        return self.call("eth_getStorageAt", [address, position, "latest"])

    def call_contract(self, to: str, data: str) -> Optional[str]:
        try:
            res = self.call("eth_call", [{"to": to, "data": data}, "latest"])
            return res if res and res != "0x" else None
        except Exception:
            return None

    # JSON-RPC requests sent in one HTTP request by call_batch. Public endpoints differ in how many they accept:
    # publicnode takes 100, but the bnbchain / defibit / ninicoin dataseeds answer every item of a batch of 40+ with
    # a rate-limit error (tested 2026-12-03: 30 accepted everywhere). A refused batch is uploaded again to the next
    # endpoint and, once all refuse, batching is off for BATCH_RETRY_AFTER_SEC, so every call goes out on its own:
    # on the worker that was most of its outbound traffic. Keep this at what every endpoint accepts.
    BATCH_CHUNK = 30
    BATCH_RETRY_AFTER_SEC = 60.0
    _batch_off_until = 0.0

    def _post_batch(self, part: List[Tuple[str, list]]) -> Optional[List[Any]]:
        """One JSON-RPC batch request. Returns the results in the order of `part` (None for an item that errored or
        reverted), or None when no endpoint answered with a usable batch. A batch where every item came back
        empty is treated as a refusal, not as an answer, so the caller re-asks one by one."""
        if self._http_client is None or time.time() < self._batch_off_until:
            return None
        payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(part)]
        headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        sent = len(json.dumps(payload))
        methods = sorted({m for m, _ in part})
        label = "batch:" + "+".join(methods)
        for _ in range(len(self.endpoints)):
            rpc_url = self.endpoints[self.current_idx]
            ok, received = False, 0
            try:
                resp = self._http_client.post(rpc_url, json=payload, headers=headers)
                received = getattr(resp, "num_bytes_downloaded", 0) or 0
                if getattr(resp, "status_code", 200) != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                data = resp.json()
                if not isinstance(data, list):
                    raise RuntimeError("endpoint does not accept batches")
                by_id = {d.get("id"): d for d in data if isinstance(d, dict)}
                results = []
                for i in range(len(part)):
                    d = by_id.get(i)
                    results.append(None if d is None or "error" in d else d.get("result"))
                if len(part) > 1 and all(r is None for r in results):
                    raise RuntimeError("batch answered with nothing")
                ok = True
                return results
            except Exception:
                ok = False
                self.current_idx = (self.current_idx + 1) % len(self.endpoints)
            finally:
                RPC_STATS.record(label, len(part), sent, received, ok)
        self._batch_off_until = time.time() + self.BATCH_RETRY_AFTER_SEC
        return None

    def call_batch(self, calls: List[Tuple[str, list]], chunk: Optional[int] = None) -> List[Any]:
        """Runs many (method, params) calls with one HTTP request per `chunk` of them. Returns one result per call,
        in order, with None where a call errored or reverted (the same as call()). If batches are not supported, the
        calls go out one by one through call(), so the answers are the same either way."""
        n = len(calls)
        out: List[Any] = [None] * n
        size = max(1, chunk or self.BATCH_CHUNK)
        for start in range(0, n, size):
            part = calls[start:start + size]
            res = self._post_batch(part)
            if res is None:
                res = [self.call(m, p) for m, p in part]
            out[start:start + len(part)] = res
        return out


def keccak_selector(func_sig: str) -> str:
    common = {
        "name()": "0x06fdde03",
        "symbol()": "0x95d89b41",
        "decimals()": "0x313ce567",
        "totalSupply()": "0x18160ddd",
        "freeAvailable(address)": "0x9a5f5d31",
        "mint()": "0x1249c58b",
        "mint(uint8)": "0x6ecd2306",
        "quoteBNB(uint8)": "0x41aa70ca",
        "price()": "0xa035b1fe",
        "status()": "0x9508933b",
        "token()": "0xfc0c546a",
        "ownerOf(uint256)": "0x6352211e",
        "tokenURI(uint256)": "0xc87b56dd",
        "supportsInterface(bytes4)": "0x01ffc9a7",
        "paused()": "0x5c975abb",
        "MAX_SUPPLY()": "0x32cb6b0c",
        "totalMinted()": "0xa2309ff8",
        "agentKeyOf(address)": "0x1f1b9756"
    }
    if func_sig in common:
        return common[func_sig]
    try:
        from Crypto.Hash import keccak
        k = keccak.new(digest_bits=256)
        k.update(func_sig.encode("utf-8"))
        return "0x" + k.hexdigest()[:8]
    except ImportError:
        return ""


def decode_string(hex_res: str) -> str:
    try:
        raw = bytes.fromhex(hex_res[2:])
        if len(raw) < 64:
            return raw.decode("utf-8", errors="ignore").strip("\x00")
        offset = int.from_bytes(raw[0:32], "big")
        length = int.from_bytes(raw[offset:offset+32], "big")
        str_bytes = raw[offset+32:offset+32+length]
        return str_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return ""


_UNSAFE_TEXT_RE = re.compile(r"[<>`\x00-\x1f\x7f]")


def clean_chain_text(text: str, max_len: int = 80) -> str:
    """A token name / symbol read from a contract, made safe to display: whoever deploys a contract chooses its
    name(), so markup characters (< > `) and control characters are dropped and the length is capped. The page
    escapes these too; this keeps them out of the database and every client in the first place."""
    return _UNSAFE_TEXT_RE.sub("", text or "").strip()[:max_len]


# Default BSC RPC Endpoints (with fallback)
PUBLIC_RPC_ENDPOINTS = [
    "https://bsc-rpc.publicnode.com",
    "https://bsc-dataseed.bnbchain.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
    "https://bsc.publicnode.com"
]


# eth_getLogs for the agent-ID mint counter: publicnode serves wide block ranges.
PUBLIC_LOG_RPC_ENDPOINTS = [
    "https://bsc-rpc.publicnode.com",
    "https://bsc.publicnode.com"
]


RPC_ENDPOINTS = build_rpc_endpoints(PUBLIC_RPC_ENDPOINTS)


LOG_RPC_ENDPOINTS = build_rpc_endpoints(PUBLIC_LOG_RPC_ENDPOINTS)
