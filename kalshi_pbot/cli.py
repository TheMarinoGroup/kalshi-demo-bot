"""CLI for the Kalshi demo/paper bot."""

from __future__ import annotations

from typing import Annotated

import structlog
import typer

from kalshi_pbot.config import LATENCY_BUCKETS, Settings, load_settings
from kalshi_pbot.logging_setup import configure_logging

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Kalshi demo/paper bot for 15-minute crypto Up/Down market-making.",
)
log = structlog.get_logger(__name__)


def _settings(
    *,
    dry_run: bool | None = None,
    demo_submit: bool = False,
    mock: bool = False,
    series: str | None = None,
    bankroll: float | None = None,
    latency: int | None = None,
    tape: str | None = None,
    hud: bool = False,
) -> Settings:
    overrides: dict[str, object] = {}
    if mock:
        overrides["mock"] = True
        overrides["dry_run"] = True
        overrides["paper_tape"] = True
    if demo_submit:
        overrides["dry_run"] = False
        overrides["paper_tape"] = False
        overrides["mock"] = False
    elif dry_run is True:
        overrides["dry_run"] = True
        overrides["paper_tape"] = True
    if series:
        overrides["series"] = series
    if bankroll is not None:
        overrides["bankroll"] = bankroll
    if latency is not None:
        overrides["latency_ms"] = latency
    if tape:
        overrides["tape_path"] = tape
    if hud:
        overrides["hud"] = True
    settings = load_settings(**overrides)
    if demo_submit and not settings.has_credentials():
        raise typer.BadParameter(
            "--demo-submit needs KALSHI_API_KEY_ID and a private key path or PEM."
        )
    if demo_submit and settings.env != "demo" and not settings.allow_production:
        raise typer.BadParameter("Refusing non-demo submit without KALSHI_ALLOW_PRODUCTION=1")
    return settings


@app.command()
def run(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run/--no-dry-run", help="Log orders only (default)."),
    ] = True,
    demo_submit: Annotated[
        bool,
        typer.Option(
            "--demo-submit",
            help="Place/cancel orders on the Kalshi DEMO API. Off by default.",
        ),
    ] = False,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Use synthetic 15m crypto books (implies dry-run)."),
    ] = False,
    series: Annotated[
        str | None,
        typer.Option("--series", help="Comma-separated series tickers."),
    ] = None,
    bankroll: Annotated[
        float | None,
        typer.Option("--bankroll", help="Paper bankroll; risk limits rescale."),
    ] = None,
    latency: Annotated[
        int,
        typer.Option(
            "--latency",
            help="Paper-matcher latency bucket in ms (50, 150, or 500).",
        ),
    ] = 150,
    tape: Annotated[
        str | None,
        typer.Option("--tape", help="JSONL paper-tape path."),
    ] = None,
    hud: Annotated[
        bool,
        typer.Option("--hud", help="Serve the Bloomberg-style desk HUD (default :8080)."),
    ] = False,
) -> None:
    """Discover windows, evaluate maker/pair quotes, and paper-tape or demo-submit."""
    if latency not in LATENCY_BUCKETS:
        raise typer.BadParameter(f"--latency must be one of {LATENCY_BUCKETS}")
    settings = _settings(
        dry_run=dry_run,
        demo_submit=demo_submit,
        mock=mock,
        series=series,
        bankroll=bankroll,
        latency=latency,
        tape=tape,
        hud=hud,
    )
    configure_logging(settings.log_level, settings.log_json)
    if demo_submit:
        log.warning("demo_submit_enabled", order_rest=settings.resolved_order_rest)
    from kalshi_pbot.runner import run_bot

    run_bot(settings)


@app.command()
def hud(
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Synthetic 15m books (still paper-tape)."),
    ] = False,
    series: Annotated[str | None, typer.Option("--series")] = None,
    latency: Annotated[int, typer.Option("--latency")] = 150,
    host: Annotated[str, typer.Option("--host")] = "0.0.0.0",
    port: Annotated[int, typer.Option("--port")] = 8080,
) -> None:
    """Run the paper bot and open the desk HUD. Never POSTs orders."""
    if latency not in LATENCY_BUCKETS:
        raise typer.BadParameter(f"--latency must be one of {LATENCY_BUCKETS}")
    settings = _settings(dry_run=True, mock=mock, series=series, latency=latency, hud=True)
    settings.hud_host = host
    settings.hud_port = port
    configure_logging(settings.log_level, settings.log_json)
    log.info("hud_start", url=f"http://127.0.0.1:{port}", mock=mock, paper_tape=True)
    from kalshi_pbot.runner import run_bot

    run_bot(settings)


