"""Macro LIVE pilot: OID prefix, crypto deny, dry-run default, blotter split."""

from __future__ import annotations

import subprocess
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import structlog
from fastapi.testclient import TestClient

from kalshi_pbot.config import PROD_REST, Settings
from kalshi_pbot.execution import ExecutionEngine, apply_client_order_prefix, build_order_body
from kalshi_pbot.hud_server import HudHub, create_app
from kalshi_pbot.hud_state import MidHistory
from kalshi_pbot.macro_live import (
    DEFAULT_MACRO_SERIES,
    MACRO_DATA_DIR,
    MACRO_OID_PREFIX,
    MacroArmError,
    MacroLivePilot,
    load_macro_settings,
    resolve_macro_arm,
)
from kalshi_pbot.macro_series import (
    is_crypto_denied,
    is_macro_series,
    window_allowed,
)
from kalshi_pbot.portfolio import Portfolio
from kalshi_pbot.reconcile import Reconciler, fill_from_api, price_from_order
from kalshi_pbot.risk_engine import RiskEngine
from kalshi_pbot.runner import PaperBot
from kalshi_pbot.tape import JsonlTape
from kalshi_pbot.types import (
    IntentKind,
    Liquidity,
    MarketWindow,
    Outcome,
    QuoteIntent,
    RejectReason,
    RestingOrder,
    TimeInForce,
)
from tests.test_reconcile import FakeRest, _fill, _resting_order, _yes_position


@pytest.fixture(autouse=True)
def _clear_log_context():
    yield
    structlog.contextvars.clear_contextvars()


def _data(tmp_path: Path) -> str:
    return str(tmp_path / "macro-live-pilot")


def _entry(ticker: str, *, price: str = "0.40", count: str = "10") -> QuoteIntent:
    return QuoteIntent(
        market_ticker=ticker,
        event_ticker=ticker,
        outcome=Outcome.NO,
        price=Decimal(price),
        count=Decimal(count),
        liquidity=Liquidity.MAKER,
        tif=TimeInForce.GTC,
        post_only=True,
        kind=IntentKind.ENTRY,
    )


def test_dig6_defaults_unchanged() -> None:
    settings = Settings()
    assert settings.series_policy == "dig6"
    assert settings.client_order_prefix == ""
    assert settings.desk_tag == ""
    assert settings.desk_profile == "dig6_tight"
    assert settings.live_armed is False
    assert settings.hud_port == 8080
    assert settings.bankroll == Decimal("500")
    assert settings.clip == Decimal("10")
    assert settings.clip_floor == Decimal("10")
    assert settings.clip_ceiling == Decimal("30")
    assert settings.series_tickers == ("KXBTC15M",)
    assert settings.dry_run is True
    assert settings.live_submit is False
    # Dig6 demo-submit does not consult the macro arm latch.
    armed_shape = Settings(dry_run=False, paper_tape=False, live_armed=False)
    assert armed_shape.live_submit is True
    body = build_order_body(_entry("KXBTC15M-T"))
    oid = str(body["client_order_id"])
    uuid.UUID(oid)
    assert not oid.startswith("MACRO-")


def test_dry_run_is_the_default(tmp_path: Path) -> None:
    settings = load_macro_settings(data_dir=_data(tmp_path))
    assert settings.dry_run is True
    assert settings.paper_tape is False
    assert settings.live_armed is False
    assert settings.live_submit is False
    assert settings.allow_production is False
    assert settings.env == "demo"
    assert settings.hud_port == 8082
    assert settings.client_order_prefix == MACRO_OID_PREFIX
    assert settings.desk_tag == "macro-live"
    assert settings.desk_profile == "macro_live_pilot"
    assert settings.bankroll == Decimal("34")
    assert settings.clip == Decimal("5")
    assert settings.clip_ceiling == Decimal("5")
    assert settings.max_open_notional == Decimal("5.00")
    assert settings.max_onesided == Decimal("5.00")
    assert settings.daily_loss_limit == Decimal("3.40")
    assert settings.kill_latch_path.endswith("macro-live-pilot/kill-latch.json")
    assert settings.tape_path.endswith("macro-live-pilot/tape.jsonl")
    assert settings.windows_path.endswith("macro-live-pilot/windows.json")
    assert "data/live-pilot/" not in settings.kill_latch_path.replace("\\", "/")
    assert settings.kill_latch_path != "data/kill-latch.json"
    assert "KXBTC15M" not in settings.series_tickers
    assert "KXETH15M" not in settings.series_tickers
    assert "KXFEDDECISION" in settings.series_tickers


