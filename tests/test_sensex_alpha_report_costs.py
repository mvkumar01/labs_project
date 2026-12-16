"""Sensex_alpha's inverted trade table keeps gross P&L only; the report adds BSE charges from the
recorded ask-in / bid-out prices (as the Overview card does), so net P&L and win rates show."""
from labs.engine.charges import sensex_round_trip_charges
from labs.services.strategy_report import SOURCES, normalize, summarize

ROW = dict(trade_date="2026-12-16", seq=1, status="closed", side="PUT", original_side="CALL",
           strike=84200, tradingsymbol="SENSEX26D1784200PE", expiry_code="26D17",
           entry_ts="2026-12-16T09:20:00+05:30", exit_ts="2026-12-16T15:25:00+05:30",
           entry_bid=359.0, entry_ask=360.7, exit_bid=695.0, exit_ask=697.0,
           option_pnl_pts=334.3, option_gross_rs=6686.0, quote_status="priced", exit_reason="eod_1525")


def test_closed_priced_trade_gets_bse_charges_and_net():
    t = normalize(dict(ROW), SOURCES["sensex_alpha"], "sensex_alpha")
    fee = sensex_round_trip_charges(360.7, 695.0, 20)["total"]
    assert t["qty"] == 20 and t["charges"] == fee and t["costs"] == fee
    assert abs(t["net"] - (6686.0 - fee)) < 1e-9
    s = summarize([t])
    assert s["missing_costs"] == 0


def test_unpriced_or_open_rows_stay_unknown():
    unpriced = dict(ROW, quote_status="exit_bid_unavailable", exit_bid=None, option_gross_rs=None)
    assert normalize(unpriced, SOURCES["sensex_alpha"], "sensex_alpha")["charges"] is None
    held = dict(ROW, status="open", exit_reason="holding")
    assert normalize(held, SOURCES["sensex_alpha"], "sensex_alpha")["charges"] is None


def test_other_books_are_untouched():
    t = normalize(dict(ROW), SOURCES["sx_pc400"], "sx_pc400")
    assert t["charges"] is None
