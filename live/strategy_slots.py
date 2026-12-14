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
    if isinstance(getattr(adapter, "_symbol_cache", None), dict):
        v._symbol_cache = dict(adapter._symbol_cache)
    if hasattr(adapter, "net_positions"):
        v.get_position = types.MethodType(lambda self: slot_position(self, user_id, conn_id), v)
    if hasattr(adapter, "available_funds"):
        account_funds = v.available_funds              # bound to the view: same broker session
        v.available_funds = lambda: funds_share(user_id, conn_id, account_funds())
    cache[key] = v
    return v


# ── Step 3: the account layer - capital %, priority, account loss cap ──────────────────────────────────────────
PCT_KEY, PRIORITY_KEY, INTENT_KEY = "capital_pct", "slot_priority", "entry_intent"
ACCOUNT_LOSS_KEY = "account_loss_cap"          # on the connection's own id; 0 or unset = no account cap
ACCOUNT_KILL_KEY = "account_kill_switch"       # on the connection's own id; 1 = every strategy halted
MANUAL_EXIT_KEY = "manual_exit"                # on the slot: the entry_time of the open position to close
# Strategies whose runner takes a manual exit (the Proposer runner and Nifty Omega). The Alpha v2.x replay presets
# follow a paper replay and are left out: a manual exit there would put live out of step with it.
MANUAL_EXIT_ENGINES = ("proposer", "nifty_omega", "crudem_combo", "bn_selective")
INTENT_TTL_S, WAIT_MAX_S, GRACE_S, POLL_S = 60.0, 15.0, 0.3, 0.25
_claimed: set = set()


def _cfg(user_id: str, conn_id: str, key: str, conn=None):
    with _live_conn(conn) as c:
        row = c.execute("SELECT value FROM live_config WHERE user_id=? AND conn_id=? AND key=?",
                        (user_id, conn_id, key)).fetchone()
    return row[0] if row else None


def _set(user_id: str, conn_id: str, key: str, value, conn=None) -> None:
    from live.live_service import set_config
    set_config(user_id, conn_id, key, value, conn)


def capital_pct(user_id: str, conn_id: str, conn=None) -> float | None:
    """The slot's share of the account's live free funds in percent (0 < pct <= 100), or None = all of it."""
    try:
        pct = float(_cfg(user_id, conn_id, PCT_KEY, conn) or 0)
    except (TypeError, ValueError):
        return None
    return pct if 0 < pct <= 100 else None


def funds_share(user_id: str, conn_id: str, funds, conn=None):
    """What a slot may size an entry on: its % of the account's live free funds (the broker's free funds already
    exclude the premium of trades that are in, so an open trade shrinks the next entry). No % set: all of it."""
    pct = capital_pct(user_id, conn_id, conn)
    if funds is None or pct is None:
        return funds
    return float(funds) * pct / 100.0


def validate_pcts(user_id: str, conn_id: str, pcts: dict, conn=None) -> None:
    """Refuse a set of slot percentages over 100% in total for the account ({slot_id: pct}; others keep theirs)."""
    total = 0.0
    for sid in list_slots(user_id, conn_id, conn):
        p = pcts.get(sid, capital_pct(user_id, sid, conn))
        if p is not None:
            p = float(p)
            if not 0 <= p <= 100:
                raise SlotError("A capital share is between 0 and 100%")
            total += p
    if total > 100.0 + 1e-9:
        raise SlotError(f"The strategies' capital shares add up to {total:g}%, over 100%")


def priority(user_id: str, conn_id: str, conn=None) -> int:
    """1 = highest. Unset: the slot's place in the account's list (the connection's own strategy first)."""
    try:
        p = int(_cfg(user_id, conn_id, PRIORITY_KEY, conn) or 0)
    except (TypeError, ValueError):
        p = 0
    if p >= 1:
        return p
    ids = list_slots(user_id, conn_id, conn)
    return ids.index(conn_id) + 1 if conn_id in ids else len(ids) + 1


def _intent_active(user_id: str, conn_id: str, now: float, conn=None) -> bool:
    try:
        ts = float(_cfg(user_id, conn_id, INTENT_KEY, conn) or 0)
    except (TypeError, ValueError):
        return False
    return ts > 0 and now - ts < INTENT_TTL_S


