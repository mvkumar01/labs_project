"""
Zerodha adapter (secondary) — wraps kiteconnect.KiteConnect.

★ Permitted to import the broker SDK (lives under live/brokers/). ★

CRITICAL DRY-RUN GUARD (spec §5.4, §13): identical to angel.py —
`_LIVE_ORDERS_ENABLED = False` makes `place_order` / `exit_all` raise
NotImplementedError("LIVE_ARMED not enabled — Phase 1 gated") so NO real
order can fire in this build.

ACCOUNT ISOLATION (spec §12.2): Gate 4 (`gate_account_isolation` in
live_executor) blocks arming if this account is already claimed by another
user's connection. This adapter uses NFO MIS LIMIT orders at LTP.

MULTI-USER: one instance per (user_id, conn_id). Each user's Zerodha session
comes from that user's OWN stored encrypted token (creds).
auth.session_manager.get_kite() is available as shared neutral infra and may
be used ONLY here inside live/brokers/.
"""
import os
from urllib.parse import urlencode

from .base import BrokerAdapter, OrderResult, Position
from live.brokers.order_transport import send_order


def build_login_url(api_key: str, state: str = '') -> str:
    params = {'v': '3', 'api_key': api_key}
    if state:
        params['redirect_params'] = urlencode({'state': state})
    return 'https://kite.zerodha.com/connect/login?' + urlencode(params)


def exchange_request_token(*, api_key: str, api_secret: str, request_token: str) -> dict:
    # OAuth token exchange is a DATA/auth call — direct, not via the static IP.
    from kiteconnect import KiteConnect

    kite = KiteConnect(api_key=api_key)
    data = kite.generate_session(request_token, api_secret=api_secret)
    kite.set_access_token(data["access_token"])
    profile = kite.profile()
    return {
        "access_token": data.get("access_token"),
        "public_token": data.get("public_token"),
        "user_id": profile.get("user_id") or data.get("user_id"),
    }


def _live_orders_enabled() -> bool:
    env_enabled = os.environ.get("LIVE_ORDERS_ENABLED", "0").strip().lower()
    return _LIVE_ORDERS_ENABLED and env_enabled in {"1", "true", "yes"}

# ── Phase-1 enablement flag (reviewed commit only). ──────────────────────
_LIVE_ORDERS_ENABLED = True


