from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from db.accounts import UnknownAccountError, create_account
from db.corporate import add_action, remove_action
from db.fills import fetch_fills, insert_fills
from db.instruments import upsert_instrument
from db.positions import open_positions
from db.trades import UnattributableDerivedFillError, list_trades, regroup_account
from db.transfers import insert_transfers
from ledger.corporate import _spinoff_fill_id, adjust_fills
from ledger.types import AssetClass, AssetTransfer, Fill, FillSource, Instrument, Side
from tests.conftest import requires_db

# account_with_1800, zxcb and zxcc are fixtures, auto-discovered from conftest.py.
from tests.db.conftest import _fill, _merger, _spinoff, _split, _symbol_change

pytestmark = requires_db

T0 = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
# Deliberately earlier than T0 above (used by every other fixture in this
# file) and before the 2026-03-02 ex-date `_split` defaults to -- a fill
# executed on T0 would fall on the wrong side of the split and the
# split-dependent tests below would pass vacuously.
_SPLIT_T0 = datetime(2026, 2, 1, 9, 0, tzinfo=UTC)


async def seed(conn, specs):
    acc = await create_account(conn, name="T", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="SPY", quote_currency="USD"),
    )
    fills = [
        Fill(
            id=uuid4(),
            account_id=acc,
            instrument_id=inst,
            executed_at=T0 + timedelta(minutes=i * 10),
            side=side,
            quantity=Decimal(q),
            price=Decimal(p),
            fee=Decimal("0"),
            fee_currency="USD",
            source=FillSource.MANUAL,
            venue_fill_id=f"v{i}",
            is_estimated=False,
        )
        for i, (side, q, p) in enumerate(specs)
    ]
    await insert_fills(conn, fills)
    return acc


async def test_regroup_writes_one_closed_trade_with_pnl(conn):
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    assert await regroup_account(conn, acc) == 1
    trades = await list_trades(conn, acc)
    assert len(trades) == 1
    assert trades[0]["status"] == "closed"
    assert trades[0]["realized_pnl"] == Decimal("20")
    assert trades[0]["avg_entry"] == Decimal("100")


async def test_allocations_are_persisted(conn):
    acc = await seed(conn, [(Side.BUY, "2", "100"), (Side.SELL, "3", "110")])
    await regroup_account(conn, acc)
    rows = await conn.fetch(
        "SELECT tf.quantity FROM trade_fill tf "
        "JOIN trade t ON t.id = tf.trade_id WHERE t.account_id = $1 "
        "ORDER BY tf.quantity",
        acc,
    )
    quantities = sorted(r["quantity"] for r in rows)
    assert quantities == [Decimal("1"), Decimal("2"), Decimal("2")]


async def test_regroup_is_idempotent(conn):
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    await regroup_account(conn, acc)
    assert len(await list_trades(conn, acc)) == 1


async def test_regroup_preserves_user_authored_fields(conn):
    """The whole point of upserting instead of rebuilding. A routine re-import
    must never silently destroy hand-entered judgment."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)

    await conn.execute(
        """
        UPDATE trade SET notes = 'thesis: CPI hot', planned_risk = 50,
                         strategy_tag = 'orb', intent = 'trade'
         WHERE account_id = $1
        """,
        acc,
    )

    await regroup_account(conn, acc)

    t = (await list_trades(conn, acc))[0]
    assert t["notes"] == "thesis: CPI hot"
    assert t["planned_risk"] == Decimal("50")
    assert t["strategy_tag"] == "orb"
    assert t["realized_pnl"] == Decimal("20")  # derived value still refreshed
    assert t["r_multiple"] == Decimal("0.4")  # recomputed from planned_risk


async def test_regroup_keeps_the_same_trade_id_across_runs(conn):
    """A stable id is what lets subsystem B attach a thesis to a trade."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    first = (await list_trades(conn, acc))[0]["id"]
    await regroup_account(conn, acc)
    assert (await list_trades(conn, acc))[0]["id"] == first


async def test_appending_a_later_fill_updates_the_same_trade(conn):
    """Scaling into an open position must not create a second trade."""
    acc = await seed(conn, [(Side.BUY, "1", "100")])
    await regroup_account(conn, acc)
    original = (await list_trades(conn, acc))[0]["id"]

    # `instrument` has no account_id and no cascade path, so a prior manual CLI
    # run (or an earlier test that left rows behind) can leave it holding rows
    # this test never created. An unscoped "SELECT id FROM instrument LIMIT 1"
    # can silently bind to the wrong instrument instead of the SPY one this
    # account actually trades. Scope through `fill`, which does carry
    # account_id, the same rule tests/db/test_importing.py already documents
    # and follows.
    inst = await conn.fetchval("SELECT instrument_id FROM fill WHERE account_id = $1 LIMIT 1", acc)
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0 + timedelta(hours=2),
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("110"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="later",
                is_estimated=False,
            )
        ],
    )
    await regroup_account(conn, acc)

    trades = await list_trades(conn, acc)
    assert len(trades) == 1
    assert trades[0]["id"] == original
    assert trades[0]["avg_entry"] == Decimal("105")