def test_live_submit_without_env_refuses_to_arm(tmp_path: Path) -> None:
    with pytest.raises(MacroArmError, match="MACRO_LIVE_ARMED"):
        load_macro_settings(
            live_submit=True,
            data_dir=_data(tmp_path),
            environ={},
        )
    assert resolve_macro_arm(live_submit=False, environ={"MACRO_LIVE_ARMED": "1"}) is False


def test_live_submit_and_env_arms_production(tmp_path: Path) -> None:
    settings = load_macro_settings(
        live_submit=True,
        data_dir=_data(tmp_path),
        environ={"MACRO_LIVE_ARMED": "1"},
    )
    assert settings.dry_run is False
    assert settings.paper_tape is False
    assert settings.live_armed is True
    assert settings.live_submit is True
    assert settings.env == "production"
    assert settings.allow_production is True
    assert settings.resolved_order_rest == PROD_REST
    assert settings.resolved_portfolio_rest == PROD_REST
    # Unarmed shape must not POST even if dry_run was flipped by hand.
    held = Settings(
        series_policy="macro",
        series="KXFED",
        dry_run=False,
        paper_tape=False,
        live_armed=False,
        bankroll=Decimal("34"),
        clip_dollars=Decimal("5"),
        clip_min_override=Decimal("0.01"),
        clip_max_override=Decimal("5"),
        max_open_override=Decimal("5"),
        daily_loss_override=Decimal("3.40"),
        max_onesided_override=Decimal("5"),
        soft_onesided=Decimal("5"),
    )
    assert held.live_submit is False


def test_refuses_dig6_ports_and_data_dirs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="8080"):
        load_macro_settings(data_dir=_data(tmp_path), hud_port=8080)
    with pytest.raises(ValueError, match="8081"):
        load_macro_settings(data_dir=_data(tmp_path), hud_port=8081)
    with pytest.raises(ValueError, match="live-pilot"):
        load_macro_settings(data_dir="data/live-pilot")
    assert MACRO_DATA_DIR == "data/macro-live-pilot"


@pytest.mark.parametrize(
    "ticker",
    [
        "KXBTC15M",
        "KXETH15M",
        "KXBTC5M",
        "KXETH5M",
        "KXSOL15M",
        "KXDOGE5M",
        "KXBTC15M-26SEP231200-T",
        "KXETH15M-MOCK",
        "KXBTC1H",
        "KXNBA",
    ],
)
def test_crypto_and_non_macro_series_denied(ticker: str) -> None:
    assert is_macro_series(ticker) is False


@pytest.mark.parametrize(
    "ticker",
    ["KXBTC15M", "KXETH15M", "KXBTC5M", "KXETH5M", "KXSOL15M", "KXDOGE15M"],
)
def test_crypto_short_windows_hard_denied(ticker: str) -> None:
    assert is_crypto_denied(ticker) is True


@pytest.mark.parametrize(
    "ticker",
    [
        "KXFED",
        "KXFEDDECISION",
        "KXCPI",
        "KXCPICORE",
        "KXGDP",
        "KXPAYROLLS",
        "KXU3",
        "KXNFP",
        "KXPCE",
    ],
)
def test_macro_prefixes_allowed(ticker: str) -> None:
    assert is_macro_series(ticker) is True
    assert is_crypto_denied(ticker) is False


def test_default_discovery_series_are_on_the_allowlist() -> None:
    assert DEFAULT_MACRO_SERIES
    for series in DEFAULT_MACRO_SERIES:
        assert is_macro_series(series), series