class ZerodhaAdapter(BrokerAdapter):
    broker_name = "zerodha"
    _segment = "NFO"                # per-instance override via use_segment (SENSEX on BFO)
    _underlying = "NIFTY"

    def __init__(self, *, user_id: str, conn_id: str, creds: dict):
        super().__init__(user_id=user_id, conn_id=conn_id, creds=creds)
        self._kite = None

    def use_segment(self, segment: str, underlying: str) -> None:
        """Trade another index's options on this connection (SENSEX on BFO).
        Default stays NFO/NIFTY, so the NIFTY runner's adapters are unchanged."""
        self._segment = str(segment).upper()
        self._underlying = str(underlying).upper()

    def broker_symbol(self, kite_symbol: str) -> str:
        return kite_symbol

    def _exchange(self):
        return self._kite.EXCHANGE_BFO if self._segment == "BFO" else self._kite.EXCHANGE_NFO

    # ── session ─────────────────────────────────────────────────────────
    def connect(self) -> None:
        """Build a KiteConnect session from THIS user's own encrypted creds.

        Missing per-user credentials fail closed. Session setup and reads go
        direct; order mutations use the assigned order transport.
        """
        api_key = self._creds.get("api_key")
        access_token = self._creds.get("access_token")
        if not api_key or not access_token:
            raise RuntimeError("missing Zerodha api_key/access_token for this user connection")
        from kiteconnect import KiteConnect  # SDK isolated to this pkg

        self._kite = KiteConnect(api_key=api_key)
        self._kite.set_access_token(access_token)

    def is_connected(self) -> bool:
        if self._kite is None:
            return False
        try:
            self._kite.profile()  # cheap authenticated ping
            return True
        except Exception:
            return False

    def account_ref(self) -> str:
        user_id = (self._creds.get("user_id") or "").strip()
        return f"zerodha:{user_id}" if user_id else f"zerodha:{self._creds.get('api_key', '')}"

    # ── market reads ─────────────────────────────────────────────────────
    def available_funds(self) -> float | None:
        if self._kite is None:
            return None
        data = self._kite.margins() or {}

        def _num(value):
            if value is None:
                return None
            try:
                return float(str(value).replace(",", ""))
            except (TypeError, ValueError):
                return None

        equity = data.get("equity") or {}
        available = equity.get("available") or {}
        for key in (
            "live_balance",
            "cash",
            "opening_balance",
            "intraday_payin",
            "adhoc_margin",
            "collateral",
        ):
            value = _num(available.get(key))
            if value is not None:
                return value

        # Some Kite responses expose the actionable margin as equity.net.
        value = _num(equity.get("net"))
        if value is not None:
            return value
        return None

    def get_spot(self) -> float:
        key = "BSE:SENSEX" if self._underlying == "SENSEX" else "NSE:NIFTY 50"
        data = self._kite.ltp(key)
        return float(data[key]["last_price"])

    def get_ltp(self, symbol: str) -> float:
        key = f"{self._segment}:{symbol}"
        return float(self._kite.ltp(key)[key]["last_price"])

    def quote(self, symbols: list) -> dict:
        keys = [f"{self._segment}:{s}" for s in symbols]
        return self._kite.quote(keys)

    def get_position(self) -> Position:
        # First MIS non-zero net leg of this connection's underlying.
        try:
            rows = self.net_positions()
        except Exception:
            return Position(symbol=None, qty=0, side=None)
        return rows[0] if rows else Position(symbol=None, qty=0, side=None)

    def net_positions(self) -> list[Position]:
        """Every MIS non-zero net leg of this connection's underlying, in the broker's order (strategy slots).
        A read failure raises."""
        out = []
        for p in self._kite.positions()["net"]:
            if self._segment != "NFO" and p.get("exchange") not in (None, self._segment):
                continue
            if (p["tradingsymbol"].startswith(self._underlying)
                    and p["product"] == "MIS"
                    and p["quantity"] != 0):
                sym = p["tradingsymbol"]
                side = ("CALL" if sym.endswith("CE")
                        else ("PUT" if sym.endswith("PE") else None))
                out.append(Position(symbol=sym, qty=p["quantity"], side=side))
        return out

    def get_order_status(self, broker_order_id: str) -> dict:
        for o in self._kite.orders():
            if str(o.get("order_id")) == str(broker_order_id):
                return o
        return {}

    def configuration_is_clear(self) -> bool:
        """Fresh account-wide exposure check; do not use get_position's fallback."""
        positions = self._kite.positions()
        orders = self._kite.orders()
        if (not isinstance(positions, dict) or not isinstance(positions.get("net"), list)
                or not isinstance(orders, list)):
            raise RuntimeError("Invalid broker exposure response")
        if any(int(row["quantity"] or 0) != 0 for row in positions["net"]):
            return False
        terminal = {"complete", "completed", "filled", "cancelled", "canceled", "rejected"}
        return all(str(row.get("status") or "").strip().lower() in terminal for row in orders)

    # ── THE GUARDED CALLS ─────────────────────────────────────────────────
    def place_order(self, *, side: str, symbol: str, qty: int,
                    price: float, idempotency_key: str) -> OrderResult:
        if not _live_orders_enabled():
            raise NotImplementedError(
                "LIVE_ARMED not enabled — Phase 1 gated. Zerodha live order "
                "placement is disabled (Phase-0 dry-run). Enable only via the "
                "Phase-1 enablement commit after a clean dry-run session."
            )
        # ── real branch — reached only in Phase 1 (LIVE_ARMED + 7 gates) ──
        # Static IP used ONLY for the order placement.
        order_id = send_order(self, 'entry', dict(
                variety=self._kite.VARIETY_REGULAR,
                exchange=self._exchange(),
                tradingsymbol=symbol,
                transaction_type=self._kite.TRANSACTION_TYPE_BUY,
                quantity=qty,
                product=self._kite.PRODUCT_MIS,
                order_type=self._kite.ORDER_TYPE_LIMIT,
                # IOC, not the kite default DAY: an entry limit must not rest
                # into a later bar and fill stale (see angel.place_order note —
                # 2026-07-14 phantom-lot incident). Exits stay DAY (exit_all).
                validity=self._kite.VALIDITY_IOC,
                price=price,
                tag=idempotency_key[:20],  # Zerodha tag max 20 chars
            ), idempotency_key)
        return OrderResult(
            broker_order_id=str(order_id),
            status="PLACED",
            avg_fill_price=None,
            raw={"order_id": order_id},
        )

    def exit_all(self, *, symbol: str, qty: int, reason: str,
                 idempotency_key: str, price: float | None = None) -> OrderResult:
        if not _live_orders_enabled():
            raise NotImplementedError(
                "LIVE_ARMED not enabled — Phase 1 gated. Zerodha live exit "
                "placement is disabled (Phase-0 dry-run)."
            )
        # get_ltp is a DATA fetch — run it direct BEFORE entering the proxy
        # scope so only the placement itself consumes the static IP.
        pos = self.get_position()
        requested_symbol = str(symbol or "").strip().upper()
        broker_symbol = str(pos.symbol or "").strip().upper()
        requested_qty = abs(int(qty or 0))
        broker_qty = int(pos.qty or 0)
        if broker_symbol != requested_symbol or broker_qty <= 0:
            return OrderResult(
                broker_order_id=None,
                status="NO_LONG_POSITION",
                avg_fill_price=None,
                raw={
                    "requested_symbol": requested_symbol,
                    "requested_qty": requested_qty,
                    "broker_symbol": pos.symbol,
                    "broker_qty": pos.qty,
                    "reason": reason,
                },
            )
        if requested_qty <= 0 or requested_qty > broker_qty:
            return OrderResult(
                broker_order_id=None,
                status="EXIT_QTY_EXCEEDS_POSITION",
                avg_fill_price=None,
                raw={
                    "requested_symbol": requested_symbol,
                    "requested_qty": requested_qty,
                    "broker_symbol": pos.symbol,
                    "broker_qty": pos.qty,
                    "reason": reason,
                },
            )
        # Caller-supplied marketable SELL limit (crosses the spread so a stop
        # fills); own-LTP fallback only when the caller sent none.
        exit_price = price if price and price > 0 else self.get_ltp(symbol)
        order_id = send_order(self, 'exit', dict(
                variety=self._kite.VARIETY_REGULAR,
                exchange=self._exchange(),
                tradingsymbol=symbol,
                transaction_type=self._kite.TRANSACTION_TYPE_SELL,
                quantity=qty,
                product=self._kite.PRODUCT_MIS,
                order_type=self._kite.ORDER_TYPE_LIMIT,
                price=exit_price,
                tag=idempotency_key[:20],
            ), idempotency_key)
        return OrderResult(
            broker_order_id=str(order_id),
            status="PLACED",
            avg_fill_price=None,
            raw={"order_id": order_id, "reason": reason},
        )
