"""SQLite-backed storage for trades and incomes.

Replaces the previous trades.csv / incomes.csv flat files.
On first run, automatically imports existing CSV files if found in APP_DATA_DIR.
"""

import sqlite3
from collections.abc import Callable

import pandas as pd

from paths import APP_DATA_DIR

DB_FILE = APP_DATA_DIR / "sharefolio.db"
_initialized = False

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    date     TEXT    NOT NULL,
    ticker   TEXT    NOT NULL,
    exchange TEXT    NOT NULL,
    currency TEXT    NOT NULL,
    fx       REAL,
    type     TEXT    NOT NULL,
    quantity REAL    NOT NULL,
    price    REAL    NOT NULL,
    fees     REAL    NOT NULL,
    note     TEXT    NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS incomes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    date       TEXT    NOT NULL,
    ticker     TEXT    NOT NULL,
    exchange   TEXT    NOT NULL,
    currency   TEXT    NOT NULL,
    fx         REAL,
    amount     REAL    NOT NULL,
    tax_credit REAL    NOT NULL,
    fees       REAL    NOT NULL,
    note       TEXT    NOT NULL DEFAULT ''
);
"""

_TRADES_COLS = ["date", "ticker", "exchange", "currency", "fx", "type", "quantity", "price", "fees", "note"]
_INCOMES_COLS = ["date", "ticker", "exchange", "currency", "fx", "amount", "tax_credit", "fees", "note"]
# Set while a row's fx has been converted to another base currency: the fx as entered
# (NULL if it was blank) and the base currency it was entered for. See rebase_fx().
_FX_ORIGIN_COLS = ["fx_original", "fx_original_base"]
_TEXT_COLS = {"date", "ticker", "exchange", "currency", "type", "note"}


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    """Prepare a DataFrame for SQLite insertion.

    - Fills NaN in text columns with '' (satisfies NOT NULL TEXT constraints)
    - Converts NaN in numeric columns to None (stored as SQL NULL)
    """
    df = df.copy()
    for col in df.columns:
        if col in _TEXT_COLS:
            df[col] = df[col].fillna("")
        else:
            df[col] = df[col].where(df[col].notna(), other=None)
    return df


def _open() -> sqlite3.Connection:
    con = sqlite3.connect(DB_FILE)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db() -> None:
    """Create tables (idempotent) and migrate from CSV if the tables are empty."""
    global _initialized
    if _initialized:
        return
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    con = _open()
    con.executescript(_SCHEMA)
    for table in ("trades", "incomes"):
        existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for column, sql_type in zip(_FX_ORIGIN_COLS, ("REAL", "TEXT")):
            if column not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
    con.commit()
    con.close()
    _migrate_from_csv()
    _initialized = True


def _migrate_from_csv() -> None:
    """One-time import of existing CSV files into the SQLite tables."""
    trades_csv = APP_DATA_DIR / "trades.csv"
    incomes_csv = APP_DATA_DIR / "incomes.csv"
    con = _open()
    try:
        if trades_csv.exists() and con.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0:
            df = pd.read_csv(trades_csv)
            df["note"] = df["note"].fillna("")
            df[_TRADES_COLS].to_sql("trades", con, if_exists="append", index=False)

        if incomes_csv.exists() and con.execute("SELECT COUNT(*) FROM incomes").fetchone()[0] == 0:
            df = pd.read_csv(incomes_csv)
            df["note"] = df["note"].fillna("")
            if "tax_credit" not in df.columns and "imputation" in df.columns:
                df = df.rename(columns={"imputation": "tax_credit"})
            df[_INCOMES_COLS].to_sql("incomes", con, if_exists="append", index=False)
        con.commit()
    finally:
        con.close()


def has_trades() -> bool:
    """Return True if the trades table is non-empty. Safe to call before init_db()."""
    try:
        con = _open()
        try:
            return con.execute("SELECT COUNT(*) FROM trades").fetchone()[0] > 0
        finally:
            con.close()
    except Exception:
        return False


def read_trades() -> pd.DataFrame:
    """Return all trades ordered by date. Includes the 'id' column."""
    init_db()
    con = _open()
    try:
        df = pd.read_sql("SELECT * FROM trades ORDER BY date", con)
    finally:
        con.close()
    if df.empty:
        return pd.DataFrame(columns=["id"] + _TRADES_COLS + _FX_ORIGIN_COLS)
    df["note"] = df["note"].fillna("")
    df["fx"] = df["fx"].where(df["fx"].notna(), None)
    return df


def _replace_all(table: str, columns: list[str], df: pd.DataFrame) -> None:
    init_db()
    cols = [c for c in columns + _FX_ORIGIN_COLS if c in df.columns]
    rows = [tuple(row) for row in _clean(df[cols]).itertuples(index=False, name=None)]
    placeholders = ", ".join("?" * len(cols))
    col_list = ", ".join(cols)
    con = _open()
    try:
        con.execute("BEGIN EXCLUSIVE")
        con.execute(f"DELETE FROM {table}")
        con.executemany(f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})", rows)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def write_trades(df: pd.DataFrame) -> None:
    """Replace all trades atomically (DELETE + INSERT in one transaction). For CSV import only."""
    _replace_all("trades", _TRADES_COLS, df)


def read_incomes() -> pd.DataFrame:
    """Return all incomes ordered by date. Includes the 'id' column."""
    init_db()
    con = _open()
    try:
        df = pd.read_sql("SELECT * FROM incomes ORDER BY date", con)
    finally:
        con.close()
    if df.empty:
        return pd.DataFrame(columns=["id"] + _INCOMES_COLS + _FX_ORIGIN_COLS)
    df["note"] = df["note"].fillna("")
    df["fx"] = df["fx"].where(df["fx"].notna(), None)
    return df


def write_incomes(df: pd.DataFrame) -> None:
    """Replace all incomes atomically (DELETE + INSERT in one transaction). For CSV import only."""
    _replace_all("incomes", _INCOMES_COLS, df)


# Single edits touch only their own rows. The app and the MCP server may write at the
# same time, so rewriting a whole table could undo what the other one just saved. It
# also keeps ids stable, which Claude relies on to edit a row it listed earlier.

def insert(trades: list[dict], incomes: list[dict]) -> tuple[list[int], list[int]]:
    """Add rows, all or none. Returns the ids of the new trades and incomes."""
    init_db()
    con = _open()
    try:
        con.execute("BEGIN IMMEDIATE")
        ids = []
        for table, columns, rows in (("trades", _TRADES_COLS, trades), ("incomes", _INCOMES_COLS, incomes)):
            sql = (f"INSERT INTO {table} ({', '.join(columns)}) "
                   f"VALUES ({', '.join('?' * len(columns))})")
            ids.append([con.execute(sql, [row[c] for c in columns]).lastrowid for row in rows])
        con.commit()
        return ids[0], ids[1]
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def update(trades: dict[int, dict], incomes: dict[int, dict]) -> None:
    """Overwrite rows, given by id, all or none. Raises LookupError if one does not exist.

    If the date, currency or fx changed, the fx now counts as entered for the current
    base currency, so the rate remembered from an earlier one is dropped.
    """
    init_db()
    con = _open()
    try:
        con.execute("BEGIN IMMEDIATE")
        for table, columns, rows in (("trades", _TRADES_COLS, trades), ("incomes", _INCOMES_COLS, incomes)):
            for row_id, row in rows.items():
                old = con.execute(f"SELECT date, currency, fx FROM {table} WHERE id = ?", (row_id,)).fetchone()
                if old is None:
                    raise LookupError(f"{table} {row_id}")
                assignments = [f"{c} = ?" for c in columns]
                same_date = pd.Timestamp(old[0]).normalize() == pd.Timestamp(row["date"])
                if not (same_date and old[1:] == (row["currency"], row["fx"])):
                    assignments += [f"{c} = NULL" for c in _FX_ORIGIN_COLS]
                con.execute(f"UPDATE {table} SET {', '.join(assignments)} WHERE id = ?",
                            [*(row[c] for c in columns), row_id])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def delete(trade_ids: list[int], income_ids: list[int]) -> None:
    """Delete rows by id, all or none. Ids that don't exist are ignored."""
    init_db()
    con = _open()
    try:
        with con:
            con.executemany("DELETE FROM trades WHERE id = ?", [(i,) for i in trade_ids])
            con.executemany("DELETE FROM incomes WHERE id = ?", [(i,) for i in income_ids])
    finally:
        con.close()


