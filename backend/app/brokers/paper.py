"""Paper-trading broker: fills orders against the configured market-data feed.

Fills pay the quoted spread plus configurable slippage and commission. Test
hooks allow injecting partial fills, rejections and network failures so the
execution engine's failure handling can be exercised deterministically.
"""
from __future__ import annotations

import threading
from dataclasses import replace

from ..marketdata.base import CATALOG, DataUnavailable
from .base import BrokerAccount, BrokerError, BrokerUnavailable, OrderRequest, OrderStatus


class PaperBroker:
    name = "paper"
    supported_markets = {"stock", "etf", "crypto", "forex", "commodity", "futures"}
    supports_brackets = False  # protective legs are managed by the position manager

    def __init__(self, provider_getter, slippage_bps: float = 2.0) -> None:
        self._provider = provider_getter
        self.slippage_bps = slippage_bps
        self._orders: dict[str, OrderStatus] = {}
        self._reqs: dict[str, OrderRequest] = {}
        self._lock = threading.Lock()
        # ---- failure-injection hooks (tests / chaos drills)
        self.partial_fill_ratio: float | None = None  # e.g. 0.4 -> first fill only 40%
        self.fail_next: str | None = None  # "network_before" | "network_after" | "reject"

    def account(self) -> BrokerAccount:  # paper cash lives in the DB (PaperAccount)
        raise NotImplementedError

    def _fill_price(self, req: OrderRequest) -> float:
        q = self._provider().get_quote(req.symbol)
        slip = self.slippage_bps / 10_000
        return q.ask * (1 + slip) if req.side == "buy" else q.bid * (1 - slip)

    def submit(self, req: OrderRequest) -> OrderStatus:
        with self._lock:
            if req.client_order_id in self._orders:  # idempotent like real brokers
                return self._orders[req.client_order_id]
            mode, self.fail_next = self.fail_next, None
            if mode == "network_before":
                raise BrokerUnavailable("simulated timeout before order reached broker")
            if mode == "reject":
                raise BrokerError("simulated broker rejection: insufficient permissions")
            if req.symbol not in CATALOG:
                raise BrokerError(f"unknown symbol {req.symbol}")
            try:
                px = self._fill_price(req)
            except DataUnavailable as e:
                raise BrokerUnavailable(str(e)) from e
            if req.order_type == "limit" and req.limit_price is not None:
                marketable = px <= req.limit_price if req.side == "buy" else px >= req.limit_price
                if not marketable:
                    st = OrderStatus(req.client_order_id, f"paper-{req.client_order_id}", "submitted")
                    self._orders[req.client_order_id], self._reqs[req.client_order_id] = st, req
                    return st
                px = min(px, req.limit_price) if req.side == "buy" else max(px, req.limit_price)
            ratio = self.partial_fill_ratio or 1.0
            self.partial_fill_ratio = None
            qty = req.quantity * ratio
            inst = CATALOG[req.symbol]
            fees = qty * px * inst.fee_bps / 10_000
            status = "filled" if ratio >= 1.0 else "partially_filled"
            st = OrderStatus(req.client_order_id, f"paper-{req.client_order_id}", status, qty, px, fees)
            self._orders[req.client_order_id], self._reqs[req.client_order_id] = st, req
            if mode == "network_after":
                raise BrokerUnavailable("simulated timeout after order was accepted")
            return st

    def process(self) -> list[OrderStatus]:
        """Advance working orders (partial remainders, resting limits). Returns changed orders."""
        changed = []
        with self._lock:
            for cid, st in list(self._orders.items()):
                if st.status not in ("submitted", "partially_filled"):
                    continue
                req = self._reqs[cid]
                try:
                    px = self._fill_price(req)
                except DataUnavailable:
                    continue
                if req.order_type == "limit" and req.limit_price is not None:
                    if (req.side == "buy" and px > req.limit_price) or (req.side == "sell" and px < req.limit_price):
                        continue
                    px = min(px, req.limit_price) if req.side == "buy" else max(px, req.limit_price)
                remaining = req.quantity - st.filled_qty
                fees = remaining * px * CATALOG[req.symbol].fee_bps / 10_000
                avg = ((st.avg_fill_price or 0) * st.filled_qty + px * remaining) / req.quantity
                new = replace(st, status="filled", filled_qty=req.quantity, avg_fill_price=avg, fees=st.fees + fees)
                self._orders[cid] = new
                changed.append(new)
        return changed

    def get_order(self, client_order_id: str) -> OrderStatus | None:
        return self._orders.get(client_order_id)

    def cancel(self, client_order_id: str) -> None:
        with self._lock:
            st = self._orders.get(client_order_id)
            if st and st.status in ("submitted", "partially_filled"):
                self._orders[client_order_id] = replace(st, status="canceled")

    def positions(self) -> list[dict]:
        return []


_paper: PaperBroker | None = None


def get_paper_broker() -> PaperBroker:
    global _paper
    if _paper is None:
        from ..marketdata.real import get_provider

        _paper = PaperBroker(get_provider)
    return _paper


def reset_paper_broker() -> None:
    global _paper
    _paper = None
