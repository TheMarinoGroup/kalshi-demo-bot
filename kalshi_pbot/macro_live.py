"""Kalshi macro event-contract live pilot.

Separate from Dig6 crypto 15m MM:

* ``client_order_id`` prefix ``MACRO-`` (Dig6 uses bare UUIDs)
* data directory ``data/macro-live-pilot/`` (never ``data/live-pilot/``)
* HUD/API on port **8082** (Dig6 paper is 8080, Dig6 live is 8081)
* tape and logs tagged ``desk=macro-live``
* kill latch at ``data/macro-live-pilot/kill-latch.json``

Default is dry-run. Real Default-shard orders require ``--live-submit`` and
``MACRO_LIVE_ARMED=1``. This module does not auto-quote the Dig6 maker and
does not transfer balance between shards.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from kalshi_pbot.config import PROD_REST, Settings
from kalshi_pbot.macro_series import is_macro_market_ticker
from kalshi_pbot.runner import PaperBot
from kalshi_pbot.types import (
    CancelIntent,
    D,
    IntentKind,
    Liquidity,
    Outcome,
    QuoteIntent,
    TimeInForce,
)

log = structlog.get_logger(__name__)

MACRO_DESK = "macro-live"
MACRO_PROFILE = "macro_live_pilot"
MACRO_DATA_DIR = "data/macro-live-pilot"
MACRO_HUD_PORT = 8082
MACRO_OID_PREFIX = "MACRO-"
MACRO_BANKROLL = Decimal("34")
MACRO_CLIP = Decimal("5")
MACRO_CLIP_FLOOR = Decimal("0.01")
MACRO_DAILY_KILL = Decimal("3.40")  # ≈10% of the $34 Default-shard cash cap
MACRO_MAX_IDEA = Decimal("5")
MACRO_MAX_ONESIDED = Decimal("5")
DIG6_HUD_PORTS = frozenset({8080, 8081})
DIG6_DATA_DIRS = frozenset({"data", "data/live-pilot"})

# Concrete series queried at startup. Allowlist is prefix-based, so
# KXFEDDECISION is admitted by KXFED*, KXCPICORE by KXCPI*, and so on.
DEFAULT_MACRO_SERIES: tuple[str, ...] = (
    "KXFEDDECISION",
    "KXFED",
    "KXCPI",
    "KXCPICORE",
    "KXGDP",
    "KXPAYROLLS",
    "KXU3",
    "KXNFP",
    "KXPCE",
    "KXPCECORE",
    "KXJOBLESS",
    "KXPPI",
    "KXRETAIL",
    "KXISM",
    "KXFOMC",
)


class MacroArmError(RuntimeError):
    """Raised when --live-submit is missing MACRO_LIVE_ARMED=1."""


class MacroOrderBody(BaseModel):
    ticker: str = Field(min_length=3, max_length=120)
    side: str = Field(min_length=2, max_length=8)
    price: str = Field(min_length=1, max_length=16)
    count: str = Field(min_length=1, max_length=16)
    post_only: bool = True


class MacroCancelBody(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    ticker: str = Field(default="", max_length=120)


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def env_live_armed(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return _truthy(env.get("MACRO_LIVE_ARMED")) or _truthy(env.get("KALSHI_LIVE_ARMED"))


def resolve_macro_arm(
    *,
    live_submit: bool,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Real orders only when the CLI flag and the env latch are both set.

    Env alone does not arm. The flag alone does not arm.
    """
    armed = env_live_armed(environ)
    if live_submit and not armed:
        raise MacroArmError(
            "Refusing real orders. Macro pilot stays dry-run unless you pass "
            "--live-submit AND set MACRO_LIVE_ARMED=1 "
            "(KALSHI_LIVE_ARMED=1 is accepted as an alias)."
        )
    if armed and not live_submit:
        log.info(
            "macro_live_armed_ignored",
            desk=MACRO_DESK,
            hint="MACRO_LIVE_ARMED is set but --live-submit was not passed; staying dry-run",
        )
    return bool(live_submit and armed)


def assert_macro_data_dir(path: str) -> str:
    norm = path.replace("\\", "/").rstrip("/")
    leaf = norm.split("/")[-1]
    if norm in DIG6_DATA_DIRS or leaf == "live-pilot":
        raise ValueError(
            f"macro pilot refuses Dig6 data dir {path!r}; use {MACRO_DATA_DIR}"
        )
    if "macro-live-pilot" not in norm:
        raise ValueError(
            f"macro data dir must live under a macro-live-pilot path, got {path!r}"
        )
    return norm


def assert_macro_port(port: int) -> int:
    if port in DIG6_HUD_PORTS:
        raise ValueError(
            f"macro HUD port {port} collides with Dig6 "
            f"(paper 8080 / live 8081); use {MACRO_HUD_PORT}"
        )
    if port <= 0:
        raise ValueError("hud port must be positive")
    return port