async def test_regroup_does_not_touch_manual_trades(conn):
    """IMPORTANT 2 fix: the original version of this test flipped the account's
    only trade to manual, which empties `fills` and makes `regroup_account` hit
    its early-exit path without the auto pass ever running — the assertion
    passed for the wrong reason. A second instrument with its own live fill
    forces the auto pass to actually execute alongside the untouched manual
    trade."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    await conn.execute(
        "UPDATE trade SET grouping_mode = 'manual', notes = 'keep me' WHERE account_id = $1",
        acc,
    )

    other_inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="QQQ", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=other_inst,
                executed_at=T0 + timedelta(hours=5),
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("50"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="q1",
                is_estimated=False,
            )
        ],
    )

    written = await regroup_account(conn, acc)
    assert written == 1  # proves the auto pass actually ran, on the QQQ fill

    trades = await list_trades(conn, acc)
    assert len(trades) == 2
    manual = [t for t in trades if t["grouping_mode"] == "manual"]
    assert len(manual) == 1
    assert manual[0]["notes"] == "keep me"


async def test_intent_defaults_from_the_account(conn):
    acc = await create_account(
        conn, name="IRA", venue="manual", account_type="cash", default_intent="investment"
    )
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="VTI", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("250"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="x1",
                is_estimated=False,
            )
        ],
    )
    await regroup_account(conn, acc)
    assert (await list_trades(conn, acc))[0]["intent"] == "investment"


async def test_mixed_account_leaves_intent_unassigned(conn):
    acc = await create_account(
        conn, name="Brokerage", venue="manual", account_type="cash", default_intent="mixed"
    )
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="AAPL", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("200"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="y1",
                is_estimated=False,
            )
        ],
    )
    await regroup_account(conn, acc)
    assert (await list_trades(conn, acc))[0]["intent"] == "unassigned"


# --- Fix round 1 additions -------------------------------------------------
#
# CRITICAL 1: manual_fill_ids used to be computed BEFORE the protect-UPDATE ran
# (at the very end), so an orphaned trade's surviving fill got double-allocated
# to both the old (now-manual) trade and a freshly-grouped auto trade. Fixed by
# splitting the protection into Pass A (runs before manual_fill_ids is computed)
# and Pass B (runs after grouping, and drops stale allocations it protects).
#
# CRITICAL 2: three mutants of the amendment-2 protection survived the original
# suite with no test able to catch them. The tests below were each verified, in
# a scratch copy of db/trades.py, to fail under the corresponding mutant:
#
#   Mutant A — delete the Pass A and Pass B protect-UPDATEs entirely, leaving
#              only the final DELETE.
#   Mutant B — swap the order so DELETE runs before the protect-UPDATEs.
#   Mutant C — add `intent = EXCLUDED.intent` to the trade upsert's DO UPDATE SET.
#
# See task-10-report.md "Fix round 1" section for the exact diffs and captured
# failure output.
#
# FIX ROUND 2 UPDATE: the two-pass split above (Pass A before grouping, Pass B
# after) was itself a bug. Pass A excluded a protected trade's fills WHOLE via
# manual_fill_ids, but a zero-crossing fill can be only PARTLY that trade's —
# the rest belongs to a different trade that opens on the same fill. Excluding
# it whole starved that other trade of its share, which was then silently
# reaped by the final DELETE (0 over-allocations, 16/200 fuzz cases with an
# under-allocation — an open position disappeared). db/trades.py now uses a
# single protection step, AFTER grouping and BEFORE the final DELETE: every
# live fill is regrouped in full first (manual_fill_ids only ever excludes
# fills that were *already* manual going into this call), so there is nothing
# left to starve by the time a stale trade is converted to manual. A protected
# trade also has opening_fill_id and all derived P&L columns nulled — it owns
# zero fills, so leaving stale numbers on it would double-count against
# whatever trade its fills now belong to. Most of the Pass A/B tests above
# still pass unchanged against the unified code (the underlying behaviour they
# assert — a trade with content survives as manual, one without is deleted,
# protection runs before the final DELETE — did not change, only the
# mechanism); one (`test_orphaned_trade_with_notes_becomes_manual_and_survives_regroup`)
# had its expectations corrected below, because its old assertion that the
# surviving fill simply vanished was itself a symptom of the two-pass bug. See
# task-10-report.md "Fix round 2" for the zero-crossing repro and the fuzz run.


async def test_orphaned_trade_with_notes_becomes_manual_and_survives_regroup(conn):
    """Kills mutant A: without protection, this trade (orphaned by a deleted
    opening fill, carrying notes) is deleted instead of preserved.

    NOTE (fix round 2): the surviving SELL fill is NOT the deleted trade's alone
    — after its BUY opening fill is gone, that SELL fill must still be
    regrouped in full, forming its own new trade. (An earlier version of this
    test asserted `len(trades) == 1`, i.e. that the surviving fill vanished
    entirely — that was itself a symptom of the two-pass bug fix round 2
    corrected, not correct behaviour.)"""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", trade["id"])
    await conn.execute("DELETE FROM fill WHERE id = $1", trade["opening_fill_id"])

    await regroup_account(conn, acc)
    trades = await list_trades(conn, acc)
    assert len(trades) == 2
    protected = next(t for t in trades if t["id"] == trade["id"])
    assert protected["notes"] == "keep me"
    assert protected["grouping_mode"] == "manual"
    reformed = next(t for t in trades if t["id"] != trade["id"])
    assert reformed["grouping_mode"] == "auto"
    assert reformed["qty_opened"] == Decimal("1")  # the surviving SELL, fully accounted for

    # Idempotent under repeated regroup: no duplicate ever appears for either.
    await regroup_account(conn, acc)
    await regroup_account(conn, acc)
    trades = await list_trades(conn, acc)
    assert len(trades) == 2
    assert {t["id"] for t in trades} == {protected["id"], reformed["id"]}


async def test_orphaned_trade_without_user_content_is_deleted(conn):
    """The counterpart to the test above: a trade with nothing to protect is
    genuinely stale and must be reaped, not converted to manual."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    original = (await list_trades(conn, acc))[0]
    await conn.execute("DELETE FROM fill WHERE id = $1", original["opening_fill_id"])

    await regroup_account(conn, acc)

    ids = {t["id"] for t in await list_trades(conn, acc)}
    assert original["id"] not in ids


async def test_pass_b_protects_a_trade_orphaned_by_a_regroup_before_the_final_delete(conn):
    """Kills mutant B. Unlike the Pass A tests above (opening_fill_id IS NULL,
    protected before grouping even runs), this exercises Pass B: a backdated
    fill changes which fill opens the trade, so the *old* trade's
    opening_fill_id is still non-NULL but no longer matches any group's
    opening. If the final DELETE ever runs before Pass B's protect-UPDATE, this
    trade — despite carrying notes — is deleted before Pass B gets a chance to
    save it."""
    acc = await create_account(conn, name="T2", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="SPY", quote_currency="USD"),
    )
    f1 = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0 + timedelta(minutes=10),
        side=Side.BUY,
        quantity=Decimal("1"),
        price=Decimal("100"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="v1",
        is_estimated=False,
    )
    sell = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0 + timedelta(minutes=20),
        side=Side.SELL,
        quantity=Decimal("1"),
        price=Decimal("120"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="v2",
        is_estimated=False,
    )
    await insert_fills(conn, [f1, sell])
    await regroup_account(conn, acc)
    original = (await list_trades(conn, acc))[0]
    assert original["opening_fill_id"] == f1.id
    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", original["id"])

    # A fill executed BEFORE f1 rewrites the grouping: the trade never returns to
    # flat (BUY 1 + BUY 1 - SELL 1 = open long 1), so f0/f1/sell merge into one
    # open trade whose opening allocation is now f0, not f1.
    f0 = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0,
        side=Side.BUY,
        quantity=Decimal("1"),
        price=Decimal("90"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="v0",
        is_estimated=False,
    )
    await insert_fills(conn, [f0])
    await regroup_account(conn, acc)

    trades = {t["id"]: t for t in await list_trades(conn, acc)}
    assert original["id"] in trades, "the notes-carrying trade must survive, not be deleted"
    protected = trades[original["id"]]
    assert protected["grouping_mode"] == "manual"
    assert protected["notes"] == "keep me"

    new_trade = next(t for t in trades.values() if t["id"] != original["id"])
    assert new_trade["opening_fill_id"] == f0.id
    assert new_trade["qty_opened"] == Decimal("2")

    # The protected trade's stale allocations must be gone — f1 and sell now
    # belong only to the new trade, never both.
    rows = await conn.fetch(
        """
        SELECT f.id, f.quantity AS fill_qty, COALESCE(SUM(tf.quantity), 0) AS allocated
          FROM fill f
          LEFT JOIN trade_fill tf ON tf.fill_id = f.id
         WHERE f.account_id = $1
         GROUP BY f.id, f.quantity
        """,
        acc,
    )
    for r in rows:
        assert r["allocated"] == r["fill_qty"]


async def test_intent_override_survives_regroup(conn):
    """Kills mutant C: if the trade upsert's DO UPDATE SET ever writes
    `intent = EXCLUDED.intent` unconditionally, a user's override is silently
    clobbered back to the account's default on the very next regroup."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    await conn.execute("UPDATE trade SET intent = 'investment' WHERE id = $1", trade["id"])

    await regroup_account(conn, acc)

    updated = (await list_trades(conn, acc))[0]
    assert updated["intent"] == "investment"


async def test_pass_a_protection_does_not_double_allocate_fills(conn):
    """CRITICAL 1's exact reproduction: after an orphaned trade with notes is
    protected, the fill it still shares with a new auto trade must be allocated
    exactly once — never zero, never twice — across repeated regroups."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", trade["id"])
    await conn.execute("DELETE FROM fill WHERE id = $1", trade["opening_fill_id"])

    for i in range(4):
        await regroup_account(conn, acc)
        rows = await conn.fetch(
            """
            SELECT f.id, f.quantity AS fill_qty, COALESCE(SUM(tf.quantity), 0) AS allocated
              FROM fill f
              LEFT JOIN trade_fill tf ON tf.fill_id = f.id
             WHERE f.account_id = $1
             GROUP BY f.id, f.quantity
            """,
            acc,
        )
        for r in rows:
            assert r["allocated"] == r["fill_qty"], (
                f"regroup #{i + 1}: fill {r['id']} fill_qty={r['fill_qty']} "
                f"allocated={r['allocated']} INVARIANT VIOLATED"
            )