@app.command()
def discover(
    mock: Annotated[bool, typer.Option("--mock")] = False,
    series: Annotated[str | None, typer.Option("--series")] = None,
) -> None:
    """List open + unopened 15-minute windows via GET /events (prod public REST)."""
    settings = _settings(mock=mock, series=series)
    configure_logging(settings.log_level, settings.log_json)
    from kalshi_pbot.runner import discover_once

    markets = discover_once(settings)
    if not markets:
        typer.echo("No open 15m windows found (try --mock).")
        raise typer.Exit(code=0)
    for market in markets:
        typer.echo(
            f"{market.series_ticker:10} {market.ticker:28} "
            f"open={market.open_time.isoformat()} close={market.close_time.isoformat()} "
            f"fee={market.fee_type}×{market.fee_multiplier}"
        )


@app.command()
def status() -> None:
    """Print resolved config and Risk Desk v1 limits (no secrets)."""
    settings = load_settings()
    configure_logging(settings.log_level, settings.log_json)
    typer.echo(f"env              {settings.env}")
    typer.echo(f"data_rest        {settings.resolved_data_rest}")
    typer.echo(f"portfolio_rest   {settings.resolved_portfolio_rest}  (reconcile-read)")
    typer.echo(f"order_rest       {settings.resolved_order_rest}  (order-write)")
    typer.echo(f"ws               {settings.resolved_ws_url}")
    typer.echo(f"dry_run          {settings.dry_run}")
    typer.echo(f"paper_tape       {settings.paper_tape}")
    typer.echo(f"latency_ms       {settings.latency_ms}")
    typer.echo(f"live_submit      {settings.live_submit}")
    typer.echo(f"credentials      {settings.has_credentials()}")
    typer.echo(f"series           {','.join(settings.series_tickers)}")
    typer.echo(f"bankroll         ${settings.bankroll}  (paper-v2 Option B default $500)")
    typer.echo(f"clip             ${settings.clip}  (band $10–$30)")
    typer.echo(f"max_open         ${settings.max_open_notional}  (5%)")
    typer.echo(f"daily_loss_kill  ${settings.daily_loss_limit}  (2%)")
    typer.echo(f"max_onesided     ${settings.max_onesided}  (3%)")
    typer.echo(f"max_windows      {settings.max_windows}")
    typer.echo(f"unpaired_age_s   {settings.max_unpaired_age_seconds}  (soft abort; 0=off)")
    typer.echo(
        f"soft_onesided    ${settings.soft_onesided}  "
        f"(flatten; hard kill ${settings.max_onesided})"
    )
    typer.echo(f"only_underround  {settings.only_quote_underround}")
    typer.echo(f"kelly_max        {settings.kelly_max}  (size ≤ this fraction of bankroll)")
    typer.echo(
        f"desk_mode        {settings.desk_mode}  "
        "(PAPER auto / HITL approvals; LIVE → LIVE_BLOCKED, no unlock)"
    )
    typer.echo(f"hitl_timeout_s   {settings.hitl_timeout_seconds}")
    typer.echo(f"allow_production {settings.allow_production}  (must stay false on this desk)")
    typer.echo(f"last_seconds     {settings.last_seconds}  (Risk Desk floor 60s)")
    typer.echo(
        f"settle_recycle   {settings.effective_settle_recycle_seconds}s  "
        f"(close→settlement p99≈59s; not expected_expiration)"
    )
    typer.echo(
        f"settle_rare_tail {settings.settle_rare_tail}  ({settings.settle_rare_tail_seconds}s)"
    )
    typer.echo(f"quote_mode       {settings.quote_mode}")
    typer.echo(f"min_edge         {settings.min_edge}")
    typer.echo(f"taker_pair_arb   {settings.taker_pair_arb}")
    typer.echo(f"windows_path     {settings.windows_path}")
    typer.echo(f"tape_path        {settings.tape_path}")
    typer.echo(f"kill_latch       {settings.kill_latch_path}")
    typer.echo(
        f"cancel_orphans   {settings.cancel_orphans}  "
        "(demo-submit only; production never auto-cancels)"
    )
    typer.echo(f"min_window_min   {settings.min_window_minutes}  (15m+ only)")
    typer.echo(f"hud              {settings.hud}  (:{settings.hud_port})")


