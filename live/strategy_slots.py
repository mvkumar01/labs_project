"""Strategy slots: several strategies on one broker account at the same time (Vipin, 2026-12-08).

A slot is one strategy on one broker connection, with its own settings, mode, position, day P&L, orders and trades.
Its id is the connection's conn_id plus "#<name>", e.g. "3adc...:angel#omega". Every per-connection table
(live_config, live_trade_state, live_day_pnl, live_orders, live_trades) is keyed by conn_id, so a slot id gives a
slot its own rows there with no schema change. The connection's own conn_id is its first slot, so the strategy a
connection runs today keeps its history and state.

Anything that reaches the broker account - credentials, the connection row, funds, the order proxy route, the account
request budgets - resolves the slot to its connection with base_conn(). A slot never has its own broker session.

The slot names a connection carries are listed in the connection's live_config key SLOTS_KEY (a JSON list).
"""
from __future__ import annotations

import contextlib
import json
import re

SEP = "#"
SLOTS_KEY = "strategy_slots"
_NAME = re.compile(r"^[a-z0-9][a-z0-9_]{0,31}$")


class SlotError(ValueError):
    pass


def base_conn(conn_id: str) -> str:
    """The broker connection a slot belongs to; a plain conn_id is its own base."""
    return str(conn_id or "").split(SEP, 1)[0]


def slot_name(conn_id: str) -> str | None:
    """The slot's name, or None for the connection's own (first) slot."""
    _, sep, name = str(conn_id or "").partition(SEP)
    return name if sep else None


def is_slot(conn_id: str) -> bool:
    return slot_name(conn_id) is not None


def valid_name(name: str) -> bool:
    return bool(_NAME.match(str(name or "")))


def slot_id(base: str, name: str | None) -> str:
    """The slot id for `name` on connection `base`; None or "" is the connection itself."""
    base = str(base or "")
    if not base or SEP in base:
        raise SlotError("A slot belongs to a plain connection id")
    if not name:
        return base
    if not valid_name(name):
        raise SlotError("Slot names are 1-32 lowercase letters, digits or _, starting with a letter or digit")
    return f"{base}{SEP}{name}"


def family_sql(column: str = "conn_id") -> str:
    """SQL matching a connection and all its slots; bind family_args(base)."""
    return f"({column} = ? OR substr({column}, 1, ?) = ?)"


def family_args(conn_id: str) -> tuple:
    base = base_conn(conn_id)
    prefix = base + SEP
    return base, len(prefix), prefix


def _live_conn(conn):
    from storage.live_db import get_live_conn
    return contextlib.closing(get_live_conn()) if conn is None else contextlib.nullcontext(conn)


def list_slots(user_id: str, conn_id: str, conn=None) -> list[str]:
    """Every slot id of the connection, its own id first, then its named slots in the order they were added."""
    base = base_conn(conn_id)
    with _live_conn(conn) as c:
        row = c.execute("SELECT value FROM live_config WHERE user_id=? AND conn_id=? AND key=?",
                        (user_id, base, SLOTS_KEY)).fetchone()
    try:
        names = json.loads(row[0]) if row and row[0] else []
    except (TypeError, ValueError):
        names = []
    return [base] + [slot_id(base, n) for n in names if valid_name(n)]


def _save(c, user_id: str, base: str, names: list[str]) -> None:
    from live.live_service import _now_iso
    c.execute("INSERT INTO live_config(user_id, conn_id, key, value, updated_at) VALUES(?,?,?,?,?) "
              "ON CONFLICT(user_id, conn_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
              (user_id, base, SLOTS_KEY, json.dumps(names), _now_iso()))


def add_slot(user_id: str, conn_id: str, name: str, conn=None) -> str:
    """Add a named slot to a connection that exists for this user; returns its id. Adding it again is a no-op."""
    base = base_conn(conn_id)
    sid = slot_id(base, name)
    with _live_conn(conn) as c:
        if not c.execute("SELECT 1 FROM live_broker_connections WHERE user_id=? AND conn_id=?",
                         (user_id, base)).fetchone():
            raise SlotError("Connection not found")
        names = [s.partition(SEP)[2] for s in list_slots(user_id, base, c)[1:]]
        if name not in names:
            with c:
                _save(c, user_id, base, names + [name])
    return sid


