"""Portfolio data shared by the app (app.py) and the MCP server (mcp_server.py)."""

import logging
import threading
import time
import types

import pandas as pd

import db
import price_cache
import settings
from asset import Asset
from portfolio import Portfolio, convert_to_base_currency
from tax import StockGains, StockIncome, capital_gains, income

logger = logging.getLogger(__name__)

FREQ_MAP: dict[str, str] = {
    "monthly": "ME",
    "quarterly": "QE",
    "semi-annual": "6ME",
    "annual": "YE",
}


# ── Portfolio singleton ───────────────────────────────────────────────────────

_portfolio: Portfolio | None = None
_portfolio_lock = threading.Lock()
_portfolio_prices_from: float = 0.0  # price_cache.last_updated() when it was built


def _load_portfolio() -> "Portfolio | None":
    """Build a Portfolio from the SQLite database and cached price data.

    Returns None if there are no trades or the price cache isn't ready yet
    (caller should show the loading/fetching screen instead).
    """
    if not db.has_trades():
        return None
    if not price_cache.is_ready():
        return None

    trades = db.read_trades().drop(columns=["id"], errors="ignore")
    trades["date"] = pd.to_datetime(trades["date"])
    trades.set_index("date", inplace=True)
    trades.sort_index(inplace=True)
    if trades.empty:
        return None

    dividends = db.read_incomes().drop(columns=["id"], errors="ignore")
    if dividends.empty:
        dividends = pd.DataFrame(
            columns=["ticker", "exchange", "currency", "fx",
                     "amount", "tax_credit", "fees", "note"],
            index=pd.DatetimeIndex([], name="date"),
        )
    else:
        dividends["date"] = pd.to_datetime(dividends["date"])
        dividends.set_index("date", inplace=True)
        dividends.sort_index(inplace=True)

    hist_prices, hist_fx = price_cache.load()
    return Portfolio(trades, dividends, base_currency=settings.base_currency(),
                     historical_prices=hist_prices, historical_fx=hist_fx)


def get_portfolio() -> "Portfolio | None":
    """The portfolio, rebuilt if prices were downloaded or the base currency changed since."""
    with _portfolio_lock:
        current, built_from = _portfolio, _portfolio_prices_from
    if (current is None or price_cache.last_updated() != built_from
            or current.base_currency != settings.base_currency()):
        reload_portfolio()
    return _portfolio


def reload_portfolio() -> None:
    global _portfolio, _portfolio_prices_from
    prices_from = price_cache.last_updated()
    new_p = _load_portfolio()
    if new_p is not None:
        with _portfolio_lock:
            _portfolio, _portfolio_prices_from = new_p, prices_from


def _safe_reload() -> None:
    """Reload portfolio from cache; swallow errors so writes are not rolled back."""
    try:
        reload_portfolio()
    except Exception as exc:
        logger.error("Portfolio reload failed: %s", exc, exc_info=True)


def reload_in_background() -> None:
    """Fire a non-blocking portfolio rebuild from the cache. Returns immediately."""
    threading.Thread(target=_safe_reload, daemon=True).start()


def fetch_in_background() -> None:
    """Re-fetch price data to disk after trades/incomes are edited.

    Does not touch any in-memory object; the portfolio is rebuilt lazily on the
    next page navigation once the cache has been refreshed.
    """
    def _do():
        symbols, inception = fetch_params()
        if symbols:
            try:
                price_cache.fetch_and_save(symbols, inception)
            except Exception as exc:
                logger.error("Triggered price fetch failed: %s", exc, exc_info=True)
    threading.Thread(target=_do, daemon=True).start()


def fetch_params() -> "tuple[list[str], pd.Timestamp] | tuple[None, None]":
    """Read trades from the DB to derive yfinance symbols and inception date."""
    try:
        trades = db.read_trades()
        if trades.empty:
            return None, None
        symbols = sorted(set(trades["ticker"] + "." + trades["exchange"]))
        inception = pd.to_datetime(trades["date"]).min()
        return symbols, inception
    except Exception:
        return None, None


def background_fetch_loop() -> None:
    """Fetch price data from yfinance every 30 s and write to disk cache only.

    Never modifies any in-memory object. The portfolio is rebuilt lazily from
    the updated cache on the next page navigation.
    """
    while True:
        symbols, inception = fetch_params()
        if symbols:
            try:
                price_cache.fetch_and_save(symbols, inception)
            except Exception as exc:
                logger.error("Background price fetch failed: %s", exc, exc_info=True)
        time.sleep(30)


_download_lock = threading.Lock()
_seen_transactions: tuple | None = None
_failed_at: float = 0.0


def up_to_date_portfolio(max_age: float = 300) -> "Portfolio | None":
    """The portfolio including every saved transaction, for the MCP server.

    The app downloads prices every 30 seconds; the MCP server has no such loop and may
    run while the app is closed. So this downloads prices first if they are older than
    max_age seconds or don't cover all trades. If that fails, cached prices are used.
    Returns None if there are no trades or no prices at all.
    """
    global _seen_transactions, _failed_at
    with _download_lock:
        symbols, inception = fetch_params()
        if not symbols:
            return None
        while price_cache.is_fetching():
            time.sleep(0.2)
        outdated = (time.time() - price_cache.last_updated() > max_age
                    or not price_cache.covers(symbols, inception))
        # Without internet every download fails slowly, so don't repeat it for each question
        if outdated and (max_age == 0 or time.time() - _failed_at > 60):
            _failed_at = 0.0 if price_cache.fetch_and_save(symbols, inception) else time.time()

        transactions = db.fingerprint()
        if transactions != _seen_transactions:
            reload_portfolio()
            _seen_transactions = transactions
    return get_portfolio()