def test_crypto_series_do_not_fall_back_to_kxbtc(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="KXBTC15M"):
        load_macro_settings(series="KXBTC15M,KXETH15M,KXSOL15M", data_dir=_data(tmp_path))
    settings = load_macro_settings(
        series="KXFED,KXBTC15M,KXETH5M,KXCPI",
        data_dir=_data(tmp_path),
    )
    assert settings.series_tickers == ("KXFED", "KXCPI")


def test_macro_windows_skip_crypto_duration_gate() -> None:
    now = datetime(2026, 9, 23, 18, 0, tzinfo=UTC)
    fed = MarketWindow(
        ticker="KXFEDDECISION-26DEC",
        event_ticker="KXFEDDECISION-26DEC",
        series_ticker="KXFEDDECISION",
        title="Fed",
        status="active",
        open_time=now,
        close_time=now.replace(day=24),
    )
    btc = MarketWindow(
        ticker="KXBTC15M-X",
        event_ticker="KXBTC15M-X",
        series_ticker="KXBTC15M",
        title="btc",
        status="active",
        open_time=now,
        close_time=now.replace(minute=15),
    )
    macro = Settings(
        series_policy="macro",
        series="KXFEDDECISION",
        bankroll=Decimal("34"),
        clip_dollars=Decimal("5"),
        clip_min_override=Decimal("0.01"),
        clip_max_override=Decimal("5"),
        daily_loss_override=Decimal("3.40"),
        soft_onesided=Decimal("5"),
    )
    dig6 = Settings()
    assert window_allowed(fed, macro) is True
    assert window_allowed(btc, macro) is False
    assert window_allowed(btc, dig6) is True


def test_order_id_prefix_and_series_deny(tmp_path: Path) -> None:
    settings = load_macro_settings(mock=True, series="KXFED", data_dir=_data(tmp_path))
    engine = ExecutionEngine(settings, Portfolio(settings))
    engine.ready_to_trade = True
    denied = engine.submit(_entry("KXBTC15M-T"))
    assert denied["rejected"] == "series_denied"
    assert engine.dry_run_orders == []
    for ticker in ("KXETH15M-T", "KXBTC5M-T", "KXSOL15M-T"):
        assert engine.submit(_entry(ticker))["rejected"] == "series_denied"
    placed = engine.submit(_entry("KXFEDDECISION-26DEC"))
    assert placed["dry_run"] is True
    oid = str(placed["client_order_id"])
    assert oid.startswith("MACRO-")
    uuid.UUID(oid.removeprefix("MACRO-"))
    assert engine.dry_run_orders[-1]["client_order_id"] == oid
    assert settings.live_submit is False
    again = apply_client_order_prefix("MACRO-already", "MACRO-")
    assert again == "MACRO-already"


def test_cancel_all_does_not_touch_unprefixed_orders(tmp_path: Path) -> None:
    settings = load_macro_settings(mock=True, series="KXFED", data_dir=_data(tmp_path))
    port = Portfolio(settings)
    engine = ExecutionEngine(settings, port)
    engine.ready_to_trade = True
    engine.submit(_entry("KXFED-T"))
    port.upsert_resting(
        RestingOrder(
            order_id="dig6-order",
            client_order_id=str(uuid.uuid4()),
            market_ticker="KXBTC15M-T",
            event_ticker="KXBTC15M-T",
            outcome=Outcome.YES,
            price=Decimal("0.40"),
            remaining=Decimal("1"),
        ),
        enforce_open_cap=False,
    )
    result = engine.cancel_all()
    assert result["prefix"] == "MACRO-"
    assert "dig6-order" in port.resting
    assert all(not str(oid).startswith("dry-MACRO-") for oid in port.resting)


