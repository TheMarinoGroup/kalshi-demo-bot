from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from kalshi_pbot.config import Settings
from kalshi_pbot.runner import PaperBot
from kalshi_pbot.types import Fill, IntentKind, Liquidity, Outcome, PaperFill, RestingOrder
from tests.conftest import empty_snapshot


def test_mock_bot_discovers_and_dry_runs_quotes() -> None:
    settings = Settings(mock=True, dry_run=True, series="KXBTC15M", loop_seconds=0.01)
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    assert bot.universe.markets
    ticker = next(iter(bot.universe.markets))
    assert ticker.startswith("KXBTC15M")
    book = bot.books.get(ticker)
    assert book is not None
    assert book.best_yes_bid() is not None

    submitted = bot.step()
    assert submitted
    assert all(q.post_only or q.liquidity is Liquidity.TAKER for q in submitted)
    assert bot.execution.dry_run_orders
    assert bot.matcher.orders
    assert bot.portfolio.orders_submitted == len(submitted)
    assert bot.settings.paper_tape is True
    assert bot.settings.live_submit is False
    # Risk Desk utilization is logged via metrics; Option B open cap is $25
    snap = bot.portfolio.snapshot({ticker: book})
    assert snap.open_notional <= settings.max_open_notional
    entries = [q for q in submitted if q.kind is IntentKind.ENTRY]
    assert entries
    assert all("pair" not in (q.reason or "") for q in entries)
    by_ticker: dict[str, list] = {}
    for q in entries:
        by_ticker.setdefault(q.market_ticker, []).append(q)
    for quotes in by_ticker.values():
        assert len(quotes) == 1


def test_discover_once_mock() -> None:
    from kalshi_pbot.runner import discover_once

    markets = discover_once(Settings(mock=True, series="KXBTC15M,KXETH15M"))
    series = {m.series_ticker for m in markets}
    assert "KXBTC15M" in series
    assert len(markets) <= 2


