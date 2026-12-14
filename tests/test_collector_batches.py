"""Quote calls stay within what Kite accepts: 500 names, and an address that is not too long."""
from urllib.parse import quote_plus

from collector import options_collector as oc


def _names(base, n):
    return [f"{base}{40000 + 100 * i}CE" for i in range(n)]


def test_nifty_and_sensex_calls_are_unchanged():
    for base, n in (("NFO:NIFTY26D15", 624), ("BFO:SENSEX26D17", 942)):
        names = _names(base, n)
        assert oc._batches(names) == [names[:500], names[500:]]


def test_banknifty_is_split_before_the_address_is_too_long():
    names = _names("NFO:BANKNIFTY26DEC", 560)
    batches = oc._batches(names)
    assert [x for b in batches for x in b] == names
    assert all(sum(len("i=&") + len(quote_plus(x)) for x in b) <= oc._MAX_QUERY_CHARS for b in batches)
    assert len(batches) == 2 and len(batches[0]) < 500


def test_no_symbols_no_calls():
    assert oc._batches([]) == []