def test_live_cancel_all_never_deletes_the_whole_account(tmp_path: Path) -> None:
    class Rest:
        def __init__(self) -> None:
            self.cancel_all_called = False
            self.cancelled: list[str] = []

        def cancel_all_orders(self) -> httpx.Response:
            self.cancel_all_called = True
            raise AssertionError("account-wide DELETE must not run on the macro desk")

        def cancel_order(self, order_id: str, market_ticker: str) -> httpx.Response:
            self.cancelled.append(order_id)
            return httpx.Response(200, json={"order_id": order_id, "ticker": market_ticker})

    settings = load_macro_settings(
        live_submit=True,
        series="KXFED",
        data_dir=_data(tmp_path),
        environ={"MACRO_LIVE_ARMED": "1"},
    )
    port = Portfolio(settings)
    rest = Rest()
    engine = ExecutionEngine(settings, port, rest)  # type: ignore[arg-type]
    engine.ready_to_trade = True
    port.upsert_resting(
        RestingOrder(
            order_id="macro-1",
            client_order_id="MACRO-1",
            market_ticker="KXFED-T",
            event_ticker="KXFED-T",
            outcome=Outcome.NO,
            price=Decimal("0.40"),
            remaining=Decimal("1"),
        ),
        enforce_open_cap=False,
    )
    port.upsert_resting(
        RestingOrder(
            order_id="dig6-1",
            client_order_id=str(uuid.uuid4()),
            market_ticker="KXBTC15M-T",
            event_ticker="KXBTC15M-T",
            outcome=Outcome.YES,
            price=Decimal("0.40"),
            remaining=Decimal("1"),
        ),
        enforce_open_cap=False,
    )
    result = engine.cancel_all()
    assert rest.cancel_all_called is False
    assert rest.cancelled == ["macro-1"]
    assert result["prefix"] == "MACRO-"
    assert "dig6-1" in port.resting
    assert "macro-1" not in port.resting


def test_pilot_dry_run_places_no_order_and_does_not_auto_quote(tmp_path: Path) -> None:
    settings = load_macro_settings(mock=True, series="KXFED", data_dir=_data(tmp_path))
    pilot = MacroLivePilot(settings)
    pilot.reconcile.attempt()
    assert pilot.portfolio.ready_to_trade is True
    pilot.step()
    assert pilot.execution.dry_run_orders == []
    result = pilot.place_order(
        ticker="KXFED-MOCK",
        side="no",
        price=Decimal("0.40"),
        count=Decimal("10"),
    )
    assert result["dry_run"] is True
    assert str(result["client_order_id"]).startswith("MACRO-")
    assert pilot.settings.live_submit is False
    denied = pilot.place_order(
        ticker="KXBTC15M-MOCK",
        side="yes",
        price=Decimal("0.40"),
        count=Decimal("1"),
    )
    assert denied["rejected"] == "series_denied"
    too_big = pilot.place_order(
        ticker="KXCPI-MOCK",
        side="yes",
        price=Decimal("0.50"),
        count=Decimal("12"),
    )
    assert too_big["rejected"] == RejectReason.PER_FILL.value
    records = pilot.tape.iter_records()
    assert records
    assert all(row.get("desk") == "macro-live" for row in records)


def test_no_fill_uses_no_price_dollars(tmp_path: Path) -> None:
    raw = {
        "fill_id": "fill-no",
        "order_id": "ord-no",
        "client_order_id": "MACRO-fill-no",
        "ticker": "KXFED-MOCK",
        "outcome_side": "no",
        "yes_price_dollars": "0.3800",
        "no_price_dollars": "0.6200",
        "count_fp": "2.00",
        "created_time": datetime.now(UTC).isoformat(),
    }
    assert price_from_order(raw, Outcome.NO) == Decimal("0.6200")
    assert price_from_order(raw, Outcome.YES) == Decimal("0.3800")
    parsed = fill_from_api(raw, event_lookup={}, day=datetime.now(UTC).date())
    assert parsed is not None
    assert parsed.outcome is Outcome.NO
    assert parsed.price == Decimal("0.6200")

    settings = load_macro_settings(mock=True, series="KXFED", data_dir=_data(tmp_path))
    pilot = MacroLivePilot(settings)
    pilot._handle_fill_msg(raw)
    pos = pilot.portfolio.positions["KXFED-MOCK"]
    assert pos.no_qty == Decimal("2.00")
    assert pos.no_cost == Decimal("1.2400")
    assert pos.yes_cost == 0

    pilot._handle_fill_msg(
        {
            **raw,
            "fill_id": "fill-btc",
            "ticker": "KXBTC15M-T",
            "client_order_id": "MACRO-btc",
            "outcome_side": "yes",
        }
    )
    pilot._handle_fill_msg(
        {
            **raw,
            "fill_id": "fill-bare",
            "client_order_id": str(uuid.uuid4()),
        }
    )
    assert "KXBTC15M-T" not in pilot.portfolio.positions
    assert len(pilot.portfolio.fills) == 1


