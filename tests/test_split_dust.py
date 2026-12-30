"""A position a corporate action rescaled must still be able to reach flat.

100 + 257 shares under a 3-for-357 reverse split are exactly 3 shares, but each
lot is divided separately and neither quotient terminates, so the lots sum to 3
plus or minus a few units in the 50th digit. An exact comparison with zero then
leaves a finished trade open for ever, or opens a phantom one on the far side.
"""

from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.corporate import ActionType, CorporateAction, adjust_fills, adjust_transfers
from ledger.grouping import TransferError, group_fills
from ledger.pnl import compute_pnl
from ledger.types import AssetTransfer, Direction, Fill, FillSource, Side, TradeStatus

ACC = UUID("00000000-0000-0000-0000-0000000000a1")
INST = UUID("00000000-0000-0000-0000-0000000000b1")
MULTIPLIERS = {INST: Decimal(1)}


def _fill(side, qty, price, month, day=1):
    return Fill(
        id=uuid4(),
        account_id=ACC,
        instrument_id=INST,
        executed_at=datetime(2026, month, day, tzinfo=UTC),
        side=side,
        quantity=Decimal(qty),
        price=Decimal(price),
        fee=Decimal(0),
        fee_currency="USD",
        source=FillSource.CSV,
        venue_fill_id=None,
        is_estimated=False,
    )


def _reverse_split(num, den, month=3):
    return CorporateAction(
        instrument_id=INST,
        action_type=ActionType.REVERSE_SPLIT,
        ex_date=date(2026, month, 1),
        ratio_numerator=Decimal(num),
        ratio_denominator=Decimal(den),
    )


def _transfer(qty, month):
    return AssetTransfer(
        id=uuid4(),
        account_id=ACC,
        instrument_id=INST,
        occurred_at=datetime(2026, month, 1, tzinfo=UTC),
        quantity=Decimal(qty),
        market_value=None,
    )


def _residue(fills, expected):
    with localcontext() as ctx:
        ctx.prec = 200
        return sum((f.quantity for f in fills), Decimal(0)) - expected


def _pnl(group, fills):
    return compute_pnl(
        group.allocations,
        {f.id: f for f in fills},
        MULTIPLIERS,
        group.direction,
        transfers=group.transfers,
    )


# (shares after the split, sign of what the division leaves behind)
BOTH_SIGNS = pytest.mark.parametrize(("after", "sign"), [(3, 1), (2, -1)])


@BOTH_SIGNS
@pytest.mark.parametrize(
    ("entry", "exit_", "direction", "profit"),
    [
        (Side.BUY, Side.SELL, Direction.LONG, 1),
        (Side.SELL, Side.BUY, Direction.SHORT, -1),
    ],
)
def test_selling_every_split_share_closes_the_trade(
    after, sign, entry, exit_, direction, profit
):
    lots = [_fill(entry, "100", "1", 1), _fill(entry, "257", "1", 2)]
    adjusted = adjust_fills(lots, [_reverse_split(after, 357)])
    residue = _residue(adjusted, after)
    assert residue != 0 and (residue > 0) == (sign > 0), "setup must leave this residue"

    # 357 in at 1 each, 400 out: a gain of 43 long, a loss of 43 short.
    fills = [*adjusted, _fill(exit_, after, Decimal(400) / after, 4)]
    (group,) = group_fills(fills)
    assert group.status is TradeStatus.CLOSED
    assert group.direction is direction

    pnl = _pnl(group, fills)
    assert pnl.open_quantity == 0
    assert pnl.open_cost_basis == 0
    assert abs(pnl.realized_pnl - profit * 43) < Decimal("1E-15")


@BOTH_SIGNS
def test_transferring_out_every_split_share_closes_the_trade(after, sign):
    fills = adjust_fills(
        [_fill(Side.BUY, "100", "1", 1), _fill(Side.BUY, "257", "1", 2)],
        [_reverse_split(after, 357)],
    )
    residue = _residue(fills, after)
    assert residue != 0 and (residue > 0) == (sign > 0), "setup must leave this residue"

    (group,) = group_fills(fills, [_transfer(after, 4)])
    assert group.status is TradeStatus.CLOSED
    pnl = _pnl(group, fills)
    assert pnl.open_quantity == 0
    assert pnl.realized_pnl == 0


def test_a_new_position_after_the_close_is_a_separate_trade():
    fills = [
        *adjust_fills(
            [_fill(Side.BUY, "100", "1", 1), _fill(Side.BUY, "257", "1", 2)],
            [_reverse_split(3, 357)],
        ),
        _fill(Side.SELL, "3", "100", 4),
        _fill(Side.BUY, "5", "10", 5),
    ]
    first, second = group_fills(fills)
    assert first.status is TradeStatus.CLOSED
    assert second.status is TradeStatus.OPEN
    assert _pnl(second, fills).open_quantity == 5


@pytest.mark.parametrize("left", ["0.00000001", "1E-18"])
def test_a_real_remainder_however_small_stays_open(left):
    """1E-18 is the smallest unit any traded asset has (one wei)."""
    with localcontext() as ctx:
        ctx.prec = 50
        fills = [
            _fill(Side.BUY, "1", "100", 1),
            _fill(Side.SELL, Decimal(1) - Decimal(left), "100", 2),
        ]
    (group,) = group_fills(fills)
    assert group.status is TradeStatus.OPEN
    assert _pnl(group, fills).open_quantity == Decimal(left)


def test_transferring_out_really_more_than_is_held_is_still_refused():
    with pytest.raises(TransferError, match="exceeds"):
        group_fills([_fill(Side.BUY, "1", "100", 1)], [_transfer("1.000000000000000001", 2)])


@given(
    lots=st.lists(st.integers(min_value=1, max_value=100_000), min_size=1, max_size=12),
    after=st.integers(min_value=1, max_value=5_000),
    middle=st.integers(min_value=1, max_value=5_000),
    sold=st.integers(min_value=1, max_value=5_000),
)
def test_chained_splits_always_let_a_full_exit_close(lots, after, middle, sold):
    """Two actions in a row, and an exit in up to two sales."""
    total = sum(lots)
    fills = adjust_fills(
        [_fill(Side.BUY, q, "1", 1, day) for day, q in enumerate(lots, start=1)],
        [_reverse_split(middle, total, month=3), _reverse_split(after, middle, month=4)],
    )
    if sold < after:
        fills += [_fill(Side.SELL, sold, "1", 5), _fill(Side.SELL, after - sold, "1", 6)]
    else:
        fills += [_fill(Side.SELL, after, "1", 5)]
    (group,) = group_fills(fills)
    assert group.status is TradeStatus.CLOSED
    assert _pnl(group, fills).open_quantity == 0


def test_transfers_rescaled_by_the_same_split_close_the_trade():
    split = [_reverse_split(2, 357)]
    fills = adjust_fills(
        [_fill(Side.BUY, "100", "1", 1, 1), _fill(Side.BUY, "257", "1", 1, 2)], split
    )
    transfers = adjust_transfers([_transfer("357", 2)], split)
    (group,) = group_fills(fills, transfers)
    assert group.status is TradeStatus.CLOSED
