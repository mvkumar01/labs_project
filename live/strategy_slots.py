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