def test_dig6_ws_fill_also_uses_no_price() -> None:
    bot = PaperBot(Settings(mock=True, dry_run=True, paper_tape=True, series="KXBTC15M"))
    bot._handle_fill_msg(
        {
            "fill_id": "fill-no",
            "order_id": "ord-no",
            "ticker": "KXBTC15M-MOCK",
            "outcome_side": "no",
            "yes_price_dollars": "0.3800",
            "no_price_dollars": "0.6200",
            "count": "2",
            "created_time": datetime.now(UTC).isoformat(),
        }
    )
    pos = bot.portfolio.positions["KXBTC15M-MOCK"]
    assert pos.no_cost == Decimal("1.24")
    assert pos.yes_cost == 0


def test_reconcile_scopes_out_crypto_and_foreign_orders(tmp_path: Path) -> None:
    settings = load_macro_settings(
        live_submit=True,
        series="KXFED",
        data_dir=_data(tmp_path),
        environ={"MACRO_LIVE_ARMED": "1"},
    )
    fed_order = _resting_order(
        "KXFED-T",
        order_id="ord-fed",
        outcome="no",
        remaining="2.00",
        yes_px="0.4000",
        no_px="0.6000",
    )
    fed_order["client_order_id"] = "MACRO-fed-1"
    bare = _resting_order("KXFED-T", order_id="ord-bare", remaining="1.00")
    bare["client_order_id"] = str(uuid.uuid4())
    btc_order = _resting_order("KXBTC15M-T", order_id="ord-btc", remaining="1.00")
    btc_order["client_order_id"] = "MACRO-should-drop"
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    fed_fill = _fill(
        "KXFED-T",
        fill_id="fill-fed",
        outcome="no",
        count="2.00",
        yes_px="0.3800",
        no_px="0.6200",
        created=created,
    )
    fed_fill["client_order_id"] = "MACRO-fill-fed"
    btc_fill = _fill(
        "KXBTC15M-T",
        fill_id="fill-btc",
        outcome="yes",
        count="1.00",
        created=created,
    )
    btc_fill["client_order_id"] = "MACRO-btc-fill"
    rest = FakeRest(
        [
            _yes_position("KXBTC15M-T", qty="20.00", exposure="10.0000"),
            _yes_position("KXFED-T", qty="2.00", exposure="0.8000"),
        ],
        [fed_order, bare, btc_order],
        fills=[fed_fill, btc_fill],
    )
    rec = Reconciler(settings, rest=rest, portfolio=Portfolio(settings))
    state = rec.attempt(datetime.now(UTC))
    assert state.ready_to_trade is True
    assert set(rec.portfolio.positions) == {"KXFED-T"}
    assert set(rec.portfolio.resting) == {"ord-fed"}
    assert rec.portfolio.resting["ord-fed"].client_order_id == "MACRO-fed-1"
    assert rec.portfolio.resting["ord-fed"].price == Decimal("0.6000")
    assert len(rec.portfolio.fills) == 1
    assert rec.portfolio.fills[0].price == Decimal("0.6200")
    assert rec.portfolio.fills[0].outcome is Outcome.NO


