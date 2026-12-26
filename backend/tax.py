"""Capital gains and income in a date range, grouped by stock, for the Tax Tool page.

Sales are matched to purchases first in, first out, over the full trade history. An
ADJUSTMENT at price 0 (split or consolidation) spreads the cost over the new share
count.

Gains are the plain difference between sale and purchase price. Fees are never split
over individual rows: they are totalled per stock and deducted from its result. The
whole fee of a purchase counts once, with the first sale that uses shares from it.
"""

from dataclasses import dataclass, field

import pandas as pd

_EPSILON = 1e-9


@dataclass
class _Lot:
    date: pd.Timestamp
    quantity: float
    price: float
    note: str
    unclaimed_fee: float
    split_adjusted: bool = False


@dataclass
class Parcel:
    """Part of a sale that came from a single purchase."""
    purchase_date: pd.Timestamp
    quantity: float
    purchase_price: float
    cost: float
    proceeds: float
    note: str
    split_adjusted: bool

    @property
    def gain(self) -> float:
        return self.proceeds - self.cost


@dataclass
class Sale:
    date: pd.Timestamp
    quantity: float
    price: float
    fee: float
    note: str
    parcels: list[Parcel] = field(default_factory=list)
    purchase_fees: float = 0.0
    unmatched_quantity: float = 0.0  # sold without a recorded purchase; no gain is computed for it

    @property
    def proceeds(self) -> float:
        return self.quantity * self.price


@dataclass
class StockGains:
    ticker: str
    exchange: str
    currency: str
    sales: list[Sale]

    @property
    def parcels(self) -> list[Parcel]:
        return [parcel for sale in self.sales for parcel in sale.parcels]

    @property
    def proceeds(self) -> float:
        return sum(parcel.proceeds for parcel in self.parcels)

    @property
    def cost(self) -> float:
        return sum(parcel.cost for parcel in self.parcels)

    @property
    def gain(self) -> float:
        """Before fees."""
        return self.proceeds - self.cost

    @property
    def purchase_fees(self) -> float:
        return sum(sale.purchase_fees for sale in self.sales)

    @property
    def sale_fees(self) -> float:
        # A sale without any known purchase is left out of the result, and so is its fee
        return sum(sale.fee for sale in self.sales if sale.parcels)

    @property
    def fees(self) -> float:
        return self.purchase_fees + self.sale_fees

    @property
    def net(self) -> float:
        return self.gain - self.fees

    @property
    def has_unmatched(self) -> bool:
        return any(sale.unmatched_quantity for sale in self.sales)


@dataclass
class IncomeEntry:
    date: pd.Timestamp
    amount: float
    tax_credit: float
    fee: float
    note: str


@dataclass
class StockIncome:
    ticker: str
    exchange: str
    currency: str
    entries: list[IncomeEntry]

    @property
    def amount(self) -> float:
        """Before fees, without tax credits."""
        return sum(entry.amount for entry in self.entries)

    @property
    def tax_credit(self) -> float:
        return sum(entry.tax_credit for entry in self.entries)

    @property
    def fees(self) -> float:
        return sum(entry.fee for entry in self.entries)

    @property
    def net(self) -> float:
        return self.amount - self.fees


