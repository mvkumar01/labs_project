# Bank Nifty Selective - live preset `bn_selective`

Asked for by Vipin, 2026-12-14. The paper book `bn_selective` (v2) on real Bank Nifty monthly options.

- **Decisions:** `live/engine/bn_selective.py`. Rule, constants and inputs are imported from the book
  (`labs/engine/bn_selective_tracker.py`, `bn_alpha_tracker.py`), read at the 5-minute mark.
- **Orders:** `live/bn_selective_runner.py`, in the live runner (task 253170), through the shared gates and ledger.
- **Rule:** alpha (previous close +/-400, nearest monthly expiry) crosses +/-30 and lands at 60..200: buy the ATM
  option. One trade a day. Out at a 200-point index stop, 50 behind the best once 100 ahead, alpha 100 in favour or
  30 against at a mark, or 15:25.
- **Entry:** IOC from the live ask + 2%, at most three tries, 5% chase cap, only within 90 s of the mark. A missed
  signal is reported on Telegram and not chased; it uses up the day, as in the book.
- **Lots:** 30 per lot. The configured lots are a maximum, cut to what the strategy's share of free funds covers.
- **Between marks** the index price is watched against the stop / trail level of the last mark. The book fills at that
  level; a real sale happens at the price after the touch.
- **Fails closed:** no official previous close from Kite, no baseline from the last session, or a Bank Nifty position
  the strategy did not open = no entry. A broker position that differs from the bot's = no order, one alert.
- **Differences from the book:** no entry after 15:15; real fills instead of the snapshot's ask and bid.

Checks (2026-12-14): 1,500 random sessions and 103 stored sessions (22 Jun - 20 Nov 2026, 34 trades) walked mark by mark
give the book's side, entry minute, strike, entry ask, exit reason and exit minute every time.

Needs the collector's BANKNIFTY option snapshots. They were missing from 23 Nov to 14 Dec 2026: the quote request had
grown past the address length Kite accepts (fixed in 1e7be0f).
