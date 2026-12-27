"""Stable contract shared by the CRUDEOILM combination's selector, runner and execution gates."""
VERSION = "crudem_combo_v1"
ABI = "crudem-combo-c8-live-v1"
TRAILING_VERSION = "crudem_trailing_v1"
TRAILING_ABI = "crudem-ema-atr15-be15-trail075-live-v1"
ENGINE = "crudem_combo"


def selected(version):
    return version in (VERSION, TRAILING_VERSION)


def abi(version):
    return TRAILING_ABI if version == TRAILING_VERSION else ABI
