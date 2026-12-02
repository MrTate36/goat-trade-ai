"""Live broker adapters.

* Alpaca  - US stocks/ETFs/crypto (paper + live endpoints). Bracket orders supported.
* OANDA   - FX and metals (practice + live). Stop-loss / take-profit on fill.
* Coinbase / Kraken / Interactive Brokers - declared but not yet implemented:
  they refuse to trade rather than pretend. Implement `submit/get_order/...`
  following the Alpaca adapter as a template.

All adapters use client order IDs so a retried submission can never create a
duplicate order at the broker.
"""
from __future__ import annotations

import httpx

from .base import BrokerAccount, BrokerError, BrokerUnavailable, OrderRequest, OrderStatus

ALPACA_STATUS = {"new": "submitted", "accepted": "submitted", "pending_new": "submitted", "partially_filled": "partially_filled",
                 "filled": "filled", "canceled": "canceled", "expired": "canceled", "rejected": "rejected",
                 "done_for_day": "canceled", "replaced": "canceled"}


def _wrap(fn):
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except httpx.HTTPStatusError as e:
            if e.response.status_code >= 500 or e.response.status_code == 429:
                raise BrokerUnavailable(f"{e.response.status_code}: {e.response.text[:200]}") from e
            raise BrokerError(f"{e.response.status_code}: {e.response.text[:300]}") from e
        except httpx.HTTPError as e:
            raise BrokerUnavailable(str(e)) from e
    return inner