def load_macro_settings(
    *,
    live_submit: bool = False,
    mock: bool = False,
    series: str | None = None,
    data_dir: str | None = None,
    hud_port: int = MACRO_HUD_PORT,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Settings for the macro pilot. Dig6 defaults are not read as the profile.

    Constructor kwargs override ``KALSHI_*`` env values, so a Dig6 ``.env``
    (bankroll 500, series KXBTC15M, port 8080, ``data/tape.jsonl``) cannot
    retarget this desk.
    """
    if mock and live_submit:
        log.info("macro_mock_forces_dry_run", desk=MACRO_DESK)
    armed = False if mock else resolve_macro_arm(live_submit=live_submit, environ=environ)
    data = assert_macro_data_dir(data_dir or MACRO_DATA_DIR)
    port = assert_macro_port(hud_port)
    series_s = series.strip() if series else ",".join(DEFAULT_MACRO_SERIES)
    overrides: dict[str, object] = {
        "series_policy": "macro",
        "series": series_s,
        "bankroll": MACRO_BANKROLL,
        "clip_dollars": MACRO_CLIP,
        "clip_min_override": MACRO_CLIP_FLOOR,
        "clip_max_override": MACRO_CLIP,
        "max_open_override": MACRO_MAX_IDEA,
        "daily_loss_override": MACRO_DAILY_KILL,
        "max_onesided_override": MACRO_MAX_ONESIDED,
        # Validator requires a soft layer when daily kill <= clip. The pilot
        # does not run the Dig6 unpaired-age flatten loop.
        "soft_onesided": MACRO_CLIP,
        "max_unpaired_age_seconds": 45,
        "client_order_prefix": MACRO_OID_PREFIX,
        "desk_tag": MACRO_DESK,
        "desk_profile": MACRO_PROFILE,
        "hud": True,
        "hud_port": port,
        "windows_path": f"{data}/windows.json",
        "tape_path": f"{data}/tape.jsonl",
        "kill_latch_path": f"{data}/kill-latch.json",
        "dry_run": not armed,
        "paper_tape": False,
        "live_armed": armed,
        "mock": mock,
        "cancel_orphans": False,
        "max_windows": 1,
        "quote_mode": "one_sided",
    }
    if armed:
        overrides.update(
            env="production",
            allow_production=True,
            allow_prod_ws=True,
            ws_env="production",
            order_rest=PROD_REST,
            portfolio_rest=PROD_REST,
        )
    settings = Settings(**overrides)
    kept = settings.series_tickers
    if not kept:
        raise ValueError("macro series allowlist is empty")
    Path(data).mkdir(parents=True, exist_ok=True)
    return settings


class MacroLivePilot(PaperBot):
    """Discover macro markets, reconcile, and place/cancel. No Dig6 auto-quote."""

    def __init__(self, settings: Settings) -> None:
        if settings.series_policy != "macro":
            raise RuntimeError("MacroLivePilot requires series_policy=macro")
        structlog.contextvars.bind_contextvars(desk=settings.desk_tag or MACRO_DESK)
        super().__init__(settings)
        self.pending_order: dict[str, Any] | None = None

    def step(self, now: datetime | None = None) -> list[QuoteIntent]:
        """Reconcile and honor the kill latch. Do not run maker / pair-arb."""
        now = now or datetime.now(UTC)
        self.reconcile.maybe_attempt(now)
        self.portfolio.reset_day_if_needed(now)
        books = {
            market.ticker: book
            for market in self.universe.markets.values()
            if (book := self.books.get(market.ticker)) is not None
        }
        snapshot = self.portfolio.snapshot(books)
        self.risk.maybe_trip_limits(snapshot)
        if self.risk.kill_active:
            self._sync_kill_flags()
            self.execution.cancel_all()
            self.hitl.note_reason(self.risk.kill_reason or "kill")
        elif self.pending_order is not None and self.portfolio.ready_to_trade:
            pending = self.pending_order
            self.pending_order = None
            self.place_order(**pending)
        self._publish_hud(now)
        return []

    def _close_time_for(self, ticker: str) -> tuple[str, datetime]:
        pools = list(self.universe.markets.values()) + list(self.universe.upcoming)
        for market in pools:
            if market.ticker == ticker:
                return market.event_ticker, market.close_time
        return ticker, datetime.now(UTC) + timedelta(days=7)

    def place_order(
        self,
        *,
        ticker: str,
        side: str,
        price: Decimal | str,
        count: Decimal | str,
        post_only: bool = True,
    ) -> dict[str, Any]:
        """Place one event-contract order through risk + execution.

        ``price`` is the outcome price (what you pay for YES or for NO).
        ``count`` is contracts. Notional is ``price × count`` and must sit
        inside the $5 clip / idea cap. Dry-run does not POST.
        """
        market = ticker.strip().upper()
        outcome_raw = side.strip().lower()
        if outcome_raw not in {"yes", "no"}:
            return {"ok": False, "rejected": "side", "dry_run": not self.settings.live_submit}
        if not is_macro_market_ticker(market):
            log.warning("macro_series_denied", ticker=market, desk=MACRO_DESK)
            if self.tape:
                self.tape.write("series_denied", ticker=market)
            return {
                "ok": False,
                "rejected": "series_denied",
                "ticker": market,
                "dry_run": True,
            }
        px = D(price)
        qty = D(count)
        outcome = Outcome.YES if outcome_raw == "yes" else Outcome.NO
        event_ticker, close_time = self._close_time_for(market)
        intent = QuoteIntent(
            market_ticker=market,
            event_ticker=event_ticker,
            outcome=outcome,
            price=px,
            count=qty,
            liquidity=Liquidity.MAKER if post_only else Liquidity.TAKER,
            tif=TimeInForce.GTC,
            post_only=post_only,
            kind=IntentKind.ENTRY,
            reason="macro_live_pilot",
        )
        decision = self.risk.evaluate(
            intent,
            self.portfolio.snapshot(),
            close_time=close_time,
            now=datetime.now(UTC),
        )
        if not decision.allowed:
            log.info(
                "macro_risk_reject",
                ticker=market,
                reason=decision.reason.value,
                detail=decision.detail,
                desk=MACRO_DESK,
            )
            if self.tape:
                self.tape.write(
                    "risk_reject",
                    ticker=market,
                    reason=decision.reason.value,
                    detail=decision.detail,
                )
            return {
                "ok": False,
                "rejected": decision.reason.value,
                "detail": decision.detail,
                "dry_run": not self.settings.live_submit,
            }
        result = self.execution.submit(intent)
        result["desk"] = MACRO_DESK
        result["live_submit"] = self.settings.live_submit
        return result

    def cancel_order(self, *, order_id: str, ticker: str = "") -> dict[str, Any]:
        order = self.portfolio.resting.get(order_id)
        prefix = self.settings.client_order_prefix or MACRO_OID_PREFIX
        if order is not None and not str(order.client_order_id).startswith(prefix):
            return {
                "ok": False,
                "rejected": "not_macro_order",
                "order_id": order_id,
                "dry_run": not self.settings.live_submit,
            }
        market = ticker or (order.market_ticker if order else "")
        event = order.event_ticker if order else market
        if not market:
            return {"ok": False, "rejected": "missing_ticker", "order_id": order_id}
        return self.execution.cancel(
            CancelIntent(
                market_ticker=market,
                event_ticker=event,
                order_id=order_id,
                client_order_id=order.client_order_id if order else None,
                reason="macro_cancel",
            )
        )

    def status_payload(self) -> dict[str, Any]:
        return {
            "desk": self.settings.desk_tag or MACRO_DESK,
            "profile": self.settings.desk_profile,
            "dry_run": self.settings.dry_run,
            "live_armed": self.settings.live_armed,
            "live_submit": self.settings.live_submit,
            "hud_port": self.settings.hud_port,
            "data_dir": str(Path(self.settings.tape_path).parent),
            "kill_latch": self.settings.kill_latch_path,
            "client_order_prefix": self.settings.client_order_prefix,
            "bankroll": str(self.settings.bankroll),
            "clip": str(self.settings.clip),
            "clip_min": str(self.settings.clip_floor),
            "clip_max": str(self.settings.clip_ceiling),
            "max_idea": str(self.settings.max_open_notional),
            "daily_kill": str(self.settings.daily_loss_limit),
            "max_onesided": str(self.settings.max_onesided),
            "series": list(self.settings.series_tickers),
            "ready_to_trade": self.portfolio.ready_to_trade,
            "auto_quote": False,
        }

    def mount_routes(self, app: FastAPI) -> None:
        pilot = self

        @app.get("/api/macro/status")
        def macro_status() -> dict[str, Any]:
            return pilot.status_payload()

        @app.post("/api/macro/order")
        def macro_order(body: MacroOrderBody) -> dict[str, Any]:
            try:
                result = pilot.place_order(
                    ticker=body.ticker,
                    side=body.side,
                    price=body.price,
                    count=body.count,
                    post_only=body.post_only,
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return result

        @app.post("/api/macro/cancel")
        def macro_cancel(body: MacroCancelBody) -> dict[str, Any]:
            return pilot.cancel_order(order_id=body.order_id, ticker=body.ticker)


def run_macro_pilot(settings: Settings, pending: dict[str, Any] | None = None) -> None:
    structlog.contextvars.bind_contextvars(desk=settings.desk_tag or MACRO_DESK)
    bot = MacroLivePilot(settings)
    if pending:
        bot.pending_order = pending
    log.info(
        "macro_live_start",
        desk=MACRO_DESK,
        dry_run=settings.dry_run,
        live_armed=settings.live_armed,
        live_submit=settings.live_submit,
        port=settings.hud_port,
        data_dir=str(Path(settings.tape_path).parent),
        kill_latch=settings.kill_latch_path,
        prefix=settings.client_order_prefix,
        bankroll=str(settings.bankroll),
        clip=str(settings.clip),
        daily_kill=str(settings.daily_loss_limit),
        max_idea=str(settings.max_open_notional),
        series=list(settings.series_tickers),
        auto_quote=False,
    )
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        bot.stop()