async def test_regroup_removes_stale_auto_trades_when_all_fills_are_deleted(conn):
    """IMPORTANT 1: the old early `if not fills: return 0` skipped cleanup
    entirely, so an account whose fills were all deleted kept reporting phantom
    auto trades with stale P&L forever."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    assert len(await list_trades(conn, acc)) == 1

    await conn.execute("DELETE FROM fill WHERE account_id = $1", acc)
    await regroup_account(conn, acc)

    assert await list_trades(conn, acc) == []


async def test_primary_underlying_rolls_options_up_to_their_stock(conn):
    """IMPORTANT 3: primary_underlying must store COALESCE(underlying, symbol),
    not the bare instrument symbol — otherwise an option's contract string
    ('SPY 260821C00500000') never rolls up with its stock's own trades."""
    acc = await create_account(conn, name="Opt", venue="manual", account_type="cash")
    opt = await upsert_instrument(
        conn,
        Instrument(
            id=None,
            asset_class=AssetClass.OPTION,
            symbol="SPY 260821C00500000",
            quote_currency="USD",
            underlying="SPY",
            strike=Decimal("500"),
            expiry=datetime(2026, 8, 21, tzinfo=UTC).date(),
            option_right="call",
            contract_multiplier=Decimal("100"),
        ),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=opt,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("5"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="o1",
                is_estimated=False,
            )
        ],
    )
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    assert trade["primary_underlying"] == "SPY"


# --- Fix round 2 additions -------------------------------------------------


async def test_protection_does_not_starve_the_other_side_of_a_zero_crossing_fill(conn):
    """The exact bug fix-round-2 found: a fill that both closes one trade and
    opens another is only PARTLY the closing trade's. The old two-pass version
    (Pass A before grouping) excluded such a fill WHOLE whenever the closing
    trade got protected, starving the opening trade of its own share — which
    was then silently reaped by the final DELETE. SELL 1 @100 opens a short of
    1; BUY 5 @90 closes that short (1) and opens a long of 4 on the very same
    fill. Verified to fail against the two-pass code from fix round 1 (see
    task-10-report.md "Fix round 2" for the captured failure)."""
    acc = await create_account(conn, name="ZeroCross", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="SPY", quote_currency="USD"),
    )
    sell = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0,
        side=Side.SELL,
        quantity=Decimal("1"),
        price=Decimal("100"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="s1",
        is_estimated=False,
    )
    buy = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0 + timedelta(minutes=10),
        side=Side.BUY,
        quantity=Decimal("5"),
        price=Decimal("90"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="b1",
        is_estimated=False,
    )
    await insert_fills(conn, [sell, buy])
    await regroup_account(conn, acc)

    trades = await list_trades(conn, acc)
    assert len(trades) == 2
    closed = next(t for t in trades if t["status"] == "closed")
    opened = next(t for t in trades if t["status"] == "open")
    assert opened["qty_opened"] == Decimal("4")

    # Protect the closed trade: give it notes, then delete ITS opening fill
    # (the SELL). The BUY fill — shared between both trades — stays live.
    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", closed["id"])
    await conn.execute("DELETE FROM fill WHERE id = $1", closed["opening_fill_id"])

    await regroup_account(conn, acc)

    rows = await conn.fetch(
        """
        SELECT f.id, f.quantity AS fill_qty, COALESCE(SUM(tf.quantity), 0) AS allocated
          FROM fill f
          LEFT JOIN trade_fill tf ON tf.fill_id = f.id
         WHERE f.account_id = $1
         GROUP BY f.id, f.quantity
        """,
        acc,
    )
    for r in rows:
        assert r["allocated"] == r["fill_qty"], (
            f"fill {r['id']} fill_qty={r['fill_qty']} allocated={r['allocated']} INVARIANT VIOLATED"
        )
    # The full net position from the one remaining fill (BUY 5) must still be
    # accounted for somewhere — not silently reduced to the stale 1 the closed
    # trade used to hold.
    assert sum(r["allocated"] for r in rows) == Decimal("5")