class AlpacaBroker:
    """Alpaca Trading API v2 (paper + live).

    Venue rules this adapter enforces:
    * US stocks/ETFs: bracket orders (entry + take-profit + stop) require WHOLE shares,
      so sizing for this venue uses a 1-share lot step.
    * Crypto: bracket orders are not available, so the entry is a plain GTC order and
      the engine watches the approved stop/targets and sends closing orders itself.
    """

    name = "alpaca"
    supported_markets = {"stock", "etf", "crypto"}
    supports_brackets = True

    def __init__(self, key_id: str, secret: str, paper: bool = True, transport: httpx.BaseTransport | None = None) -> None:
        self.paper = paper
        self.base = "https://paper-api.alpaca.markets" if paper else "https://api.alpaca.markets"
        self.c = httpx.Client(timeout=10.0, transport=transport,
                              headers={"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret})

    # ---- venue capabilities
    def brackets_for(self, asset_class: str) -> bool:
        return asset_class in ("stock", "etf")

    def lot_step(self, asset_class: str, default: float) -> float:
        return 1.0 if asset_class in ("stock", "etf") else default

    @staticmethod
    def _px(v: float) -> str:
        return f"{v:.2f}" if v >= 1 else f"{v:.4f}"

    @staticmethod
    def _qty(v: float) -> str:
        return f"{v:.9f}".rstrip("0").rstrip(".")

    @_wrap
    def account(self) -> BrokerAccount:
        r = self.c.get(f"{self.base}/v2/account")
        r.raise_for_status()
        a = r.json()
        return BrokerAccount(float(a["equity"]), float(a["cash"]), float(a["buying_power"]), a.get("currency", "USD"))

    @staticmethod
    def _status(o: dict) -> OrderStatus:
        return OrderStatus(o["client_order_id"], o["id"], ALPACA_STATUS.get(o["status"], "submitted"),
                           float(o.get("filled_qty") or 0), float(o["filled_avg_price"]) if o.get("filled_avg_price") else None, 0.0, o)

    @_wrap
    def submit(self, req: OrderRequest) -> OrderStatus:
        crypto = "/" in req.symbol
        body: dict = {"symbol": req.symbol, "qty": self._qty(req.quantity), "side": req.side, "type": req.order_type,
                      "time_in_force": "gtc" if crypto else req.time_in_force, "client_order_id": req.client_order_id}
        if req.limit_price:
            body["limit_price"] = self._px(req.limit_price)
        if req.stop_price:
            body["stop_price"] = self._px(req.stop_price)
        if not crypto:
            if req.stop_loss and req.take_profit:
                body["order_class"] = "bracket"
                body["stop_loss"] = {"stop_price": self._px(req.stop_loss)}
                body["take_profit"] = {"limit_price": self._px(req.take_profit)}
            elif req.stop_loss:
                body["order_class"] = "oto"
                body["stop_loss"] = {"stop_price": self._px(req.stop_loss)}
        r = self.c.post(f"{self.base}/v2/orders", json=body)
        if r.status_code == 422 and "client_order_id" in r.text:
            # Duplicate client id -> the order already exists; return its state instead of resubmitting.
            existing = self.get_order(req.client_order_id)
            if existing:
                return existing
        r.raise_for_status()
        return self._status(r.json())

    @_wrap
    def get_order(self, client_order_id: str) -> OrderStatus | None:
        r = self.c.get(f"{self.base}/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return self._status(r.json())

    @_wrap
    def get_order_nested(self, client_order_id: str) -> dict | None:
        """Raw order incl. bracket `legs` (take-profit limit + stop) for position syncing."""
        st = self.get_order(client_order_id)
        if st is None or not st.broker_order_id:
            return None
        r = self.c.get(f"{self.base}/v2/orders/{st.broker_order_id}", params={"nested": "true"})
        r.raise_for_status()
        return r.json()

    @_wrap
    def cancel(self, client_order_id: str) -> None:
        o = self.get_order(client_order_id)
        if o and o.broker_order_id:
            self.c.delete(f"{self.base}/v2/orders/{o.broker_order_id}").raise_for_status()

    @_wrap
    def cancel_by_id(self, broker_order_id: str) -> None:
        r = self.c.delete(f"{self.base}/v2/orders/{broker_order_id}")
        if r.status_code not in (204, 404, 422):  # 422 = already filled/canceled
            r.raise_for_status()

    @_wrap
    def positions(self) -> list[dict]:
        r = self.c.get(f"{self.base}/v2/positions")
        r.raise_for_status()
        out = []
        for p in r.json():
            sym = p["symbol"]
            if p.get("asset_class") == "crypto" and "/" not in sym and sym.endswith("USD"):
                sym = sym[:-3] + "/USD"
            out.append({"symbol": sym, "qty": abs(float(p["qty"])), "avg_entry": float(p["avg_entry_price"]),
                        "mark": float(p["current_price"]), "side": p["side"]})
        return out


class OandaBroker:
    name = "oanda"
    supported_markets = {"forex", "commodity"}
    supports_brackets = True

    def __init__(self, token: str, account_id: str, practice: bool = True) -> None:
        self.base = ("https://api-fxpractice.oanda.com" if practice else "https://api-fxtrade.oanda.com") + f"/v3/accounts/{account_id}"
        self.c = httpx.Client(timeout=10.0, headers={"Authorization": f"Bearer {token}"})

    @_wrap
    def account(self) -> BrokerAccount:
        r = self.c.get(f"{self.base}/summary")
        r.raise_for_status()
        a = r.json()["account"]
        return BrokerAccount(float(a["NAV"]), float(a["balance"]), float(a["marginAvailable"]), a.get("currency", "USD"))

    @_wrap
    def submit(self, req: OrderRequest) -> OrderStatus:
        units = req.quantity if req.side == "buy" else -req.quantity
        order: dict = {"type": "MARKET" if req.order_type == "market" else "LIMIT", "instrument": req.symbol.replace("/", "_"),
                       "units": str(int(units)), "timeInForce": "FOK" if req.order_type == "market" else "GTC",
                       "clientExtensions": {"id": req.client_order_id}}
        if req.limit_price:
            order["price"] = f"{req.limit_price:.5f}"
        if req.stop_loss:
            order["stopLossOnFill"] = {"price": f"{req.stop_loss:.5f}"}
        if req.take_profit:
            order["takeProfitOnFill"] = {"price": f"{req.take_profit:.5f}"}
        r = self.c.post(f"{self.base}/orders", json={"order": order})
        r.raise_for_status()
        d = r.json()
        if "orderFillTransaction" in d:
            f = d["orderFillTransaction"]
            return OrderStatus(req.client_order_id, f.get("orderID"), "filled", abs(float(f["units"])), float(f["price"]), 0.0, d)
        if "orderCancelTransaction" in d:
            return OrderStatus(req.client_order_id, None, "rejected", raw=d)
        return OrderStatus(req.client_order_id, d.get("orderCreateTransaction", {}).get("id"), "submitted", raw=d)

    @_wrap
    def get_order(self, client_order_id: str) -> OrderStatus | None:
        r = self.c.get(f"{self.base}/orders/@{client_order_id}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        o = r.json()["order"]
        st = {"FILLED": "filled", "CANCELLED": "canceled", "PENDING": "submitted"}.get(o["state"], "submitted")
        return OrderStatus(client_order_id, o["id"], st, raw=o)

    @_wrap
    def cancel(self, client_order_id: str) -> None:
        self.c.put(f"{self.base}/orders/@{client_order_id}/cancel").raise_for_status()

    @_wrap
    def positions(self) -> list[dict]:
        r = self.c.get(f"{self.base}/openPositions")
        r.raise_for_status()
        out = []
        for p in r.json().get("positions", []):
            for side in ("long", "short"):
                u = float(p[side]["units"])
                if u:
                    out.append({"symbol": p["instrument"].replace("_", "/"), "qty": abs(u), "avg_entry": float(p[side]["averagePrice"]),
                                "mark": None, "side": side})
        return out


def brackets_for(broker, asset_class: str) -> bool:
    fn = getattr(broker, "brackets_for", None)
    return fn(asset_class) if fn else bool(getattr(broker, "supports_brackets", False))


def lot_step_for(broker, asset_class: str, default: float) -> float:
    fn = getattr(broker, "lot_step", None)
    return fn(asset_class, default) if fn else default


class NotImplementedBroker:
    """Placeholder that refuses to trade - never silently pretends to execute."""

    supports_brackets = False

    def __init__(self, name: str, markets: set[str]) -> None:
        self.name = name
        self.supported_markets = markets

    def _no(self, *a, **k):
        raise BrokerError(f"{self.name} adapter is not implemented yet - trading disabled for this broker")

    account = submit = get_order = cancel = positions = _no


BROKERS = {
    "alpaca": {"markets": AlpacaBroker.supported_markets, "fields": ["key_id", "secret"], "implemented": True},
    "oanda": {"markets": OandaBroker.supported_markets, "fields": ["key_id(token)", "secret(account_id)"], "implemented": True},
    "coinbase": {"markets": {"crypto"}, "fields": ["key_id", "secret"], "implemented": False},
    "kraken": {"markets": {"crypto"}, "fields": ["key_id", "secret"], "implemented": False},
    "ibkr": {"markets": {"stock", "etf", "forex", "futures", "options", "commodity"}, "fields": ["gateway_url", "account_id"], "implemented": False},
}


# Test hook: an httpx transport that stands in for Alpaca's servers.
ALPACA_TRANSPORT: httpx.BaseTransport | None = None


def build_live_broker(broker: str, key_id: str, secret: str, environment: str):
    paper = environment != "live"
    if broker == "alpaca":
        return AlpacaBroker(key_id, secret, paper=paper, transport=ALPACA_TRANSPORT)
    if broker == "oanda":
        return OandaBroker(key_id, secret, practice=paper)
    if broker in BROKERS:
        return NotImplementedBroker(broker, BROKERS[broker]["markets"])
    raise BrokerError(f"Unknown broker {broker}")
