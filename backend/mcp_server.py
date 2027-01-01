"""MCP server that lets Claude Desktop read and edit the portfolio.

Claude Desktop starts it (`server.py --mcp`) and talks to it over stdin and stdout. It
works on the same database as the app, whether or not the app is open.
"""

import functools
import html
import math
import os
import re
import sys
from typing import Annotated, Literal

os.environ["TQDM_DISABLE"] = "1"  # progress bars would fill Claude's log file

import pandas as pd
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

import db
import entries
import i18n
import price_cache
import service
import settings
from configs import EXCHANGE_CURRENCY_MAP, SUPPORTED_CURRENCIES
from entries import EntryError, MissingFields
from paths import APP_DATA_DIR
from tax import totals_by_currency

INSTRUCTIONS = """\
Sharefolio is the user's share portfolio tracker. These tools read and change their real records.

Recording transactions:
- Never guess or assume a value. If the user has not given every required field, ask for all the
  missing ones in a single message and wait for the answer before calling a tool. This includes
  fees and tax credit: ask, don't assume 0. When asking, also mention the optional fields (fx, note).
- What follows directly from what they said is not a guess: "today", a total and a price that give
  the quantity, or the exchange of a stock they already hold.
- Anything that changes the number of shares is a trade. Cash received (dividends, distributions,
  interest) is income. A dividend that was reinvested in shares is one add_income call with
  `reinvestment`, not two entries. Reinvested shares can have a cost of 0: if the user says the
  price or cost was 0 or free, record price 0 without questioning it. If they gave no price, ask.
- Splits, consolidations and restructures are ADJUSTMENT trades. They normally cost nothing: don't
  ask for a price or fees, and record 0. If the user does give a price or fees, record those.
- Before editing or deleting, find the entries with list_trades or list_incomes. If it is not clear
  which ones are meant, ask. Show what you are about to delete and get a yes first.
- For several entries make one call to add_transactions, update_transactions or delete_transactions,
  not one call per entry. Before editing several, show the old and new values and get a yes, unless
  the user gave the entries and values themselves. If there are too many to show, give the number
  of entries, the date range and a few examples. Make sure you listed them all (next_offset).
- After saving, tell the user briefly what was recorded, including any warnings.

Importing a CSV file or a pasted list:
- Work out yourself which column belongs in which field, whatever the headers are called. Convert
  dates to YYYY-MM-DD, split up symbols such as "BHP.AX", and make sold quantities positive.
- Include every row. Send them all with add_transactions, up to 200 rows per call, in date order.
- Ask first, once, about what the file does not answer: a missing fees column, dates that could be
  day/month or month/day, an unknown exchange, rows that are neither a trade nor income.
- Afterwards compare the number of rows recorded with the number in the file and report both.

Summaries: use the figures from the tools rather than calculating your own. Always name the
currency. Lead with the main result, then what drove it. This is not financial or tax advice.

Language: reply in the language Sharefolio is set to, given as reply_language in the tool results
(currently {language}), unless the user asks for another one. Keep tickers and BUY/SELL as they are.
In Chinese, a split is 拆股 and a consolidation is 併股.
"""

LANGUAGES = {"en": "English", "zh_Hant": "Traditional Chinese (繁體中文)"}


def _reply_language() -> str:
    return LANGUAGES[settings.language()]


server = MCPServer("Sharefolio", instructions=INSTRUCTIONS.format(language=_reply_language()),
                   log_level="WARNING")