class PricesNotReady(Exception):
    """FX rates are needed but have not been downloaded yet."""


def tax_report(start: pd.Timestamp, end: pd.Timestamp,
               in_base_currency: bool) -> tuple[list[StockGains], list[StockIncome]]:
    """Capital gains and income from start to end (both inclusive)."""
    # Read from the database, not the portfolio, which lags behind edits
    trades, incomes = _by_date(db.read_trades()), _by_date(db.read_incomes())
    base = settings.base_currency()
    if in_base_currency:
        if price_cache.is_ready():
            historical_fx = price_cache.load()[1]
        elif {*trades["currency"], *incomes["currency"]} <= {base}:
            historical_fx = pd.DataFrame(index=pd.DatetimeIndex([]))
        else:
            raise PricesNotReady
        trades = convert_to_base_currency(trades, ["price", "fees"], historical_fx, base)
        incomes = convert_to_base_currency(incomes, ["amount", "tax_credit", "fees"], historical_fx, base)
    currency = base if in_base_currency else None
    return capital_gains(trades, start, end, currency), income(incomes, start, end, currency)


def _by_date(df: pd.DataFrame) -> pd.DataFrame:
    df["date"] = pd.to_datetime(df["date"], format="mixed")
    return df.sort_values(["date", "id"]).set_index("date")


def default_tax_period() -> tuple[str, str]:
    """Current tax year to date: from 1 July for AUD, from 1 January otherwise."""
    today = pd.Timestamp.today().normalize()
    first_month = 7 if settings.base_currency() == "AUD" else 1
    start = pd.Timestamp(today.year - (today.month < first_month), first_month, 1)
    return start.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")


def fx_to_store(currency: str, fx: float | None) -> float | None:
    """The fx to store: 1 for assets in the base currency, None (look it up) if left blank."""
    return 1.0 if currency == settings.base_currency() else fx


def safe_div(a: float, b: float) -> float:
    return a / b if b else 0.0


def build_history_data(group_or_asset, is_asset: bool = False) -> dict:
    result: dict = {}
    for period_name, freq in FREQ_MAP.items():
        perf = group_or_asset.cumulative_performance(freq=freq)
        if perf.empty:
            result[period_name] = {
                "labels": [], "capital_gains": [], "income": [],
                "total_return": [], "capital_gains_pct": [],
                "income_pct": [], "total_return_pct": [],
            }
            continue
        result[period_name] = {
            "labels": perf["period"].tolist(),
            "capital_gains": perf["period_total_pnl"].round(2).tolist(),
            "income": perf["period_total_dividends"].round(2).tolist(),
            "total_return": perf["period_total_return"].round(2).tolist(),
            "capital_gains_pct": perf["period_total_pnl_pct"].round(4).tolist(),
            "income_pct": perf["period_total_dividends_pct"].round(4).tolist(),
            "total_return_pct": perf["period_total_return_pct"].round(4).tolist(),
        }
    return result


def asset_summary(
    base_asset: Asset,
    orig_asset: Asset,
) -> types.SimpleNamespace:
    """Build a flat namespace with all fields the templates need."""
    commitment_base = base_asset.commitment or 1.0
    commitment_orig = orig_asset.commitment or 1.0

    dto = types.SimpleNamespace(
        ticker=base_asset.ticker,
        exchange=base_asset.exchange,
        currency=orig_asset.currency,
        name=base_asset.name or base_asset.ticker,
        current_holdings=0.0 if abs(base_asset.holdings) < 1e-9 else base_asset.holdings,
        current_share_price=round(float(orig_asset.daily_performance_df["close"].iloc[-1]), 2),
        # base currency fields
        current_value_base_currency=round(base_asset.current_market_value, 2),
        cost_basis_base_currency=round(base_asset.current_cost_basis, 2),
        total_return_dollar_base_currency=round(base_asset.cumulative_total_return, 2),
        total_return_pct_base_currency=round(safe_div(base_asset.cumulative_total_return, commitment_base), 4),
        total_capital_gains_dollar_base_currency=round(base_asset.total_pnl, 2),
        total_capital_gains_pct_base_currency=round(safe_div(base_asset.total_pnl, commitment_base), 4),
        total_income_dollar_base_currency=round(base_asset.total_dividends, 2),
        total_income_pct_base_currency=round(safe_div(base_asset.total_dividends, commitment_base), 4),
        # asset currency fields
        current_value_asset_currency=round(orig_asset.current_market_value, 2),
        cost_basis_asset_currency=round(orig_asset.current_cost_basis, 2),
        total_return_dollar_asset_currency=round(orig_asset.cumulative_total_return, 2),
        total_return_pct_asset_currency=round(safe_div(orig_asset.cumulative_total_return, commitment_orig), 4),
        total_capital_gains_dollar_asset_currency=round(orig_asset.total_pnl, 2),
        total_capital_gains_pct_asset_currency=round(safe_div(orig_asset.total_pnl, commitment_orig), 4),
        total_income_dollar_asset_currency=round(orig_asset.total_dividends, 2),
        total_income_pct_asset_currency=round(safe_div(orig_asset.total_dividends, commitment_orig), 4),
    )
    return dto
