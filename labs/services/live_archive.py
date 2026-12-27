"""Views grouped under Archive in the Alpha Labs dashboard, and the books that no longer run.

To bring a book back: take its key out of ARCHIVE_TABS (or ARCHIVED_CARDS) and out of STOPPED_BOOKS, then restart the
paper loop. Its stored days and trades are kept, and its tab still opens from the Archive page.
"""

ARCHIVE_TABS = {
    "alpha_v211b": "Alpha 2.11 replay (B)",
    "alpha_v212": "Alpha v2.12",
    "alpha_v212b10": "Alpha v2.14 A",
    "alpha_v214": "Alpha v2.14 B",
    "alpha_v214c": "Alpha v2.14 C",
    "alpha_v214d": "Alpha v2.14 D",
    "baskets": "v2.11 Baskets",
    # Archived on 27 Dec 2026 (Vipin)
    "theta_straddle": "09:20 Theta Straddle",
    "theta_iron_fly": "09:20 Iron Fly",
    "sensex_alpha": "Sensex_alpha",
    "proposer_px": "Sensex Proposer + Renko",
    "proposer_v3": "Sensex Proposer v3",
    "proposer_v3_dt35": "Sensex V3 3.5%",
    "proposer_v3_dt35_clock": "Sensex V3 3.5% · Pramanaa timing",
    "proposer_v4": "Sensex V4",
    "proposer_v5": "Sensex V5",
    "proposer_v5_dt25": "Sensex V5 2.5%",
    "proposer_v6_dt25_f125": "Sensex 2.5% V6 · floor 125",
    "gold_cci": "GOLD CCI short",
    "gold_cci_v2": "Gold CCI V2 · 3%",
    "crypto_xs": "Crypto taker imbalance",
    "crypto_xs_c": "Crypto taker imbalance · crypto only",
    "crudeoilm_ma20": "CRUDEOILM EMA20",
    "crudeoilm_keltner": "CRUDEOILM Keltner/Star",
}

# Overview cards that are gone although their tab stays (the expiry sale keeps book A) or have no tab of their own.
# The live_* cards only showed how many real-money accounts are armed: hiding them changes nothing in live trading.
ARCHIVED_CARDS = frozenset({
    "nifty_expiry_sale_B", "nifty_expiry_sale_B50", "dry_gold", "live_proposer", "live_nifty", "live_gold",
})

# Paper books the paper loop no longer replays, by the loop's own names (sensex_alpha_inverted is the Sensex_alpha tab).
# gold_cci: its candle download goes on (gold_cci_tracker.store_candles), the real-money gold runner starts from it.
# crudeoilm_ma20, crudeoilm_keltner: the paper loop has not run them since 14 Oct 2026.
# crypto_xs is archived but NOT stopped: Crypto trend reads its candles and Crypto taker + trend its daily results.
STOPPED_BOOKS = frozenset({
    "theta_straddle", "theta_iron_fly", "sensex_alpha_inverted", "proposer_px", "proposer_v3", "proposer_v3_dt35",
    "proposer_v3_dt35_clock", "proposer_v4", "proposer_v5", "proposer_v5_dt25", "proposer_v6_dt25_f125", "gold_cci",
    "gold_cci_v2", "crypto_xs_c", "nifty_expiry_sale_B", "nifty_expiry_sale_B50",
    "crudeoilm_ma20", "crudeoilm_keltner",
})
STOPPED_ON = "27 Dec 2026"
STOPPED_EARLIER = {"crudeoilm_ma20": "14 Oct 2026", "crudeoilm_keltner": "14 Oct 2026"}


def archived_card(card_key: str, tab: str | None = None) -> bool:
    """True when a card does not belong on the Overview."""
    return card_key in ARCHIVED_CARDS or (tab or card_key) in ARCHIVE_TABS


def stopped_tab(tab: str) -> bool:
    return tab in STOPPED_BOOKS or (tab == "sensex_alpha" and "sensex_alpha_inverted" in STOPPED_BOOKS)


def stopped_on(tab: str) -> str:
    return STOPPED_EARLIER.get(tab, STOPPED_ON)