async def test_protected_trade_contributes_no_pnl(conn):
    """A protected trade owns zero fills after protection; leaving stale P&L on
    it would double-count against whatever trade its fills now belong to. Its
    own derived columns must all be NULL, and the account-wide sum of
    realized_pnl must reflect only the live trades."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    assert trade["realized_pnl"] == Decimal("20")

    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", trade["id"])
    await conn.execute("DELETE FROM fill WHERE id = $1", trade["opening_fill_id"])
    await regroup_account(conn, acc)

    trades = await list_trades(conn, acc)
    protected = next(t for t in trades if t["id"] == trade["id"])
    assert protected["grouping_mode"] == "manual"
    assert protected["realized_pnl"] is None
    assert protected["gross_realized_pnl"] is None
    assert protected["qty_opened"] is None
    assert protected["qty_closed"] is None
    assert protected["avg_entry"] is None
    assert protected["avg_exit"] is None
    assert protected["fees_total"] is None
    assert protected["fees_realized"] is None
    assert protected["open_quantity"] is None
    assert protected["open_cost_basis"] is None
    assert protected["r_multiple"] is None
    # NOT NULL DEFAULT FALSE -- unlike the columns above, NULL isn't available.
    # A trade owning zero live fills has nothing estimated about it, so
    # protection resets this to FALSE rather than leaving a stale True.
    assert protected["is_estimated"] is False

    # The surviving fill (the SELL) forms a brand-new open short with no
    # realized P&L yet, so the account-wide total must be exactly zero — not
    # the stale 20 the protected row used to hold.
    live_total = sum(
        (t["realized_pnl"] for t in trades if t["realized_pnl"] is not None), Decimal("0")
    )
    assert live_total == Decimal("0")


async def test_protected_trades_opening_fill_id_is_released(conn):
    """opening_fill_id must be freed on protection so a later regroup that
    happens to re-derive the same fill as an opening allocation creates a
    fresh trade rather than colliding with, and silently mutating, the
    protected manual row via ON CONFLICT."""
    acc = await seed(conn, [(Side.BUY, "1", "100"), (Side.SELL, "1", "120")])
    await regroup_account(conn, acc)
    trade = (await list_trades(conn, acc))[0]
    opening = trade["opening_fill_id"]
    inst = await conn.fetchval("SELECT instrument_id FROM fill WHERE id = $1", opening)

    await conn.execute("UPDATE trade SET notes = 'keep me' WHERE id = $1", trade["id"])

    # A backdated fill changes the grouping: opening_fill_id stays live but no
    # longer opens anything, so the trade gets protected via the "no longer
    # matches any group's opening" branch.
    earlier = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0 - timedelta(minutes=30),
        side=Side.BUY,
        quantity=Decimal("1"),
        price=Decimal("80"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="earlier",
        is_estimated=False,
    )
    await insert_fills(conn, [earlier])
    await regroup_account(conn, acc)

    protected = next(t for t in await list_trades(conn, acc) if t["id"] == trade["id"])
    assert protected["grouping_mode"] == "manual"
    assert protected["opening_fill_id"] is None

    # Remove the backdated fill so the original opening fill would, on its
    # own, re-derive the exact same opening allocation as before.
    await conn.execute("DELETE FROM fill WHERE id = $1", earlier.id)
    await regroup_account(conn, acc)

    still_protected = next(t for t in await list_trades(conn, acc) if t["id"] == trade["id"])
    assert still_protected["grouping_mode"] == "manual"
    assert still_protected["notes"] == "keep me"
    assert still_protected["opening_fill_id"] is None
    assert still_protected["realized_pnl"] is None

    # A brand-new trade formed instead, entirely separate from the protected one.
    new_trade = next(t for t in await list_trades(conn, acc) if t["opening_fill_id"] == opening)
    assert new_trade["id"] != trade["id"]


# --- Task 1: quantity-aware exclusion in group_fills -------------------------
#
# Fix round 3 had added test_regroup_refuses_a_manual_trade_holding_a_partial_fill,
# asserting regroup_account raised NotImplementedError for exactly this scenario
# (a manual trade holding only part of a zero-crossing fill). Task 1 replaced
# that hard failure with quantity-aware exclusion (db/trades.py now reduces a
# fill's available quantity by what manual trades hold, instead of excluding it
# whole), so that assertion is obsolete and was deleted rather than left
# skipped or xfailed. The test below covers the same scenario's new, correct
# behavior.


async def test_partial_manual_allocation_leaves_the_remainder_groupable(conn):
    """SELL 1 @100 then BUY 5 @90 closes a short of 1 and opens a long of 4.
    Marking the closed short manual must not strand the open long of 4: the
    BUY fill is only 1/5 the manual trade's, and the other 4 must regroup.

    Asserts on the surviving open quantity, not on a trade count -- a count of
    2 would also hold if the remainder were grouped with the wrong quantity.
    """
    acc = await create_account(conn, name="PartialManual2", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="SPY", quote_currency="USD"),
    )
    sell = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0,
        side=Side.SELL,
        quantity=Decimal("1"),
        price=Decimal("100"),
        fee=Decimal("1.00"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="s1",
        is_estimated=False,
    )
    buy = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=T0 + timedelta(minutes=10),
        side=Side.BUY,
        quantity=Decimal("5"),
        price=Decimal("90"),
        fee=Decimal("5.00"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="b1",
        is_estimated=False,
    )
    await insert_fills(conn, [sell, buy])
    await regroup_account(conn, acc)

    closed = next(t for t in await list_trades(conn, acc) if t["status"] == "closed")
    await conn.execute("UPDATE trade SET grouping_mode = 'manual' WHERE id = $1", closed["id"])

    await regroup_account(conn, acc)  # must not raise

    rows = await conn.fetch(
        "SELECT qty_opened, qty_closed, status FROM trade WHERE account_id = $1", acc
    )
    open_qty = sum(r["qty_opened"] - r["qty_closed"] for r in rows if r["status"] == "open")
    assert open_qty == Decimal("4")
    total_allocated = await conn.fetchval(
        "SELECT sum(quantity) FROM trade_fill WHERE fill_id = $1", buy.id
    )
    assert total_allocated == Decimal("5")

    # Fee conservation: the sum of fees_total across every trade in the account
    # must equal the fee actually paid across the fills that fund them, no
    # matter how a fill's quantity was split between a manual holder and the
    # auto-grouped remainder. When a fill is partly held by a manual trade,
    # db/trades.py hands the pure grouper a quantity-reduced copy of that fill
    # (`remaining = f.quantity - manual_held...`); if the fee isn't prorated
    # alongside the quantity, compute_pnl's `fee_share = f.fee * qty /
    # f.quantity` uses the reduced quantity as its own denominator and the
    # auto remainder absorbs the fill's ENTIRE fee on top of whatever the
    # manual trade already recorded for it -- manufacturing fee out of thin
    # air. Here: sell fee 1.00 + buy fee 5.00 = 6.00 paid; a broken prorate
    # inflates the account total to 7.00 (manual trade's frozen 2.00, which
    # already counted 1.00 of the buy fill's fee, plus the reduced-quantity
    # remainder wrongly absorbing the buy fill's full 5.00 instead of its
    # rightful 4.00 share).
    total_fees_paid = sell.fee + buy.fee
    total_fees_total = await conn.fetchval(
        "SELECT sum(fees_total) FROM trade WHERE account_id = $1", acc
    )
    assert total_fees_total == total_fees_paid


# --- Task 5: persist open_quantity, open_cost_basis, fees_realized ---------


async def test_regroup_persists_derived_pnl_columns(conn):
    """unrealized_pnl() must be able to read its inputs from the database
    without re-running the grouper. Asserts on values, not on non-NULL --
    a column written as 0 would satisfy a NOT NULL check and still be wrong."""
    acc = await create_account(conn, name="t", venue="fidelity", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ACME", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("4"),
                price=Decimal("100"),
                fee=Decimal("8"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="b1",
                is_estimated=False,
            ),
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0 + timedelta(minutes=10),
                side=Side.SELL,
                quantity=Decimal("1"),
                price=Decimal("120"),
                fee=Decimal("2"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="s1",
                is_estimated=False,
            ),
        ],
    )

    await regroup_account(conn, acc)

    row = await conn.fetchrow(
        """SELECT open_quantity, open_cost_basis, fees_realized, realized_pnl,
                  gross_realized_pnl
             FROM trade WHERE account_id = $1""",
        acc,
    )
    assert row["open_quantity"] == Decimal("3")
    assert row["open_cost_basis"] == Decimal("102")        # 100 + 8/4
    assert row["fees_realized"] == Decimal("4")            # 2 exit + 8 * 1/4
    assert row["realized_pnl"] == row["gross_realized_pnl"] - row["fees_realized"]


async def test_regroup_persists_derived_pnl_columns_for_short(conn):
    """SHORT open_cost_basis carries the entry fee SUBTRACTED (net sale
    proceeds), not added -- the opposite sign from the LONG case above. The
    round-trip through the database is what's under test: a sign flip in
    persistence would not be caught by a long-only test."""
    acc = await create_account(conn, name="t", venue="fidelity", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ACME", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.SELL,
                quantity=Decimal("4"),
                price=Decimal("100"),
                fee=Decimal("8"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="s1",
                is_estimated=False,
            ),
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0 + timedelta(minutes=10),
                side=Side.BUY,
                quantity=Decimal("1"),
                price=Decimal("80"),
                fee=Decimal("2"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="b1",
                is_estimated=False,
            ),
        ],
    )

    await regroup_account(conn, acc)

    row = await conn.fetchrow(
        """SELECT open_quantity, open_cost_basis, fees_realized, realized_pnl,
                  gross_realized_pnl
             FROM trade WHERE account_id = $1""",
        acc,
    )
    assert row["open_quantity"] == Decimal("3")
    assert row["open_cost_basis"] == Decimal("98")         # 100 - 8/4 (subtracted for SHORT)
    assert row["fees_realized"] == Decimal("4")             # 2 exit + 8 * 1/4
    assert row["realized_pnl"] == row["gross_realized_pnl"] - row["fees_realized"]


async def test_a_trade_containing_an_estimated_fill_is_itself_estimated(conn):
    """Any estimated fill taints the trade: an opening-balance fill makes the
    whole trade's P&L an estimate, so spec 4 excludes it from R-multiple and
    win-rate. Uses ANY, not ALL -- one estimated leg is enough."""
    acc = await create_account(conn, name="t", venue="fidelity", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ACME", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("5"),
                price=Decimal("100"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="b1",
                is_estimated=True,
            ),
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0 + timedelta(minutes=10),
                side=Side.SELL,
                quantity=Decimal("5"),
                price=Decimal("110"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="s1",
                is_estimated=False,
            ),
        ],
    )

    await regroup_account(conn, acc)

    assert await conn.fetchval(
        "SELECT is_estimated FROM trade WHERE account_id = $1", acc
    ) is True


async def test_a_trade_of_only_exact_fills_is_not_estimated(conn):
    """Negative control: without it the test above passes for a function that
    hardcodes True."""
    acc = await seed(conn, [(Side.BUY, "5", "100"), (Side.SELL, "5", "110")])

    await regroup_account(conn, acc)

    assert await conn.fetchval(
        "SELECT is_estimated FROM trade WHERE account_id = $1", acc
    ) is False


async def test_a_trade_with_an_estimated_closing_fill_is_also_estimated(conn):
    """The rollup is ANY over every constituent fill, not just the opening
    fill's flag -- an exact opening leg followed by an estimated closing leg
    must still taint the trade."""
    acc = await create_account(conn, name="t", venue="fidelity", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ACME", quote_currency="USD"),
    )
    await insert_fills(
        conn,
        [
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0,
                side=Side.BUY,
                quantity=Decimal("5"),
                price=Decimal("100"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="b1",
                is_estimated=False,
            ),
            Fill(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                executed_at=T0 + timedelta(minutes=10),
                side=Side.SELL,
                quantity=Decimal("5"),
                price=Decimal("110"),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.MANUAL,
                venue_fill_id="s1",
                is_estimated=True,
            ),
        ],
    )

    await regroup_account(conn, acc)

    assert await conn.fetchval(
        "SELECT is_estimated FROM trade WHERE account_id = $1", acc
    ) is True


# --- Item 7: an unknown account_id used to reach TradeIntent(None) ----------


async def test_regroup_account_names_the_unknown_account_id(conn):
    """Fails if regroup_account still feeds a no-match fetchval's None straight
    into TradeIntent(None): that raises `ValueError: None is not a valid
    TradeIntent`, which names no account at all — the opposite of a clean
    error. cmd_import already handles this properly via get_account; this is
    the same treatment for regroup_account (and, through it, cmd_regroup)."""
    bogus = uuid4()
    with pytest.raises(UnknownAccountError, match=str(bogus)):
        await regroup_account(conn, bogus)


# --- Task 2: corporate actions applied in regroup_account -------------------
#
# `account_with_1800` and `_split` come from tests/db/conftest.py (Task 1),
# not from this file -- see the import at the top. `partly_manual_account`
# stays local here: this file is its only consumer.


@pytest_asyncio.fixture
async def partly_manual_account(conn):
    """One account, one BUY fill of 1800 on a fabricated ZXCO equity executed
    before the 2026-03-02 ex-date, with a manual trade permanently holding
    1200 of it -- so only 600 reaches the auto grouper and, after a 1:6
    split, 100.

    Built by direct INSERT rather than by flipping an auto-grouped trade to
    manual: a single BUY fill has no zero-crossing for regroup_account to
    split on its own, so the only way to get a manual trade holding PART of
    it is to construct the trade and its trade_fill allocation by hand, the
    same way tests/db/test_cli.py's protected-trade fixtures do."""
    acc = await create_account(conn, name="PartlyManual", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ZXCO", quote_currency="USD"),
    )
    fill = Fill(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        executed_at=_SPLIT_T0,
        side=Side.BUY,
        quantity=Decimal("1800"),
        price=Decimal("0.05"),
        fee=Decimal("0"),
        fee_currency="USD",
        source=FillSource.MANUAL,
        venue_fill_id="zx-partial",
        is_estimated=False,
    )
    await insert_fills(conn, [fill])

    trade_id = await conn.fetchval(
        """
        INSERT INTO trade (account_id, direction, status, opened_at,
                            open_quantity, open_cost_basis, grouping_mode, notes)
        VALUES ($1, 'long', 'open', $2, $3, $4, 'manual', 'manual hold')
        RETURNING id
        """,
        acc,
        _SPLIT_T0,
        Decimal("1200"),
        Decimal("0.05"),
    )
    await conn.execute(
        "INSERT INTO trade_fill (trade_id, fill_id, account_id, quantity) VALUES ($1,$2,$3,$4)",
        trade_id,
        fill.id,
        acc,
        Decimal("1200"),
    )
    return acc, inst


