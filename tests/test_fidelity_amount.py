"""Fidelity rounds the price it prints; its Amount is the money that moved.

A fill must reproduce the Amount, and must go on being recognised by the
PRINTED price, which is what every fill already in a ledger was hashed on.
"""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from db.importing import _fill_dedupe_keys
from importers.base import content_hash
from importers.fidelity import FidelityImporter
from ledger.cash import CashFillRow, net_cash

ACC = UUID("00000000-0000-0000-0000-0000000000a1")
HEADER = "Run Date,Account Number,Action,Symbol,Description,Quantity,Price,Commission,Fees,Amount\n"


def _parse(*rows: str):
    return FidelityImporter().parse(HEADER + "\n".join(rows) + "\n")


def _row(verb, qty, price, amount, *, symbol="ZXCO", commission="", fees=""):
    return (
        f"01/15/2026,X12345678,{verb},{symbol},ZEPHYR EXPLORATION CO,"
        f"{qty},{price},{commission},{fees},{amount}"
    )


def _cash(fill) -> Decimal:
    return net_cash(
        [],
        [
            CashFillRow(
                side=fill.side,
                quantity=fill.quantity,
                price=fill.price,
                multiplier=fill.instrument.contract_multiplier,
                fee=fill.fee,
            )
        ],
    )


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row("YOU BOUGHT", 4000, 0.12, "-484.50"), id="buy"),
        pytest.param(_row("YOU SOLD", -4000, 0.12, "467.49", fees="0.01"), id="sell with a fee"),
        pytest.param(_row("YOU BOUGHT", 700, 0.33, "-233.10", commission="1.00"), id="buy + fee"),
        pytest.param(_row("REINVESTMENT", 0.013, 52.4, "-0.70"), id="rounded quantity"),
        pytest.param(
            _row(
                "YOU BOUGHT OPENING TRANSACTION", 3, 1.23, "-370.05",
                symbol="-ZXCO280121C100", commission="1.95", fees="0.10",
            ),
            id="option",
        ),
    ],
)
def test_a_fill_moves_exactly_the_cash_the_broker_reports(row):
    result = _parse(row)
    (fill,) = result.fills
    amount = Decimal(row.rsplit(",", 1)[1])
    assert abs(_cash(fill) - amount) < Decimal("1E-9")
    assert result.warnings == ()


def test_a_price_that_already_explains_the_amount_is_left_as_printed():
    (fill,) = _parse(_row("YOU BOUGHT", 3, "18.20", "-54.61", fees="0.01")).fills
    assert str(fill.price) == "18.20"


@pytest.mark.parametrize(
    "amount",
    [
        pytest.param("", id="blank"),
        pytest.param("0.00", id="zero"),
        pytest.param("not-a-number", id="garbled"),
        pytest.param("NaN", id="not finite"),
        pytest.param("484.50", id="wrong sign"),
        pytest.param("-4845.00", id="too far off to be rounding"),
        pytest.param("-459.98", id="just past the rounding limit"),
    ],
)
def test_an_amount_that_cannot_be_right_keeps_the_printed_price_and_says_so(amount):
    # 4000 at 0.12: rounding explains 460 to 500, give or take a cent, nothing outside it.
    result = _parse(_row("YOU BOUGHT", 4000, "0.12", amount))
    (fill,) = result.fills
    assert fill.price == Decimal("0.12")
    (warning,) = result.warnings
    assert "ZXCO" in warning and "Amount" in warning
    assert result.blocking == ()


def test_a_fee_larger_than_the_amount_keeps_the_printed_price():
    """The amount less the fee is negative; a price must not be."""
    result = _parse(_row("YOU BOUGHT", 1, "0.01", "-0.01", fees="0.02"))
    (fill,) = result.fills
    assert fill.price == Decimal("0.01")
    assert len(result.warnings) == 1


def test_a_missing_price_is_still_reported_when_the_amount_could_supply_one():
    result = _parse(_row("YOU BOUGHT", 10, "", "-0.04"))
    assert any("zero price" in w for w in result.warnings)


def test_the_dedupe_key_stays_on_the_printed_price():
    """The keys every ledger already holds. Two rows alike but for Amount must
    also keep counting as the first and second of one shape, not as two shapes."""
    result = _parse(
        _row("YOU BOUGHT", 4000, "0.12", "-484.50"),
        _row("YOU BOUGHT", 4000, "0.12", "-481.20"),
    )
    assert len({f.price for f in result.fills}) == 2
    when = datetime(2026, 1, 15, tzinfo=UTC)
    assert _fill_dedupe_keys(ACC, result.fills) == [
        (None, content_hash(ACC, when, "ZXCO", "buy", Decimal(4000), Decimal("0.12"), n))
        for n in (0, 1)
    ]