def claim_entry_turn(user_id: str, conn_id: str, *, dry_run: bool = False, sleep=None, clock=None,
                     conn=None) -> float:
    """Call right before a LIVE entry is sized. Marks this slot's entry as in flight; a slot that is not the
    account's top priority then waits (up to WAIT_MAX_S) while a higher-priority slot's entry is in flight, so it
    sizes on the funds that entry left. Returns the seconds waited (0: no wait; size as usual). The runner loop
    releases the turn after the slot's cycle (release_entry_turn). One strategy on the account, or a dry run:
    no-op."""
    import time
    sleep, clock = sleep or time.sleep, clock or time.time
    if dry_run or not has_named_slots(user_id, conn_id, conn):
        return 0.0
    _set(user_id, conn_id, INTENT_KEY, f"{clock():.3f}", conn)
    _claimed.add((user_id, conn_id))
    mine = priority(user_id, conn_id, conn)
    above = [s for s in list_slots(user_id, conn_id, conn) if s != conn_id and priority(user_id, s, conn) < mine]
    if not above:
        return 0.0
    sleep(GRACE_S)
    waited = GRACE_S
    while waited < WAIT_MAX_S and any(_intent_active(user_id, s, clock(), conn) for s in above):
        sleep(POLL_S)
        waited += POLL_S
    return waited


def release_entry_turn(user_id: str, conn_id: str) -> None:
    """Clear this process's in-flight entry mark for the slot, if it set one. Safe to call every cycle."""
    if (user_id, conn_id) in _claimed:
        _claimed.discard((user_id, conn_id))
        _set(user_id, conn_id, INTENT_KEY, "")


def account_loss_ok(user_id: str, conn_id: str, dry_run: bool = False, conn=None) -> bool:
    """False once today's realized P&L of all the account's slots together is at or below -account cap (set on the
    connection's own id). No cap set: True."""
    try:
        cap = abs(float(_cfg(user_id, base_conn(conn_id), ACCOUNT_LOSS_KEY, conn) or 0))
    except (TypeError, ValueError):
        cap = 0.0
    if cap <= 0:
        return True
    from live.live_service import today_ist_iso
    col = "realized_pnl_dry" if dry_run else "realized_pnl"
    with _live_conn(conn) as c:
        row = c.execute(f"SELECT COALESCE(SUM({col}), 0) FROM live_day_pnl WHERE user_id=? AND trade_date=? AND "
                        + family_sql(), (user_id, today_ist_iso(), *family_args(conn_id))).fetchone()
    return float(row[0] or 0) > -cap


def _read_as(adapter, index: str):
    """The adapter filtering positions by `index` (it reads one underlying at a time); the original is untouched."""
    import copy
    if not hasattr(adapter, "_underlying"):
        return adapter
    v = copy.copy(adapter)
    v._underlying = index
    if hasattr(adapter, "_segment"):
        v._segment = "BFO" if index == "SENSEX" else "NFO"
    if isinstance(getattr(adapter, "_read_cache", None), dict):
        v._read_cache = {}
    return v


def account_mismatches(account_adapter, user_id: str, conn_id: str, conn=None) -> list[dict]:
    """Index option contracts where the broker's net quantity differs from the sum the account's slots hold OPEN
    (real positions). For the status page; never blocks anything. A broker read failure raises. Gold and crude
    futures are checked by their own runners and left out here."""
    broker: dict[str, int] = {}
    for index in ("NIFTY", "BANKNIFTY", "SENSEX"):
        broker.update({p.symbol: int(p.qty or 0) for p in _read_as(account_adapter, index).net_positions()})
    held = {s: q for s, q in open_holdings(user_id, conn_id, conn=conn).items()
            if s.upper().startswith(("NIFTY", "BANKNIFTY", "SENSEX"))}
    return [{"symbol": s, "broker_qty": broker.get(s, 0), "slots_qty": held.get(s, 0)}
            for s in sorted(set(broker) | set(held)) if broker.get(s, 0) != held.get(s, 0)]


# ── Step 4: manual exit of one strategy's position ────────────────────────────────────────────────────────────
def manual_exit_supported(user_id: str, conn_id: str, conn=None) -> bool:
    return (_cfg(user_id, conn_id, "decision_engine", conn) or "") in MANUAL_EXIT_ENGINES


def request_manual_exit(user_id: str, conn_id: str, conn=None) -> str:
    """Ask the slot's runner to close the slot's open position (only its own quantity) at its next cycle; returns
    the position's symbol. The request names the position by its entry time, so it never closes a later one. The
    strategy keeps trading on its next signal."""
    if not manual_exit_supported(user_id, conn_id, conn):
        raise SlotError("This strategy has no manual exit; disarm it or exit at the broker")
    with _live_conn(conn) as c:
        st = c.execute("SELECT position, symbol, entry_time FROM live_trade_state WHERE user_id=? AND conn_id=?",
                       (user_id, conn_id)).fetchone()
    if not st or st[0] != "OPEN" or not st[2]:
        raise SlotError("No open position")
    _set(user_id, conn_id, MANUAL_EXIT_KEY, st[2], conn)
    return st[1]


def manual_exit_requested(user_id: str, conn_id: str, state: dict, conn=None) -> bool:
    """True when a manual exit was asked for this exact open position."""
    entry = (state or {}).get("entry_time")
    return bool(entry) and (state or {}).get("position") == "OPEN" and \
        _cfg(user_id, conn_id, MANUAL_EXIT_KEY, conn) == entry