def test_macro_clip_band_and_dig6_band() -> None:
    macro = Settings(
        series_policy="macro",
        series="KXFED",
        bankroll=Decimal("34"),
        clip_dollars=Decimal("5"),
        clip_min_override=Decimal("0.01"),
        clip_max_override=Decimal("5"),
        max_open_override=Decimal("5"),
        daily_loss_override=Decimal("3.40"),
        max_onesided_override=Decimal("5"),
        soft_onesided=Decimal("5"),
    )
    engine = RiskEngine(macro)
    now = datetime(2026, 9, 23, 18, 0, tzinfo=UTC)
    close = datetime(2026, 12, 16, 19, 0, tzinfo=UTC)
    snap = Portfolio(macro).snapshot()
    allowed = engine.evaluate(
        _entry("KXFED-T", price="0.50", count="10"),
        snap,
        close_time=close,
        now=now,
    )
    assert allowed.allowed is True
    rejected = engine.evaluate(
        _entry("KXFED-T", price="0.50", count="11"),
        snap,
        close_time=close,
        now=now,
    )
    assert rejected.allowed is False
    assert rejected.reason is RejectReason.PER_FILL

    dig6 = RiskEngine(Settings())
    dig6_snap = Portfolio(Settings()).snapshot()
    small = dig6.evaluate(
        _entry("KXBTC15M-T", price="0.50", count="10"),
        dig6_snap,
        close_time=close,
        now=now,
    )
    assert small.allowed is False
    assert small.reason is RejectReason.PER_FILL


def test_tape_tags_macro_desk_only(tmp_path: Path) -> None:
    macro = JsonlTape(tmp_path / "macro" / "tape.jsonl", desk="macro-live")
    row = macro.write("dry_run", ticker="KXFED-T")
    assert row["desk"] == "macro-live"
    dig6 = JsonlTape(tmp_path / "dig6" / "tape.jsonl")
    bare = dig6.write("quote", ticker="KXBTC15M-T")
    assert "desk" not in bare


def test_status_and_http_order_stay_dry_run(tmp_path: Path) -> None:
    settings = load_macro_settings(mock=True, series="KXFED", data_dir=_data(tmp_path))
    pilot = MacroLivePilot(settings)
    pilot.reconcile.attempt()
    status = pilot.status_payload()
    assert status["desk"] == "macro-live"
    assert status["dry_run"] is True
    assert status["live_armed"] is False
    assert status["live_submit"] is False
    assert status["hud_port"] == 8082
    assert status["auto_quote"] is False
    assert status["client_order_prefix"] == "MACRO-"
    app = create_app(pilot, HudHub(), MidHistory())
    client = TestClient(app)
    health = client.get("/api/health")
    assert health.status_code == 200
    body = client.get("/api/macro/status").json()
    assert body["live_submit"] is False
    placed = client.post(
        "/api/macro/order",
        json={"ticker": "KXFED-MOCK", "side": "no", "price": "0.40", "count": "10"},
    )
    assert placed.status_code == 200
    payload = placed.json()
    assert payload["dry_run"] is True
    assert str(payload["client_order_id"]).startswith("MACRO-")
    denied = client.post(
        "/api/macro/order",
        json={"ticker": "KXETH15M-MOCK", "side": "yes", "price": "0.40", "count": "1"},
    )
    assert denied.json()["rejected"] == "series_denied"


def test_launcher_and_cli_help() -> None:
    text = Path("start-macro-live-pilot.ps1").read_text(encoding="utf-8")
    assert "macro-live" in text
    assert "8082" in text
    assert "data/macro-live-pilot/" in text
    assert "MACRO_LIVE_ARMED" in text
    assert "MACRO-" in text
    assert "data/live-pilot/" in text
    assert "-LiveSubmit" in text
    result = subprocess.run(
        [sys.executable, "-m", "kalshi_pbot", "macro-live", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    combined = f"{result.stdout}\n{result.stderr}"
    assert "--live-submit" in combined
    assert "--mock" in combined
    hud = Path("start-hud.bat").read_text(encoding="ascii")
    assert "python -m kalshi_pbot hud" in hud
    assert "8080" in hud
    assert "macro-live" not in hud
