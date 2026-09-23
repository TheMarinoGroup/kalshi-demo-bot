"""Macro event-series allowlist for the live pilot.

Dig6 crypto Up/Down (``KXBTC15M``, ``KXETH15M``, any crypto ``*15M`` / ``*5M``)
is hard-denied. Unknown series are denied too. This module does not change
``kalshi_pbot.series`` — that gate stays 15-minute-or-longer crypto only.
"""

from __future__ import annotations

import re
from typing import Any

import structlog

from kalshi_pbot.series import is_supported_window
from kalshi_pbot.types import MarketWindow

log = structlog.get_logger(__name__)

# Prefix match: KXFED* covers KXFED and KXFEDDECISION, KXCPI* covers KXCPICORE, …
MACRO_ALLOW_PREFIXES: tuple[str, ...] = (
    "KXFED",
    "KXCPI",
    "KXGDP",
    "KXPAYROLLS",
    "KXU3",
    "KXNFP",
    "KXPCE",
    "KXJOBLESS",
    "KXPPI",
    "KXRETAIL",
    "KXISM",
    "KXFOMC",
    "KXUNEMPLOY",
    "KXUNRATE",
    "KXINFLATION",
    "KXHPI",
    "KXHOUSING",
    "KXEXISTINGHOME",
    "KXEFFR",
    "KXFFR",
)

# Dig6 books, any tenor. Plus other crypto Up/Down 5m/15m clips.
_CRYPTO_ASSETS = (
    "BTC",
    "ETH",
    "SOL",
    "DOGE",
    "XRP",
    "BNB",
    "ADA",
    "AVAX",
    "LINK",
    "LTC",
    "BCH",
    "SHIB",
    "PEPE",
    "WIF",
    "BONK",
    "HYPE",
    "SUI",
    "TON",
    "DOT",
    "NEAR",
    "APT",
)
_CRYPTO_SHORT = re.compile(
    r"(?:^|-)(?:" + "|".join(_CRYPTO_ASSETS) + r")\d*(?:5M|15M)$",
    re.IGNORECASE,
)


def series_head(ticker: str) -> str:
    """Series token of a series ticker or a market ticker (``SERIES-REST``)."""
    return (ticker or "").strip().upper().split("-", 1)[0]


def is_crypto_denied(ticker: str) -> bool:
    """Hard-deny Dig6 crypto Up/Down: every KXBTC*/KXETH* plus crypto *5M/*15M."""
    head = series_head(ticker)
    if not head:
        return False
    if head.startswith("KXBTC") or head.startswith("KXETH"):
        return True
    if head.endswith("15M") or head.endswith("5M"):
        body = head[2:] if head.startswith("KX") else head
        if _CRYPTO_SHORT.search(body) or any(asset in head for asset in _CRYPTO_ASSETS):
            return True
    return False


def is_macro_series(ticker: str) -> bool:
    """True when the series (or market) head is on the macro allowlist and not crypto-denied."""
    head = series_head(ticker)
    if not head or is_crypto_denied(head):
        return False
    return any(head.startswith(prefix) for prefix in MACRO_ALLOW_PREFIXES)


def is_macro_market_ticker(ticker: str) -> bool:
    return is_macro_series(ticker)


def is_macro_window(market: MarketWindow) -> bool:
    if is_crypto_denied(market.series_ticker) or is_crypto_denied(market.ticker):
        return False
    return is_macro_series(market.series_ticker)


def window_allowed(market: MarketWindow, settings: object) -> bool:
    """Dig6 keeps the 15m+ duration gate. Macro uses the event allowlist."""
    if getattr(settings, "series_policy", "dig6") == "macro":
        return is_macro_window(market)
    minutes = int(getattr(settings, "min_window_minutes", 15))
    return is_supported_window(market, minutes)


def filter_macro_series(tickers: list[str]) -> tuple[str, ...]:
    """Keep allowlisted series. Crypto and unknown names are dropped (deny wins)."""
    kept: list[str] = []
    denied: list[str] = []
    for raw in tickers:
        ticker = raw.strip().upper()
        if not ticker or ticker in kept:
            continue
        if is_macro_series(ticker):
            kept.append(ticker)
        else:
            denied.append(ticker)
    if denied:
        log.warning("macro_series_dropped", denied=denied, kept=kept)
    return tuple(kept)


def order_belongs_to_macro(client_order_id: str, prefix: str) -> bool:
    if not prefix:
        return False
    return str(client_order_id or "").startswith(prefix)


def fill_belongs_on_macro_desk(raw: dict[str, Any], prefix: str) -> bool:
    """Account-wide fills enter the macro blotter only with our prefix and a macro ticker."""
    ticker = str(raw.get("ticker") or raw.get("market_ticker") or "")
    if not is_macro_market_ticker(ticker):
        return False
    return order_belongs_to_macro(str(raw.get("client_order_id") or ""), prefix)


def scope_macro_snapshot(
    positions: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    settlements: list[dict[str, Any]],
    *,
    prefix: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Drop Dig6 crypto rows and non-prefixed orders/fills so blotters do not mix.

    Positions and settlements have no client order id. They are kept only when
    the ticker is an allowlisted macro series (crypto is always removed).
    Resting orders and fills must also carry the ``MACRO-`` prefix.
    """

    def _ticker(raw: dict[str, Any]) -> str:
        return str(raw.get("ticker") or raw.get("market_ticker") or "")

    kept_positions = [row for row in positions if is_macro_market_ticker(_ticker(row))]
    kept_orders = [
        row
        for row in orders
        if is_macro_market_ticker(_ticker(row))
        and order_belongs_to_macro(str(row.get("client_order_id") or ""), prefix)
    ]
    kept_fills = [row for row in fills if fill_belongs_on_macro_desk(row, prefix)]
    kept_settlements = [row for row in settlements if is_macro_market_ticker(_ticker(row))]
    return kept_positions, kept_orders, kept_fills, kept_settlements
