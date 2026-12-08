# Strategy slots — several strategies on one broker account

Vipin, 2026-12-08. Status: steps 1–2 built (slot ids, account resolver, slot list; runners enrol slots). Steps 3–6 not built.

## What a slot is

A slot is one strategy on one broker connection. Its id is the connection's `conn_id` plus `#<name>`
(e.g. `3adc…:angel#omega`). The connection's own `conn_id` is its first slot, so the strategy a connection runs
today keeps its history and state with nothing migrated.

Every per-connection table (`live_config`, `live_trade_state`, `live_day_pnl`, `live_orders`, `live_trades`) is keyed
by `conn_id`, so a slot gets its own settings, mode, position, day P&L, orders and trades with no schema change.

Anything that reaches the broker account resolves a slot to its connection with `strategy_slots.base_conn()`:
credentials, the connection row and its funds, the order proxy route, and the account's order-request budgets and
"uncertain request" lock (these count the connection and all its slots). A slot never has its own broker session.

The named slots of a connection are the JSON list in its `live_config` key `strategy_slots`.

## Decisions (Vipin, 2026-12-08)

| Topic | Decision |
|---|---|
| Priority | Each slot has a priority (1 = highest). Entries that arrive together go through the account's order queue in priority order; each lower one is sized after the higher ones fill. Exits always go before entries. |
| Capital | Each slot has a % share (total ≤ 100%) of **today's live free funds**. Lots at entry = the most whole lots within both the slot's share (minus its own open premium) and the account's free funds, capped by the slot's max lots. A trade that is in shrinks the next one automatically. Broker RMS has the final say (4 → 2 → 1 on a funds rejection). |
| Settings per slot | Preset, %, max or fixed lots, daily loss cap, day target, priority. Lots / % apply from the next entry; loss cap / day target at once. |
| Arm / disarm per slot | Each slot has its own mode. Disarming with a trade open offers "finish the trade" or "exit now". |
| Manual exit | An Exit button per slot sells only that slot's quantity (limit at the bid, reason `manual_exit`). The slot **keeps trading** on its next signal. |
| Opposite trades across slots | **Allowed** — each slot is its own book. |
| Same option in two slots | Allowed. The broker shows one combined position; each slot records its own fills by order id, exits only its own quantity, and the reconcile compares the broker's net with the sum of the slots. All slots on an account use the same product type. |
| Account level | Account kill switch (all slots, flatten), account daily loss cap, order queue, reconcile across slots. |

## Build steps

1. **Slot ids, resolver, slot list** — done; no behaviour change for a plain connection.
2. **Runners enrol slots** — done.
   - `runner_connections()` / `readiness_connections()` list each connection's slots; the proposer and live runners
     claim a slot by its strategy, as they claimed a connection.
   - One broker session per account in a runner process (`adapters[base]`); each slot trades through
     `strategy_slots.view()`: a shallow copy carrying the slot id (the order gates check the slot's own mode and
     arming), its own read/contract caches, and `slot_position()` as `get_position()`.
   - `slot_position()`: each broker net leg (`net_positions()`, new on the Angel and Zerodha adapters) less what the
     other slots hold OPEN on that contract; the slot's own contract first. With no other slot holding anything it
     equals the adapter's own `get_position()`. Exits are verified against it, so a slot can never sell another
     slot's lots.
   - Day target, one-loss stop, day P&L, intent sequence and order checks already query by exact `conn_id`, so they
     count only the slot's own trades.
   - A connection with no named slots gets its adapter unchanged.
   - Not for the MCX runners (gold, crude), which keep one strategy per connection.
3. Account layer: priority order queue, % sizing on free funds, account loss cap and kill switch, reconcile across
   slots.
4. Configure page (slots, priority, %, settings, arm/disarm) and status page (positions per slot, Exit, account totals).
5. Optional clash rules, off by default (lots cap per option).
6. Dry run of two slots on one account for a full day against both paper books, then arm one slot live.
