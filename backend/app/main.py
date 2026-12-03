"""FastAPI app: screens option chains, surfaces strategy ideas, and places
paper or (optionally, gated) live orders.

Endpoints:
  GET  /api/health                          (public)
  POST /api/auth/login, /api/auth/logout    (public)
  GET  /api/auth/me                         (auth required)
  GET  /api/strategies                      (public)
  GET  /api/screen?ticker=AAPL              (public)
  GET  /api/scan?tickers=AAPL,MSFT&...      (public)
  GET  /api/public/quote?symbol=AAPL        (public)
  GET  /api/public/history?symbol=&range=   (public)
  GET  /api/public/news?symbols=AAPL,MSFT   (public)
  GET  /api/public/screen-stocks?...        (public; criteria-based stock screener)
  GET  /api/public/scan-fields               (public; the "RG Profit Options Screener" field picker's registry)
  GET  /api/public/scan-presets               (public; preset filter/sort "views" shown as tabs, e.g. "Most capitalized")
  GET  /api/public/profit-screener?...&filters=[{"field":,"min":,"max":}]
                                              (public; "RG Profit Options Screener" -- adds
                                              ADV/relative volume/ATR/fundamentals, ranked by
                                              relative volume, narrowed by any `filters`)
  GET  /api/public/level2?symbol=AAPL       (public; clearly-labeled simulated data)
  GET  /api/broker/status                   (auth required)
  POST /api/broker/mode                     (auth required; in-app paper/live toggle)
  GET  /api/account, /api/positions         (auth required)
  GET  /api/orders, POST /api/orders        (auth required)
  POST /api/orders/{id}/cancel              (auth required)
  GET  /api/broker/etrade/auth-url          (auth required)
  POST /api/broker/etrade/complete-auth     (auth required)

The screener/research/scanner endpoints are public -- they surface ideas, not
money. Only the trading module (account, orders, broker connection) requires
the admin login. Trading defaults to a paper (simulated) broker. Real order
placement only happens if BOTH ACTIVE_BROKER=etrade AND LIVE_TRADING_ENABLED=true
are set, and even then every order requires an explicit confirm_live=true in
the request body -- see app/trading/__init__.get_broker() and README.md.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db
from .auth import clear_session_cookie, require_auth, set_session_cookie, verify_password
from .config import get_settings
from .models import ScreeningCriteria
from .providers import ProviderError, get_provider
from .screener import screen_chain
from .stock_screener import StockScreenCriteria
from .serializers import (
    account_to_dict,
    contract_to_dict,
    idea_to_dict,
    order_to_dict,
    position_to_dict,
    underlying_to_dict,
)
from .scan_fields import SCAN_FIELDS, SCAN_FIELDS_BY_KEY, ScanFilter, apply_filters
from .scan_presets import SCAN_PRESETS
from .strategies import all_strategies, get_strategy
from .technicals import average_true_range, average_volume
from .trading import BrokerError, OrderRequest, effective_mode, get_broker
from .trading.etrade_broker import ETradeBroker

app = FastAPI(title="Options Strategy Screener", version="0.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


_watcher_task: Optional[asyncio.Task] = None
_WATCHER_INTERVAL_SECONDS = 30


async def _stop_order_watcher_loop() -> None:
    """Periodically fills any pending stop/stop-limit/trailing-stop paper
    order whose trigger the market has reached, independent of whether
    anyone is actively viewing the page (the account/positions/orders
    routes also run this check on every request, as a lower-latency
    complement to this loop, not a replacement for it)."""
    while True:
        await asyncio.sleep(_WATCHER_INTERVAL_SECONDS)
        try:
            get_broker().check_pending_orders()
        except Exception:
            # A broker that can't be constructed right now (e.g. E*TRADE not
            # yet connected) or a transient provider error -- try again next
            # cycle rather than taking the whole loop down.
            pass


@app.on_event("startup")
async def _startup() -> None:
    settings = get_settings()
    db.init_db(settings.paper_starting_cash)
    global _watcher_task
    _watcher_task = asyncio.create_task(_stop_order_watcher_loop())


@app.on_event("shutdown")
async def _shutdown() -> None:
    global _watcher_task
    if _watcher_task is not None:
        _watcher_task.cancel()
        try:
            await _watcher_task
        except asyncio.CancelledError:
            pass
        _watcher_task = None


def _criteria_from_query(min_oi: Optional[int], min_delta: Optional[float], min_dte: Optional[int]) -> ScreeningCriteria:
    settings = get_settings()
    return ScreeningCriteria(
        min_open_interest=min_oi if min_oi is not None else settings.min_open_interest,
        min_abs_delta=min_delta if min_delta is not None else settings.min_abs_delta,
        min_days_to_expiration=min_dte if min_dte is not None else settings.min_days_to_expiration,
    )


def _parse_tickers(tickers: str) -> list[str]:
    symbols = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    if not symbols:
        raise HTTPException(status_code=400, detail="Provide at least one ticker.")
    return symbols


def _is_live() -> bool:
    return effective_mode() == "etrade"


# --- Auth ------------------------------------------------------------------


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def login(body: LoginBody, response: Response) -> dict:
    settings = get_settings()
    if not settings.admin_username or not settings.admin_password_hash or not settings.secret_key:
        raise HTTPException(
            status_code=503,
            detail="Auth is not configured. See scripts/create_admin.py.",
        )
    if body.username != settings.admin_username or not verify_password(body.password, settings.admin_password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    set_session_cookie(response, body.username)
    return {"status": "ok", "username": body.username}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict:
    clear_session_cookie(response)
    return {"status": "ok"}


@app.get("/api/auth/me")
def me(username: str = Depends(require_auth)) -> dict:
    return {"username": username}


# --- Health ------------------------------------------------------------------


@app.get("/api/health")
def health() -> dict:
    settings = get_settings()
    return {"status": "ok", "data_provider": settings.data_provider}


# --- Screener / strategies (auth required) ------------------------------------


@app.get("/api/strategies")
def list_strategies() -> dict:
    return {"strategies": [s.metadata() for s in all_strategies()]}


@app.get("/api/screen")
def screen(
    ticker: str = Query(..., description="Single ticker symbol, e.g. AAPL"),
    min_oi: Optional[int] = Query(None, ge=0),
    min_delta: Optional[float] = Query(None, ge=0, le=1),
    min_dte: Optional[int] = Query(None, ge=0),
) -> dict:
    provider = get_provider()
    criteria = _criteria_from_query(min_oi, min_delta, min_dte)
    try:
        underlying = provider.get_underlying(ticker)
        chain = provider.get_option_chain(ticker, min_days_to_expiration=criteria.min_days_to_expiration)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    screened = screen_chain(chain, underlying, criteria)
    return {
        "underlying": underlying_to_dict(underlying),
        "criteria": {
            "min_open_interest": criteria.min_open_interest,
            "min_abs_delta": criteria.min_abs_delta,
            "min_days_to_expiration": criteria.min_days_to_expiration,
        },
        "contracts": [contract_to_dict(c) for c in screened],
    }


@app.get("/api/scan")
def scan(
    tickers: str = Query(..., description="Comma-separated ticker symbols, e.g. AAPL,MSFT"),
    strategy: str = Query("all", description="Strategy key, or 'all'"),
    min_oi: Optional[int] = Query(None, ge=0),
    min_delta: Optional[float] = Query(None, ge=0, le=1),
    min_dte: Optional[int] = Query(None, ge=0),
) -> dict:
    provider = get_provider()
    criteria = _criteria_from_query(min_oi, min_delta, min_dte)

    if strategy == "all":
        strategies = all_strategies()
    else:
        found = get_strategy(strategy)
        if found is None:
            raise HTTPException(status_code=404, detail=f"Unknown strategy '{strategy}'.")
        strategies = [found]

    results = []
    for symbol in _parse_tickers(tickers):
        try:
            underlying = provider.get_underlying(symbol)
            chain = provider.get_option_chain(symbol, min_days_to_expiration=criteria.min_days_to_expiration)
        except ProviderError as exc:
            results.append({"symbol": symbol, "error": str(exc), "ideas": []})
            continue

        screened = screen_chain(chain, underlying, criteria)
        ideas = []
        for strat in strategies:
            for idea in strat.scan(symbol, underlying, screened):
                ideas.append(idea_to_dict(idea))
        results.append(
            {
                "symbol": symbol,
                "underlying": underlying_to_dict(underlying),
                "qualifying_contracts": len(screened),
                "ideas": ideas,
            }
        )

    return {
        "criteria": {
            "min_open_interest": criteria.min_open_interest,
            "min_abs_delta": criteria.min_abs_delta,
            "min_days_to_expiration": criteria.min_days_to_expiration,
        },
        "results": results,
    }


# --- Public market data: quotes, history, news, simulated level 2 ---------------
#
# These back the public site's News, Watchlist, Research, and Level 2 sections.
# None of them touch money or orders, so none require login.


@app.get("/api/public/quote")
def public_quote(symbol: str = Query(..., description="Ticker symbol, e.g. AAPL")) -> dict:
    provider = get_provider()
    try:
        return provider.get_quote_detail(symbol.strip().upper())
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_VALID_RANGES = {"1D", "5D", "1W", "1M", "1Y"}


@app.get("/api/public/history")
def public_history(
    symbol: str = Query(..., description="Ticker symbol, e.g. AAPL"),
    range: str = Query("1M", description="One of 1D, 5D, 1W, 1M, 1Y"),
) -> dict:
    range_key = range.strip().upper()
    if range_key not in _VALID_RANGES:
        raise HTTPException(status_code=400, detail=f"range must be one of {sorted(_VALID_RANGES)}")
    provider = get_provider()
    try:
        points = provider.get_history(symbol.strip().upper(), range_key)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"symbol": symbol.strip().upper(), "range": range_key, "points": points}


@app.get("/api/public/news")
def public_news(symbols: str = Query("AAPL,MSFT,NVDA,TSLA,SPY", description="Comma-separated ticker symbols")) -> dict:
    provider = get_provider()
    try:
        items = provider.get_news(_parse_tickers(symbols))
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items.sort(key=lambda item: item.get("published_at", ""), reverse=True)
    return {"items": items}


_VALID_DIRECTIONS = {"gainers", "losers", "either"}


@app.get("/api/public/screen-stocks")
def public_screen_stocks(
    min_price: float = Query(0.0, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    min_volume: int = Query(0, ge=0),
    min_change_pct: float = Query(0.0, ge=0, description="Magnitude threshold; sign picked by `direction`"),
    direction: str = Query("either", description="gainers | losers | either"),
    min_market_cap: float = Query(0.0, ge=0),
    limit: int = Query(25, ge=1, le=50),
) -> dict:
    if direction not in _VALID_DIRECTIONS:
        raise HTTPException(status_code=400, detail=f"direction must be one of {sorted(_VALID_DIRECTIONS)}")
    if max_price is not None and max_price < min_price:
        raise HTTPException(status_code=400, detail="max_price must be >= min_price")

    criteria = StockScreenCriteria(
        min_price=min_price,
        max_price=max_price,
        min_volume=min_volume,
        min_change_pct=min_change_pct,
        direction=direction,
        min_market_cap=min_market_cap,
        limit=limit,
    )
    provider = get_provider()
    try:
        stocks = provider.screen_stocks(criteria)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "criteria": {
            "min_price": min_price,
            "max_price": max_price,
            "min_volume": min_volume,
            "min_change_pct": min_change_pct,
            "direction": direction,
            "min_market_cap": min_market_cap,
            "limit": limit,
        },
        "stocks": stocks,
    }


@app.get("/api/public/scan-fields")
def public_scan_fields() -> dict:
    """The RG Profit Options Screener's "Add Scan Filters" picker, grouped
    by category -- a curated subset of Think-or-Swim's own field list (see
    scan_fields.py's module docstring for which ToS fields are left out and
    why: no free data source carries them)."""
    categories: dict[str, list[dict]] = {}
    for f in SCAN_FIELDS:
        categories.setdefault(f.category, []).append({"key": f.key, "label": f.label, "unit": f.unit})
    return {"categories": categories}


@app.get("/api/public/scan-presets")
def public_scan_presets() -> dict:
    """Preset "views" for the RG Profit Options Screener, shown as clickable tabs (modeled on
    Think-or-Swim/TradingView's own screener presets). See scan_presets.py's module docstring: the
    exact thresholds are RG's own reconstruction, not a verified replica of TradingView's
    (undisclosed) formulas."""
    return {
        "presets": [
            {
                "key": p.key,
                "label": p.label,
                "filters": [{"field": f.field, "min": f.min, "max": f.max, "equals": f.equals} for f in p.filters],
                "sort_field": p.sort_field,
                "sort_dir": p.sort_dir,
            }
            for p in SCAN_PRESETS
        ]
    }


@app.get("/api/public/profit-screener")
def rg_profit_options_screener(
    min_price: float = Query(0.0, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    min_volume: int = Query(0, ge=0),
    min_change_pct: float = Query(0.0, ge=0, description="Magnitude threshold; sign picked by `direction`"),
    direction: str = Query("either", description="gainers | losers | either"),
    min_market_cap: float = Query(0.0, ge=0),
    limit: int = Query(25, ge=1, le=50),
    filters: Optional[str] = Query(
        None, description='JSON array, e.g. [{"field":"pe_ratio","min":0,"max":20}] -- see /api/public/scan-fields'
    ),
) -> dict:
    """RG Profit Options Screener: a Think-or-Swim-style "Add Scan Filters"
    scan. The min_price/max_price/min_volume/min_change_pct/direction/
    min_market_cap params pick the base universe (same as
    /api/public/screen-stocks); `filters` then narrows that universe by any
    number of additional fields (see /api/public/scan-fields for the list)
    with a min and/or max each. Every match is enriched with Average Daily
    Volume, Relative Volume, Average True Range, and a handful of
    fundamentals, then ranked by relative volume (highest first).

    Three scope notes, since all are judgment calls rather than guesses:
      - `filters` apply AFTER the base universe query, which is itself
        capped at `limit` (default 25, max 50) -- this narrows the top N
        movers/volume leaders the base query already found, not the full
        market. A tight fundamental filter (e.g. Beta > 2) can legitimately
        return nothing if none of those top N happen to qualify, even if
        qualifying stocks exist elsewhere in the market.
      - Average Daily Volume/ATR use a 20/14-day lookback (common defaults,
        not vendor-specified); a symbol with less history than that omits
        the fields it can't support rather than computing a misleadingly
        short average.
      - Relative volume here is today's full volume divided by that 20-day
        average -- it is NOT time-of-day-adjusted the way a real-time ToS
        scan is (comparing volume-so-far to the average volume at this same
        point in the session), since that needs an intraday volume profile
        this app's providers don't expose. Treat it as a daily, not
        intraday, relative-volume reading.
    """
    if direction not in _VALID_DIRECTIONS:
        raise HTTPException(status_code=400, detail=f"direction must be one of {sorted(_VALID_DIRECTIONS)}")
    if max_price is not None and max_price < min_price:
        raise HTTPException(status_code=400, detail="max_price must be >= min_price")

    scan_filters: list[ScanFilter] = []
    if filters:
        try:
            raw_filters = json.loads(filters)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"filters must be valid JSON: {exc}") from exc
        if not isinstance(raw_filters, list):
            raise HTTPException(status_code=400, detail="filters must be a JSON array")
        for raw in raw_filters:
            if not isinstance(raw, dict) or "field" not in raw:
                raise HTTPException(status_code=400, detail=f"Invalid filter entry: {raw!r}")
            # "sector" isn't in the numeric picker (SCAN_FIELDS_BY_KEY) -- it's a string, matched
            # by `equals` rather than min/max -- but the screener presets use it, so it's accepted
            # here without being offered in /api/public/scan-fields.
            if raw["field"] not in SCAN_FIELDS_BY_KEY and raw["field"] != "sector":
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown filter field '{raw['field']}'. See /api/public/scan-fields.",
                )
            f_min, f_max, f_equals = raw.get("min"), raw.get("max"), raw.get("equals")
            if f_min is not None and f_max is not None and f_min > f_max:
                raise HTTPException(status_code=400, detail=f"filter '{raw['field']}': min must be <= max")
            scan_filters.append(ScanFilter(field=raw["field"], min=f_min, max=f_max, equals=f_equals))

    criteria = StockScreenCriteria(
        min_price=min_price,
        max_price=max_price,
        min_volume=min_volume,
        min_change_pct=min_change_pct,
        direction=direction,
        min_market_cap=min_market_cap,
        limit=limit,
    )
    provider = get_provider()
    try:
        stocks = provider.screen_stocks(criteria)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rows = []
    for stock in stocks:
        enriched = dict(stock)
        try:
            enriched.update(provider.get_quote_detail(stock["symbol"]))
        except ProviderError:
            pass  # fundamentals are a nice-to-have here -- the base quote still stands
        avg_volume = None
        atr = None
        try:
            bars = provider.get_history(stock["symbol"], "1M")
            avg_volume = average_volume(bars)
            atr = average_true_range(bars)
        except ProviderError:
            pass
        volume = enriched.get("volume") or 0
        relative_volume = round(volume / avg_volume, 2) if avg_volume else None
        price, year_high = enriched.get("price"), enriched.get("year_high")
        pct_from_high_pct = round((price / year_high - 1) * 100.0, 2) if price and year_high else None
        enriched.update(avg_volume=avg_volume, relative_volume=relative_volume, atr=atr, pct_from_high_pct=pct_from_high_pct)
        rows.append(enriched)

    rows = apply_filters(rows, scan_filters)
    rows.sort(key=lambda r: r.get("relative_volume") or 0, reverse=True)
    return {
        "criteria": {
            "min_price": min_price,
            "max_price": max_price,
            "min_volume": min_volume,
            "min_change_pct": min_change_pct,
            "direction": direction,
            "min_market_cap": min_market_cap,
            "limit": limit,
        },
        "filters": [{"field": f.field, "min": f.min, "max": f.max, "equals": f.equals} for f in scan_filters],
        "stocks": rows,
    }


@app.get("/api/public/level2")
def public_level2(symbol: str = Query(..., description="Ticker symbol, e.g. AAPL")) -> dict:
    """A synthetic order book, clearly labeled as simulated.

    Real level 2 / market depth data requires a paid direct-exchange feed
    (e.g. Nasdaq TotalView, CBOE) that this app does not have access to --
    yfinance and other free sources do not provide it. Rather than pretend
    otherwise, this generates a plausible-looking book around the live quote
    for demo purposes, and every caller must surface `simulated: true`.
    """
    provider = get_provider()
    try:
        quote = provider.get_quote_detail(symbol.strip().upper())
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    price = quote["price"]
    tick = max(0.01, round(price * 0.0005, 2))
    rng = random.Random(f"{symbol.upper()}:{int(time.time() // 5)}")

    def ladder(direction: int) -> list[dict]:
        levels = []
        p = price
        for i in range(10):
            p = round(p + direction * tick * (1 + i * rng.uniform(0.8, 1.3)), 2)
            levels.append({"price": max(0.01, p), "size": rng.randint(1, 50) * 100})
        return levels

    return {
        "symbol": symbol.strip().upper(),
        "simulated": True,
        "disclaimer": (
            "Simulated data for demonstration only. Real Level 2 / market-depth "
            "data requires a paid exchange feed this app does not subscribe to."
        ),
        "bids": ladder(-1),
        "asks": ladder(1),
    }


# --- Trading (auth required) ---------------------------------------------------


@app.get("/api/broker/status")
def broker_status(username: str = Depends(require_auth)) -> dict:
    settings = get_settings()
    is_live = _is_live()
    return {
        "active_broker_setting": settings.active_broker,
        "live_trading_enabled": settings.live_trading_enabled,
        "effective_broker": "etrade" if is_live else "paper",
        "is_live": is_live,
        # Whether the in-app toggle below can do anything: it's a no-op
        # while the server hasn't opened LIVE_TRADING_ENABLED itself.
        "toggle_available": settings.live_trading_enabled,
    }


class BrokerModeBody(BaseModel):
    mode: str  # "paper" | "etrade"


@app.post("/api/broker/mode")
def set_broker_mode(body: BrokerModeBody, username: str = Depends(require_auth)) -> dict:
    if body.mode not in ("paper", "etrade"):
        raise HTTPException(status_code=400, detail="mode must be 'paper' or 'etrade'.")
    settings = get_settings()
    if body.mode == "etrade" and not settings.live_trading_enabled:
        raise HTTPException(
            status_code=400,
            detail=(
                "Live trading is not enabled on the server. Set LIVE_TRADING_ENABLED=true "
                "(and ACTIVE_BROKER=etrade) there first -- this in-app toggle only switches "
                "between paper and live once the server has already allowed it."
            ),
        )
    db.set_active_mode(body.mode)
    return broker_status(username)


def _broker_with_pending_checked():
    """get_broker(), having first given it a chance to fill any pending stop/
    stop-limit/trailing-stop order the market has since reached -- a
    lower-latency complement to the periodic background sweep, so opening
    the Account/Orders panel reflects a trigger immediately rather than
    waiting up to _WATCHER_INTERVAL_SECONDS for it to show up."""
    broker = get_broker()
    try:
        broker.check_pending_orders()
    except Exception:
        pass  # best-effort; the request below still returns whatever state is on record
    return broker


@app.get("/api/account")
def get_account(username: str = Depends(require_auth)) -> dict:
    try:
        return account_to_dict(_broker_with_pending_checked().get_account())
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/positions")
def get_positions(username: str = Depends(require_auth)) -> dict:
    try:
        return {"positions": [position_to_dict(p) for p in _broker_with_pending_checked().get_positions()]}
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/orders")
def list_orders(username: str = Depends(require_auth)) -> dict:
    try:
        return {"orders": [order_to_dict(o) for o in _broker_with_pending_checked().list_orders()]}
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class OrderBody(BaseModel):
    symbol: str
    asset_type: str  # "equity" | "option"
    side: str  # "buy" | "sell"
    quantity: int
    order_type: str  # "market" | "limit" | "stop" | "stop_limit" | "trailing_stop"
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    trail_amount: Optional[float] = None
    trail_percent: Optional[float] = None
    time_in_force: str = "day"  # "day" | "gtc"
    option_type: Optional[str] = None
    strike: Optional[float] = None
    expiration: Optional[str] = None  # ISO date, e.g. "2026-09-25"
    rationale: Optional[str] = None
    confirm_live: bool = False


@app.post("/api/orders")
def place_order(body: OrderBody, username: str = Depends(require_auth)) -> dict:
    if _is_live() and not body.confirm_live:
        raise HTTPException(
            status_code=400,
            detail=(
                "LIVE TRADING is enabled and this would place a REAL order with real money. "
                "Resubmit with confirm_live=true to proceed."
            ),
        )
    try:
        expiration = date.fromisoformat(body.expiration) if body.expiration else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid expiration date: {exc}") from exc

    request = OrderRequest(
        symbol=body.symbol,
        asset_type=body.asset_type,
        side=body.side,
        quantity=body.quantity,
        order_type=body.order_type,
        limit_price=body.limit_price,
        stop_price=body.stop_price,
        trail_amount=body.trail_amount,
        trail_percent=body.trail_percent,
        time_in_force=body.time_in_force,
        option_type=body.option_type,
        strike=body.strike,
        expiration=expiration,
        rationale=body.rationale,
    )
    try:
        result = get_broker().place_order(request)
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return order_to_dict(result)


@app.post("/api/orders/{order_id}/cancel")
def cancel_order(order_id: int, username: str = Depends(require_auth)) -> dict:
    try:
        result = get_broker().cancel_order(order_id)
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return order_to_dict(result)


class EtradeCompleteAuthBody(BaseModel):
    request_token: str
    request_token_secret: str
    verifier: str


@app.get("/api/broker/etrade/auth-url")
def etrade_auth_url(username: str = Depends(require_auth)) -> dict:
    try:
        authorize_url, request_token, request_token_secret = ETradeBroker.start_authorization()
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "authorize_url": authorize_url,
        "request_token": request_token,
        "request_token_secret": request_token_secret,
    }


@app.post("/api/broker/etrade/complete-auth")
def etrade_complete_auth(body: EtradeCompleteAuthBody, username: str = Depends(require_auth)) -> dict:
    try:
        ETradeBroker.complete_authorization(body.request_token, body.request_token_secret, body.verifier)
    except BrokerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


_FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
if _FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIR), html=True), name="frontend")
