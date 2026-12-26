"""FastAPI backend for the Sharefolio desktop app.

Serves the pages shown in the Electron window. Started by server.py.
"""

import hmac
import io
import json
import locale as _locale
import logging
import os
import secrets
import subprocess
import sys
import threading
import time as _time
import types
from contextlib import asynccontextmanager
from urllib.parse import quote

import pandas as pd
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData, Headers
from starlette.middleware.sessions import SessionMiddleware

import db
import price_cache as _price_cache
from asset import Asset
from configs import SUPPORTED_CURRENCIES, SUPPORTED_EXCHANGES
from i18n import LANGUAGE_NAMES, SUPPORTED_LANGUAGES, t as _t
from paths import APP_DATA_DIR, RESOURCE_DIR
from portfolio import Portfolio, convert_to_base_currency
from tax import capital_gains, income, totals_by_currency

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

CONFIG_FILE = APP_DATA_DIR / "config.json"


try:
    db.init_db()
except Exception:
    logger.exception("db.init_db() failed")


def _detect_default_currency() -> str:
    try:
        loc = (_locale.getdefaultlocale()[0] or "").upper()
        if "_AU" in loc:
            return "AUD"
        if "_CA" in loc:
            return "CAD"
        if "_TW" in loc or loc.startswith("ZH_HANT"):
            return "TWD"
    except Exception:
        pass
    try:
        tz = _time.tzname[0].upper()
        if tz in ("AEST", "AEDT", "ACST", "ACDT", "AWST"):
            return "AUD"
    except Exception:
        pass
    return "USD"


_DEFAULT_BASE_CURRENCY: str = _detect_default_currency()


def _detect_default_language() -> str:
    try:
        loc = (_locale.getdefaultlocale()[0] or "").upper()
        if "ZH_TW" in loc or "ZH_HANT" in loc or "ZH_HK" in loc:
            return "zh_Hant"
    except Exception:
        pass
    return "en"


_DEFAULT_LANGUAGE: str = _detect_default_language()


def _load_config() -> dict:
    if CONFIG_FILE.exists():
        with CONFIG_FILE.open() as f:
            return json.load(f)
    return {}


def _save_config(cfg: dict) -> None:
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_FILE.open("w") as f:
        json.dump(cfg, f, indent=2)


_config: dict = _load_config()
BASE_CURRENCY: str = _config.get("base_currency", _DEFAULT_BASE_CURRENCY)
LANGUAGE: str = _config.get("language", _DEFAULT_LANGUAGE)
if LANGUAGE not in SUPPORTED_LANGUAGES:
    LANGUAGE = "en"

CURRENCY_ICONS: dict[str, str] = {
    "AUD": "🇦🇺",
    "USD": "🇺🇸",
    "CAD": "🇨🇦",
    "TWD": "🇹🇼",
}
EXCHANGE_ICONS: dict[str, str] = {
    "US": "🇺🇸",
    "AX": "🇦🇺",
    "TW": "🇹🇼",
    "TWO": "🇹🇼",
    "TO": "🇨🇦",
}
EXCHANGE_NAMES: dict[str, str] = {
    "US": "NYSE / NASDAQ (US)",
    "AX": "ASX (Australia)",
    "TW": "TWSE (Taiwan)",
    "TWO": "OTC Market (Taiwan)",
    "TO": "TSX (Canada)",
}
FREQ_MAP: dict[str, str] = {
    "monthly": "ME",
    "quarterly": "QE",
    "semi-annual": "6ME",
    "annual": "YE",
}
EXCHANGE_CURRENCIES: dict[str, str] = {
    "US": "USD",
    "AX": "AUD",
    "TW": "TWD",
    "TWO": "TWD",
    "TO": "CAD",
}

# ── App setup ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    threading.Thread(target=_background_fetch_loop, daemon=True).start()
    yield


