"""Reading a holdings file someone uploads: "this is my book, show me what corporate actions do to it".

Format (CSV, header row required; column names are matched loosely):

    account,symbol,quantity,avg_cost,tds_rate
    MY_FUND,RELIANCE,1000,1450.50,0
    MY_FUND,INE009A01021,250,,0
    RAO_FAMILY,ITC,5000,410,10

  account    who holds it (letters, digits, space, _ - .; up to 40 characters)
  symbol     NSE symbol (RELIANCE, also NSE:RELIANCE or RELIANCE.NS) or the ISIN
  quantity   whole shares, more than 0 (demat holdings are whole shares; shorts aren't supported)
  avg_cost   optional, ₹ per share; blank means "use the closing price on the book date"
  tds_rate   optional, % withheld on this account's dividends (10 for a resident individual with PAN,
             0 for a fund); one rate per account

The whole file is checked before anything changes. Every problem is reported with its row
number, and if there is any problem nothing is loaded.
"""
from __future__ import annotations

import csv
import difflib
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

MAX_ROWS = 10_000
ALIASES = {
    "account": ("account", "account_id", "accountid", "portfolio", "client", "holder"),
    "symbol": ("symbol", "isin", "ticker", "security", "scrip", "stock", "instrument"),
    "quantity": ("quantity", "qty", "shares", "units", "holding", "holdings"),
    "avg_cost": ("avg_cost", "avgcost", "average_cost", "avg_price", "avgprice", "average_price", "buy_price",
                 "cost_per_share", "price"),
    "tds_rate": ("tds_rate", "tds", "tax_rate", "taxrate", "tds%", "withholding"),
}
ISIN_RX = re.compile(r"^IN[A-Z0-9]{9}[0-9]$")
ACCOUNT_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,39}$")

TEMPLATE = """account,symbol,quantity,avg_cost,tds_rate
MY_FUND,RELIANCE,1000,1450.50,0
MY_FUND,INFY,250,,0
RAO_FAMILY,ITC,5000,410,10
"""


@dataclass
class Holding:
    row: int
    account: str
    isin: str
    symbol: str
    quantity: Decimal
    avg_cost: Decimal | None


@dataclass
class Book:
    holdings: list[Holding] = field(default_factory=list)
    tds: dict[str, Decimal] = field(default_factory=dict)          # account -> rate as a fraction (0.10)
    errors: list[dict] = field(default_factory=list)                # {row, column, message}

    @property
    def accounts(self) -> list[str]:
        return sorted({h.account for h in self.holdings})


def _num(s: str) -> Decimal | None:
    s = (s or "").strip().replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ValueError("not a number")
    if not d.is_finite():
        raise ValueError("not a number")
    return d


def _clean_symbol(s: str) -> str:
    s = (s or "").strip().upper()
    s = re.sub(r"^(NSE|BSE)\s*:\s*", "", s)
    s = re.sub(r"\.(NS|BO)$", "", s)
    return s