async def test_a_stored_reverse_split_reaches_the_position(conn, account_with_1800):
    """The whole point of the subsystem. Before this wiring, adjust_fills was
    never called anywhere in production code -- an action could be stored and
    would change nothing."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _split(instrument_id))
    await regroup_account(conn, account_id)
    (position,) = await open_positions(conn, account_id)
    assert position.quantity == Decimal(300)


async def test_removing_the_action_restores_the_original_quantity(conn, account_with_1800):
    """Derived at read time, so removal is a genuine undo rather than a second
    restatement.

    The intermediate 300 is what makes this test bind, and it is not decoration:
    without it, deleting the `adjust_fills` call from `db/trades.py` turns every
    step here into a no-op and the closing 1800 stays true -- the test would
    pass under its own designated mutant, pinning nothing about removal being an
    undo. Same guard, for the same reason, as
    test_corporate_remove_undoes_the_adjustment in tests/db/test_cli.py.
    """
    account_id, instrument_id = account_with_1800
    action_id = await add_action(conn, _split(instrument_id))
    await regroup_account(conn, account_id)
    (adjusted,) = await open_positions(conn, account_id)
    assert adjusted.quantity == Decimal(300)
    await remove_action(conn, action_id)
    await regroup_account(conn, account_id)
    (position,) = await open_positions(conn, account_id)
    assert position.quantity == Decimal(1800)


async def test_the_stored_fill_is_never_rewritten(conn, account_with_1800):
    """Fills are ground truth. The adjustment is a view over them, and writing
    it back would make the action impossible to undo and double-apply on the
    next regroup."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _split(instrument_id))
    await regroup_account(conn, account_id)
    (fill,) = await fetch_fills(conn, account_id)
    assert fill.quantity == Decimal(1800)


async def test_a_fill_partly_held_by_a_manual_trade_is_not_dropped(
    conn, partly_manual_account
):
    """The ordering test. trade_fill quantities are in pre-split units, so
    adjusting BEFORE the manual reduction compares 300 against a holding of
    1200, yields a negative remainder, and drops the fill from the ledger
    entirely. Reversing the two steps must turn this red.

    Ruling C: `positions != []` is too weak here -- the account also holds a
    permanent manual trade (1200 of the fill), and because that trade's
    opening_fill_id is NULL, open_positions reports it as its OWN unvaluable
    row (instrument_id falls back to the trade's own id, per
    db/positions.py), keyed separately from the auto-grouped ZXCO row. That
    row alone satisfies `positions != []` even when the auto-grouped fill
    has vanished entirely -- exactly the failure this test exists to catch.
    So this asserts on the ZXCO row specifically: 1800 - 1200 = 600 reaches
    the grouper, and a 1:6 split takes that to 100."""
    account_id, instrument_id = partly_manual_account
    await add_action(conn, _split(instrument_id))
    await regroup_account(conn, account_id)
    positions = await open_positions(conn, account_id)
    zxco = next(p for p in positions if p.instrument_id == instrument_id)
    assert zxco.quantity == Decimal(100)


async def test_an_account_with_no_actions_is_unaffected(conn, account_with_1800):
    account_id, _instrument_id = account_with_1800
    await regroup_account(conn, account_id)
    (position,) = await open_positions(conn, account_id)
    assert position.quantity == Decimal(1800)


# After both spinoff ex-dates used below, so a fill dated with it is deterministically
# ordered AFTER the synthetic child in grouping. tests/db/conftest.py's _fill defaults
# to a time before the ex-dates, and two fills sharing a timestamp are ordered by
# str(id) -- which for a uuid4 SELL is a coin toss between closing the spun-off long
# and opening its own short.
_AFTER_EX_DATE = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)

# An hour after conftest's _T0, and so after the synthetic child a spinoff mints
# from a fill dated _T0 -- but still before the 2026-04-02 ex-date of the chained
# spinoff below, which has to apply to it. Same hazard _AFTER_EX_DATE exists for:
# a real fill sharing a timestamp with a derived one leaves group_fills' str(id)
# tie-break to decide which of the two UPSERT constants that trade exercises.
_AFTER_THE_CHILD = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)


async def test_a_spinoff_survives_a_second_regroup(conn, account_with_1800, zxcb):
    """THE reaping test. Both the protection UPDATE and the final DELETE treat
    opening_fill_id IS NULL as stale, and a derived trade has no opening fill by
    construction -- so it is written and then reaped by the very next statement.

    The SECOND regroup is not what catches that (the reap runs inside the same
    call, so the single-regroup tests below redden too). It is here because it is
    the only coverage of the two ON CONFLICT paths a derived trade takes on a
    re-run: _TRADE_UPSERT_ON_DERIVED's
    `ON CONFLICT (account_id, opening_derived_fill_id)` target and derived_fill's
    `ON CONFLICT (id) DO UPDATE`. Both are no-ops on a first pass with an empty
    table; a wrong conflict target raises UniqueViolationError only on the
    second."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _spinoff(instrument_id, zxcb))
    await regroup_account(conn, account_id)
    await regroup_account(conn, account_id)
    positions = await open_positions(conn, account_id)
    assert {p.instrument_id for p in positions} == {instrument_id, zxcb}


async def test_a_spinoff_creates_the_child_position(conn, account_with_1800, zxcb):
    """1800 shares, 1:10 spinoff, 37.5% of basis allocated -> 180 shares of ZXCB."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _spinoff(instrument_id, zxcb))
    await regroup_account(conn, account_id)
    positions = {p.instrument_id: p for p in await open_positions(conn, account_id)}
    assert positions[zxcb].quantity == Decimal(180)
    assert positions[instrument_id].quantity == Decimal(1800)


async def test_removing_a_spinoff_removes_its_derived_fill(conn, account_with_1800, zxcb):
    """Derived rows must not outlive the action that produced them, or removal
    stops being a genuine undo and becomes a second restatement."""
    account_id, instrument_id = account_with_1800
    action_id = await add_action(conn, _spinoff(instrument_id, zxcb))
    await regroup_account(conn, account_id)
    assert await conn.fetchval(
        "SELECT count(*) FROM derived_fill WHERE account_id = $1", account_id
    ) == 1
    await remove_action(conn, action_id)
    await regroup_account(conn, account_id)
    assert await conn.fetchval(
        "SELECT count(*) FROM derived_fill WHERE account_id = $1", account_id
    ) == 0
    (position,) = await open_positions(conn, account_id)
    assert position.instrument_id == instrument_id


