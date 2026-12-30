"""A symbol typed by hand must land on the instrument an import would use."""

from datetime import date
from decimal import Decimal

import pytest

from importers.fidelity import parse_option_symbol
from importers.typed_symbol import typed_instrument
from ledger.types import AssetClass, instrument_natural_key


@pytest.mark.parametrize(
    "typed",
    [
        "-ZZQ261120C7.5",  # as Fidelity prints it
        "ZZQ261120C7.5",
        " zzq261120c7.50 ",
        "ZZQ261120C00007500",  # OCC: strike in thousandths, eight digits
        "ZZQ   261120C00007500",  # OCC, padded to six characters
    ],
)
def test_every_spelling_of_an_option_is_the_contract_an_import_would_mint(typed):
    got = typed_instrument(typed)
    imported = parse_option_symbol("-ZZQ261120C7.5")
    assert instrument_natural_key(got) == instrument_natural_key(imported)
    # upsert_instrument repaints the symbol, so it has to match as well.
    assert got.symbol == imported.symbol
    assert got.asset_class is AssetClass.OPTION
    assert got.contract_multiplier == Decimal(100)
    assert (got.expiry, got.strike, got.option_right) == (
        date(2026, 11, 20),
        Decimal("7.5"),
        "call",
    )


def test_a_whole_strike_keeps_its_zeros():
    assert typed_instrument("ZZQ261120P00500000").symbol == "-ZZQ261120P500"


@pytest.mark.parametrize("symbol", ["ZZF", "zzf", "BRK.B", "BRK-B", "ISIN:US0000000001"])
def test_a_plain_symbol_is_still_a_share(symbol):
    got = typed_instrument(symbol)
    assert got.asset_class is AssetClass.EQUITY
    assert got.symbol == symbol.upper()


@pytest.mark.parametrize(
    "symbol", ["ZZQ 7.5C 11/20", "ZZQ Nov 20 2026 7.5 call", "-ZZQ", "ZZQ261340C7.5"]
)
def test_something_shaped_like_an_option_but_unreadable_is_refused(symbol):
    """Falling back to "share" would count it 100 times too small."""
    with pytest.raises(ValueError, match="-SPY261120C500"):
        typed_instrument(symbol)


def test_a_blank_symbol_is_refused():
    with pytest.raises(ValueError, match="blank"):
        typed_instrument("  ")