def remove_slot(user_id: str, conn_id: str, conn=None) -> None:
    """Remove a named slot. Refused while it is not disarmed, holds a position or has an order not yet final.
    Its trades and orders stay in the ledger under its id."""
    name = slot_name(conn_id)
    if not name:
        raise SlotError("The connection's own slot cannot be removed")
    base = base_conn(conn_id)
    with _live_conn(conn) as c:
        mode = c.execute("SELECT value FROM live_config WHERE user_id=? AND conn_id=? AND key='mode'",
                         (user_id, conn_id)).fetchone()
        if mode and (mode[0] or "DISARMED") != "DISARMED":
            raise SlotError("Disarm the strategy before removing it")
        pos = c.execute("SELECT position FROM live_trade_state WHERE user_id=? AND conn_id=?",
                        (user_id, conn_id)).fetchone()
        if pos and pos[0] == "OPEN":
            raise SlotError("Close the strategy's position before removing it")
        names = [s.partition(SEP)[2] for s in list_slots(user_id, base, c)[1:]]
        if name in names:
            with c:
                _save(c, user_id, base, [n for n in names if n != name])


# ── Step 2: a slot's view of its account's broker adapter ───────────────────────────────────────────────────────
def has_named_slots(user_id: str, conn_id: str, conn=None) -> bool:
    return len(list_slots(user_id, conn_id, conn)) > 1


def open_holdings(user_id: str, conn_id: str, exclude: str | None = None, conn=None) -> dict[str, int]:
    """{symbol: qty} the account's slots hold OPEN in their DB state (real positions only), leaving out `exclude`."""
    out: dict[str, int] = {}
    ids = [s for s in list_slots(user_id, conn_id, conn) if s != exclude]
    if not ids:
        return out
    with _live_conn(conn) as c:
        rows = c.execute(
            "SELECT symbol, qty FROM live_trade_state WHERE user_id=? AND position='OPEN' AND COALESCE(virtual,0)=0 "
            f"AND conn_id IN ({','.join('?' * len(ids))})", (user_id, *ids)).fetchall()
    for sym, qty in rows:
        if sym:
            out[str(sym)] = out.get(str(sym), 0) + int(qty or 0)
    return out


def slot_position(adapter, user_id: str, conn_id: str, conn=None):
    """The broker position as this slot sees it: each of the account's net legs less what the OTHER slots hold OPEN
    on that contract; the slot's own open contract first, else the first leg left, else flat. With no other slot
    holding anything this is exactly the adapter's own get_position(). A broker read failure raises."""
    from live.brokers.base import Position
    rows = adapter.net_positions()
    others = open_holdings(user_id, conn_id, exclude=conn_id, conn=conn)
    left = []
    for p in rows:
        qty = int(p.qty or 0)
        if qty > 0:
            qty -= others.get(p.symbol, 0)
        if qty != 0:
            left.append(Position(symbol=p.symbol, qty=qty, side=p.side))
    with _live_conn(conn) as c:
        st = c.execute("SELECT position, symbol FROM live_trade_state WHERE user_id=? AND conn_id=?",
                       (user_id, conn_id)).fetchone()
    own = st[1] if st and st[0] == "OPEN" else None
    for p in left:
        if own and p.symbol == own:
            return p
    return left[0] if left else Position(symbol=None, qty=0, side=None)


def view(adapter, user_id: str, conn_id: str, cache: dict):
    """The adapter a slot trades through. A connection with no named slots gets its account adapter unchanged.
    Otherwise a shallow copy of the account adapter that carries the slot's id (so the order gates check the slot's
    own mode and arming), its own read and contract caches (a slot may trade another underlying), the shared broker
    session, and slot_position() as get_position(). The copy is kept until the account adapter is rebuilt."""
    if conn_id == base_conn(conn_id) and not has_named_slots(user_id, conn_id):
        return adapter
    import copy
    import types
    key = "slot:" + conn_id
    cached = cache.get(key)
    if cached is not None and getattr(cached, "_slot_account", None) is adapter:
        return cached
    v = copy.copy(adapter)
    v.conn_id = conn_id
    v._slot_account = adapter
    if isinstance(getattr(adapter, "_read_cache", None), dict):
        v._read_cache = {}
    if isinstance(getattr(adapter, "_token_cache", None), dict):
        v._token_cache = dict(adapter._token_cache)
    if hasattr(adapter, "net_positions"):
        v.get_position = types.MethodType(lambda self: slot_position(self, user_id, conn_id), v)
    cache[key] = v
    return v