async def test_run_does_not_burst_discover_after_startup() -> None:
    """discover_seconds is 15s; the loop must not refresh again immediately."""
    settings = Settings(
        mock=True,
        dry_run=True,
        series="KXBTC15M",
        loop_seconds=0.01,
        discover_seconds=15.0,
    )
    bot = PaperBot(settings)
    calls = {"n": 0}
    original = bot.universe.refresh

    def counted(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    bot.universe.refresh = counted  # type: ignore[method-assign]

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        bot.stop()

    await asyncio.gather(bot.run(), stop_soon())
    assert calls["n"] == 1


def _yes_fill(ticker: str, *, count: str = "20", price: str = "0.50") -> Fill:
    return Fill(
        fill_id="f1",
        order_id="o1",
        market_ticker=ticker,
        event_ticker=ticker,
        outcome=Outcome.YES,
        price=Decimal(price),
        count=Decimal(count),
        fee=Decimal("0"),
        is_taker=False,
        ts_ms=int(datetime.now(UTC).timestamp() * 1000),
    )


def test_runner_skips_new_onesided_when_unpaired_exists() -> None:
    settings = Settings(mock=True, dry_run=True, series="KXBTC15M,KXETH15M", max_windows=2)
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    btc = next(t for t in bot.universe.markets if t.startswith("KXBTC15M"))
    eth = next(t for t in bot.universe.markets if t.startswith("KXETH15M"))
    bot.portfolio.apply_fill(_yes_fill(btc))

    submitted = bot.step()
    eth_entries = [
        q
        for q in submitted
        if q.market_ticker == eth and q.kind is IntentKind.ENTRY
    ]
    assert eth_entries == []
    btc_quotes = [q for q in submitted if q.market_ticker == btc]
    assert btc_quotes
    assert all(q.kind in {IntentKind.COMPLETE_PAIR, IntentKind.FLATTEN} for q in btc_quotes)


def test_runner_age_aborts_unpaired() -> None:
    settings = Settings(
        mock=True,
        dry_run=True,
        series="KXBTC15M",
        max_unpaired_age_seconds=45,
        soft_onesided=Decimal("30"),
    )
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    ticker = next(iter(bot.universe.markets))
    bot.portfolio.apply_fill(_yes_fill(ticker))
    pos = bot.portfolio.positions[ticker]
    pos.unpaired_since = datetime.now(UTC) - timedelta(seconds=46)

    submitted = bot.step()
    flats = [q for q in submitted if q.kind is IntentKind.FLATTEN]
    assert flats
    assert all(q.reason == "unpaired_age_abort" for q in flats)
    assert pos.unpaired_qty > 0


def test_runner_soft_onesided_aborts_without_kill() -> None:
    settings = Settings(
        mock=True,
        dry_run=True,
        series="KXBTC15M",
        bankroll=Decimal("1000"),
        clip_dollars=Decimal("10"),
    )
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    ticker = next(iter(bot.universe.markets))
    bot.portfolio.apply_fill(_yes_fill(ticker, count="30", price="0.50"))  # $15
    pos = bot.portfolio.positions[ticker]
    pos.unpaired_since = datetime.now(UTC)

    submitted = bot.step()
    flats = [q for q in submitted if q.kind is IntentKind.FLATTEN]
    assert flats
    assert all(q.reason == "unpaired_soft_abort" for q in flats)
    assert not bot.risk.kill_active


def _keepalive_closed() -> ConnectionClosedError:
    return ConnectionClosedError(None, Close(1011, "keepalive ping timeout"))


class _FlakyWs:
    """Closed on first subscribe (rollover send-on-dead), then healthy after reconnect."""

    def __init__(self) -> None:
        self.subscribe_calls = 0
        self.reconnect_calls = 0
        self.channels: list[list[str]] = []
        self._ws = object()

    async def subscribe(self, channels: list[str], **kwargs: object) -> None:
        del kwargs
        self.subscribe_calls += 1
        self.channels.append(list(channels))
        if self.reconnect_calls == 0:
            raise _keepalive_closed()

    async def reconnect(self) -> None:
        self.reconnect_calls += 1

    async def close(self) -> None:
        return None


async def test_resubscribe_reconnects_after_closed_ws_and_continues() -> None:
    """Universe rollover send-on-closed must reconnect+resubscribe, not kill the desk."""
    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    bot.universe.refresh()
    assert bot.universe.markets
    fake = _FlakyWs()
    bot.client.ws = fake  # type: ignore[attr-defined]

    await bot._resubscribe()

    assert fake.reconnect_calls == 1
    assert fake.subscribe_calls > 1
    assert any("ticker" in ch for ch in fake.channels)


async def test_resubscribe_continues_if_reconnect_also_fails() -> None:
    class _DeadWs:
        async def subscribe(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            raise _keepalive_closed()

        async def reconnect(self) -> None:
            raise _keepalive_closed()

    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    bot.client.ws = _DeadWs()  # type: ignore[attr-defined]
    await bot._resubscribe()


async def test_run_survives_closed_ws_during_universe_rollover() -> None:
    """Main loop discover → _resubscribe on a dead socket must not end the process."""
    settings = Settings(
        mock=True,
        dry_run=True,
        series="KXBTC15M",
        loop_seconds=0.01,
        discover_seconds=0.03,
    )
    bot = PaperBot(settings)
    fake = _FlakyWs()
    bot.client.ws = fake  # type: ignore[attr-defined]

    original = bot.universe.refresh
    calls = {"n": 0}

    def refresh_and_change(*args, **kwargs):
        markets = original(*args, **kwargs)
        calls["n"] += 1
        # After startup refresh, change the ticker set so the loop resubscribes.
        if calls["n"] >= 2 and bot.universe.markets:
            extra = next(iter(bot.universe.markets.values()))
            bot.universe.markets[f"{extra.ticker}-ROLL"] = extra
        return markets

    bot.universe.refresh = refresh_and_change  # type: ignore[method-assign]

    async def stop_soon() -> None:
        await asyncio.sleep(0.12)
        bot.stop()

    await asyncio.gather(bot.run(), stop_soon())
    assert calls["n"] >= 2
    assert fake.reconnect_calls == 1
    assert fake.subscribe_calls > 1


def test_runner_open_overshoot_flattens_without_kill() -> None:
    """Reserved complete + cheap YES cost (Dig6 33.327) must not latch paper kill."""
    settings = Settings(mock=True, dry_run=True, paper_tape=True, series="KXBTC15M")
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    ticker = next(iter(bot.universe.markets))
    qty = Decimal("33.327")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    bot.portfolio.apply_fill(
        Fill(
            fill_id="cheap-yes",
            order_id="yes-1",
            market_ticker=ticker,
            event_ticker=ticker,
            outcome=Outcome.YES,
            price=Decimal("0.30"),
            count=qty,
            fee=Decimal("0"),
            is_taker=False,
            ts_ms=now_ms,
        )
    )
    bot.portfolio.positions[ticker].unpaired_since = datetime.now(UTC)
    bot.portfolio.upsert_resting(
        RestingOrder(
            order_id="complete-no",
            client_order_id="complete-no",
            market_ticker=ticker,
            event_ticker=ticker,
            outcome=Outcome.NO,
            price=Decimal("0.70"),
            remaining=qty,
        ),
        enforce_open_cap=False,
    )
    before = bot.portfolio.snapshot()
    assert before.open_notional > settings.max_open_notional
    submitted = bot.step()
    after = bot.portfolio.snapshot()
    assert not bot.risk.kill_active
    assert after.open_notional <= settings.max_open_notional
    assert after.open_notional <= Decimal("10.00") + Decimal("0.05")
    assert all(o.order_id != "complete-no" for o in after.resting)
    flats = [q for q in submitted if q.kind is IntentKind.FLATTEN]
    assert flats
    assert all(q.reason == "open_notional_abort" for q in flats)


def test_runner_skips_paper_fill_that_would_exceed_max_open() -> None:
    settings = Settings(mock=True, dry_run=True, paper_tape=True, series="KXBTC15M")
    bot = PaperBot(settings)
    ticker = "KXBTC15M-MOCK"
    bot.portfolio.apply_fill(_yes_fill(ticker, count="40", price="0.50"))  # $20
    assert bot.portfolio.snapshot().open_notional == Decimal("20")
    paper = PaperFill(
        order_id="orphan-yes",
        market_ticker=ticker,
        event_ticker=ticker,
        outcome=Outcome.YES,
        price=Decimal("0.50"),
        count=Decimal("40"),
        fee=Decimal("0"),
        ts_ms=1,
        latency_ms=150,
        reason="trade_at_level",
    )
    bot.matcher.drain = lambda now_ms: [paper]  # type: ignore[method-assign]
    bot._drain_matcher(1)
    snap = bot.portfolio.snapshot()
    assert snap.open_notional == Decimal("20")
    assert snap.open_notional <= settings.max_open_notional
    assert len(bot.portfolio.fills) == 1


def test_runner_daily_loss_still_latches_paper() -> None:
    settings = Settings(mock=True, dry_run=True, paper_tape=True, series="KXBTC15M")
    bot = PaperBot(settings)
    bot.universe.refresh()
    bot.universe.hydrate_books(bot.books)
    bot.portfolio.realized_pnl = Decimal("-11")
    submitted = bot.step()
    assert bot.risk.kill_active
    assert "daily_loss" in bot.risk.kill_reason
    assert all(q.kind is IntentKind.FLATTEN or q.reduce_only for q in submitted)


def test_runner_restores_daily_kill_latch_on_new_process() -> None:
    settings = Settings(mock=True, dry_run=True, paper_tape=True, series="KXBTC15M")
    first = PaperBot(settings)
    first.risk.maybe_trip_daily(empty_snapshot(settings, daily_pnl=Decimal("-11")))
    assert first.risk.kill_active
    second = PaperBot(settings)
    assert second.risk.kill_active
    assert "daily_loss" in second.risk.kill_reason
    assert second.portfolio.kill_active is True


def _ws_fill_body(**overrides: object) -> dict:
    body: dict = {
        "trade_id": "fill-1",
        "order_id": "ord-1",
        "market_ticker": "KXBTC15M-T",
        "outcome_side": "yes",
        "side": "yes",
        "yes_price_dollars": "0.0700",
        "no_price_dollars": "0.9300",
        "price_dollars": "0.0700",
        "count_fp": "10.00",
        "fee_cost": "0.0000",
        "is_taker": False,
        "ts_ms": 1_700_000_000_000,
    }
    body.update(overrides)
    return body


def _capture_fills(bot: PaperBot) -> list[Fill]:
    seen: list[Fill] = []
    original = bot.portfolio.apply_fill

    def capture(fill: Fill, **kwargs: object) -> bool:
        seen.append(fill)
        return original(fill, **kwargs)

    bot.portfolio.apply_fill = capture  # type: ignore[method-assign]
    return seen


def test_live_ws_no_fill_uses_no_price() -> None:
    """Paired YES@0.07 + NO must book the NO leg (~0.93), not the YES price."""
    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    seen = _capture_fills(bot)
    bot._handle_fill_msg(_ws_fill_body())
    bot._handle_fill_msg(
        _ws_fill_body(
            trade_id="fill-no",
            order_id="ord-no",
            outcome_side="no",
            side="no",
            book_side="ask",
        )
    )

    assert [fill.outcome for fill in seen] == [Outcome.YES, Outcome.NO]
    assert seen[0].price == Decimal("0.07")
    assert seen[1].price == Decimal("0.93")
    snap = bot.portfolio.snapshot()
    assert snap.realized_pnl == Decimal("0")
    assert snap.daily_pnl == Decimal("0")
    pos = bot.portfolio.positions["KXBTC15M-T"]
    assert pos.yes_qty == Decimal("0")
    assert pos.no_qty == Decimal("0")


def test_live_ws_no_fill_without_no_price_uses_complement() -> None:
    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    seen = _capture_fills(bot)
    body = _ws_fill_body(outcome_side="no", side="no", trade_id="fill-no")
    del body["no_price_dollars"]
    bot._handle_fill_msg(body)
    assert len(seen) == 1
    assert seen[0].outcome is Outcome.NO
    assert seen[0].price == Decimal("0.9300")


def test_live_ws_no_fill_price_dollars_alone_is_yes_leg() -> None:
    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    seen = _capture_fills(bot)
    bot._handle_fill_msg(
        {
            "trade_id": "fill-no",
            "order_id": "ord-no",
            "market_ticker": "KXBTC15M-T",
            "outcome_side": "no",
            "price_dollars": "0.07",
            "count_fp": "10.00",
            "ts_ms": 1,
        }
    )
    assert len(seen) == 1
    assert seen[0].price == Decimal("0.9300")


def test_live_ws_yes_fill_price_unchanged() -> None:
    bot = PaperBot(Settings(mock=True, dry_run=True, series="KXBTC15M"))
    seen = _capture_fills(bot)
    bot._handle_fill_msg(_ws_fill_body(yes_price_dollars="0.0700", price_dollars="0.0700"))
    only_legacy = _ws_fill_body(trade_id="fill-legacy", order_id="ord-legacy")
    del only_legacy["yes_price_dollars"]
    del only_legacy["no_price_dollars"]
    bot._handle_fill_msg(only_legacy)
    assert [fill.outcome for fill in seen] == [Outcome.YES, Outcome.YES]
    assert seen[0].price == Decimal("0.07")
    assert seen[1].price == Decimal("0.07")