app = FastAPI(title="Sharefolio", lifespan=_lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


class _RequireToken:
    """Reject requests that don't carry the token Electron generated at launch.

    Without this, any web page or program on the computer could read or change
    the portfolio through the localhost port. Inactive when SHAREFOLIO_TOKEN is
    not set, e.g. when running server.py by hand.
    """

    def __init__(self, app, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            sent = Headers(scope=scope).get("x-sharefolio-token", "").encode()
            if not hmac.compare_digest(sent, self.token):
                await PlainTextResponse("Forbidden", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


# The session cookie only carries flash messages, so a new key per launch is fine.
app.add_middleware(SessionMiddleware, secret_key=secrets.token_hex(32))
if os.environ.get("SHAREFOLIO_TOKEN"):
    app.add_middleware(_RequireToken, token=os.environ["SHAREFOLIO_TOKEN"])

app.mount("/static", StaticFiles(directory=RESOURCE_DIR / "static"), name="static")


# ── Template helpers ──────────────────────────────────────────────────────────

def _url_for(name: str, **params) -> str:
    if name == "static":
        return "/static/" + quote(params["filename"])
    return str(app.url_path_for(name, **params))


def _template_context(request: Request) -> dict:
    def get_flashed_messages(with_categories: bool = False) -> list:
        messages = request.session.pop("_flashes", [])
        return messages if with_categories else [message for _, message in messages]

    return {
        "t": lambda key, **kw: _t(key, LANGUAGE, **kw),
        "language": LANGUAGE,
        "html_lang": "zh-Hant" if LANGUAGE == "zh_Hant" else "en",
        "supported_languages": SUPPORTED_LANGUAGES,
        "language_names": LANGUAGE_NAMES,
        "is_macos": sys.platform == "darwin",
        "url_for": _url_for,
        "get_flashed_messages": get_flashed_messages,
    }


_templates = Jinja2Templates(directory=RESOURCE_DIR / "templates",
                             context_processors=[_template_context])


def render(request: Request, template: str, status_code: int = 200, **context) -> Response:
    return _templates.TemplateResponse(request, template, context, status_code=status_code)


def flash(request: Request, message: str) -> None:
    request.session.setdefault("_flashes", []).append(["message", message])


def redirect(name: str) -> RedirectResponse:
    return RedirectResponse(_url_for(name), status_code=303)


async def form_data(request: Request) -> FormData:
    return await request.form()


# ── Portfolio singleton ───────────────────────────────────────────────────────

_portfolio: Portfolio | None = None
_portfolio_lock = threading.Lock()
_portfolio_built_at: float = 0.0


def _load_portfolio() -> "Portfolio | None":
    """Build a Portfolio from the SQLite database and cached price data.

    Returns None if there are no trades or the price cache isn't ready yet
    (caller should show the loading/fetching screen instead).
    """
    if not db.has_trades():
        return None
    if not _price_cache.is_ready():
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

    hist_prices, hist_fx = _price_cache.load()
    return Portfolio(trades, dividends, base_currency=BASE_CURRENCY,
                     historical_prices=hist_prices, historical_fx=hist_fx)


def get_portfolio() -> "Portfolio | None":
    global _portfolio, _portfolio_built_at
    with _portfolio_lock:
        needs_build = _portfolio is None or _price_cache.last_updated() > _portfolio_built_at
        current = _portfolio

    if needs_build:
        new_p = _load_portfolio()
        if new_p is not None:
            with _portfolio_lock:
                _portfolio = new_p
                _portfolio_built_at = _time.time()
            return new_p
        return current

    return current


def reload_portfolio() -> None:
    global _portfolio, _portfolio_built_at
    new_p = _load_portfolio()
    with _portfolio_lock:
        if new_p is not None:
            _portfolio = new_p
            _portfolio_built_at = _time.time()


def _safe_reload() -> None:
    """Reload portfolio from cache; swallow errors so writes are not rolled back."""
    try:
        reload_portfolio()
    except Exception as exc:
        logger.error("Portfolio reload failed: %s", exc, exc_info=True)


def _async_reload() -> None:
    """Fire a non-blocking portfolio rebuild from the cache. Returns immediately."""
    threading.Thread(target=_safe_reload, daemon=True).start()


def _async_fetch_and_reload() -> None:
    """Re-fetch price data to disk after trades/incomes are edited.

    Does not touch any in-memory object; the portfolio is rebuilt lazily on the
    next page navigation once the cache has been refreshed.
    """
    def _do():
        symbols, inception = _get_fetch_params()
        if symbols:
            try:
                _price_cache.fetch_and_save(symbols, inception)
            except Exception as exc:
                logger.error("Triggered price fetch failed: %s", exc, exc_info=True)
    threading.Thread(target=_do, daemon=True).start()


def _get_fetch_params() -> "tuple[list[str], pd.Timestamp] | tuple[None, None]":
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


def _background_fetch_loop() -> None:
    """Fetch price data from yfinance every 30 s and write to disk cache only.

    Never modifies any in-memory object. The portfolio is rebuilt lazily from
    the updated cache on the next page navigation.
    """
    while True:
        symbols, inception = _get_fetch_params()
        if symbols:
            try:
                _price_cache.fetch_and_save(symbols, inception)
            except Exception as exc:
                logger.error("Background price fetch failed: %s", exc, exc_info=True)
        _time.sleep(30)


# ── DB-backed helpers ─────────────────────────────────────────────────────────

def _display_date(dates: pd.Series) -> pd.Series:
    """Format as '5 Jan 2026'. strftime's '%-d' does not exist on Windows."""
    return dates.dt.day.astype(str) + dates.dt.strftime(" %b %Y")


def _read_trades() -> pd.DataFrame:
    df = db.read_trades()
    if df.empty:
        return pd.DataFrame(columns=["date", "date_display", "ticker", "exchange", "currency", "fx",
                                     "type", "quantity", "price", "fees", "note", "id"])
    parsed = pd.to_datetime(df["date"], format="mixed", dayfirst=False)
    df["date"] = parsed.dt.strftime("%Y-%m-%d")
    df["date_display"] = _display_date(parsed)
    return df


def _write_trades(df: pd.DataFrame) -> None:
    out = df.drop(columns=["id", "date_display"], errors="ignore")
    db.write_trades(out)


def _read_incomes() -> pd.DataFrame:
    df = db.read_incomes()
    if df.empty:
        return pd.DataFrame(columns=["date", "date_display", "ticker", "exchange", "currency", "fx",
                                     "amount", "tax_credit", "fees", "note", "id", "imputation"])
    df["imputation"] = df["tax_credit"]
    parsed = pd.to_datetime(df["date"], format="mixed", dayfirst=False)
    df["date"] = parsed.dt.strftime("%Y-%m-%d")
    df["date_display"] = _display_date(parsed)
    return df


def _write_incomes(df: pd.DataFrame) -> None:
    out = df.drop(columns=["id", "imputation", "date_display"], errors="ignore")
    db.write_incomes(out)


def _entered_fx(currency: str, value: str) -> float | None:
    """The fx to store: 1 for assets in the base currency, None (look it up) if left blank."""
    if currency == BASE_CURRENCY:
        return 1.0
    return float(value) if value else None


def _update_fx(df: pd.DataFrame, row: pd.Series, date: str, currency: str, value: str) -> None:
    """Set the fx of an edited row, before its date and currency are changed.

    If any of them changed, the fx now counts as entered for the current base
    currency, so the rate remembered from an earlier base currency is dropped.
    """
    fx = _entered_fx(currency, value)
    old = df[row].iloc[0]
    same_fx = old["fx"] == fx or (pd.isna(old["fx"]) and fx is None)
    if not (same_fx and old["date"] == date and old["currency"] == currency):
        df.loc[row, ["fx_original", "fx_original_base"]] = None
    df.loc[row, "fx"] = fx


def _uploaded_fx(df: pd.DataFrame) -> pd.Series:
    fx = df["fx"] if "fx" in df.columns else pd.Series(float("nan"), index=df.index)
    return fx.where(df["currency"] != BASE_CURRENCY, 1.0)


# ── Data helpers ──────────────────────────────────────────────────────────────

def _safe_div(a: float, b: float) -> float:
    return a / b if b else 0.0


def _trim_active(df: pd.DataFrame) -> pd.DataFrame:
    """Trim a daily performance df to start from the first date with any trade activity."""
    active = df[df["cost_basis"] != 0]
    if active.empty:
        return df
    return df[df.index >= active.index[0]]


_TRADES_REQUIRED = {"date", "ticker", "exchange", "currency", "type", "quantity", "price", "fees"}
_INCOMES_REQUIRED = {"date", "ticker", "exchange", "currency", "amount", "tax_credit", "fees"}


def _validate_csv(content: str, required_cols: set[str]) -> list[str]:
    errors: list[str] = []
    try:
        df = pd.read_csv(io.StringIO(content))
    except Exception as e:
        return [f"Could not parse file as CSV: {e}"]
    missing = required_cols - set(df.columns)
    if missing:
        errors.append(f"Missing required columns: {', '.join(sorted(missing))}")
        return errors
    try:
        pd.to_datetime(df["date"])
    except Exception:
        errors.append("Column 'date' contains values that cannot be parsed as dates")
    for col in required_cols - {"date", "ticker", "exchange", "currency", "type"}:
        try:
            pd.to_numeric(df[col])
        except Exception:
            errors.append(f"Column '{col}' contains non-numeric values")
    return errors



def _build_history_data(group_or_asset, is_asset: bool = False) -> dict:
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


def _make_asset_dto(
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
        total_return_pct_base_currency=round(_safe_div(base_asset.cumulative_total_return, commitment_base), 4),
        total_capital_gains_dollar_base_currency=round(base_asset.total_pnl, 2),
        total_capital_gains_pct_base_currency=round(_safe_div(base_asset.total_pnl, commitment_base), 4),
        total_income_dollar_base_currency=round(base_asset.total_dividends, 2),
        total_income_pct_base_currency=round(_safe_div(base_asset.total_dividends, commitment_base), 4),
        # asset currency fields
        current_value_asset_currency=round(orig_asset.current_market_value, 2),
        cost_basis_asset_currency=round(orig_asset.current_cost_basis, 2),
        total_return_dollar_asset_currency=round(orig_asset.cumulative_total_return, 2),
        total_return_pct_asset_currency=round(_safe_div(orig_asset.cumulative_total_return, commitment_orig), 4),
        total_capital_gains_dollar_asset_currency=round(orig_asset.total_pnl, 2),
        total_capital_gains_pct_asset_currency=round(_safe_div(orig_asset.total_pnl, commitment_orig), 4),
        total_income_dollar_asset_currency=round(orig_asset.total_dividends, 2),
        total_income_pct_asset_currency=round(_safe_div(orig_asset.total_dividends, commitment_orig), 4),
    )
    return dto


# ── API ───────────────────────────────────────────────────────────────────────

@app.get("/api/cache-status")
def api_cache_status():
    return JSONResponse({
        "ready": _price_cache.is_ready(),
        "fetching": _price_cache.is_fetching(),
        "last_updated": _price_cache.last_updated(),
    })


@app.post("/api/trigger-fetch")
def api_trigger_fetch():
    """Start a background price fetch if one isn't already running."""
    if _price_cache.is_fetching():
        return JSONResponse({"started": False, "reason": "already fetching"})
    symbols, inception = _get_fetch_params()
    if not symbols:
        return JSONResponse({"started": False, "reason": "no trades"})
    _async_fetch_and_reload()
    return JSONResponse({"started": True})


def _require_portfolio(request: Request):
    """Return (portfolio, None) or (None, Response).

    Shows the fetching page when the price cache isn't ready yet, and the
    no-data page when there are no transactions at all.
    """
    if not db.has_trades():
        return None, render(request, "no_data.html")

    if not _price_cache.is_ready():
        next_url = request.url.path
        if request.url.query:
            next_url += "?" + request.url.query
        return None, render(request, "fetching.html", next_url=next_url)

    p = get_portfolio()
    if p is None:
        return None, render(request, "no_data.html")
    return p, None


# ── Error handlers ────────────────────────────────────────────────────────────

@app.exception_handler(404)
def page_not_found(request: Request, exc: Exception):
    return render(request, "404.html", status_code=404)


@app.exception_handler(500)
def internal_error(request: Request, exc: Exception):
    return render(request, "500.html", status_code=500)


# ── Home ──────────────────────────────────────────────────────────────────────

@app.get("/")
def index(request: Request):
    return render(request, "index.html", year=2026)


# ── Portfolio ─────────────────────────────────────────────────────────────────

@app.get("/portfolio")
def portfolio(request: Request):
    p, no_data = _require_portfolio(request)
    if no_data:
        return no_data
    total = p.total_group_base_currency
    daily = total.daily_performance_df

    last = daily.iloc[-1]
    commitment = float(last["commitment"]) or 1.0
    total_return = float(last["total_return"])
    total_pnl = float(last["realised_pnl"]) + float(last["unrealised_pnl"])
    total_income = float(last["dividends"]) + float(last["tax_credit"])

    # ── Base currency KPI ─────────────────────────────────────────────────────
    portfolio_total_value_base_currency = round(float(last["market_value"]), 2)
    portfolio_total_contribution_base_currency = round(commitment, 2)
    portfolio_total_return_dollar_base_currency = round(total_return, 2)
    portfolio_total_return_pct_base_currency = round(_safe_div(total_return, commitment), 4)
    portfolio_total_capital_gains_dollar_base_currency = round(total_pnl, 2)
    portfolio_total_capital_gains_pct_base_currency = round(_safe_div(total_pnl, commitment), 4)
    portfolio_total_income_dollar_base_currency = round(total_income, 2)
    portfolio_total_income_pct_base_currency = round(_safe_div(total_income, commitment), 4)

    # ── TWR chart (base) ─────────────────────────────────────────────────────
    daily_trimmed = _trim_active(daily)
    portfolioValueBase_dates = daily_trimmed.index.strftime("%Y-%m-%d").tolist()
    portfolioValueBase_values = (daily_trimmed["twr"] * 100).round(4).tolist()

    # ── Pie chart (base) ──────────────────────────────────────────────────────
    all_asset_tickers: list[str] = []
    asset_weights_base: list[float] = []
    open_base = {sym: a for sym, a in p.assets_base_currency.items() if a.holdings > 0}
    total_mv_base = sum(a.current_market_value for a in open_base.values())
    for sym, asset in sorted(open_base.items(), key=lambda x: x[1].current_market_value, reverse=True):
        all_asset_tickers.append(asset.ticker)
        asset_weights_base.append(round(_safe_div(asset.current_market_value, total_mv_base), 4))

    # ── Historical performance chart (base) ───────────────────────────────────
    portfolio_history_base_data = _build_history_data(total)

    # ── Asset currency (per exchange) ─────────────────────────────────────────
    exchanges_in_portfolio = sorted(p.group_by_exchanges.keys())

    portfolio_total_contribution_asset_currencies: dict[str, float] = {}
    portfolio_total_value_asset_currencies: dict[str, float] = {}
    portfolio_total_return_dollar_asset_currencies: dict[str, float] = {}
    portfolio_total_return_pct_asset_currencies: dict[str, float] = {}
    portfolio_total_capital_gains_dollar_asset_currencies: dict[str, float] = {}
    portfolio_total_capital_gains_pct_asset_currencies: dict[str, float] = {}
    portfolio_total_income_dollar_asset_currencies: dict[str, float] = {}
    portfolio_total_income_pct_asset_currencies: dict[str, float] = {}
    portfolioValueAsset_dates: dict[str, list] = {}
    portfolioValueAsset_values: dict[str, list] = {}
    all_asset_tickers_asset_currencies: dict[str, list] = {}
    asset_weights_asset: dict[str, list] = {}
    portfolio_history_asset_currency_data: dict[str, dict] = {}

    for exch in exchanges_in_portfolio:
        group = p.group_by_exchanges[exch]
        g_daily = group.daily_performance_df
        if g_daily.empty:
            continue
        g_last = g_daily.iloc[-1]
        g_commit = float(g_last["commitment"]) or 1.0
        g_return = float(g_last["total_return"])
        g_pnl = float(g_last["realised_pnl"]) + float(g_last["unrealised_pnl"])
        g_income = float(g_last["dividends"]) + float(g_last["tax_credit"])

        portfolio_total_contribution_asset_currencies[exch] = round(g_commit, 2)
        portfolio_total_value_asset_currencies[exch] = round(float(g_last["market_value"]), 2)
        portfolio_total_return_dollar_asset_currencies[exch] = round(g_return, 2)
        portfolio_total_return_pct_asset_currencies[exch] = round(_safe_div(g_return, g_commit), 4)
        portfolio_total_capital_gains_dollar_asset_currencies[exch] = round(g_pnl, 2)
        portfolio_total_capital_gains_pct_asset_currencies[exch] = round(_safe_div(g_pnl, g_commit), 4)
        portfolio_total_income_dollar_asset_currencies[exch] = round(g_income, 2)
        portfolio_total_income_pct_asset_currencies[exch] = round(_safe_div(g_income, g_commit), 4)

        g_daily_trimmed = _trim_active(g_daily)
        portfolioValueAsset_dates[exch] = g_daily_trimmed.index.strftime("%Y-%m-%d").tolist()
        portfolioValueAsset_values[exch] = (g_daily_trimmed["twr"] * 100).round(4).tolist()

        # Pie chart for this exchange
        open_orig = {sym: a for sym, a in p.assets_original_currency.items()
                     if a.exchange == exch and a.holdings > 0}
        total_mv_orig = sum(a.current_market_value for a in open_orig.values())
        tickers_exch: list[str] = []
        weights_exch: list[float] = []
        for sym, asset in sorted(open_orig.items(), key=lambda x: x[1].current_market_value, reverse=True):
            tickers_exch.append(asset.ticker)
            weights_exch.append(round(_safe_div(asset.current_market_value, total_mv_orig), 4))
        all_asset_tickers_asset_currencies[exch] = tickers_exch
        asset_weights_asset[exch] = weights_exch

        portfolio_history_asset_currency_data[exch] = _build_history_data(group)

    return render(
        request,
        "portfolio.html",
        base_currency=BASE_CURRENCY,
        # KPI base
        portfolio_total_value_base_currency=portfolio_total_value_base_currency,
        portfolio_total_contribution_base_currency=portfolio_total_contribution_base_currency,
        portfolio_total_return_dollar_base_currency=portfolio_total_return_dollar_base_currency,
        portfolio_total_return_pct_base_currency=portfolio_total_return_pct_base_currency,
        portfolio_total_capital_gains_dollar_base_currency=portfolio_total_capital_gains_dollar_base_currency,
        portfolio_total_capital_gains_pct_base_currency=portfolio_total_capital_gains_pct_base_currency,
        portfolio_total_income_dollar_base_currency=portfolio_total_income_dollar_base_currency,
        portfolio_total_income_pct_base_currency=portfolio_total_income_pct_base_currency,
        # Charts base
        portfolioValueBase_dates=portfolioValueBase_dates,
        portfolioValueBase_values=portfolioValueBase_values,
        all_asset_tickers=all_asset_tickers,
        asset_weights_base=asset_weights_base,
        portfolio_history_base_data=portfolio_history_base_data,
        # Asset currency (by exchange, keyed as 'currencies' in template)
        currencies=exchanges_in_portfolio,
        portfolio_total_contribution_asset_currencies=portfolio_total_contribution_asset_currencies,
        portfolio_total_value_asset_currencies=portfolio_total_value_asset_currencies,
        portfolio_total_return_dollar_asset_currencies=portfolio_total_return_dollar_asset_currencies,
        portfolio_total_return_pct_asset_currencies=portfolio_total_return_pct_asset_currencies,
        portfolio_total_capital_gains_dollar_asset_currencies=portfolio_total_capital_gains_dollar_asset_currencies,
        portfolio_total_capital_gains_pct_asset_currencies=portfolio_total_capital_gains_pct_asset_currencies,
        portfolio_total_income_dollar_asset_currencies=portfolio_total_income_dollar_asset_currencies,
        portfolio_total_income_pct_asset_currencies=portfolio_total_income_pct_asset_currencies,
        portfolioValueAsset_dates=portfolioValueAsset_dates,
        portfolioValueAsset_values=portfolioValueAsset_values,
        all_asset_tickers_asset_currencies=all_asset_tickers_asset_currencies,
        asset_weights_asset=asset_weights_asset,
        portfolio_history_asset_currency_data=portfolio_history_asset_currency_data,
    )


# ── Holdings ──────────────────────────────────────────────────────────────────

@app.get("/holdings")
def holdings(request: Request):
    p, no_data = _require_portfolio(request)
    if no_data:
        return no_data
    all_symbols = sorted(p.assets_base_currency.keys())

    asset_list = []
    for sym in all_symbols:
        base_a = p.assets_base_currency[sym]
        orig_a = p.assets_original_currency[sym]
        asset_list.append(_make_asset_dto(base_a, orig_a))

    exchanges_in_portfolio = sorted(p.group_by_exchanges.keys())
    portfolio_total_contribution_asset_currencies = {
        exch: round(float(p.group_by_exchanges[exch].daily_performance_df.iloc[-1]["commitment"]), 2)
        for exch in exchanges_in_portfolio
        if not p.group_by_exchanges[exch].daily_performance_df.empty
    }

    return render(
        request,
        "holdings.html",
        base_currency=BASE_CURRENCY,
        assets=asset_list,
        currencies=exchanges_in_portfolio,
        portfolio_total_contribution_asset_currencies=portfolio_total_contribution_asset_currencies,
        currency_icon=CURRENCY_ICONS,
        currency_icons=CURRENCY_ICONS,
        exchange_currencies=EXCHANGE_CURRENCIES,
    )


# ── Asset detail ──────────────────────────────────────────────────────────────

@app.get("/holdings/{ticker}")
def holding_detail(request: Request, ticker: str):
    p, no_data = _require_portfolio(request)
    if no_data:
        return no_data

    # Find the matching symbol (ticker may appear in multiple exchanges)
    base_sym = next((s for s in p.assets_base_currency if s.startswith(ticker + ".")), None)
    if base_sym is None:
        return render(request, "404.html", status_code=404)

    base_a = p.assets_base_currency[base_sym]
    orig_a = p.assets_original_currency[base_sym]
    dto = _make_asset_dto(base_a, orig_a)

    # Historical performance data per tab
    asset_history_base_data = _build_history_data(base_a)
    asset_history_asset_data = _build_history_data(orig_a)

    # Trades and incomes for this asset
    trades_df = _read_trades()
    incomes_df = _read_incomes()
    asset_trades = trades_df[trades_df["ticker"] == ticker].sort_values("date", ascending=False).to_dict("records")
    asset_incomes = incomes_df[incomes_df["ticker"] == ticker].sort_values("date", ascending=False).to_dict("records")

    return render(
        request,
        "holding_details.html",
        ticker=ticker,
        base_currency=BASE_CURRENCY,
        asset_currency=orig_a.currency,
        currency_icon=CURRENCY_ICONS.get(orig_a.currency, ""),
        exchange_icon=EXCHANGE_ICONS.get(orig_a.exchange, ""),
        asset=dto,
        trades=asset_trades,
        incomes=asset_incomes,
        asset_history_base_data=asset_history_base_data,
        asset_history_asset_data=asset_history_asset_data,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
        currency=orig_a.currency,
    )


# ── Trades ────────────────────────────────────────────────────────────────────

@app.get("/trades")
def trades(request: Request):
    keyword = request.query_params.get("keyword", "").strip().lower()
    df = _read_trades()
    if keyword:
        mask = df.apply(lambda r: keyword in str(r).lower(), axis=1)
        df = df[mask]
    records = df.sort_values("date", ascending=False).to_dict("records")
    return render(
        request,
        "trades.html",
        trades=records,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


@app.get("/addtrade")
def add_trade(request: Request):
    return render(
        request,
        "add_trade.html",
        currencies=SUPPORTED_CURRENCIES,
        exchanges=SUPPORTED_EXCHANGES,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


@app.post("/addtrade")
def create_trade(request: Request, form: FormData = Depends(form_data)):
    df = _read_trades()
    fx_val = form.get("fx", "").strip()
    new_row = {
        "date": form["date"],
        "ticker": form["ticker"].strip().upper(),
        "exchange": form["exchange"],
        "currency": form["currency"],
        "fx": _entered_fx(form["currency"], fx_val),
        "type": form["type"],
        "quantity": float(form["quantity"]),
        "price": float(form["price"]),
        "fees": float(form["fees"]),
        "note": form.get("note", "").strip(),
    }
    df = pd.concat([df.drop(columns=["id"]), pd.DataFrame([new_row])], ignore_index=True)
    _write_trades(df)
    _async_fetch_and_reload()
    flash(request, "Trade added successfully.")
    return redirect("trades")


@app.get("/trades/edit/{trade_id:int}")
def edit_trade(request: Request, trade_id: int):
    df = _read_trades()
    if trade_id not in df["id"].values:
        return render(request, "404.html", status_code=404)
    row = df[df["id"] == trade_id].iloc[0].to_dict()

    return render(
        request,
        "edit_trade.html",
        trade=row,
        currencies=SUPPORTED_CURRENCIES,
        exchanges=SUPPORTED_EXCHANGES,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


@app.post("/trades/edit/{trade_id:int}")
def save_trade(request: Request, trade_id: int, form: FormData = Depends(form_data)):
    df = _read_trades()
    if trade_id not in df["id"].values:
        return render(request, "404.html", status_code=404)

    fx_val = form.get("fx", "").strip()
    _update_fx(df, df["id"] == trade_id, form["date"], form["currency"], fx_val)
    df.loc[df["id"] == trade_id, "date"] = form["date"]
    df.loc[df["id"] == trade_id, "ticker"] = form["ticker"].strip().upper()
    df.loc[df["id"] == trade_id, "exchange"] = form["exchange"]
    df.loc[df["id"] == trade_id, "currency"] = form["currency"]
    df.loc[df["id"] == trade_id, "type"] = form["type"]
    df.loc[df["id"] == trade_id, "quantity"] = float(form["quantity"])
    df.loc[df["id"] == trade_id, "price"] = float(form["price"])
    df.loc[df["id"] == trade_id, "fees"] = float(form["fees"])
    df.loc[df["id"] == trade_id, "note"] = form.get("note", "").strip()
    _write_trades(df)
    _async_fetch_and_reload()
    flash(request, "Trade updated successfully.")
    return redirect("trades")


@app.post("/trades/update/{trade_id:int}")
def update_trade(request: Request, trade_id: int, form: FormData = Depends(form_data)):
    return save_trade(request, trade_id, form)


@app.post("/trades/delete/{trade_id:int}")
def delete_trade_route(request: Request, trade_id: int):
    df = _read_trades()
    df = df[df["id"] != trade_id].drop(columns=["id"])
    _write_trades(df)
    _async_fetch_and_reload()
    flash(request, "Trade deleted.")
    return redirect("trades")


@app.get("/downloadtrades")
def download_trades(request: Request):
    df = _read_trades().drop(columns=["id", "date_display", "fx_original", "fx_original_base"], errors="ignore")
    csv_str = df.to_csv(index=False)
    if request.query_params.get("format") == "data":
        return JSONResponse({"content": csv_str, "filename": "trades.csv"})
    return Response(
        csv_str,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trades.csv"},
    )


@app.post("/uploadtrades")
def upload_trades(request: Request, form: FormData = Depends(form_data)):
    file = form.get("file")
    if not file or not file.filename.endswith(".csv"):
        flash(request, "Please upload a valid CSV file.")
        return redirect("trades")
    try:
        content = file.file.read().decode("utf-8")
    except Exception as e:
        return render(request, "upload_error.html", filename=file.filename,
                      file_type="Trades", errors=[f"Could not read file: {e}"],
                      back_url=_url_for("trades"))
    errors = _validate_csv(content, _TRADES_REQUIRED)
    if errors:
        return render(request, "upload_error.html", filename=file.filename,
                      file_type="Trades", errors=errors,
                      back_url=_url_for("trades"))
    df_up = pd.read_csv(io.StringIO(content))
    df_up["date"] = pd.to_datetime(df_up["date"], format="mixed", dayfirst=False).dt.strftime("%Y-%m-%d")
    df_up["fx"] = _uploaded_fx(df_up)
    db.write_trades(df_up)
    _async_fetch_and_reload()
    flash(request, "Trades CSV uploaded successfully.")
    return redirect("trades")


# ── Incomes ───────────────────────────────────────────────────────────────────

@app.get("/incomes")
def incomes(request: Request):
    keyword = request.query_params.get("keyword", "").strip().lower()
    df = _read_incomes()
    if keyword:
        mask = df.apply(lambda r: keyword in str(r).lower(), axis=1)
        df = df[mask]
    records = df.sort_values("date", ascending=False).to_dict("records")
    return render(
        request,
        "incomes.html",
        incomes=records,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


def _get_holdings_list() -> list[tuple[str, str, str]]:
    """Return (ticker, exchange, currency) tuples for all known assets."""
    trades_df = _read_trades()
    seen: set[tuple] = set()
    result: list[tuple] = []
    for _, row in trades_df.iterrows():
        key = (str(row["ticker"]), str(row["exchange"]), str(row["currency"]))
        if key not in seen:
            seen.add(key)
            result.append(key)
    return sorted(result)


@app.get("/addincome")
def add_income(request: Request):
    holdings = _get_holdings_list()

    return render(
        request,
        "add_income.html",
        holdings=holdings,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


@app.post("/addincome")
def create_income(request: Request, form: FormData = Depends(form_data)):
    holding_val = form["holding"]
    ticker, exchange, currency = holding_val.split("|")
    fx_val = form.get("fx", "").strip()
    add_drp = "add_drp" in form

    df = _read_incomes().drop(columns=["id", "imputation"])
    new_income = {
        "date": form["date"],
        "ticker": ticker.strip().upper(),
        "exchange": exchange,
        "currency": currency,
        "fx": _entered_fx(currency, fx_val),
        "amount": float(form["amount"]),
        "tax_credit": float(form["imputation"]),
        "fees": float(form["fees"]),
        "note": form.get("note", "").strip(),
    }
    df = pd.concat([df, pd.DataFrame([new_income])], ignore_index=True)
    _write_incomes(df)

    if add_drp:
        drp_fx = form.get("drp_fx", "").strip()
        trades_df = _read_trades().drop(columns=["id"])
        new_trade = {
            "date": form.get("drp_date", form["date"]),
            "ticker": ticker.strip().upper(),
            "exchange": exchange,
            "currency": currency,
            "fx": _entered_fx(currency, drp_fx),
            "type": "BUY",
            "quantity": float(form["drp_quantity"]),
            "price": float(form["drp_price"]),
            "fees": float(form.get("drp_fees", 0)),
            "note": "DRP",
        }
        trades_df = pd.concat([trades_df, pd.DataFrame([new_trade])], ignore_index=True)
        _write_trades(trades_df)

    _async_fetch_and_reload()
    flash(request, "Income added successfully.")
    return redirect("incomes")


@app.get("/incomes/edit/{income_id:int}")
def edit_income(request: Request, income_id: int):
    df = _read_incomes()
    if income_id not in df["id"].values:
        return render(request, "404.html", status_code=404)
    row = df[df["id"] == income_id].iloc[0].to_dict()
    holdings = _get_holdings_list()

    return render(
        request,
        "edit_income.html",
        income=row,
        holdings=holdings,
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


@app.post("/incomes/edit/{income_id:int}")
def save_income(request: Request, income_id: int, form: FormData = Depends(form_data)):
    df = _read_incomes()
    if income_id not in df["id"].values:
        return render(request, "404.html", status_code=404)

    holding_val = form["holding"]
    ticker, exchange, currency = holding_val.split("|")
    fx_val = form.get("fx", "").strip()
    _update_fx(df, df["id"] == income_id, form["date"], currency, fx_val)
    df.loc[df["id"] == income_id, "date"] = form["date"]
    df.loc[df["id"] == income_id, "ticker"] = ticker.strip().upper()
    df.loc[df["id"] == income_id, "exchange"] = exchange
    df.loc[df["id"] == income_id, "currency"] = currency
    df.loc[df["id"] == income_id, "amount"] = float(form["amount"])
    df.loc[df["id"] == income_id, "tax_credit"] = float(form["imputation"])
    df.loc[df["id"] == income_id, "fees"] = float(form["fees"])
    df.loc[df["id"] == income_id, "note"] = form.get("note", "").strip()
    _write_incomes(df)
    _async_fetch_and_reload()
    flash(request, "Income updated successfully.")
    return redirect("incomes")


@app.post("/incomes/update/{income_id:int}")
def update_income(request: Request, income_id: int, form: FormData = Depends(form_data)):
    return save_income(request, income_id, form)


@app.post("/incomes/delete/{income_id:int}")
def delete_income_route(request: Request, income_id: int):
    df = _read_incomes().drop(columns=["imputation"])
    df = df[df["id"] != income_id].drop(columns=["id"])
    _write_incomes(df)
    _async_fetch_and_reload()
    flash(request, "Income deleted.")
    return redirect("incomes")


@app.get("/downloadincomes")
def download_incomes(request: Request):
    df = _read_incomes().drop(columns=["id", "imputation", "date_display", "fx_original", "fx_original_base"],
                               errors="ignore")
    csv_str = df.to_csv(index=False)
    if request.query_params.get("format") == "data":
        return JSONResponse({"content": csv_str, "filename": "incomes.csv"})
    return Response(
        csv_str,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=incomes.csv"},
    )


@app.post("/uploadincomes")
def upload_incomes(request: Request, form: FormData = Depends(form_data)):
    file = form.get("file")
    if not file or not file.filename.endswith(".csv"):
        flash(request, "Please upload a valid CSV file.")
        return redirect("incomes")
    try:
        content = file.file.read().decode("utf-8")
    except Exception as e:
        return render(request, "upload_error.html", filename=file.filename,
                      file_type="Incomes", errors=[f"Could not read file: {e}"],
                      back_url=_url_for("incomes"))
    errors = _validate_csv(content, _INCOMES_REQUIRED)
    if errors:
        return render(request, "upload_error.html", filename=file.filename,
                      file_type="Incomes", errors=errors,
                      back_url=_url_for("incomes"))
    df_up = pd.read_csv(io.StringIO(content))
    df_up["date"] = pd.to_datetime(df_up["date"], format="mixed", dayfirst=False).dt.strftime("%Y-%m-%d")
    if "tax_credit" not in df_up.columns and "imputation" in df_up.columns:
        df_up = df_up.rename(columns={"imputation": "tax_credit"})
    df_up["fx"] = _uploaded_fx(df_up)
    db.write_incomes(df_up)
    _async_fetch_and_reload()
    flash(request, "Incomes CSV uploaded successfully.")
    return redirect("incomes")


# ── Tax tool ──────────────────────────────────────────────────────────────────

def _default_tax_period() -> tuple[str, str]:
    """Current tax year to date: from 1 July for AUD, from 1 January otherwise."""
    today = pd.Timestamp.today().normalize()
    first_month = 7 if BASE_CURRENCY == "AUD" else 1
    start = pd.Timestamp(today.year - (today.month < first_month), first_month, 1)
    return start.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")


def _asset_names() -> dict[str, str]:
    """Company names by TICKER.EXCHANGE, as far as they have been looked up."""
    try:
        with (APP_DATA_DIR / "asset_names.json").open(encoding="utf-8") as f:
            names = json.load(f)
    except (OSError, ValueError):
        return {}
    return {key if "." in key else f"{key}.US": name for key, name in names.items()}


def _by_date_index(df: pd.DataFrame) -> pd.DataFrame:
    df["date"] = pd.to_datetime(df["date"], format="mixed")
    return df.sort_values(["date", "id"]).set_index("date")


@app.get("/tax")
def tax(request: Request):
    args = request.query_params
    default_start, default_end = _default_tax_period()
    start, end = args.get("start", default_start), args.get("end", default_end)
    currency_mode = "asset" if args.get("currency") == "asset" else "base"

    error = gains = incomes_list = None
    if "start" in args or "end" in args:
        try:
            start_date = pd.to_datetime(start, format="%Y-%m-%d")
            end_date = pd.to_datetime(end, format="%Y-%m-%d")
        except ValueError:
            start_date = end_date = pd.NaT
        if pd.isna(start_date) or pd.isna(end_date):
            error = "tax.error_dates"
        elif start_date > end_date:
            error = "tax.error_order"
        else:
            # Read from the database, not the portfolio, which lags behind edits
            trades_df = _by_date_index(db.read_trades())
            incomes_df = _by_date_index(db.read_incomes())
            if currency_mode == "base":
                currencies = {*trades_df["currency"], *incomes_df["currency"]}
                if _price_cache.is_ready():
                    historical_fx = _price_cache.load()[1]
                elif currencies <= {BASE_CURRENCY}:
                    historical_fx = pd.DataFrame(index=pd.DatetimeIndex([]))
                else:
                    return render(request, "fetching.html", next_url=f"{request.url.path}?{request.url.query}")
                trades_df = convert_to_base_currency(
                    trades_df, ["price", "fees"], historical_fx, BASE_CURRENCY)
                incomes_df = convert_to_base_currency(
                    incomes_df, ["amount", "tax_credit", "fees"], historical_fx, BASE_CURRENCY)
            currency = BASE_CURRENCY if currency_mode == "base" else None
            gains = capital_gains(trades_df, start_date, end_date, currency)
            incomes_list = income(incomes_df, start_date, end_date, currency)

    return render(
        request,
        "tax.html",
        start=start,
        end=end,
        currency_mode=currency_mode,
        base_currency=BASE_CURRENCY,
        error=error,
        gains=gains,
        incomes=incomes_list,
        totals=totals_by_currency(gains or [], incomes_list or []),
        names=_asset_names(),
        exchange_names=EXCHANGE_NAMES,
        currency_icons=CURRENCY_ICONS,
    )


# ── Info / FAQ ────────────────────────────────────────────────────────────────

@app.get("/info")
def info(request: Request):
    return render(request, "info.html")


# ── Settings ──────────────────────────────────────────────────────────────────

@app.get("/settings")
def settings(request: Request):
    return render(
        request,
        "settings.html",
        base_currency=BASE_CURRENCY,
        supported_currencies=SUPPORTED_CURRENCIES,
        app_data_dir=str(APP_DATA_DIR),
    )


@app.post("/settings")
def save_settings(request: Request, form: FormData = Depends(form_data)):
    global _config, BASE_CURRENCY, LANGUAGE
    form_name = form.get("form_name", "base_currency")
    if form_name == "language":
        new_language = form.get("language", "").strip()
        if new_language in SUPPORTED_LANGUAGES:
            LANGUAGE = new_language
            _config["language"] = new_language
            _save_config(_config)
            flash(request, _t("settings.flash_language_changed", new_language,
                     language=LANGUAGE_NAMES[new_language]))
        else:
            flash(request, _t("settings.flash_language_invalid", LANGUAGE))
    else:
        new_currency = form.get("base_currency", "").strip()
        if new_currency in SUPPORTED_CURRENCIES:
            new_config = {**_config, "base_currency": new_currency}
            try:
                db.rebase_fx(BASE_CURRENCY, new_currency,
                             _price_cache.load()[1] if _price_cache.is_ready() else None,
                             before_commit=lambda: _save_config(new_config))
            except LookupError:
                flash(request, _t("settings.flash_currency_no_rates", LANGUAGE))
                return redirect("settings")
            _config = new_config
            BASE_CURRENCY = new_currency
            _async_reload()
            flash(request, _t("settings.flash_currency_changed", LANGUAGE, currency=new_currency))
        else:
            flash(request, _t("settings.flash_currency_invalid", LANGUAGE))
    return redirect("settings")


@app.get("/open-data-folder")
def open_data_folder():
    if sys.platform == "win32":
        os.startfile(APP_DATA_DIR)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, str(APP_DATA_DIR)])
    return Response(status_code=204)
