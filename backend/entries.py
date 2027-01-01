"""Checks trades and incomes that Claude wants to record, before they are saved.

The forms in the app make sure every field is filled in. Claude can leave a field out
or misread a CSV file, so everything is checked here and nothing is ever guessed.
"""

import math
import re

import pandas as pd

import price_cache
import service
import settings
from configs import EXCHANGE_CURRENCY_MAP

TRADE_FIELDS = ["date", "ticker", "exchange", "type", "quantity", "price", "fees"]
INCOME_FIELDS = ["date", "ticker", "amount", "tax_credit", "fees"]
_EPSILON = 1e-9


class EntryError(Exception):
    """The entry can't be saved as it is."""


class MissingFields(EntryError):
    def __init__(self, fields: list[str]):
        super().__init__("missing " + ", ".join(fields))
        self.fields = fields


def _require(entry: dict, fields: list[str]) -> None:
    missing = [f for f in fields if entry.get(f) is None or str(entry[f]).strip() == ""]
    if missing:
        raise MissingFields(missing)


def _date(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise EntryError(f"date '{value}' must be written as YYYY-MM-DD")
    try:
        day = pd.Timestamp(value.strip())
    except ValueError:
        raise EntryError(f"date '{value}' does not exist") from None
    if day > pd.Timestamp.today():
        raise EntryError(f"date {value} is in the future")
    return day.strftime("%Y-%m-%d")


def _ticker(value: str, exchange: str | None) -> str:
    ticker = value.strip().upper()
    if exchange:
        ticker = ticker.removesuffix(f".{exchange}")
    # The rest of the app splits TICKER.EXCHANGE at the dot
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9^=\-]*", ticker):
        raise EntryError(f"ticker '{value}' is not valid. Use the Yahoo Finance symbol without the "
                         "exchange suffix, with '-' instead of '.' (for example BRK-B)")
    return ticker


def _number(entry: dict, field: str, minimum: float | None = 0.0) -> float:
    value = float(entry[field])
    if not math.isfinite(value):
        raise EntryError(f"{field} is not a number")
    if minimum is not None and value < minimum:
        raise EntryError(f"{field} can't be negative")
    return value


def _fx(entry: dict, currency: str, date: str) -> float | None:
    """The fx to store. 0 counts as blank."""
    base = settings.base_currency()
    if not entry.get("fx") or currency == base:
        return service.fx_to_store(currency, None)
    fx = _number(entry, "fx")
    market = _market_fx(base, currency, date)
    if market and abs(math.log(fx / market)) > 0.2 and abs(math.log(1 / fx / market)) < 0.1:
        raise EntryError(f"fx {fx:g} looks upside down. It must be {currency} per 1 {base}, "
                         f"about {market:.4g} on {date}; {1 / fx:.6g} would fit")
    return fx


def _market_fx(base: str, currency: str, date: str) -> float | None:
    if not price_cache.is_ready():
        return None
    rates = price_cache.load()[1].get(f"{base}{currency}=X")
    rates = rates.dropna()[:pd.Timestamp(date)] if rates is not None else []
    return float(rates.iloc[-1]) if len(rates) else None


def _currency(entry: dict, exchange: str) -> str:
    return entry.get("currency") or EXCHANGE_CURRENCY_MAP[exchange]


def check_trade(entry: dict) -> dict:
    """Return the row to save. Raises EntryError if something is missing or wrong."""
    if entry.get("type") == "ADJUSTMENT":  # a split or consolidation costs nothing unless stated
        entry = {**entry, "price": entry.get("price") or 0, "fees": entry.get("fees") or 0}
    _require(entry, TRADE_FIELDS)
    trade_type = entry["type"]
    quantity = _number(entry, "quantity", None if trade_type == "ADJUSTMENT" else 0.0)
    if quantity == 0:
        raise EntryError("quantity can't be 0")
    date, currency = _date(entry["date"]), _currency(entry, entry["exchange"])
    return {
        "date": date,
        "ticker": _ticker(entry["ticker"], entry["exchange"]),
        "exchange": entry["exchange"],
        "currency": currency,
        "fx": _fx(entry, currency, date),
        "type": trade_type,
        "quantity": quantity,
        "price": _number(entry, "price"),
        "fees": _number(entry, "fees"),
        "note": (entry.get("note") or "").strip(),
    }


def check_income(entry: dict, trades: list[dict]) -> dict:
    """Return the row to save. trades: all trades, since income belongs to a stock that was traded."""
    _require(entry, INCOME_FIELDS)
    ticker = _ticker(entry["ticker"], entry.get("exchange"))
    listings = {(t["exchange"], t["currency"]) for t in trades if t["ticker"] == ticker}
    if entry.get("exchange"):
        listings = {listing for listing in listings if listing[0] == entry["exchange"]}
    if entry.get("currency"):
        listings = {listing for listing in listings if listing[1] == entry["currency"]}
    if not listings:
        raise EntryError(f"there is no trade for {ticker}"
                         + (f" on {entry['exchange']}" if entry.get("exchange") else "")
                         + ". Income can only be recorded for a stock with at least one trade")
    if len(listings) > 1:
        raise EntryError(f"{ticker} was traded on more than one exchange or currency "
                         f"({', '.join(sorted(f'{e}/{c}' for e, c in listings))}); say which one")
    exchange, currency = listings.pop()
    date = _date(entry["date"])
    return {
        "date": date,
        "ticker": ticker,
        "exchange": exchange,
        "currency": currency,
        "fx": _fx(entry, currency, date),
        "amount": _number(entry, "amount", None),
        "tax_credit": _number(entry, "tax_credit", None),
        "fees": _number(entry, "fees"),
        "note": (entry.get("note") or "").strip(),
    }


def check_reinvestment(entry: dict, income: dict) -> dict:
    """Return the BUY trade for shares received instead of a cash dividend."""
    try:
        _require(entry, ["date", "quantity", "price", "fees"])
    except MissingFields as error:
        raise MissingFields([f"reinvestment {field}" for field in error.fields]) from None
    return check_trade({**entry, "ticker": income["ticker"], "exchange": income["exchange"],
                        "currency": income["currency"], "type": "BUY", "note": "DRP"})


def is_same(a: dict, b: dict) -> bool:
    """Whether two entries look like the same transaction. Notes, fx and fees may differ."""
    keys = ["date", "ticker", "exchange"] + (["type", "quantity", "price"] if "type" in a else ["amount"])
    return all(abs(a[k] - b[k]) < _EPSILON if isinstance(a[k], float) else a[k] == b[k] for k in keys)


def oversold(trades: list[dict]) -> dict[str, tuple[str, float]]:
    """Stocks whose holding goes below zero: the first date it does, and by how many shares."""
    held: dict[str, float] = {}
    result: dict[str, tuple[str, float]] = {}
    # On the same day, count purchases before sales
    for t in sorted(trades, key=lambda t: (t["date"], t["type"] == "SELL")):
        symbol = f"{t['ticker']}.{t['exchange']}"
        held[symbol] = held.get(symbol, 0.0) + (-t["quantity"] if t["type"] == "SELL" else t["quantity"])
        if held[symbol] < -_EPSILON and symbol not in result:
            result[symbol] = (t["date"], round(-held[symbol], 6))
    return result