async def test_a_derived_fill_no_longer_produced_is_reaped(conn, account_with_1800, zxcb):
    """The removal test above cannot see the reap at all: derived_fill.
    corporate_action_id is ON DELETE CASCADE, so deleting the action takes the
    row with it whether or not regroup_account reaps anything. (Verified --
    deleting the reap leaves that test green.) A derived fill also goes stale
    while BOTH its action and its parent fill still exist, and no cascade covers
    that: here the parent fill is taken over whole by a manual trade, so the
    fill never reaches adjust_fills and this run produces no derived fill at
    all. Only the reap can remove the row left behind by the previous run."""
    account_id, instrument_id = account_with_1800
    action_id = await add_action(conn, _spinoff(instrument_id, zxcb))
    await regroup_account(conn, account_id)
    assert await conn.fetchval(
        "SELECT count(*) FROM derived_fill WHERE account_id = $1", account_id
    ) == 1

    # The ZXCO trade already holds the whole 1800 of the fill through trade_fill;
    # making it manual is what puts the fill wholly out of the auto pass's reach.
    # Direct UPDATE for the same reason partly_manual_account uses direct
    # INSERTs: manual grouping has no db/ entry point yet.
    await conn.execute(
        "UPDATE trade SET grouping_mode = 'manual' "
        " WHERE account_id = $1 AND opening_fill_id IS NOT NULL",
        account_id,
    )
    await regroup_account(conn, account_id)

    assert await conn.fetchval(
        "SELECT count(*) FROM derived_fill WHERE account_id = $1", account_id
    ) == 0
    # Scoped by the id add_action returned, not by instrument_id: `instrument`
    # rows are global to the shared test database, so any other test's ZXCO
    # action would be counted here.
    assert await conn.fetchval(
        "SELECT count(*) FROM corporate_action WHERE id = $1", action_id
    ) == 1


async def test_the_derived_fill_records_its_parent_and_its_action(
    conn, account_with_1800, zxcb
):
    """Provenance is recovered by inverting _spinoff_fill_id, not guessed. A row
    that cannot be attributed is a bug, not a row to insert with NULLs."""
    account_id, instrument_id = account_with_1800
    action_id = await add_action(conn, _spinoff(instrument_id, zxcb))
    (parent,) = await fetch_fills(conn, account_id)
    await regroup_account(conn, account_id)
    row = await conn.fetchrow(
        "SELECT * FROM derived_fill WHERE account_id = $1", account_id
    )
    assert row["derived_from_fill_id"] == parent.id
    assert row["corporate_action_id"] == action_id
    assert row["instrument_id"] == zxcb


async def test_the_provenance_closure_does_not_expand_without_a_chain(
    conn, account_with_1800, zxcb, monkeypatch
):
    """COST, not behaviour -- and the only test that can see it. A closure round
    applies every spinoff action to every candidate INCLUDING the ids that action
    just minted, because _spinoff_fill_id hashes the parent and so applying an
    action to its own child always yields a fresh, never-mapped id. A closure
    that always exhausts its round budget grows as R*(n+1)^n for R fills and n
    spinoff actions. Measured against this exact account (R=1, n=4): 448 hash
    computations and a 340-entry map, versus 4 and 4 expanding lazily. At a
    still-modest 20 fills with 6 actions it is 1,343,520 and 1,119,720, versus
    120 and 120 -- and regroup_account runs on every `import --commit`, on a 4 GB
    box. The round bound makes the closure terminate, not affordable.

    Counting _spinoff_fill_id calls is the point: every assertion about positions
    or provenance passes identically under the blown-up version, so nothing else
    in this file can tell the two apart."""
    account_id, instrument_id = account_with_1800
    for month in (3, 4, 5, 6):
        await add_action(conn, _spinoff(instrument_id, zxcb, ex_date=date(2026, month, 2)))

    calls = 0
    real_spinoff_fill_id = _spinoff_fill_id

    def _counted(parent_fill_id, action):
        nonlocal calls
        calls += 1
        return real_spinoff_fill_id(parent_fill_id, action)

    monkeypatch.setattr("db.trades._spinoff_fill_id", _counted)
    await regroup_account(conn, account_id)

    # One fill x four actions, expanded once and stopped. The eager closure this
    # replaced ran all four rounds for the same account and the same four derived
    # fills: 448 calls, measured.
    assert calls == 4
    assert await conn.fetchval(
        "SELECT count(*) FROM derived_fill WHERE account_id = $1", account_id
    ) == 4