def fingerprint() -> tuple:
    """Changes whenever a trade or income does."""
    init_db()
    con = _open()
    try:
        return tuple(hash(tuple(con.execute(f"SELECT * FROM {table} ORDER BY id")))
                     for table in ("trades", "incomes"))
    finally:
        con.close()


def rebase_fx(old_base: str, new_base: str, historical_fx: pd.DataFrame | None,
              before_commit: Callable[[], None]) -> None:
    """Convert every entered fx from old_base to new_base at the rate of the trade date.

    fx is the number of asset-currency units per 1 unit of base currency. Blank
    rates stay blank (they are looked up when needed), and assets in the new base
    currency get 1. The rate as entered is kept, so switching back restores it
    exactly. Raises LookupError, changing nothing, if a needed rate is missing.

    before_commit runs inside the transaction; if it fails nothing is converted.
    """
    if new_base == old_base:
        before_commit()
        return
    init_db()

    def rate_on(date: str, base: str, table: str) -> float:
        """Units of `base` per 1 unit of new_base."""
        pair = f"{new_base}{base}=X"
        day = pd.Timestamp(date).normalize()
        if historical_fx is None or pair not in historical_fx.columns:
            raise LookupError(pair)
        rates = historical_fx[pair].dropna()
        # Rates start at the first trade; an earlier trade means they are still being downloaded
        if rates.empty or (table == "trades" and day < historical_fx.index.min()):
            raise LookupError(f"{pair} on {date}")
        earlier = rates[:day]
        return float(earlier.iloc[-1] if not earlier.empty else rates.iloc[0])

    con = _open()
    try:
        con.execute("BEGIN IMMEDIATE")
        for table in ("trades", "incomes"):
            rows = con.execute(
                f"SELECT id, date, currency, fx, fx_original, fx_original_base FROM {table}").fetchall()
            updates = []
            for row_id, date, currency, fx, original, original_base in rows:
                if original_base:
                    entered, entered_base = original, original_base
                else:
                    entered, entered_base = fx, old_base

                if entered_base == new_base:
                    fx = 1.0 if currency == new_base else entered
                    original = original_base = None
                elif currency == new_base:
                    fx, original, original_base = 1.0, entered, entered_base
                elif not entered or entered <= 0:
                    fx = original = original_base = None
                else:
                    if currency == entered_base:
                        entered = 1.0
                    fx = entered * rate_on(date, entered_base, table)
                    original, original_base = entered, entered_base
                updates.append((fx, original, original_base, row_id))
            con.executemany(
                f"UPDATE {table} SET fx = ?, fx_original = ?, fx_original_base = ? WHERE id = ?", updates)
        before_commit()
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