def parse_book(text: str, repo, unknown_hint: str = "") -> Book:
    """repo: anything with security(isin) and isin_for_symbol(symbol), plus a list of known symbols.
    unknown_hint is added to "unknown symbol" messages (the sample week only has a few companies)."""
    book = Book()
    err = lambda row, col, msg: book.errors.append({"row": row, "column": col, "message": msg})  # noqa: E731
    text = (text or "").lstrip("\ufeff")
    if not text.strip():
        err(None, None, "The file is empty.")
        return book
    try:
        dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    header = next(reader, [])
    norm = [re.sub(r"[\s]+", "_", h.strip().lower()) for h in header]
    cols: dict[str, int] = {}
    for key, names in ALIASES.items():
        for i, h in enumerate(norm):
            if h in names and key not in cols:
                cols[key] = i
    missing = [k for k in ("account", "symbol", "quantity") if k not in cols]
    if missing:
        err(1, None, "The header row needs columns for " + ", ".join(missing) +
            f". Found: {', '.join(h for h in header if h.strip()) or 'nothing'}. Download the template to see the format.")
        return book

    known = None
    seen: dict[tuple[str, str], int] = {}
    tds_seen: dict[str, tuple[Decimal, int]] = {}
    n = 0
    for i, rec in enumerate(reader, start=2):
        if not any(c.strip() for c in rec):
            continue                                                  # blank line
        n += 1
        if n > MAX_ROWS:
            err(i, None, f"More than {MAX_ROWS:,} holdings. Split the file.")
            break
        get = lambda k: rec[cols[k]].strip() if k in cols and cols[k] < len(rec) else ""  # noqa: E731
        acct, sym_raw, qty_raw = get("account"), get("symbol"), get("quantity")
        ok = True
        if not acct:
            err(i, "account", "Account is empty."); ok = False                                  # noqa: E702
        elif not ACCOUNT_RX.match(acct):
            err(i, "account", f"Account '{acct}' can use letters, digits, spaces and _ - . (up to 40)."); ok = False  # noqa: E702

        sym = _clean_symbol(sym_raw)
        isin = None
        if not sym:
            err(i, "symbol", "Symbol is empty."); ok = False                                    # noqa: E702
        elif ISIN_RX.match(sym):
            if repo.security(sym):
                isin = sym
            else:
                err(i, "symbol", f"ISIN {sym} isn't a listed equity we know."); ok = False      # noqa: E702
        else:
            isin = repo.isin_for_symbol(sym)
            if not isin:
                if known is None:
                    known = [r["symbol"] for r in repo.rows("SELECT symbol FROM securities WHERE kind='EQUITY'")]
                close = difflib.get_close_matches(sym, known, n=3, cutoff=0.75)
                hint = f" Did you mean {' or '.join(close)}?" if close else (f" {unknown_hint}" if unknown_hint else "")
                err(i, "symbol", f"'{sym_raw.strip()}' isn't a listed NSE symbol.{hint}"); ok = False  # noqa: E702

        qty = None
        try:
            qty = _num(qty_raw)
            if qty is None:
                raise ValueError("empty")
            if qty <= 0:
                err(i, "quantity", "Quantity must be more than 0 (short positions aren't supported)."); ok = False  # noqa: E702
            elif qty != qty.to_integral_value():
                err(i, "quantity", f"{qty_raw} isn't a whole number of shares."); ok = False      # noqa: E702
        except ValueError:
            err(i, "quantity", f"Quantity '{qty_raw}' isn't a number." if qty_raw else "Quantity is empty."); ok = False  # noqa: E702

        cost = None
        try:
            cost = _num(get("avg_cost"))
            if cost is not None and cost < 0:
                err(i, "avg_cost", "Average cost can't be negative."); ok = False                # noqa: E702
        except ValueError:
            err(i, "avg_cost", f"Average cost '{get('avg_cost')}' isn't a number."); ok = False  # noqa: E702

        tds_raw = get("tds_rate").replace("%", "").strip()
        if tds_raw and acct:
            try:
                t = _num(tds_raw)
                if t is None:
                    pass
                elif 0 < t < 1:
                    err(i, "tds_rate", f"TDS is a percentage: write 10 for 10% (got {tds_raw})."); ok = False  # noqa: E702
                elif t < 0 or t > 30:
                    err(i, "tds_rate", f"TDS rate {tds_raw}% is outside 0 to 30%."); ok = False      # noqa: E702
                else:
                    prev = tds_seen.get(acct)
                    if prev and prev[0] != t:
                        err(i, "tds_rate", f"Account {acct} has TDS {prev[0]}% on row {prev[1]} and {t}% here: "
                                           f"one rate per account."); ok = False                     # noqa: E702
                    tds_seen.setdefault(acct, (t, i))
            except ValueError:
                err(i, "tds_rate", f"TDS rate '{tds_raw}' isn't a number."); ok = False             # noqa: E702

        if ok and isin:
            k = (acct, isin)
            if k in seen:
                err(i, "symbol", f"{acct} holds {sym} on row {seen[k]} already: put it on one row.")
                continue
            seen[k] = i
            sec = repo.security(isin) or {}
            book.holdings.append(Holding(i, acct, isin, sec.get("symbol", sym), qty, cost))
    if not book.holdings and not book.errors:
        err(None, None, "No holdings found below the header row.")
    book.tds = {a: (t / 100) for a, (t, _) in tds_seen.items()}
    return book
