from asset import Asset
import json
import os
import pandas as pd
import yfinance as yf
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock, get_ident
from configs import SUPPORTED_FX_PAIRS
from paths import APP_DATA_DIR
from portfolio_group import PortfolioGroup
from price_cache import download_prices


def convert_to_base_currency(df: pd.DataFrame, money_columns: list[str],
                             historical_fx: pd.DataFrame, base_currency: str) -> pd.DataFrame:
    """Return df (indexed by date) with money_columns converted to base_currency.

    fx convention: how many asset-currency units per 1 base-currency unit (e.g.
    AUDUSD for USD assets). The row's own 'fx' is used if provided, otherwise the
    historical rate of that date, or the previous available one.
    """
    all_dates = historical_fx.index.union(df.index.unique())
    daily_fx = historical_fx.reindex(all_dates).ffill().bfill()
    converted = df.merge(daily_fx, left_index=True, right_index=True, how="left")
    if converted.empty:
        return converted

    converted["fx"] = pd.to_numeric(converted["fx"])
    converted[money_columns] = converted[money_columns].astype(float)
    for currency in converted["currency"].unique():
        rows = converted["currency"] == currency
        if currency == base_currency:
            converted.loc[rows, "fx"] = 1.0
            continue
        rates = converted.loc[rows, "fx"].where(converted.loc[rows, "fx"] > 0)
        fx_pair = f"{base_currency}{currency}=X"
        if fx_pair in converted.columns:
            rates = rates.fillna(converted.loc[rows, fx_pair])
        if rates.isna().any():
            raise ValueError(f"No FX rate for {fx_pair}: neither 'fx' column nor historical data available")
        converted.loc[rows, "fx"] = rates
        converted.loc[rows, money_columns] = converted.loc[rows, money_columns].div(rates, axis=0)
    return converted