@app.command()
def replay(
    tape: Annotated[
        str,
        typer.Argument(help="JSONL paper tape to aggregate."),
    ] = "data/tape.jsonl",
) -> None:
    """Replay a paper tape into an expectancy summary (no orders)."""
    settings = load_settings()
    configure_logging(settings.log_level, settings.log_json)
    from kalshi_pbot.expectancy import replay_tape

    report = replay_tape(tape, settings)
    typer.echo(f"records          {report.records}")
    typer.echo(f"quotes           {report.quotes}")
    typer.echo(f"paper_fills      {report.paper_fills}")
    typer.echo(f"ambiguous_wipes  {report.ambiguous_wipes}")
    typer.echo(f"fees             {report.fees}")
    typer.echo(f"fill_notional    {report.fill_notional}")
    typer.echo(f"by_latency       {report.by_latency}")
    typer.echo(f"by_kind          {report.by_kind}")


@app.command()
def flatten(
    demo_submit: Annotated[bool, typer.Option("--demo-submit")] = False,
) -> None:
    """Cancel all resting orders. Demo-submit required to hit the API."""
    settings = _settings(demo_submit=demo_submit, dry_run=not demo_submit)
    configure_logging(settings.log_level, settings.log_json)
    from kalshi_pbot.execution import ExecutionEngine
    from kalshi_pbot.kalshi_client import KalshiClient
    from kalshi_pbot.portfolio import Portfolio

    if settings.dry_run or settings.paper_tape:
        log.info("flatten_dry_run", hint="pass --demo-submit to cancel demo orders")
        return
    client = KalshiClient(settings)
    try:
        engine = ExecutionEngine(settings, Portfolio(settings), client.rest)
        result = engine.cancel_all()
        log.info("flatten_done", **{k: str(v) for k, v in result.items()})
    finally:
        client.close()


@app.command("macro-live")
def macro_live(
    live_submit: Annotated[
        bool,
        typer.Option(
            "--live-submit",
            help="Post real Default-shard orders. Also requires MACRO_LIVE_ARMED=1.",
        ),
    ] = False,
    mock: Annotated[
        bool,
        typer.Option("--mock", help="Synthetic macro books. Stays dry-run."),
    ] = False,
    series: Annotated[
        str | None,
        typer.Option("--series", help="Comma-separated macro series (KXFED*, KXCPI*, …)."),
    ] = None,
    ticker: Annotated[
        str | None,
        typer.Option("--ticker", help="Optional one-shot market ticker to place after reconcile."),
    ] = None,
    side: Annotated[
        str | None,
        typer.Option("--side", help="yes or no (outcome you buy). Requires --ticker."),
    ] = None,
    price: Annotated[
        float | None,
        typer.Option("--price", help="Outcome price in dollars (NO uses the NO price)."),
    ] = None,
    count: Annotated[
        float | None,
        typer.Option("--count", help="Contract count. Notional = price × count, max $5."),
    ] = None,
    port: Annotated[
        int,
        typer.Option("--port", help="HUD/API port. Default 8082. 8080 and 8081 are refused."),
    ] = 8082,
) -> None:
    """Macro event pilot (Fed/CPI/GDP/Payrolls). Dry-run unless explicitly armed.

    Does not start the Dig6 crypto 15m maker. Data stays in data/macro-live-pilot/.
    """
    from kalshi_pbot.macro_live import MacroArmError, load_macro_settings, run_macro_pilot

    try:
        settings = load_macro_settings(
            live_submit=live_submit,
            mock=mock,
            series=series,
            hud_port=port,
        )
    except MacroArmError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    configure_logging(settings.log_level, settings.log_json)
    pending = None
    if ticker or side or price is not None or count is not None:
        if not ticker or not side or price is None or count is None:
            raise typer.BadParameter("--ticker requires --side, --price, and --count")
        pending = {
            "ticker": ticker,
            "side": side,
            "price": price,
            "count": count,
        }
    log.info(
        "macro_live_cli",
        desk="macro-live",
        dry_run=settings.dry_run,
        live_armed=settings.live_armed,
        url=f"http://127.0.0.1:{settings.hud_port}",
        data_dir="data/macro-live-pilot",
    )
    run_macro_pilot(settings, pending=pending)


@app.command("reset-kill")
def reset_kill() -> None:
    """Document how to clear a latched kill switch (process restart + this flag)."""
    typer.echo(
        "Daily-loss and manual kills stay latched (persisted in data/kill-latch.json) "
        "until an explicit reset. Watchdog process restart does not clear them. "
        "Paper-tape open overshoot is refused before register/fill and does not trip kill."
    )


if __name__ == "__main__":
    app()
