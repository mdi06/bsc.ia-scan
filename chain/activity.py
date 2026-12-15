"""Which contracts may have changed lately, worked out from the blocks the worker already downloads.

The fast sweeper used to re-read the minted count of every live drop every 15 s whether anything had happened or not,
and that polling was about 75% of the worker's outbound traffic, which is the part the cloud host bills. A drop's
count only moves when something happens on chain, so the sweeper now re-reads the drops that were the `to` of a
transaction in the blocks the discovery loop reads (a direct mint, an owner raising the cap). The blocks are downloaded
anyway, so this costs nothing to send.

Not used: eth_getLogs for every mint log (Transfer from the zero address) on the chain, which would also catch mints
made through another contract. Every public endpoint the worker uses refuses a log query without an address list
(publicnode: "Please specify an address", the bnbchain dataseeds: "limit exceeded"), and listing every live drop in
each query would send more than the polling it replaces. The sweeper covers those mints another way (see
worker._sweep_targets)."""

import threading
from typing import Any, Iterable, Optional, Set


class ChainActivity:
    """Contracts touched by transactions since the sweeper last asked.

    note_block() is called by the discovery loop for every block it reads; take() by the sweeper. If the sweeper stops
    asking, the pending set is capped: past `max_pending` addresses it is dropped and take() answers None, which means
    "too much to track, sweep everything once"."""

    def __init__(self, max_pending: int = 100_000):
        self.max_pending = max_pending
        self._lock = threading.Lock()
        self._touched: Set[str] = set()
        self._overflow = False

    def note_block(self, num: int, txs: Iterable[Any]) -> None:
        with self._lock:
            if self._overflow:
                return
            for tx in txs or ():
                to = tx.get("to") if isinstance(tx, dict) else None
                if to:
                    self._touched.add(str(to).lower())
            if len(self._touched) > self.max_pending:
                self._touched = set()
                self._overflow = True

    def take(self) -> Optional[Set[str]]:
        """The contracts touched since the last call (lowercase), or None if too many piled up to track."""
        with self._lock:
            touched, overflow = self._touched, self._overflow
            self._touched, self._overflow = set(), False
        return None if overflow else touched