def tool(annotations: ToolAnnotations):
    """Register a tool whose results say which language to reply in.

    The setting can change during a chat, so the instructions alone are not enough.
    """
    def decorator(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            try:
                result = function(*args, **kwargs)
            except ToolError as error:
                raise ToolError(f"{error}\n(Reply in {_reply_language()}.)") from None
            return {**result, "reply_language": _reply_language()} if isinstance(result, dict) else result
        return server.tool(annotations=annotations)(wrapper)
    return decorator


READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ADD = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

# ── Fields ────────────────────────────────────────────────────────────────────
# Required fields are optional in the schema. A model that must fill in a field makes a
# value up; one that may leave it out gets told to ask the user.

Exchange = Literal["US", "AX", "TO", "TW", "TWO"]
Currency = Literal["AUD", "CAD", "TWD", "USD"]
TradeType = Literal["BUY", "SELL", "ADJUSTMENT"]
Frequency = Literal["monthly", "quarterly", "semi-annual", "annual"]
View = Annotated[Literal["base", "asset"], Field(
    description="'base': everything converted to the user's base currency. "
                "'asset': each exchange or stock in its own currency, without FX effects.")]

Date = Annotated[str | None, Field(description="Transaction date, YYYY-MM-DD. Required.")]
Ticker = Annotated[str | None, Field(
    description="Yahoo Finance symbol without exchange suffix, e.g. AAPL, BHP, 2330, BRK-B. Required.")]
ExchangeField = Annotated[Exchange | None, Field(
    description="US = NYSE/NASDAQ, AX = ASX, TO = TSX, TW = TWSE, TWO = Taiwan OTC. Required for trades.")]
CurrencyField = Annotated[Currency | None, Field(
    description="Leave out to use the currency of the exchange.")]
Fx = Annotated[float | None, Field(
    description="Optional. Units of the stock's currency per 1 unit of the user's base currency "
                "(base AUD, US stock, 1 AUD = 0.64 USD: 0.64). Leave out unless the user gives a rate; "
                "the market rate of the day is then used.")]
Type = Annotated[TradeType | None, Field(
    description="ADJUSTMENT is for splits and consolidations. Required.")]
Quantity = Annotated[float | None, Field(
    description="Number of shares, positive for BUY and SELL. For ADJUSTMENT, the change in the number "
                "of shares: 100 shares splitting 2-for-1 is 100, a consolidation is negative. Required.")]
Price = Annotated[float | None, Field(
    description="Price per share in the stock's currency. Required for BUY and SELL; 0 is valid for shares "
                "received at no cost, such as a reinvestment. For ADJUSTMENT leave it out (0) unless "
                "the user mentions a cost.")]
Fees = Annotated[float | None, Field(
    description="Total fees in the stock's currency. Required; ask the user, don't assume 0. "
                "For ADJUSTMENT leave it out (0) unless the user mentions fees.")]
Amount = Annotated[float | None, Field(
    description="Total cash amount before fees, without the tax credit, in the stock's currency. Required.")]
TaxCredit = Annotated[float | None, Field(
    description="Franking (imputation) credit attached to the dividend. Required; ask the user, "
                "don't assume 0.")]
Note = Annotated[str | None, Field(description="Optional.")]


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Reinvestment(_Entry):
    """Shares received instead of cash (DRP). Saved as a BUY trade."""
    date: Date = None
    quantity: Quantity = None
    price: Price = None
    fees: Fees = None
    fx: Fx = None


class Trade(_Entry):
    date: Date = None
    ticker: Ticker = None
    exchange: ExchangeField = None
    type: Type = None
    quantity: Quantity = None
    price: Price = None
    fees: Fees = None
    currency: CurrencyField = None
    fx: Fx = None
    note: Note = None


class Income(_Entry):
    date: Date = None
    ticker: Ticker = None
    amount: Amount = None
    tax_credit: TaxCredit = None
    fees: Fees = None
    exchange: ExchangeField = None
    currency: CurrencyField = None
    fx: Fx = None
    note: Note = None
    reinvestment: Reinvestment | None = None


class TradeChange(Trade):
    """The id of a trade and the fields to change."""
    id: int


class IncomeChange(_Entry):
    """The id of an income and the fields to change."""
    id: int
    date: Date = None
    ticker: Ticker = None
    amount: Amount = None
    tax_credit: TaxCredit = None
    fees: Fees = None
    exchange: ExchangeField = None
    fx: Fx = None
    note: Note = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _number(value, digits: int = 2) -> float | None:
    value = float(value)
    return round(value, digits) if math.isfinite(value) else None


def _percent(value) -> float | None:
    return _number(float(value) * 100)


def _rows(df: pd.DataFrame) -> list[dict]:
    """Rows as Claude sees them."""
    if df.empty:
        return []
    df = df.drop(columns=["fx_original", "fx_original_base"], errors="ignore")
    df["date"] = pd.to_datetime(df["date"], format="mixed").dt.strftime("%Y-%m-%d")
    records = df.sort_values(["date", "id"]).to_dict("records")
    return [{k: None if isinstance(v, float) and math.isnan(v) else v for k, v in row.items()}
            for row in records]


def _trades() -> list[dict]:
    return _rows(db.read_trades())


def _incomes() -> list[dict]:
    return _rows(db.read_incomes())


def _portfolio():
    if not db.has_trades():
        raise ToolError("The portfolio is empty: no trades have been recorded yet.")
    portfolio = service.up_to_date_portfolio()
    if portfolio is None:
        raise ToolError("Prices could not be downloaded from Yahoo Finance. Check the internet "
                        "connection and try again. Transactions can still be read and edited.")
    return portfolio


def _prices_as_of() -> str:
    return pd.Timestamp(price_cache.last_updated(), unit="s", tz="UTC").strftime("%Y-%m-%d %H:%M UTC")


def _without_trades(trades: list[dict], incomes: list[dict]) -> set[str]:
    traded = {(t["ticker"], t["exchange"]) for t in trades}
    return {f"{i['ticker']}.{i['exchange']}" for i in incomes if (i["ticker"], i["exchange"]) not in traded}


def _new_warnings(before: tuple[list[dict], list[dict]], after: tuple[list[dict], list[dict]]) -> list[str]:
    """Problems that a change causes. before and after: all trades and all incomes."""
    known = entries.oversold(before[0])
    warnings = [f"{symbol}: more shares sold than held from {date} on ({short:g} too many). "
                "A purchase or split may be missing, or a quantity may be wrong."
                for symbol, (date, short) in entries.oversold(after[0]).items()
                if known.get(symbol) != (date, short)]
    orphans = _without_trades(*after) - _without_trades(*before)
    if orphans:
        warnings.append(f"Income is still recorded for {', '.join(sorted(orphans))}, which has no trades any more.")
    return warnings


def _save(trades: list[Trade], incomes: list[Income], allow_duplicates: bool) -> dict:
    """Check all entries, then save them all, or none if there is any problem."""
    existing_trades, existing_incomes = _trades(), _incomes()
    single = len(trades) + len(incomes) == 1
    new_trades, new_incomes, problems, missing, duplicates = [], [], [], [], []

    def attempt(label, check, existing):
        try:
            row = check()
        except MissingFields as error:
            missing.extend(error.fields)
            problems.append(f"{label}: {error}")
        except EntryError as error:
            problems.append(f"{label}: {error}")
        else:
            same = next((old for old in existing if entries.is_same(row, old)), None)
            if same:
                duplicates.append(f"{label}: same as existing entry {same['id']}")
            return row
        return None

    for number, trade in enumerate(trades, 1):
        row = attempt(f"trade {number} ({trade.ticker}, {trade.date})",
                      lambda: entries.check_trade(trade.model_dump()), existing_trades)
        if row:
            new_trades.append(row)
    for number, item in enumerate(incomes, 1):
        label = f"income {number} ({item.ticker}, {item.date})"
        row = attempt(label, lambda: entries.check_income(item.model_dump(), existing_trades + new_trades),
                      existing_incomes)
        if row:
            new_incomes.append(row)
        if item.reinvestment and (row or single):
            basis = row or {"ticker": item.ticker or "X", "exchange": item.exchange or "US",
                            "currency": item.currency}
            drp = attempt(f"{label}, reinvestment",
                          lambda: entries.check_reinvestment(item.reinvestment.model_dump(), basis),
                          existing_trades)
            if drp:
                new_trades.append(drp)

    if problems:
        advice = ("Ask the user for everything that is missing, in one message. Don't fill it in yourself."
                  if missing else "Correct the entries, asking the user where needed.")
        raise ToolError("Nothing was recorded.\n" + "\n".join(problems) + "\n" + advice)
    if duplicates and not allow_duplicates:
        raise ToolError("Nothing was recorded, because this seems to be in the portfolio already:\n"
                        + "\n".join(duplicates)
                        + "\nAsk the user whether to leave these out or record them again. To record "
                          "them again, repeat the call with allow_duplicates=true.")

    trade_ids, income_ids = db.insert(new_trades, new_incomes)
    service.fetch_in_background()
    return {
        "recorded_trades": [{"id": i, **row} for i, row in zip(trade_ids, new_trades)],
        "recorded_incomes": [{"id": i, **row} for i, row in zip(income_ids, new_incomes)],
        "warnings": _new_warnings((existing_trades, existing_incomes),
                                  (existing_trades + new_trades, existing_incomes + new_incomes)),
    }


def _find(rows: list[dict], row_id: int, kind: str) -> dict:
    row = next((row for row in rows if row["id"] == row_id), None)
    if row is None:
        raise EntryError(f"there is no {kind} with id {row_id}. Use list_{kind}s to find the current ids")
    return row


def _changed(old: dict, changes: dict) -> dict:
    if not changes:
        raise EntryError("no new values were given. Ask the user what to change")
    if "exchange" in changes and "currency" not in changes and changes["exchange"] != old["exchange"]:
        changes["currency"] = EXCHANGE_CURRENCY_MAP[changes["exchange"]]
    if changes.get("currency", old["currency"]) != old["currency"]:
        changes.setdefault("fx", 0)  # the old rate was for another currency
    return {**old, **changes}


def _changed_trade(old: dict, changes: dict) -> dict:
    return entries.check_trade(_changed(old, changes))


def _changed_income(old: dict, changes: dict, trades: list[dict]) -> dict:
    fx, ticker, exchange = (changes.get(field) for field in ("fx", "ticker", "exchange"))
    entry = _changed(old, changes)
    if ticker or exchange:  # take over the listing of the new stock
        entry["currency"] = None
        entry["exchange"] = exchange if exchange or ticker.strip().upper() != old["ticker"] else old["exchange"]
    row = entries.check_income(entry, trades)
    if row["currency"] != old["currency"] and not fx:
        row["fx"] = service.fx_to_store(row["currency"], None)
    return row


def _update(trade_changes: list[TradeChange], income_changes: list[IncomeChange]) -> dict:
    """Check all changes, then save them all, or none if there is any problem."""
    trades, incomes = _trades(), _incomes()
    problems = []

    def apply(rows: list[dict], changes: list, kind: str, check) -> dict[int, dict]:
        result = {}
        for change in changes:
            try:
                if change.id in result:
                    raise EntryError("listed more than once; combine the changes")
                old = _find(rows, change.id, kind)
                result[change.id] = check(old, change.model_dump(exclude={"id"}, exclude_none=True))
            except EntryError as error:
                problems.append(f"{kind} {change.id}: {error}")
        return result

    def merged(rows: list[dict], new: dict[int, dict]) -> list[dict]:
        return [{"id": row["id"], **new[row["id"]]} if row["id"] in new else row for row in rows]

    new_trades = apply(trades, trade_changes, "trade", _changed_trade)
    trades_after = merged(trades, new_trades)
    # Checked against the changed trades, so a stock and its income can be corrected together
    new_incomes = apply(incomes, income_changes, "income",
                        lambda old, changes: _changed_income(old, changes, trades_after))
    incomes_after = merged(incomes, new_incomes)

    if problems:
        raise ToolError("Nothing was changed.\n" + "\n".join(problems))
    try:
        db.update(new_trades, new_incomes)
    except LookupError:
        raise ToolError("Nothing was changed: an entry was deleted in the meantime. List them again.") from None
    service.fetch_in_background()

    def report(before: list[dict], after: list[dict], changed: dict) -> list[dict]:
        return [{**new, "changed_from": {field: old[field] for field in old if old[field] != new[field]}}
                for old, new in zip(before, after) if new["id"] in changed]

    return {
        "updated_trades": report(trades, trades_after, new_trades),
        "updated_incomes": report(incomes, incomes_after, new_incomes),
        "warnings": _new_warnings((trades, incomes), (trades_after, incomes_after)),
    }


def _filter(rows: list[dict], ticker, exchange, start_date, end_date, keyword) -> list[dict]:
    keyword = keyword.lower() if keyword else None
    return [row for row in rows
            if (not ticker or row["ticker"] == ticker.strip().upper())
            and (not exchange or row["exchange"] == exchange)
            and (not start_date or row["date"] >= start_date)
            and (not end_date or row["date"] <= end_date)
            and (not keyword or keyword in " ".join(map(str, row.values())).lower())]


def _page(rows: list[dict], name: str, limit: int, offset: int) -> dict:
    rows = rows[::-1]  # newest first
    page = rows[offset:offset + limit]
    result = {"total": len(rows), name: page}
    if offset + len(page) < len(rows):
        result["next_offset"] = offset + len(page)
    return result


# ── Trades ────────────────────────────────────────────────────────────────────

FilterDate = Annotated[str | None, Field(description="YYYY-MM-DD, inclusive.")]
Limit = Annotated[int, Field(ge=1, le=1000)]
Offset = Annotated[int, Field(ge=0)]


@tool(READ)
def list_trades(ticker: str | None = None, exchange: Exchange | None = None, type: TradeType | None = None,
                start_date: FilterDate = None, end_date: FilterDate = None,
                keyword: Annotated[str | None, Field(description="Text to find in any field.")] = None,
                limit: Limit = 200, offset: Offset = 0) -> dict:
    """List purchases, sales and splits, newest first, with the ids needed to edit or delete them."""
    rows = _filter(_trades(), ticker, exchange, start_date, end_date, keyword)
    return _page([row for row in rows if not type or row["type"] == type], "trades", limit, offset)


@tool(ADD)
def add_trade(date: Date = None, ticker: Ticker = None, exchange: ExchangeField = None, type: Type = None,
              quantity: Quantity = None, price: Price = None, fees: Fees = None,
              currency: CurrencyField = None, fx: Fx = None, note: Note = None,
              allow_duplicates: bool = False) -> dict:
    """Record one purchase, sale or split.

    Only call this once the user has given date, ticker, exchange, type, quantity, price and fees
    (an ADJUSTMENT needs no price or fees).
    If any is missing, ask for all missing ones in one message instead of guessing.
    """
    return _save([Trade(date=date, ticker=ticker, exchange=exchange, type=type, quantity=quantity, price=price,
                        fees=fees, currency=currency, fx=fx, note=note)], [], allow_duplicates)


@tool(CHANGE)
def update_trade(id: int, date: Date = None, ticker: Ticker = None, exchange: ExchangeField = None,
                 type: Type = None, quantity: Quantity = None, price: Price = None, fees: Fees = None,
                 currency: CurrencyField = None, fx: Fx = None, note: Note = None) -> dict:
    """Change a recorded trade. Pass only the fields to change; the others stay as they are.

    fx 0 goes back to the automatic rate. An empty note removes the note.
    """
    return _update([TradeChange(id=id, date=date, ticker=ticker, exchange=exchange, type=type, quantity=quantity,
                                price=price, fees=fees, currency=currency, fx=fx, note=note)], [])


# ── Incomes ───────────────────────────────────────────────────────────────────

@tool(READ)
def list_incomes(ticker: str | None = None, exchange: Exchange | None = None,
                 start_date: FilterDate = None, end_date: FilterDate = None,
                 keyword: Annotated[str | None, Field(description="Text to find in any field.")] = None,
                 limit: Limit = 200, offset: Offset = 0) -> dict:
    """List dividends, distributions and other income, newest first, with their ids."""
    return _page(_filter(_incomes(), ticker, exchange, start_date, end_date, keyword), "incomes", limit, offset)


@tool(ADD)
def add_income(date: Date = None, ticker: Ticker = None, amount: Amount = None, tax_credit: TaxCredit = None,
               fees: Fees = None,
               exchange: Annotated[Exchange | None, Field(
                   description="Only needed if the stock was traded on several exchanges.")] = None,
               fx: Fx = None, note: Note = None,
               reinvestment: Annotated[Reinvestment | None, Field(
                   description="Fill in if the dividend was reinvested in shares (DRP). Needs the date, "
                               "quantity, price and fees of the shares received.")] = None,
               allow_duplicates: bool = False) -> dict:
    """Record a dividend, distribution or other income, optionally with its reinvestment in shares.

    Only call this once the user has given date, ticker, amount, tax credit and fees, plus the
    reinvestment details if it was reinvested. If any is missing, ask for all missing ones in one
    message instead of guessing. The stock needs at least one recorded trade.
    """
    return _save([], [Income(date=date, ticker=ticker, amount=amount, tax_credit=tax_credit, fees=fees,
                             exchange=exchange, fx=fx, note=note, reinvestment=reinvestment)], allow_duplicates)


@tool(CHANGE)
def update_income(id: int, date: Date = None, ticker: Ticker = None, amount: Amount = None,
                  tax_credit: TaxCredit = None, fees: Fees = None, exchange: ExchangeField = None,
                  fx: Fx = None, note: Note = None) -> dict:
    """Change a recorded income. Pass only the fields to change; the others stay as they are.

    fx 0 goes back to the automatic rate. An empty note removes the note. The BUY trade of a
    reinvestment is a separate entry: change it with update_trade.
    """
    return _update([], [IncomeChange(id=id, date=date, ticker=ticker, amount=amount, tax_credit=tax_credit,
                                     fees=fees, exchange=exchange, fx=fx, note=note)])


# ── Several entries at once ───────────────────────────────────────────────────

@tool(ADD)
def add_transactions(trades: Annotated[list[Trade], Field(max_length=200)] = [],
                     incomes: Annotated[list[Income], Field(max_length=200)] = [],
                     allow_duplicates: bool = False) -> dict:
    """Record many trades and incomes at once, for example from a CSV file the user shared.

    Each row becomes its own entry. All rows are checked first; if any has a problem, nothing is
    recorded and every problem is listed, so ask the user about them together and send all rows
    again. Existing entries are kept. For larger files make several calls, oldest rows first.
    """
    if not trades and not incomes:
        raise ToolError("Nothing was recorded: no trades or incomes were given.")
    result = _save(trades, incomes, allow_duplicates)
    return {
        "trades_recorded": len(result["recorded_trades"]),
        "incomes_recorded": len(result["recorded_incomes"]),
        "trade_ids": [row["id"] for row in result["recorded_trades"]],
        "income_ids": [row["id"] for row in result["recorded_incomes"]],
        "warnings": result["warnings"],
    }


@tool(CHANGE)
def update_transactions(trades: Annotated[list[TradeChange], Field(max_length=200)] = [],
                        incomes: Annotated[list[IncomeChange], Field(max_length=200)] = []) -> dict:
    """Change many recorded trades and incomes at once.

    For each entry pass its id and only the fields to change; the others stay as they are. fx 0
    goes back to the automatic rate. An empty note removes the note. All changes are checked first;
    if any has a problem, nothing is changed and every problem is listed.
    """
    if not trades and not incomes:
        raise ToolError("Nothing was changed: no entries were given.")
    return _update(trades, incomes)


@tool(CHANGE)
def delete_transactions(trade_ids: Annotated[list[int], Field(max_length=1000)] = [],
                        income_ids: Annotated[list[int], Field(max_length=1000)] = []) -> dict:
    """Delete one or many trades and incomes, all or none.

    Can't be undone: show the user the entries and get their confirmation first. A reinvested
    dividend is two entries, the income and a BUY trade; ask whether to delete both.
    """
    if not trade_ids and not income_ids:
        raise ToolError("Nothing was deleted: no ids were given.")
    trades, incomes = _trades(), _incomes()
    for kind, rows, ids in (("trade", trades, trade_ids), ("income", incomes, income_ids)):
        unknown = sorted(set(ids) - {row["id"] for row in rows})
        if unknown:
            raise ToolError(f"Nothing was deleted: there is no {kind} with id {', '.join(map(str, unknown))}. "
                            f"Use list_{kind}s to find the current ids.")
    db.delete(trade_ids, income_ids)
    service.fetch_in_background()
    remaining = ([t for t in trades if t["id"] not in trade_ids], [i for i in incomes if i["id"] not in income_ids])
    return {
        "deleted_trades": [t for t in trades if t["id"] in trade_ids],
        "deleted_incomes": [i for i in incomes if i["id"] in income_ids],
        "warnings": _new_warnings((trades, incomes), remaining),
    }


# ── Export ────────────────────────────────────────────────────────────────────

@tool(READ)
def export_csv(kind: Literal["trades", "incomes"]) -> str:
    """All trades or incomes as CSV text, in the format that Sharefolio's "Upload CSV" button accepts."""
    rows = pd.DataFrame(_trades() if kind == "trades" else _incomes())
    if rows.empty:
        raise ToolError(f"There are no {kind} to export.")
    return rows.drop(columns=["id"]).to_csv(index=False)


# ── Holdings and performance ──────────────────────────────────────────────────

def _group_totals(group) -> dict:
    last = group.daily_performance_df.iloc[-1]
    contribution = float(last["commitment"])
    gains = float(last["realised_pnl"]) + float(last["unrealised_pnl"])
    earned = float(last["dividends"]) + float(last["tax_credit"])
    total = float(last["total_return"])
    return {
        "market_value": _number(last["market_value"]),
        "total_contribution": _number(contribution),
        "total_return": _number(total),
        "total_return_pct": _percent(service.safe_div(total, contribution)),
        "capital_gains": _number(gains),
        "capital_gains_pct": _percent(service.safe_div(gains, contribution)),
        "realised_gains": _number(last["realised_pnl"]),
        "unrealised_gains": _number(last["unrealised_pnl"]),
        "income_including_tax_credits": _number(earned),
        "income_pct": _percent(service.safe_div(earned, contribution)),
        "tax_credits": _number(last["tax_credit"]),
        "time_weighted_return_pct": _percent(last["twr"]),
    }


def _history(group_or_asset, frequency: str) -> list[dict]:
    performance = group_or_asset.cumulative_performance(freq=service.FREQ_MAP[frequency])
    return [{
        "period": row["period"],
        "end_value": _number(row["market_value"]),
        "return": _number(row["period_total_return"]),
        "return_pct": _percent(row["period_total_return_pct"]),
        "capital_gains": _number(row["period_total_pnl"]),
        "income": _number(row["period_total_dividends"]),
    } for _, row in performance.iterrows()]


def _asset_figures(portfolio, symbol: str, view: str) -> dict:
    summary = service.asset_summary(portfolio.assets_base_currency[symbol],
                                    portfolio.assets_original_currency[symbol])
    asset = (portfolio.assets_base_currency if view == "base" else portfolio.assets_original_currency)[symbol]

    def field(name: str):
        return getattr(summary, f"{name}_{view}_currency")

    return {
        "ticker": summary.ticker,
        "exchange": summary.exchange,
        "name": summary.name,
        "shares": _number(summary.current_holdings, 6),
        "price": _number(summary.current_share_price),
        "price_currency": summary.currency,
        "currency": portfolio.base_currency if view == "base" else summary.currency,
        "market_value": _number(field("current_value")),
        "cost_basis": _number(field("cost_basis")),
        "total_return": _number(field("total_return_dollar")),
        "total_return_pct": _percent(field("total_return_pct")),
        "capital_gains": _number(field("total_capital_gains_dollar")),
        "realised_gains": _number(asset.total_realised_pnl),
        "unrealised_gains": _number(asset.current_unrealised_pnl),
        "income_including_tax_credits": _number(field("total_income_dollar")),
    }


@tool(READ)
def get_portfolio_performance(currency: View = "base", frequency: Frequency = "annual") -> dict:
    """Value, return, capital gains and income of the whole portfolio, with a history per period.

    Percentages are relative to total_contribution, the user's own money put in so far, except
    time_weighted_return_pct and the return_pct of each period, which are time-weighted. The last
    period, "to date", is not complete yet.
    """
    portfolio = _portfolio()
    if currency == "base":
        groups = {"total": (portfolio.base_currency, portfolio.total_group_base_currency)}
    else:
        groups = {exchange: (EXCHANGE_CURRENCY_MAP[exchange], group)
                  for exchange, group in sorted(portfolio.group_by_exchanges.items())}
    return {
        "prices_as_of": _prices_as_of(),
        "first_trade": portfolio.inception_date.strftime("%Y-%m-%d"),
        **{name: {"currency": ccy, **_group_totals(group), "history": _history(group, frequency)}
           for name, (ccy, group) in groups.items()},
    }


@tool(READ)
def get_holdings(currency: View = "base", include_sold: Annotated[bool, Field(
        description="Also list stocks that were sold completely.")] = False) -> dict:
    """Every stock held: shares, price, value, weight, cost, return and income."""
    portfolio = _portfolio()
    holdings = [_asset_figures(portfolio, symbol, currency) for symbol in portfolio.assets_base_currency]
    if not include_sold:
        holdings = [holding for holding in holdings if holding["shares"]]
    totals: dict[str, float] = {}
    for holding in holdings:
        totals[holding["currency"]] = totals.get(holding["currency"], 0.0) + (holding["market_value"] or 0.0)
    for holding in holdings:
        holding["weight_pct"] = _percent(service.safe_div(holding["market_value"] or 0.0,
                                                          totals[holding["currency"]]))
    holdings.sort(key=lambda holding: (holding["currency"], -(holding["market_value"] or 0.0)))
    return {
        "prices_as_of": _prices_as_of(),
        "total_market_value": {ccy: _number(total) for ccy, total in totals.items()},
        "holdings": holdings,
    }


@tool(READ)
def get_holding(ticker: str, exchange: Exchange | None = None, currency: View = "base",
                frequency: Frequency = "annual") -> dict:
    """One stock in detail: figures, history per period, and all its trades and incomes."""
    portfolio = _portfolio()
    ticker = ticker.strip().upper()
    symbols = [symbol for symbol, asset in portfolio.assets_base_currency.items()
               if asset.ticker == ticker and exchange in (None, asset.exchange)]
    if not symbols:
        known = sorted({asset.ticker for asset in portfolio.assets_base_currency.values()})
        raise ToolError(f"There are no trades for {ticker}. Recorded tickers: {', '.join(known)}.")
    if len(symbols) > 1:
        raise ToolError(f"{ticker} is held on several exchanges ({', '.join(symbols)}); pass the exchange.")
    symbol = symbols[0]
    figures = _asset_figures(portfolio, symbol, currency)
    asset = (portfolio.assets_base_currency if currency == "base" else portfolio.assets_original_currency)[symbol]
    return {
        "prices_as_of": _prices_as_of(),
        **figures,
        "history": _history(asset, frequency),
        "trades": _filter(_trades(), ticker, figures["exchange"], None, None, None),
        "incomes": _filter(_incomes(), ticker, figures["exchange"], None, None, None),
    }


# ── Tax ───────────────────────────────────────────────────────────────────────

@tool(READ)
def get_tax_report(start_date: Annotated[str | None, Field(description="YYYY-MM-DD, inclusive.")] = None,
                   end_date: Annotated[str | None, Field(description="YYYY-MM-DD, inclusive.")] = None,
                   currency: View = "base") -> dict:
    """Capital gains and income for a period, such as a tax year.

    Without dates: the current tax year to date (from 1 July if the base currency is AUD, otherwise
    from 1 January). Sales are matched to purchases first in, first out. Gains per parcel are
    before fees; fees are deducted once per stock. Discounts, such as Australia's for shares held
    over 12 months, are not applied: held_days shows which parcels may qualify.
    """
    default_start, default_end = service.default_tax_period()
    try:
        start = pd.to_datetime(start_date or default_start, format="%Y-%m-%d")
        end = pd.to_datetime(end_date or default_end, format="%Y-%m-%d")
    except ValueError:
        raise ToolError("Dates must be written as YYYY-MM-DD.") from None
    if start > end:
        raise ToolError("The start date must not be after the end date.")
    try:
        if currency == "base" and db.has_trades():
            service.up_to_date_portfolio()  # makes sure the FX rates are there
        gains, incomes = service.tax_report(start, end, currency == "base")
    except service.PricesNotReady:
        raise ToolError("FX rates could not be downloaded. Try again later, or use currency='asset'.") from None

    def day(date) -> str:
        return date.strftime("%Y-%m-%d")

    return {
        "start_date": day(start),
        "end_date": day(end),
        "totals": [{key: _number(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
                    for key, value in total.items() if not key.startswith("has_")}
                   for total in totals_by_currency(gains, incomes)],
        "capital_gains": [{
            "ticker": stock.ticker, "exchange": stock.exchange, "currency": stock.currency,
            "gain_before_fees": _number(stock.gain), "fees": _number(stock.fees),
            "gain_after_fees": _number(stock.net),
            "sales": [{
                "date": day(sale.date), "quantity": _number(sale.quantity, 6), "price": _number(sale.price, 4),
                **({"quantity_without_purchase": _number(sale.unmatched_quantity, 6)}
                   if sale.unmatched_quantity else {}),
                "parcels": [{
                    "purchase_date": day(parcel.purchase_date), "held_days": (sale.date - parcel.purchase_date).days,
                    "quantity": _number(parcel.quantity, 6), "cost": _number(parcel.cost),
                    "proceeds": _number(parcel.proceeds), "gain": _number(parcel.gain),
                } for parcel in sale.parcels],
            } for sale in stock.sales],
        } for stock in gains],
        "income": [{
            "ticker": stock.ticker, "exchange": stock.exchange, "currency": stock.currency,
            "amount": _number(stock.amount), "tax_credit": _number(stock.tax_credit),
            "fees": _number(stock.fees), "payments": len(stock.entries),
        } for stock in incomes],
    }


# ── Settings and help ─────────────────────────────────────────────────────────

@tool(READ)
def get_settings() -> dict:
    """Base currency, language, light or dark theme, data folder, number of records and the age of the prices."""
    return {
        "base_currency": settings.base_currency(),
        "available_currencies": SUPPORTED_CURRENCIES,
        "language": settings.language(),
        "available_languages": i18n.LANGUAGE_NAMES,
        "theme": settings.theme(),
        "data_folder": str(APP_DATA_DIR),
        "trades": len(_trades()),
        "incomes": len(_incomes()),
        "prices_as_of": _prices_as_of() if price_cache.is_ready() else None,
    }


@tool(ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
def update_settings(base_currency: Currency | None = None,
                    language: Annotated[Literal["en", "zh_Hant"] | None, Field(
                        description="Language of the Sharefolio app.")] = None,
                    theme: Annotated[Literal["light", "dark"] | None, Field(
                        description="Colours of the Sharefolio app.")] = None) -> dict:
    """Change the base currency, the app's language or its theme, if the user asks for it.

    Entered FX rates are converted to a new base currency and restored when switching back.
    """
    if base_currency and base_currency != settings.base_currency():
        try:
            settings.set_base_currency(base_currency)
        except LookupError:
            raise ToolError("Nothing was changed: the FX rates are still being downloaded. "
                            "Call refresh_prices, then try again.") from None
    if language:
        settings.set_language(language)
    if theme:
        settings.set_theme(theme)
    return {"base_currency": settings.base_currency(), "language": settings.language(), "theme": settings.theme()}


@tool(ToolAnnotations(read_only_hint=True, open_world_hint=True))
def refresh_prices() -> dict:
    """Download the latest prices and FX rates. Other tools do this themselves when needed."""
    before = price_cache.last_updated()
    if db.has_trades():
        service.up_to_date_portfolio(max_age=0)
    if price_cache.last_updated() == before:
        raise ToolError("No new prices were downloaded. There may be no trades yet or no internet connection.")
    return {"prices_as_of": _prices_as_of()}


@tool(READ)
def get_help() -> str:
    """Sharefolio's help page: supported exchanges, how entries work and how figures are calculated."""
    language = settings.language()
    answers, number = [], 1
    while (question := i18n.t(f"faq.q{number}", language)) != f"faq.q{number}":
        answers.append(f"{question}\n{i18n.t(f'faq.a{number}', language)}")
        number += 1
    text = html.unescape(re.sub(r"<[^>]+>", " ", "\n\n".join(answers)))
    return re.sub(r"[ \t]+", " ", text)


def main() -> None:
    server.run("stdio")
    sys.stdout.flush()
    os._exit(0)  # don't wait for a download that is still running