def _match_sales(trades: pd.DataFrame) -> list[Sale]:
    """Match every sale of one stock to its purchases. Trades must be in date order."""
    lots: list[_Lot] = []
    oversold = 0.0  # shares sold before they were bought; later purchases cover these first
    sales: list[Sale] = []

    for date, trade_type, quantity, price, fee, note in trades[
        ["type", "quantity", "price", "fees", "note"]
    ].itertuples(index=True, name=None):
        change = -quantity if trade_type == "SELL" else quantity
        if change == 0:
            continue

        if trade_type == "ADJUSTMENT" and price == 0 and fee == 0:
            held = sum(lot.quantity for lot in lots)
            if held > _EPSILON and held + change > _EPSILON:
                ratio = (held + change) / held
                for lot in lots:
                    lot.quantity *= ratio
                    lot.price /= ratio
                    lot.split_adjusted = True
                continue

        if change > 0:
            covered = min(oversold, change)
            oversold -= covered
            if change - covered > _EPSILON:
                lots.append(_Lot(date, change - covered, price, note, fee))
            continue

        sale = Sale(date, -change, price, fee, note)
        remaining = -change
        while remaining > _EPSILON and lots:
            lot = lots[0]
            matched = min(remaining, lot.quantity)
            sale.parcels.append(Parcel(
                purchase_date=lot.date,
                quantity=matched,
                purchase_price=lot.price,
                cost=matched * lot.price,
                proceeds=matched * price,
                note=lot.note,
                split_adjusted=lot.split_adjusted,
            ))
            sale.purchase_fees += lot.unclaimed_fee
            lot.unclaimed_fee = 0.0
            remaining -= matched
            lot.quantity -= matched
            if lot.quantity <= _EPSILON:
                lots.pop(0)
        if remaining > _EPSILON:
            sale.unmatched_quantity = remaining
            oversold += remaining
        sales.append(sale)

    return sales


def _by_date(df: pd.DataFrame) -> pd.DataFrame:
    return df.set_axis(pd.DatetimeIndex(df.index).normalize()).sort_index(kind="stable")


def capital_gains(trades: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
                  currency: str | None = None) -> list[StockGains]:
    """Sales from start to end (both inclusive), grouped by stock.

    trades: indexed by date. currency: what the amounts are in, or None if each
    stock is in its own currency.
    """
    stocks = []
    for (ticker, exchange), stock_trades in _by_date(trades).groupby(["ticker", "exchange"]):
        # Match the full history first: earlier sales use up the oldest purchases
        sales = [sale for sale in _match_sales(stock_trades) if start <= sale.date <= end]
        if sales:
            stocks.append(StockGains(ticker, exchange, currency or stock_trades["currency"].iloc[0], sales))
    return stocks


def income(incomes: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp,
           currency: str | None = None) -> list[StockIncome]:
    """Dividends and other income from start to end (both inclusive), grouped by stock."""
    incomes = _by_date(incomes)
    incomes = incomes[(incomes.index >= start) & (incomes.index <= end)]
    stocks = []
    for (ticker, exchange), rows in incomes.groupby(["ticker", "exchange"]):
        entries = [IncomeEntry(*row) for row in rows[
            ["amount", "tax_credit", "fees", "note"]].itertuples(index=True, name=None)]
        stocks.append(StockIncome(ticker, exchange, currency or rows["currency"].iloc[0], entries))
    return stocks


def totals_by_currency(gains: list[StockGains], incomes: list[StockIncome]) -> list[dict]:
    """Overall result. Amounts in different currencies can't be added, so one entry each."""
    totals = []
    for currency in sorted({stock.currency for stock in [*gains, *incomes]}):
        sold = [stock for stock in gains if stock.currency == currency]
        paid = [stock for stock in incomes if stock.currency == currency]
        parcel_gains = [parcel.gain for stock in sold for parcel in stock.parcels]
        total = {
            "currency": currency,
            "has_sales": bool(sold),
            "has_income": bool(paid),
            "cost": sum(stock.cost for stock in sold),
            "proceeds": sum(stock.proceeds for stock in sold),
            "gains": sum(gain for gain in parcel_gains if gain > 0),
            "losses": sum(gain for gain in parcel_gains if gain < 0),
            "trade_fees": sum(stock.fees for stock in sold),
            "capital_gain": sum(stock.net for stock in sold),
            "income_amount": sum(stock.amount for stock in paid),
            "income_fees": sum(stock.fees for stock in paid),
            "income": sum(stock.net for stock in paid),
            "tax_credit": sum(stock.tax_credit for stock in paid),
        }
        total["total"] = total["capital_gain"] + total["income"] + total["tax_credit"]
        totals.append(total)
    return totals