class Portfolio:
    def __init__(
        self,
        trades: pd.DataFrame,
        dividends: pd.DataFrame,
        base_currency: str,
        historical_prices: pd.DataFrame | None = None,
        historical_fx: pd.DataFrame | None = None,
    ):
        self.trades: pd.DataFrame = trades
        self.dividends: pd.DataFrame = dividends
        self.assets_base_currency: dict[str, Asset] = {}
        self.assets_original_currency: dict[str, Asset] = {}
        self.inception_date: pd.Timestamp = self.trades.index.min()
        self.base_currency: str = base_currency

        self.historical_prices: pd.DataFrame = pd.DataFrame()
        self.historical_fx: pd.DataFrame = pd.DataFrame()

        self.trades_base: pd.DataFrame = pd.DataFrame()
        self.dividends_base: pd.DataFrame = pd.DataFrame()

        self.asset_names: dict[str: str] = dict()
        self.asset_names_file: Path = APP_DATA_DIR / "asset_names.json"
        self._saved_asset_names: dict[str, str] = {}
        self.asset_names_lock = Lock()
        self.total_group_base_currency: PortfolioGroup = None
        self.group_by_exchanges: dict[str, PortfolioGroup] = {}

        self.load_asset_names_cache()

        if historical_prices is not None and historical_fx is not None:
            self.historical_prices = historical_prices
            self.historical_fx = historical_fx
        else:
            self.fetch_historical_price_data()
        self.historical_prices = self.historical_prices.ffill()
        # Days before the first known rate have no previous one, so use the earliest.
        self.historical_fx = self.historical_fx.ffill().bfill()
        self.convert_trades_dividends_to_base_currency()
        self.load_assets_base_currency()
        self.load_assets_original_currency()
        self.group_assets()

    def load_asset_names_cache(self):
        try:
            with self.asset_names_file.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, ValueError):
            return  # missing or unreadable: names are looked up again

        if isinstance(data, dict):
            self.asset_names = {str(k): str(v) for k, v in data.items()}
        self._saved_asset_names = dict(self.asset_names)

    def save_asset_names_cache(self):
        if self.asset_names == self._saved_asset_names:
            return
        # Another thread may be reading the file, so swap in a finished copy
        temp_file = self.asset_names_file.with_suffix(f".{get_ident()}.tmp")
        try:
            self.asset_names_file.parent.mkdir(parents=True, exist_ok=True)
            with temp_file.open("w", encoding="utf-8") as file:
                json.dump(self.asset_names, file, ensure_ascii=True, indent=2, sort_keys=True)
            os.replace(temp_file, self.asset_names_file)
            self._saved_asset_names = dict(self.asset_names)
        except OSError:
            temp_file.unlink(missing_ok=True)  # only a cache; saved again next time


    def fetch_historical_price_data(self):
        all_symbols = sorted(set(self.trades["ticker"] + "." + self.trades["exchange"])) 
        yf_symbols = [s.replace(".US", "") for s in all_symbols] 
        historical_prices, _ = download_prices(yf_symbols, self.inception_date) 

        # if the start date of historical prices is after the inception date,
        if historical_prices.index.min() > self.inception_date:
            historical_prices = historical_prices.reindex(
                pd.date_range(start=self.inception_date, 
                              end=historical_prices.index.max(), 
                              freq='D'),
            )
        
        # fill the historical prices date to every day from inception date to today
        historical_prices = historical_prices.reindex(
            pd.date_range(start=self.inception_date, 
                          end=pd.Timestamp.today(), 
                          freq='D'),
            method='ffill'
        )
        historical_prices.ffill(inplace=True)

        historical_fx = yf.download(SUPPORTED_FX_PAIRS,
                                    start=self.inception_date,
                                    multi_level_index=False,
                                    auto_adjust=False,
                                    rounding=True)["Close"]

        historical_fx = historical_fx.reindex(
            pd.date_range(start=self.inception_date, 
                          end=pd.Timestamp.today(), 
                          freq='D'),
            method='ffill'
        )
        historical_fx.ffill(inplace=True)

        self.historical_prices = historical_prices
        self.historical_fx = historical_fx


    def _prices_for(self, yf_symbol: str) -> pd.Series:
        """Daily prices for a symbol; all NaN if none have been downloaded yet."""
        if yf_symbol in self.historical_prices.columns:
            return self.historical_prices[yf_symbol]
        return pd.Series(float("nan"), index=self.historical_prices.index, name=yf_symbol)

    def convert_trades_dividends_to_base_currency(self) -> None:
        self.trades_base = convert_to_base_currency(
            self.trades, ["price", "fees"], self.historical_fx, self.base_currency)
        self.dividends_base = convert_to_base_currency(
            self.dividends, ["amount", "tax_credit", "fees"], self.historical_fx, self.base_currency)

        # propagate filled-in FX rates back to the raw DataFrames
        self.trades["fx"] = self.trades_base["fx"].values
        if not self.dividends.empty:
            self.dividends["fx"] = self.dividends_base["fx"].values


    def load_assets_original_currency(self): 
        all_symbols = sorted(set(self.trades["ticker"] + "." + self.trades["exchange"])) 
        yf_symbols = [s.replace(".US", "") for s in all_symbols] 
        symbol_pairs = list(zip(all_symbols, yf_symbols)) 
        def build_asset(full_symbol: str, yf_symbol: str):
            ticker, exchange = full_symbol.split(".")
            asset_trades = self.trades[(self.trades["ticker"] + "." + self.trades["exchange"]) == full_symbol]
            asset_dividends = self.dividends[(self.dividends["ticker"] + "." + self.dividends["exchange"]) == full_symbol]
            asset_historical_prices = self._prices_for(yf_symbol)

            with self.asset_names_lock:
                cached_name = self.asset_names.get(yf_symbol)

            if cached_name is not None:
                asset_name = cached_name
            else:
                lookup_info = yf.Lookup(yf_symbol).get_all(1).to_dict()
                asset_name = lookup_info.get('shortName', {}).get(yf_symbol, yf_symbol)
                with self.asset_names_lock:
                    self.asset_names[yf_symbol] = asset_name

            return full_symbol, Asset(ticker=ticker,
                                      exchange=exchange,
                                      name=asset_name,
                                      currency=asset_trades["currency"].iloc[0],
                                      trades=asset_trades,
                                      dividends=asset_dividends,
                                      historical_prices=asset_historical_prices,
                                      historical_fx=self.historical_fx)

        max_workers = os.cpu_count() - 1
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(build_asset, full_symbol, yf_symbol) for full_symbol, yf_symbol in symbol_pairs]
            for future in tqdm(as_completed(futures), desc="Loading assets (original currency)", total=len(futures)):
                full_symbol, asset = future.result()
                self.assets_original_currency[full_symbol] = asset

        self.save_asset_names_cache()


    def load_assets_base_currency(self): 
        trades_base: pd.DataFrame = self.trades_base.copy()
        dividends_base: pd.DataFrame = self.dividends_base.copy()

        all_symbols = sorted(set(trades_base["ticker"] + "." + trades_base["exchange"])) 
        yf_symbols = [s.replace(".US", "") for s in all_symbols] 
        symbol_pairs = list(zip(all_symbols, yf_symbols)) 
        def build_asset(full_symbol: str, yf_symbol: str):
            ticker, exchange = full_symbol.split(".")
            asset_trades = trades_base[(trades_base["ticker"] + "." + trades_base["exchange"]) == full_symbol]
            asset_dividends = dividends_base[(dividends_base["ticker"] + "." + dividends_base["exchange"]) == full_symbol]
            currency = asset_trades["currency"].iloc[0]

            asset_historical_prices = self._prices_for(yf_symbol)
            if currency != self.base_currency:
                fx_pair = f"{self.base_currency}{currency}=X"
                filtered_fx_df = asset_historical_prices.to_frame(name="close").merge(
                    self.historical_fx[[fx_pair]],
                    left_index=True,
                    right_index=True,
                    how='left',
                )
                # forward-fill any NaN FX rates (e.g. weekends / early dates with no data)
                filtered_fx_df[fx_pair] = filtered_fx_df[fx_pair].ffill().bfill()
                asset_historical_prices = pd.Series(
                    filtered_fx_df["close"] / filtered_fx_df[fx_pair],
                    index=filtered_fx_df.index,
                )
            
            with self.asset_names_lock:
                cached_name = self.asset_names.get(yf_symbol)

            if cached_name is not None:
                asset_name = cached_name
            else:
                lookup_info = yf.Lookup(yf_symbol).get_all(1).to_dict()
                asset_name = lookup_info.get('shortName', {}).get(yf_symbol, yf_symbol)
                with self.asset_names_lock:
                    self.asset_names[yf_symbol] = asset_name

            return full_symbol, Asset(ticker=ticker,
                                      exchange=exchange,
                                      name=asset_name,
                                      currency=currency,
                                      trades=asset_trades,
                                      dividends=asset_dividends,
                                      historical_prices=asset_historical_prices,
                                      historical_fx=self.historical_fx)

        max_workers = os.cpu_count() - 1
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(build_asset, full_symbol, yf_symbol)
                       for full_symbol, yf_symbol in symbol_pairs]
            for future in tqdm(as_completed(futures), 
                               desc="Loading assets (base currency)", 
                               total=len(futures)):
                full_symbol, asset = future.result()
                self.assets_base_currency[full_symbol] = asset
        self.save_asset_names_cache()


    def group_assets(self):
        self.total_group_base_currency = PortfolioGroup(group_name="Total", 
                                                        trades=self.trades_base,
                                                        dividends=self.dividends_base,
                                                        assets=self.assets_base_currency)
        all_exchanges = self.trades["exchange"].unique()
        for exchange in all_exchanges:
            exchange_trades = self.trades[self.trades["exchange"] == exchange]
            exchange_dividends = self.dividends[self.dividends["exchange"] == exchange]
            exchange_assets = {ticker: asset
                               for ticker, asset
                               in self.assets_original_currency.items()
                               if asset.exchange == exchange}
            self.group_by_exchanges[exchange] = PortfolioGroup(group_name=exchange, 
                                                               trades=exchange_trades, 
                                                               dividends=exchange_dividends, 
                                                               assets=exchange_assets)

    # def cumulative_performance(self, freq: str = "M") -> pd.DataFrame:
    #     return self.total_group_base_currency.cumulative_performance(freq=freq)

    # def open_position_performance(self, freq: str = "M") -> pd.DataFrame:
    #     return self.total_group_base_currency.open_position_performance(freq=freq)

    # def cumulative_performance_by_exchange(self, freq: str = "M") -> dict[str, pd.DataFrame]:
    #     return {
    #         exchange: group.cumulative_performance(freq=freq)
    #         for exchange, group in self.group_by_exchanges.items()
    #     }

    # def open_position_performance_by_exchange(self, freq: str = "M") -> dict[str, pd.DataFrame]:
    #     return {
    #         exchange: group.open_position_performance(freq=freq)
    #         for exchange, group in self.group_by_exchanges.items()
    #     }