async def test_a_synthetic_fill_that_inverts_to_nothing_is_refused(
    conn, account_with_1800, zxcb, monkeypatch
):
    """PINS THE GUARD'S BEHAVIOUR, NOT A REACHABLE PATH. Under the provenance
    closure I could construct no input reaching this branch through
    regroup_account: every id adjust_fills can mint comes from a (candidate
    parent, stored spinoff) pair, and the closure enumerates all of them within
    its round bound. The trigger below is therefore fabricated, deliberately and
    visibly.

    The guard still earns its keep, and section 5.1a mandates it: its real job is
    a sixth action type that starts minting ids the closure does not model. Left
    uncovered, the day that action type lands is the day derived rows start
    carrying NULL provenance instead of raising."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _spinoff(instrument_id, zxcb))
    real_adjust_fills = adjust_fills

    def _also_mints_an_unmodelled_id(fills, actions, transfers=()):
        adjusted = real_adjust_fills(fills, actions, transfers)
        return [*adjusted, replace(adjusted[0], id=uuid4())]

    monkeypatch.setattr("db.trades.adjust_fills", _also_mints_an_unmodelled_id)
    with pytest.raises(UnattributableDerivedFillError):
        await regroup_account(conn, account_id)


async def test_a_spinoff_off_a_spun_off_child_is_attributed_to_the_lineage_root(
    conn, account_with_1800, zxcb, zxcc
):
    """A spinoff whose source instrument is another spinoff's resulting
    instrument applies to the first one's synthetic child, so the provenance map
    must be the closure of the fetched ids under the spinoff actions rather than
    the fetched ids alone. Reachable: holding ZXCB directly is what pulls the
    ZXCB spinoff into this account's action set, and it then applies to the
    ZXCO->ZXCB child as well as to the real ZXCB fill. Seeded with real_ids
    only, the grandchild inverts to nothing and the WHOLE ACCOUNT fails to
    regroup, on every run.

    The grandchild's immediate parent is the first child's synthetic id -- a
    derived_fill row, with no `fill` row behind it -- and
    derived_fill.derived_from_fill_id references fill(id). So what is stored is
    the lineage ROOT: the real ZXCO fill the chain started from. Verified that
    the immediate parent is not merely undesirable but unstorable: it raises
    ForeignKeyViolationError on derived_fill_derived_from_fill_id_fkey."""
    account_id, instrument_id = account_with_1800
    await insert_fills(
        conn,
        [
            _fill(account_id, zxcb, side=Side.BUY, quantity="10", price="2.00",
                  ref="zxcb-buy", executed_at=_AFTER_THE_CHILD)
        ],
    )
    fills = {f.instrument_id: f.id for f in await fetch_fills(conn, account_id)}
    first = await add_action(conn, _spinoff(instrument_id, zxcb))
    second = await add_action(conn, _spinoff(zxcb, zxcc, ex_date=date(2026, 4, 2)))
    intermediate = _spinoff_fill_id(fills[instrument_id], _spinoff(instrument_id, zxcb))

    await regroup_account(conn, account_id)

    rows = {
        r["id"]: r
        for r in await conn.fetch(
            "SELECT id, instrument_id, derived_from_fill_id, corporate_action_id "
            "  FROM derived_fill WHERE account_id = $1",
            account_id,
        )
    }
    assert {
        (r["instrument_id"], r["derived_from_fill_id"], r["corporate_action_id"])
        for r in rows.values()
    } == {
        (zxcb, fills[instrument_id], first),  # ZXCO -> ZXCB
        (zxcc, fills[zxcb], second),  # the real ZXCB holding -> ZXCC
        (zxcc, fills[instrument_id], second),  # the spun-off ZXCB child -> ZXCC
    }
    # The set above cannot see a spurious fourth row that happens to duplicate an
    # expected tuple; the count can.
    assert len(rows) == 3

    # The ruling, asserted head-on rather than left to fall out of the set above:
    # the grandchild's recorded parent is the ROOT real fill, and specifically NOT
    # the intermediate derived fill whose hash actually minted it.
    grandchild = rows[
        _spinoff_fill_id(intermediate, _spinoff(zxcb, zxcc, ex_date=date(2026, 4, 2)))
    ]
    assert grandchild["derived_from_fill_id"] == fills[instrument_id]
    assert grandchild["derived_from_fill_id"] != intermediate
    assert grandchild["corporate_action_id"] == second

    # And the chain reaches the ledger: 1800 ZXCO spins off 180 ZXCB, which joins
    # the 10 held directly, and 1/10th of those 190 spins off again as ZXCC.
    positions = {p.instrument_id: p.quantity for p in await open_positions(conn, account_id)}
    assert positions[zxcc] == Decimal(19)


async def test_two_spinoffs_are_not_cross_attributed(conn, account_with_1800, zxcb, zxcc):
    """_spinoff_fill_id hashes the resulting instrument and the ex-date, so two
    spinoffs off the same parent must land on different derived rows pointing at
    different actions."""
    account_id, instrument_id = account_with_1800
    first = await add_action(conn, _spinoff(instrument_id, zxcb))
    second = await add_action(
        conn, _spinoff(instrument_id, zxcc, ex_date=date(2026, 4, 2))
    )
    await regroup_account(conn, account_id)
    rows = await conn.fetch(
        "SELECT instrument_id, corporate_action_id FROM derived_fill WHERE account_id = $1",
        account_id,
    )
    assert {(r["instrument_id"], r["corporate_action_id"]) for r in rows} == {
        (zxcb, first),
        (zxcc, second),
    }


async def test_two_spinoffs_differing_only_in_ex_date_are_not_cross_attributed(
    conn, account_with_1800, zxcb
):
    """Spec §8 asks specifically for two spinoffs with different EX-DATES. The
    test above varies the resulting instrument and the ex-date together, so it
    cannot isolate either: a `_spinoff_fill_id` that had dropped `ex_date` from
    its hash entirely would still mint two distinct ids there, because the
    resulting instruments differ. This case holds the resulting instrument fixed
    (both spin off ZXCB) so the ex-date is the ONLY thing separating the two
    actions, and therefore the only thing that can separate their children.

    The input that would make this fail: removing `action.ex_date` from
    `_spinoff_fill_id`'s hashed string (ledger/corporate.py). Both actions then
    mint the same id for the same parent. Run against that mutant, this reddens
    before it reaches an assertion at all -- regroup_account raises
    `UniqueViolationError ... "trade_fill_derived_uniq"`, because the one trade
    ends up with two allocations naming the same derived fill. Verified, and
    recorded here rather than the len == 2 the assertions read as, so the next
    reader is not surprised by the shape of the failure.
    """
    account_id, instrument_id = account_with_1800
    first = await add_action(conn, _spinoff(instrument_id, zxcb))
    second = await add_action(
        conn, _spinoff(instrument_id, zxcb, ex_date=date(2026, 4, 2))
    )
    await regroup_account(conn, account_id)
    rows = await conn.fetch(
        "SELECT id, instrument_id, corporate_action_id FROM derived_fill WHERE account_id = $1",
        account_id,
    )
    assert len(rows) == 2
    assert len({r["id"] for r in rows}) == 2
    assert {r["instrument_id"] for r in rows} == {zxcb}
    assert {r["corporate_action_id"] for r in rows} == {first, second}


async def test_the_spun_off_shares_can_be_sold(conn, account_with_1800, zxcb):
    """D6: a view cannot be closed. A real SELL on the resulting instrument has
    to find a real opening trade to close against."""
    account_id, instrument_id = account_with_1800
    await add_action(conn, _spinoff(instrument_id, zxcb))
    await insert_fills(
        conn,
        [
            _fill(account_id, zxcb, side=Side.SELL, quantity="180", price="1.00",
                  ref="zxcb-sell", executed_at=_AFTER_EX_DATE)
        ],
    )
    await regroup_account(conn, account_id)
    positions = {p.instrument_id for p in await open_positions(conn, account_id)}
    assert zxcb not in positions
    # "No open ZXCB position" is also true when regroup produced no ZXCB trade at
    # all -- which is exactly what the reaping bug does. Pin the closed trade
    # itself, so the absence above is a close-out rather than a disappearance.
    zxcb_trades = [
        t for t in await list_trades(conn, account_id) if t["effective_instrument_id"] == zxcb
    ]
    assert [t["status"] for t in zxcb_trades] == ["closed"]


async def test_only_a_spinoff_mints_a_fill_id(conn, account_with_1800, zxcb):
    """Section 5.1: derived fills are identified by set difference against the
    fetched ids. That is only sound while spinoff is the sole action type that
    invents an id. If another type ever starts minting them, this reddens instead
    of silently mis-filing them as real."""
    account_id, instrument_id = account_with_1800
    before = {f.id for f in await fetch_fills(conn, account_id)}
    for action in (
        _split(instrument_id),
        _symbol_change(instrument_id, zxcb),
        _merger(instrument_id, zxcb),
    ):
        adjusted = adjust_fills(await fetch_fills(conn, account_id), [action])
        # `==`, not `<=`: a subset also holds when adjust_fills returns [] or
        # drops a fill, so the weaker assertion would survive mutants that lose
        # fills entirely. All three of these types rescale or remap in place --
        # they preserve every id and drop nothing -- so equality is the honest
        # statement of what "does not mint an id" means here.
        assert {f.id for f in adjusted} == before


# --- transfers (branch B): regroup threads them end to end.


async def _seed_transfer(conn, acc, *, qty="40", when=None):
    inst = await conn.fetchval("SELECT instrument_id FROM fill WHERE account_id = $1 LIMIT 1", acc)
    t = AssetTransfer(
        id=uuid4(),
        account_id=acc,
        instrument_id=inst,
        occurred_at=when or (T0 + timedelta(hours=1)),
        quantity=Decimal(qty),
        market_value=Decimal("259.20"),
    )
    await insert_transfers(conn, [t])
    return t


async def test_regroup_closes_a_transferred_position_with_zero_pnl(conn):
    acc = await seed(conn, [(Side.BUY, "40", "6")])
    t = await _seed_transfer(conn, acc, qty="40")
    assert await regroup_account(conn, acc) == 1
    trades = await list_trades(conn, acc)
    assert len(trades) == 1
    row = trades[0]
    assert row["status"] == "closed"
    assert row["qty_transferred"] == Decimal(40)
    assert row["realized_pnl"] == 0
    assert row["open_quantity"] == 0
    assert row["closed_at"] == t.occurred_at
    assert row["avg_exit"] is None
    assert not await open_positions(conn, acc)


async def test_regroup_pre_split_transfer_is_adjusted_before_grouping(conn, account_with_1800):
    # account_with_1800: BUY 1800 @ 0.05 before the 2026-03-02 ex-date. Transfer
    # the full 1800 out, also before the ex-date, then record the 1:6 reverse
    # split. Both sides adjust, so the trade closes cleanly at 300/300.
    acc, inst = account_with_1800
    await insert_transfers(
        conn,
        [
            AssetTransfer(
                id=uuid4(),
                account_id=acc,
                instrument_id=inst,
                occurred_at=datetime(2026, 2, 15, 9, 0, tzinfo=UTC),
                quantity=Decimal("1800"),
                market_value=None,
            )
        ],
    )
    await add_action(conn, _split(inst))
    assert await regroup_account(conn, acc) == 1
    trades = await list_trades(conn, acc)
    row = trades[0]
    assert row["status"] == "closed"
    assert row["qty_transferred"] == Decimal(300)
    assert row["qty_opened"] == Decimal(300)
    assert row["realized_pnl"] == 0


async def test_regroup_without_transfers_leaves_qty_transferred_null(conn):
    acc = await seed(conn, [(Side.BUY, "2", "100")])
    await regroup_account(conn, acc)
    trades = await list_trades(conn, acc)
    assert trades[0]["qty_transferred"] is None


async def test_an_expired_long_option_realizes_the_whole_premium_as_a_loss(conn):
    """The bug this file gained a test for on 2026-09-06.

    A long option that expires worthless is closed at price zero, so the
    realized P&L is the entire premium paid, as a loss. Nothing subtle --
    but it was reported as exactly 0.00 for 31 real trades, because the
    importer booked the expiry with the wrong SIDE: negative Quantity was
    read as "a short position" and turned into a BUY, which ADDED free
    contracts rather than closing anything. The position then never closed,
    so no P&L was ever realized.

    Tested here rather than only in the importer because the importer test
    can only prove which side was emitted. This proves the number the user
    actually sees, through grouping and P&L, which is where the complaint
    came from.

    Two contracts at 0.50 with a multiplier of 100 is 100.00 of premium.
    """
    acc = await create_account(conn, name="Opt", venue="manual", account_type="cash")
    opt = await upsert_instrument(
        conn,
        Instrument(
            id=None,
            asset_class=AssetClass.OPTION,
            symbol="-ZXCO261121C500",
            quote_currency="USD",
            underlying="ZXCO",
            strike=Decimal("500"),
            expiry=date(2026, 11, 21),
            option_right="call",
            contract_multiplier=Decimal("100"),
        ),
    )

    def f(side, qty, price, minutes, ref):
        return Fill(
            id=uuid4(), account_id=acc, instrument_id=opt,
            executed_at=T0 + timedelta(minutes=minutes), side=side,
            quantity=Decimal(qty), price=Decimal(price), fee=Decimal("0"),
            fee_currency="USD", source=FillSource.MANUAL, venue_fill_id=ref,
            is_estimated=False,
        )

    await insert_fills(
        conn,
        [
            f(Side.BUY, "2", "0.50", 0, "open"),
            # The expiry, as the importer now emits it: a SELL at zero.
            f(Side.SELL, "2", "0", 60, "expiry"),
        ],
    )
    await regroup_account(conn, acc)

    (trade,) = await list_trades(conn, acc)
    assert trade["status"] == "closed", "an expired option must not stay open"
    assert trade["qty_closed"] == Decimal(2)
    assert trade["avg_exit"] == Decimal(0)
    # The whole premium, lost. Not 0.00, which is what the bug reported.
    assert trade["realized_pnl"] == Decimal("-100.00")


async def test_an_expiry_booked_as_a_buy_leaves_the_position_open(conn):
    """The shape of the bug, pinned so the regression is recognisable.

    With the expiry booked as a BUY at zero -- what the importer produced
    before the fix -- the contracts are ADDED at no cost. The position stays
    open, realized P&L stays 0, and avg_entry is dragged down by the free
    contracts. Every symptom the user reported follows from this one row.
    """
    acc = await create_account(conn, name="OptBug", venue="manual", account_type="cash")
    opt = await upsert_instrument(
        conn,
        Instrument(
            id=None, asset_class=AssetClass.OPTION, symbol="-ZXCO261121C501",
            quote_currency="USD", underlying="ZXCO", strike=Decimal("501"),
            expiry=date(2026, 11, 21), option_right="call", contract_multiplier=Decimal("100"),
        ),
    )

    def f(side, qty, price, minutes, ref):
        return Fill(
            id=uuid4(), account_id=acc, instrument_id=opt,
            executed_at=T0 + timedelta(minutes=minutes), side=side,
            quantity=Decimal(qty), price=Decimal(price), fee=Decimal("0"),
            fee_currency="USD", source=FillSource.MANUAL, venue_fill_id=ref,
            is_estimated=False,
        )

    await insert_fills(
        conn,
        [f(Side.BUY, "2", "0.50", 0, "open"), f(Side.BUY, "2", "0", 60, "wrong")],
    )
    await regroup_account(conn, acc)

    (trade,) = await list_trades(conn, acc)
    assert trade["status"] == "open"
    assert trade["realized_pnl"] == Decimal(0)
    assert trade["qty_opened"] == Decimal(4), "the free contracts inflate the position"
    assert trade["avg_entry"] == Decimal("0.25"), "and halve the average entry"


async def test_selling_every_share_a_split_left_closes_the_stored_trade(conn):
    """100 + 257 shares at 3-for-357 are 3 shares, but the two lots divide to a
    sum a hair off 3. The stored trade must be closed and hold nothing."""
    acc = await create_account(conn, name="Dust", venue="manual", account_type="cash")
    inst = await upsert_instrument(
        conn,
        Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ZXCO", quote_currency="USD"),
    )
    lots = [
        _fill(acc, inst, side=Side.BUY, quantity="100", price="1", ref="dust-1"),
        _fill(acc, inst, side=Side.BUY, quantity="257", price="1", ref="dust-2"),
        replace(
            _fill(acc, inst, side=Side.SELL, quantity="3", price="120", ref="dust-3"),
            executed_at=T0,
        ),
    ]
    await insert_fills(conn, lots)
    await add_action(conn, _split(inst, num="3", den="357"))
    await regroup_account(conn, acc)

    (trade,) = await list_trades(conn, acc)
    assert trade["status"] == "closed"
    assert trade["open_quantity"] == 0
    assert trade["realized_pnl"] == Decimal(3)
    assert not await open_positions(conn, acc)


async def test_a_day_trade_from_a_date_only_venue_is_never_a_short(conn):
    """Both id orders, because an imported fill's id is random: before the fix
    one of these two accounts showed a short sale."""
    for n, (buy_id, sell_id) in enumerate([(1, 2), (4, 3)]):
        acc = await create_account(conn, name=f"D{n}", venue="manual", account_type="cash")
        inst = await upsert_instrument(
            conn,
            Instrument(id=None, asset_class=AssetClass.EQUITY, symbol="ZXD", quote_currency="USD"),
        )
        midnight = datetime(2026, 8, 3, tzinfo=UTC)
        fills = [
            Fill(
                id=UUID(int=fill_id),
                account_id=acc,
                instrument_id=inst,
                executed_at=midnight,
                side=side,
                quantity=Decimal(1),
                price=Decimal(price),
                fee=Decimal("0"),
                fee_currency="USD",
                source=FillSource.CSV,
                venue_fill_id=None,
                is_estimated=False,
            )
            for fill_id, side, price in [(buy_id, Side.BUY, 5), (sell_id, Side.SELL, 4)]
        ]
        await insert_fills(conn, fills)

        await regroup_account(conn, acc)

        (trade,) = await list_trades(conn, acc)
        assert trade["direction"] == "long"
        assert trade["status"] == "closed"
        assert trade["realized_pnl"] == Decimal(-1)
        assert trade["opening_fill_id"] == UUID(int=buy_id)


async def test_shares_sold_before_a_spinoff_mint_no_child(conn, account_with_1800, zxcb):
    """End to end for tests/test_spinoff_holding.py: 600 of 1,800 sold first, so
    1,200 were held and a 1:10 spinoff delivers 120, not 180. The sale's profit
    must be the same before and after the action is recorded."""
    account_id, instrument_id = account_with_1800
    sale = _fill(
        account_id, instrument_id, side=Side.SELL, quantity="600", price="0.07", ref="zxs",
        executed_at=datetime(2026, 3, 1, tzinfo=UTC),  # the day before the ex-date
    )
    await insert_fills(conn, [sale])
    await regroup_account(conn, account_id)
    realized = "SELECT sum(realized_pnl) FROM trade WHERE account_id = $1"
    before = await conn.fetchval(realized, account_id)

    await add_action(conn, _spinoff(instrument_id, zxcb))
    await regroup_account(conn, account_id)

    held = {p.instrument_id: p.quantity for p in await open_positions(conn, account_id)}
    assert held == {instrument_id: Decimal(1200), zxcb: Decimal(120)}
    assert await conn.fetchval(realized, account_id) == before
