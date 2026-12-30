"""Fills that share a timestamp, which is every same-day pair from a venue that
exports a date with no time.

The true order is not in the data. What the ledger owes is a fixed convention
that never depends on a random id and never invents a short sale.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import permutations
from uuid import UUID

import pytest

from ledger.grouping import group_fills
from ledger.pnl import compute_pnl
from ledger.types import AssetTransfer, Direction, Fill, FillSource, Side, TradeStatus

ACC = UUID("00000000-0000-0000-0000-0000000000a1")
INST = UUID("00000000-0000-0000-0000-0000000000b1")
DAY = datetime(2026, 3, 2, tzinfo=UTC)
ONE = {INST: Decimal(1)}


def _fills(rows, ids) -> list[Fill]:
    """rows: (side, quantity, price, day offset). `ids` stands in for uuid4."""
    return [
        Fill(
            id=UUID(int=i),
            account_id=ACC,
            instrument_id=INST,
            executed_at=DAY + timedelta(days=day),
            side=side,
            quantity=Decimal(qty),
            price=Decimal(price),
            fee=Decimal(0),
            fee_currency="USD",
            source=FillSource.CSV,
            venue_fill_id=None,
            is_estimated=False,
        )
        for (side, qty, price, day), i in zip(rows, ids, strict=True)
    ]


def _outcomes(rows, transfers=()):
    """What the ledger says for every way the random ids could have fallen."""
    seen = set()
    for ids in permutations(range(1, len(rows) + 1)):
        fills = _fills(rows, ids)
        by_id = {f.id: f for f in fills}
        trades = []
        for g in group_fills(fills, transfers):
            pnl = compute_pnl(g.allocations, by_id, ONE, g.direction, transfers=g.transfers)
            trades.append((g.direction, g.status, pnl.gross_realized_pnl, pnl.open_quantity))
        seen.add(tuple(trades))
    return seen


B, S = Side.BUY, Side.SELL
LONG, SHORT = Direction.LONG, Direction.SHORT
OPEN, CLOSED = TradeStatus.OPEN, TradeStatus.CLOSED


def test_a_day_trade_is_a_long_trade_whatever_the_ids():
    assert _outcomes([(B, "1", "5", 0), (S, "1", "4", 0)]) == {
        ((LONG, CLOSED, Decimal(-1), Decimal(0)),)
    }


def test_a_day_trade_in_several_parts_is_one_trade():
    rows = [(B, "2", "5", 0), (B, "1", "8", 0), (S, "1", "9", 0), (S, "2", "9", 0)]
    assert _outcomes(rows) == {((LONG, CLOSED, Decimal(9), Decimal(0)),)}


def test_a_sale_and_a_buy_on_top_of_a_holding_uses_the_buys_first_convention():
    """Not a discovery about what happened: 1,000 would be right had the sale
    come first. The point is that it is one answer and not two."""
    rows = [(B, "100", "10", 0), (S, "100", "20", 1), (B, "100", "22", 1)]
    assert _outcomes(rows) == {((LONG, OPEN, Decimal(400), Decimal(100)),)}


def test_a_day_that_ends_short_is_still_short():
    rows = [(B, "1", "5", 0), (S, "3", "6", 0)]
    assert _outcomes(rows) == {
        (
            (LONG, CLOSED, Decimal(1), Decimal(0)),
            (SHORT, OPEN, Decimal(0), Decimal(2)),
        )
    }


def test_an_existing_short_adds_before_it_covers():
    """Mirror image: with a short held, buys-first would cross zero and invent
    a long trade."""
    rows = [(S, "1", "10", 0), (S, "1", "12", 1), (B, "2", "8", 1)]
    assert _outcomes(rows) == {((SHORT, CLOSED, Decimal(6), Decimal(0)),)}


def test_a_transfer_out_does_not_hide_a_later_short():
    """The holding left by transfer, so the position really is short by day 3
    and the short-side convention applies."""
    out = AssetTransfer(
        id=UUID(int=99),
        account_id=ACC,
        instrument_id=INST,
        occurred_at=DAY + timedelta(days=1),
        quantity=Decimal(5),
        market_value=None,
    )
    rows = [(B, "5", "10", 0), (S, "1", "10", 2), (S, "1", "12", 3), (B, "2", "8", 3)]
    outcomes = _outcomes(rows, [out])
    assert outcomes == {
        (
            (LONG, CLOSED, Decimal(0), Decimal(0)),
            (SHORT, CLOSED, Decimal(6), Decimal(0)),
        )
    }


def test_real_times_still_win():
    """The convention only breaks exact ties."""
    fills = _fills([(S, "1", "10", 0), (B, "1", "8", 0)], (1, 2))
    from dataclasses import replace

    fills[1] = replace(fills[1], executed_at=DAY + timedelta(minutes=1))
    (group,) = group_fills(fills)
    assert group.direction is SHORT


@pytest.mark.parametrize("ids", list(permutations((1, 2, 3))))
def test_the_first_allocation_is_the_one_that_opened_the_trade(ids):
    fills = _fills([(S, "2", "6", 0), (B, "1", "5", 0), (B, "1", "4", 0)], ids)
    (group,) = group_fills(fills)
    assert {f.id: f for f in fills}[group.allocations[0].fill_id].side is B
