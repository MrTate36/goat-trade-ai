"""Broker adapter contract.

Adapters only expose trading-related operations. There is deliberately **no**
withdrawal / transfer method anywhere in the codebase, and API keys should be
created with trade-only permissions (see docs/SECURITY.md).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class BrokerError(Exception):
    """Definitive rejection from the broker (order not accepted)."""


class BrokerUnavailable(Exception):
    """Network/timeout/5xx - the order state is UNKNOWN and must be reconciled."""


@dataclass
class OrderRequest:
    client_order_id: str
    symbol: str
    side: str  # buy | sell
    quantity: float
    order_type: str  # market | limit | stop
    limit_price: float | None = None
    stop_price: float | None = None
    # Bracket legs (only those included in the approved terms)
    stop_loss: float | None = None
    take_profit: float | None = None
    time_in_force: str = "gtc"


@dataclass
class OrderStatus:
    client_order_id: str
    broker_order_id: str | None
    status: str  # submitted | partially_filled | filled | canceled | rejected
    filled_qty: float = 0.0
    avg_fill_price: float | None = None
    fees: float = 0.0
    raw: dict = field(default_factory=dict)


@dataclass
class BrokerAccount:
    equity: float
    cash: float
    buying_power: float
    currency: str = "USD"


class Broker(Protocol):
    name: str
    supported_markets: set[str]
    supports_brackets: bool

    def account(self) -> BrokerAccount: ...

    def submit(self, req: OrderRequest) -> OrderStatus: ...

    def get_order(self, client_order_id: str) -> OrderStatus | None: ...

    def cancel(self, client_order_id: str) -> None: ...

    def positions(self) -> list[dict]: ...
