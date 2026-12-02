"""In-memory stand-in for Alpaca's Trading + Market Data REST APIs (used via httpx.MockTransport).

It models the venue rules the adapter must respect, so tests fail if we send something Alpaca refuses:
* stock bracket orders need whole-share quantities
* crypto orders cannot carry an order_class (no brackets)
* client_order_id must be unique (422)
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import httpx


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FakeAlpaca:
    def __init__(self) -> None:
        self.prices = {"AAPL": 200.0, "SPY": 600.0, "BTC/USD": 100_000.0, "ETH/USD": 3_500.0}
        self.cash = 100_000.0
        self.orders: dict[str, dict] = {}  # id -> order
        self.fill_instantly = True
        self.posted: list[dict] = []  # raw request bodies, for assertions
        self.down = False

    # ------------------------------------------------------------ helpers
    def by_cid(self, cid: str) -> dict | None:
        return next((o for o in self.orders.values() if o["client_order_id"] == cid), None)

    def _new_order(self, body: dict, *, parent_cid: str | None = None, kind: str | None = None) -> dict:
        oid = str(uuid.uuid4())
        o = {"id": oid, "client_order_id": body.get("client_order_id") or f"leg-{oid[:8]}", "symbol": body["symbol"],
             "qty": str(body["qty"]), "side": body["side"], "type": body["type"], "status": "new", "filled_qty": "0",
             "filled_avg_price": None, "order_class": body.get("order_class", "simple"), "legs": None,
             "limit_price": body.get("limit_price"), "stop_price": body.get("stop_price"), "created_at": _now()}
        self.orders[oid] = o
        return o

    def fill(self, o: dict, price: float, qty: float | None = None) -> None:
        q = float(o["qty"]) if qty is None else qty
        o["filled_qty"] = str(q)
        o["filled_avg_price"] = str(price)
        o["status"] = "filled" if q >= float(o["qty"]) else "partially_filled"
        sign = -1 if o["side"] == "buy" else 1
        self.cash += sign * q * price

    def fill_leg(self, parent_cid: str, kind: str, price: float | None = None) -> None:
        parent = self.by_cid(parent_cid)
        for leg_id in parent["_legs"]:
            leg = self.orders[leg_id]
            if leg["_kind"] == kind and leg["status"] not in ("filled", "canceled"):
                self.fill(leg, price or float(leg.get("limit_price") or leg.get("stop_price")))
                other = [self.orders[x] for x in parent["_legs"] if x != leg_id]
                for x in other:  # OCO: the sibling leg is canceled
                    if x["status"] not in ("filled",):
                        x["status"] = "canceled"

    def fill_pending_entries(self) -> None:
        for o in self.orders.values():
            if o["status"] in ("new", "accepted") and o.get("_entry"):
                self.fill(o, self.prices[o["symbol"]])
                for leg_id in o.get("_legs") or []:
                    self.orders[leg_id]["status"] = "new"

    def positions(self) -> list[dict]:
        held: dict[str, float] = {}
        for o in self.orders.values():
            q = float(o["filled_qty"])
            held[o["symbol"]] = held.get(o["symbol"], 0.0) + (q if o["side"] == "buy" else -q)
        return [{"symbol": s.replace("/", ""), "qty": str(q), "avg_entry_price": str(self.prices[s]), "current_price": str(self.prices[s]),
                 "side": "long", "asset_class": "crypto" if "/" in s else "us_equity"} for s, q in held.items() if abs(q) > 1e-12]

    def _public(self, o: dict, nested: bool = False) -> dict:
        d = {k: v for k, v in o.items() if not k.startswith("_")}
        if nested and o.get("_legs"):
            d["legs"] = [self._public(self.orders[x]) for x in o["_legs"]]
        return d

    # ------------------------------------------------------------ HTTP
    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("alpaca unreachable")
        path, host, m = request.url.path, request.url.host, request.method
        if host == "data.alpaca.markets":
            return self._data(request)
        if path == "/v2/account" and m == "GET":
            equity = self.cash + sum(float(p["qty"]) * self.prices[p["symbol"] if p["symbol"] in self.prices else p["symbol"][:-3] + "/USD"]
                                     for p in self.positions())
            return httpx.Response(200, json={"equity": str(equity), "cash": str(self.cash), "buying_power": str(self.cash), "currency": "USD"})
        if path == "/v2/positions":
            return httpx.Response(200, json=self.positions())
        if path == "/v2/orders" and m == "POST":
            body = json.loads(request.content)
            self.posted.append(body)
            crypto = "/" in body["symbol"]
            if self.by_cid(body["client_order_id"]):
                return httpx.Response(422, json={"code": 40010001, "message": "client_order_id must be unique"})
            if crypto and body.get("order_class") not in (None, "simple"):
                return httpx.Response(422, json={"message": "crypto orders not allowed for advanced order_class"})
            if not crypto and body.get("order_class") in ("bracket", "oto", "oco") and float(body["qty"]) != int(float(body["qty"])):
                return httpx.Response(422, json={"message": "fractional orders must be simple orders"})
            o = self._new_order(body)
            o["_entry"] = True
            if body.get("order_class") == "bracket":
                tp = self._new_order({"symbol": body["symbol"], "qty": body["qty"], "side": "sell" if body["side"] == "buy" else "buy",
                                      "type": "limit", "limit_price": body["take_profit"]["limit_price"]})
                sl = self._new_order({"symbol": body["symbol"], "qty": body["qty"], "side": "sell" if body["side"] == "buy" else "buy",
                                      "type": "stop", "stop_price": body["stop_loss"]["stop_price"]})
                tp["_kind"], sl["_kind"] = "tp", "stop"
                tp["status"] = sl["status"] = "held"
                o["_legs"] = [tp["id"], sl["id"]]
            if self.fill_instantly and body["type"] == "market":
                self.fill(o, self.prices[body["symbol"]])
                for x in o.get("_legs") or []:
                    self.orders[x]["status"] = "new"
            else:
                o["status"] = "accepted"
            return httpx.Response(200, json=self._public(o))
        if path == "/v2/orders:by_client_order_id":
            o = self.by_cid(request.url.params["client_order_id"])
            return httpx.Response(200, json=self._public(o)) if o else httpx.Response(404, json={"message": "order not found"})
        if path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[1]
            o = self.orders.get(oid)
            if not o:
                return httpx.Response(404, json={"message": "order not found"})
            if m == "DELETE":
                if o["status"] in ("filled", "canceled"):
                    return httpx.Response(422, json={"message": "order is not cancelable"})
                o["status"] = "canceled"
                return httpx.Response(204)
            return httpx.Response(200, json=self._public(o, nested=request.url.params.get("nested") == "true"))
        return httpx.Response(404, json={"message": f"unhandled {m} {path}"})

    def _data(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/v2/stocks/") and path.endswith("/quotes/latest"):
            sym = path.split("/")[3]
            if sym not in self.prices:
                return httpx.Response(404, json={"message": "symbol not found"})
            px = self.prices[sym]
            return httpx.Response(200, json={"symbol": sym, "quote": {"ap": px * 1.0001, "bp": px * 0.9999, "t": _now()}})
        if path == "/v1beta3/crypto/us/latest/quotes":
            sym = request.url.params["symbols"]
            if sym not in self.prices:
                return httpx.Response(200, json={"quotes": {}})
            px = self.prices[sym]
            return httpx.Response(200, json={"quotes": {sym: {"ap": px * 1.0002, "bp": px * 0.9998, "t": _now()}}})
        return httpx.Response(404, json={"message": "no data"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
