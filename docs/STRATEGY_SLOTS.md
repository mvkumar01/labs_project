# Strategy slots — several strategies on one broker account

Vipin, 2026-12-08. Status: steps 1–4 built (slot ids and resolver; runners enrol slots; account layer; pages). Steps 5–6 not built.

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
   - Gold stays one strategy per connection. CRUDEOILM Combo can be one of several strategies (one per account,
     2026-12-09): the crude runner is driven from the live runner's loop like the others; its adapter (its own Angel
     session per slot) checks only CARRYFORWARD CRUDEOILM, which no options strategy holds; capital % applies to
     the margin check (lots stay fixed); an entry claims its priority turn; a manual exit cancels the resting stop
     and closes, as a target does.
3. **Account layer** — done. Settings are `live_config` keys on the slot's id unless noted.
   - **Capital %** (`capital_pct`, 0–100; unset = all): a slot's adapter view returns `available_funds()` × pct, so
     every runner's sizing (Proposer dynamic lots, Omega, v2.x) sizes on the slot's share of the broker's live free
     funds, which already exclude open trades. `validate_pcts()` refuses a total over 100% (for the configure page).
     A Proposer slot needs dynamic sizing for the share to change its lots.
   - **Priority** (`slot_priority`, 1 = highest; unset = place in the list): `claim_entry_turn()` right before a LIVE
     entry is sized marks the slot's entry in flight (`entry_intent`). The top-priority slot never waits; a lower one
     waits 0.3 s, then while a higher one's mark is set (max 15 s; a mark older than 60 s is ignored), then sizes on
     fresh funds. The runner loop clears the mark after the slot's cycle (`release_entry_turn()`). Exits never wait.
     Dry runs and one-strategy accounts never mark or wait.
   - **Account loss cap** (`account_loss_cap` on the connection's own id; unset = none): today's realized P&L of all
     slots together at or below −cap stops entries on every slot (`check_daily_loss`, `gate_daily_loss_ok`).
   - **Account kill switch** (`account_kill_switch` on the connection's own id): stops every slot (same hard halt
     as a connection's kill today: no entries or exits); a slot's own `kill_switch` stops only that slot.
   - **Account reconcile**: `account_mismatches()` lists contracts where the broker's net differs from the slots' sum
     (status page; never blocks).
4. **Pages** — done.
   - Status page card "Strategies on this account": each slot's strategy, mode, priority, capital %, lots, position,
     today's LIVE / DRY P&L; Select, Exit, Remove; account loss cap; Save; Add strategy; Exit all positions; account
     kill / clear; "Check broker vs strategies" (`account_mismatches()`).
   - The page's existing controls (arm dry run / live, disarm, kill, the configure page, readiness, status) act on
     the selected slot (`session['live_slot']`, checked against the user's account). Broker routes (credentials,
     login, funds) act on the account.
   - A new slot is DISARMED and "not set up" (`slot_unconfigured`) until a preset is saved on the configure page;
     it cannot be armed before. Changing a slot's strategy on an account with several needs that slot disarmed,
     flat and with no working order (instead of the whole broker book flat). Gold / CRUDEOILM stay one per account.
   - **Manual exit** (`manual_exit` = the open position's entry time): the Proposer runner turns it into an EXIT
     (reason `manual_exit`); Omega sells both lots (no re-entry is armed by it); CRUDEOILM cancels its resting stop,
     then closes. Only the slot's own quantity; the
     slot keeps trading on its next signal (Omega re-enters only through its own exit-armed rules). Not offered for
     the Alpha v2.x replay presets.
   - Arming checks the slot's account against the selected broker (was: the id itself).
5. Optional clash rules, off by default (lots cap per option).
6. Dry run of two slots on one account for a full day against both paper books, then arm one slot live.
