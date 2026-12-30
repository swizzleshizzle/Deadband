"""A spinoff reaches only the shares held on its ex-date.

It moves part of their cost to the new shares. It must not hand out new shares
for ones already sold, nor change the profit those sales made.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from ledger.corporate import ActionType, CorporateAction, adjust_fills, adjust_transfers
from ledger.grouping import group_fills
from ledger.pnl import compute_pnl
from ledger.types import AssetTransfer, Fill, FillSource, Side

ACC, OTHER = UUID(int=1), UUID(int=9)
PARENT, CHILD, RENAMED, CHILD2 = (UUID(int=n) for n in (2, 3, 4, 5))
B, S = Side.BUY, Side.SELL
D = Decimal


def _fill(side, qty, price, month, instrument=PARENT, account=ACC) -> Fill:
    return Fill(
        id=uuid4(),
        account_id=account,
        instrument_id=instrument,
        executed_at=datetime(2026, month, 5, tzinfo=UTC),
        side=side,
        quantity=D(qty),
        price=D(price),
        fee=D(0),
        fee_currency="USD",
        source=FillSource.CSV,
        venue_fill_id=None,
        is_estimated=False,
    )


def _action(kind=ActionType.SPINOFF, month=6, source=PARENT, result=CHILD, num=1, den=10, f="0.2"):
    return CorporateAction(
        instrument_id=source,
        action_type=kind,
        ex_date=date(2026, month, 1),
        ratio_numerator=D(num),
        ratio_denominator=D(den),
        resulting_instrument_id=result,
        basis_allocation=D(f) if kind is ActionType.SPINOFF else None,
    )


def _ledger(fills, actions, transfers=()):
    """{instrument: (realized, open quantity, open cost)} summed over its trades."""
    adjusted = adjust_fills(fills, actions, transfers)
    by_id = {f.id: f for f in adjusted}
    ones = {f.instrument_id: D(1) for f in adjusted}
    out: dict = {}
    for g in group_fills(adjusted, adjust_transfers(transfers, actions)):
        pnl = compute_pnl(g.allocations, by_id, ones, g.direction, transfers=g.transfers)
        (instrument,) = g.instrument_ids
        old = out.get(instrument, (D(0), D(0), D(0)))
        out[instrument] = (
            old[0] + pnl.realized_pnl,
            old[1] + pnl.open_quantity,
            old[2] + pnl.open_cost_basis * pnl.open_quantity,  # stored per unit
        )
    return {k: tuple(round(v, 9) for v in vs) for k, vs in out.items()}


def test_a_position_sold_before_the_spinoff_is_not_touched():
    fills = [_fill(B, 100, 10, 1), _fill(S, 100, 12, 2)]
    assert adjust_fills(fills, [_action()]) == fills


def test_a_position_held_in_full_moves_part_of_its_cost():
    assert _ledger([_fill(B, 100, 10, 1)], [_action()]) == {
        PARENT: (0, 100, 800),
        CHILD: (0, 10, 200),
    }


def test_shares_sold_before_the_spinoff_keep_their_profit():
    """50 of 100 sold at +2 each is 100, with or without the spinoff."""
    fills = [_fill(B, 100, 10, 1), _fill(S, 50, 12, 2)]
    assert _ledger(fills, [_action()]) == {
        PARENT: (100, 50, 400),
        CHILD: (0, 5, 100),
    }


def test_a_sale_far_below_cost_before_the_spinoff():
    fills = [_fill(B, 100, 10, 1), _fill(S, 50, "0.01", 2)]
    assert _ledger(fills, [_action(f="0.9")])[PARENT] == (D("-499.5"), 50, 50)


def test_buying_again_after_a_partial_sale_uses_the_average_cost_held():
    """Held: 50 left of the first lot at 10, and 50 at 20. Cost 1,500."""
    fills = [_fill(B, 100, 10, 1), _fill(S, 50, 12, 2), _fill(B, 50, 20, 3)]
    assert _ledger(fills, [_action()]) == {
        PARENT: (100, 100, 1200),
        CHILD: (0, 10, 300),
    }


def test_an_earlier_round_trip_is_left_out_of_a_later_holding():
    done = [_fill(B, 30, 7, 1), _fill(S, 30, 9, 2)]
    held = _fill(B, 100, 10, 3)
    adjusted = adjust_fills([*done, held], [_action()])
    assert [f for f in adjusted if f.id in {d.id for d in done}] == done
    assert _ledger([*done, held], [_action()]) == {PARENT: (60, 100, 800), CHILD: (0, 10, 200)}


def test_shares_transferred_out_first_earn_nothing():
    out = AssetTransfer(
        id=uuid4(), account_id=ACC, instrument_id=PARENT, quantity=D(60), market_value=None,
        occurred_at=datetime(2026, 3, 5, tzinfo=UTC),
    )
    assert _ledger([_fill(B, 100, 10, 1)], [_action()], [out]) == {
        PARENT: (0, 40, 320),
        CHILD: (0, 4, 80),
    }


def test_a_short_position_is_left_alone():
    """Covering a short is a purchase, and used to earn new shares."""
    fills = [_fill(S, 100, 12, 1), _fill(B, 40, 10, 2)]
    assert adjust_fills(fills, [_action()]) == fills


def test_each_account_has_its_own_holding():
    sold = [_fill(B, 100, 10, 1), _fill(S, 100, 12, 2)]
    held = _fill(B, 100, 10, 1, account=OTHER)
    adjusted = adjust_fills([*sold, held], [_action()])
    children = [f for f in adjusted if f.instrument_id == CHILD]
    assert [(c.account_id, c.quantity) for c in children] == [(OTHER, D(10))]


@pytest.mark.parametrize(
    "later",
    [
        _action(ActionType.SPLIT, month=8, result=None, num=2, den=1),
        _action(ActionType.SYMBOL_CHANGE, month=8, result=RENAMED, num=1, den=1),
        _action(ActionType.MERGER, month=8, result=RENAMED, num=3, den=2),
    ],
)
def test_a_later_action_does_not_change_the_profit(later):
    fills = [_fill(B, 100, 10, 1), _fill(S, 50, 12, 2)]
    got = _ledger(fills, [_action(), later])
    (parent,) = [v for k, v in got.items() if k != CHILD]
    assert (parent[0], parent[2]) == (100, 400)
    assert got[CHILD] == (0, 5, 100)


def test_an_earlier_split_counts_shares_in_the_right_units():
    fills = [_fill(B, 50, 20, 1), _fill(S, 50, 12, 4)]
    split = _action(ActionType.SPLIT, month=3, result=None, num=2, den=1)
    assert _ledger(fills, [split, _action()]) == {PARENT: (100, 50, 400), CHILD: (0, 5, 100)}


def test_two_spinoffs_with_sales_in_between_conserve_the_cost():
    """Money in 1,000, money out 50*12 + 30*9 = 870. Whatever the split between
    trades, realized profit less remaining cost must be 870 - 1,000."""
    fills = [_fill(B, 100, 10, 1), _fill(S, 50, 12, 2), _fill(S, 30, 9, 7)]
    got = _ledger(fills, [_action(), _action(month=9, result=CHILD2, den=5, f="0.25")])
    # After the first: 50 at 8. The sale of 30 at 9 earns 30. 20 left at 8 = 160.
    assert got == {PARENT: (130, 20, 120), CHILD: (0, 5, 100), CHILD2: (0, 4, 40)}
    assert sum(v[0] - v[2] for v in got.values()) == D(870 - 1000)
