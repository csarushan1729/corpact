"""Journaled, reversible state changes.

Handlers never write SQL. They call Recorder.set/insert/delete/add, which
  1. checks the row is in the state the handler thinks it is (optimistic check),
  2. writes the change inside the caller's transaction,
  3. records a Change (before/after) that goes to the journal.

Because every change has a before-image, any applied event can be undone
exactly by replaying its journal backwards (see `reverse_changes`).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections import OrderedDict
from functools import lru_cache
from dataclasses import asdict, dataclass, field

from decimal import Decimal

from .money import D, fmt, same_number

# table -> primary key columns. Only these tables can be touched by handlers.
TABLE_KEYS: dict[str, tuple[str, ...]] = {
    "securities": ("isin",),
    "symbol_history": ("isin", "symbol"),
    "positions": ("account_id", "isin"),
    "cash": ("account_id", "currency"),
    "orders": ("order_id",),
    "price_factors": ("isin", "ex_date", "event_id"),
    "entitlements": ("event_id", "account_id"),
}

# Numeric fields where a later, unrelated change (a trade, a deposit) can sit on
# top of ours. Reversal then removes only our delta instead of failing.
ADDITIVE = {("positions", "quantity"), ("positions", "cost_basis"), ("cash", "balance"),
            ("securities", "shares_outstanding")}


class StaleStateError(RuntimeError):
    pass


@dataclass
class Change:
    op: str                     # SET | INSERT | DELETE
    tbl: str
    key: dict
    field: str | None = None
    before: str | None = None
    after: str | None = None
    row: dict | None = None
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


_COLS: dict[str, frozenset] = {}


def _cols(conn: sqlite3.Connection, tbl: str) -> frozenset:
    """Column names, cached: the schema is fixed at startup (was a PRAGMA per write)."""
    c = _COLS.get(tbl)
    if c is None:
        c = _COLS[tbl] = frozenset(r[1] for r in conn.execute(f"PRAGMA table_info({tbl})"))
    return c


def _check_table(tbl: str) -> tuple[str, ...]:
    if tbl not in TABLE_KEYS:
        raise ValueError(f"table {tbl!r} is not writable by handlers")
    return TABLE_KEYS[tbl]


def _where(keys: tuple[str, ...], key: dict) -> tuple[str, list]:
    missing = [k for k in keys if k not in key]
    if missing:
        raise ValueError(f"key missing columns {missing}")
    return " AND ".join(f"{k}=?" for k in keys), [key[k] for k in keys]


def get_row(conn, tbl: str, key: dict) -> dict | None:
    keys = _check_table(tbl)
    w, args = _where(keys, key)
    r = conn.execute(f"SELECT * FROM {tbl} WHERE {w}", args).fetchone()
    return dict(r) if r else None


def _norm(v):
    t = type(v)
    if t is str:
        return v
    if t is Decimal:
        return fmt(v)
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)) or hasattr(v, "as_tuple"):
        return fmt(v)
    return str(v)


def _raw_set(conn, tbl, key, fld, value):
    keys = _check_table(tbl)
    if fld not in _cols(conn, tbl) or fld in keys:
        raise ValueError(f"bad field {tbl}.{fld}")
    w, args = _where(keys, key)
    conn.execute(f"UPDATE {tbl} SET {fld}=? WHERE {w}", [value, *args])


def _raw_insert(conn, tbl, row):
    _check_table(tbl)
    cols = [c for c in row if c in _cols(conn, tbl)]
    conn.execute(f"INSERT INTO {tbl}({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                 [row[c] for c in cols])


def _raw_delete(conn, tbl, key):
    keys = _check_table(tbl)
    w, args = _where(keys, key)
    conn.execute(f"DELETE FROM {tbl} WHERE {w}", args)


IMPACT_LINES = 25          # per category; a 1M-holder event must not produce a 1M-line message


@dataclass
class Recorder:
    """Writes go straight into the open transaction (BEGIN IMMEDIATE holds the write
    lock, so state read inside it cannot change underneath us).

    Two APIs:
      set / insert / delete / add             - one row; re-reads the row (simple handlers)
      set_many / insert_many / delete_many /
      add_many                                - bulk, one executemany per call; the caller
                                                passes the before-image it already read
    Both produce identical journal entries, so reversal does not care which was used.
    """
    conn: sqlite3.Connection
    changes: list[Change] = field(default_factory=list)
    impacts: "OrderedDict[str, list[str]]" = field(default_factory=OrderedDict)
    overflow: dict = field(default_factory=dict)
    ctx: dict = field(default_factory=dict)          # handler scratch for verify()

    # -- bulk writes ----------------------------------------------------------------
    def set_many(self, tbl: str, fld: str, items, reason: str = "") -> int:
        """items: iterable of (key: dict, before, after). Unchanged values are skipped."""
        keys = _check_table(tbl)
        if fld not in _cols(self.conn, tbl) or fld in keys:
            raise ValueError(f"bad field {tbl}.{fld}")
        params, ch = [], self.changes
        for key, before, after in items:
            a = _norm(after)
            if a == before:
                continue
            if before is not None and type(after) is Decimal:
                try:
                    if Decimal(before) == after:
                        continue
                except ArithmeticError:
                    pass
            params.append((a, *[key[k] for k in keys]))
            ch.append(Change("SET", tbl, key, fld, before, a, reason=reason))
        if params:
            w = " AND ".join(f"{k}=?" for k in keys)
            self.conn.executemany(f"UPDATE {tbl} SET {fld}=? WHERE {w}", params)
        return len(params)

    def insert_many(self, tbl: str, rows: list[dict], reason: str = "") -> int:
        if not rows:
            return 0
        keys = _check_table(tbl)
        cols = [c for c in rows[0] if c in _cols(self.conn, tbl)]
        normed = [{c: _norm(r.get(c)) for c in cols} for r in rows]
        self.conn.executemany(f"INSERT INTO {tbl}({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                              [[r[c] for c in cols] for r in normed])   # PK violation -> IntegrityError -> rollback
        self.changes.extend(Change("INSERT", tbl, {k: r[k] for k in keys}, row=r, reason=reason) for r in normed)
        return len(rows)

    def delete_many(self, tbl: str, rows: list[dict], reason: str = "") -> int:
        """rows: full current rows (needed as the before-image)."""
        if not rows:
            return 0
        keys = _check_table(tbl)
        w = " AND ".join(f"{k}=?" for k in keys)
        self.conn.executemany(f"DELETE FROM {tbl} WHERE {w}", [[r[k] for k in keys] for r in rows])
        self.changes.extend(Change("DELETE", tbl, {k: r[k] for k in keys}, row=dict(r), reason=reason) for r in rows)
        return len(rows)

    # -- set-based writes (computed inside SQLite) ------------------------------------
    def sql_set(self, tbl: str, fld: str, source_sql: str, params: list, reason: str = "",
                defaults: dict | None = None) -> tuple[int, str]:
        """Upsert `fld` from a query returning (k1, k2, v) - k2 omitted for 1-key tables.
        One INSERT..SELECT captures before/after images into journal_bulk, then one
        UPDATE..FROM and one INSERT..SELECT apply them. Returns (rows changed, bulk_id)."""
        keys = _check_table(tbl)
        if fld not in _cols(self.conn, tbl) or fld in keys:
            raise ValueError(f"bad field {tbl}.{fld}")
        bid = "B" + uuid.uuid4().hex[:12]
        k1, k2 = keys[0], (keys[1] if len(keys) > 1 else None)
        on = f"t.{k1}=s.k1" + (f" AND t.{k2}=s.k2" if k2 else "")
        cur = self.conn.execute(
            f"""INSERT INTO journal_bulk(bulk_id, k1, k2, existed, before, after)
                SELECT ?, s.k1, {"s.k2" if k2 else "NULL"}, t.rowid IS NOT NULL, t.{fld}, s.v
                FROM ({source_sql}) s LEFT JOIN {tbl} t ON {on}
                WHERE t.rowid IS NULL OR t.{fld} IS NOT s.v""", [bid, *params])
        n = cur.rowcount
        if n:
            jon = f"{tbl}.{k1}=jb.k1" + (f" AND {tbl}.{k2}=jb.k2" if k2 else "")
            self.conn.execute(f"""UPDATE {tbl} SET {fld}=jb.after FROM journal_bulk jb
                                  WHERE jb.bulk_id=? AND jb.existed=1 AND {jon}""", [bid])
            extra = [c for c in (defaults or {}) if c in _cols(self.conn, tbl)]
            cols = [k1] + ([k2] if k2 else []) + [fld] + extra
            sel = ["k1"] + (["k2"] if k2 else []) + ["after"] + ["?"] * len(extra)
            self.conn.execute(f"""INSERT INTO {tbl}({",".join(cols)}) SELECT {",".join(sel)}
                                  FROM journal_bulk WHERE bulk_id=? AND existed=0""",
                              [*[_norm(defaults[c]) for c in extra], bid])
            self.changes.append(Change("BULK_SET", tbl, {"bulk_id": bid}, fld, reason=reason,
                                       row={"count": n}))
        return n, bid

    def sql_insert(self, tbl: str, cols: list[str], select_sql: str, params: list, reason: str = "") -> tuple[int, str]:
        """INSERT..SELECT whole new rows; their keys are logged in journal_bulk for reversal."""
        keys = _check_table(tbl)
        bad = [c for c in cols if c not in _cols(self.conn, tbl)]
        if bad:
            raise ValueError(f"bad columns {bad}")
        bid = "B" + uuid.uuid4().hex[:12]
        self.conn.execute("DROP TABLE IF EXISTS temp._stage")
        self.conn.execute(f"CREATE TEMP TABLE _stage AS {select_sql}", params)
        n = self.conn.execute(f"INSERT INTO {tbl}({','.join(cols)}) SELECT {','.join(cols)} FROM temp._stage").rowcount
        self.conn.execute(f"""INSERT INTO journal_bulk(bulk_id, k1, k2, existed, before, after)
                              SELECT ?, {keys[0]}, {keys[1] if len(keys) > 1 else "NULL"}, 0, NULL, NULL
                              FROM temp._stage""", [bid])
        self.conn.execute("DROP TABLE temp._stage")
        if n:
            self.changes.append(Change("BULK_INSERT", tbl, {"bulk_id": bid}, reason=reason, row={"count": n}))
        return n, bid

    def sample(self, bid: str, limit: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT k1, k2, before, after FROM journal_bulk WHERE bulk_id=? LIMIT ?", (bid, limit))]

    @property
    def n_changes(self) -> int:
        return sum(c.row["count"] if c.op.startswith("BULK") else 1 for c in self.changes)

    def add_many(self, tbl: str, deltas: dict, scope: dict, reason: str = "", defaults: dict | None = None) -> None:
        """Bulk upsert-increment. deltas: {key_tuple: {field: delta}}; key_tuple follows
        TABLE_KEYS order. `scope` (e.g. {"isin": x} or {"currency": "INR"}) bounds the
        single pre-read of existing rows."""
        if not deltas:
            return
        keys = _check_table(tbl)
        existing = {tuple(r[k] for k in keys): r for r in fetch_keys(self.conn, tbl, list(deltas))}
        new_rows, sets = [], {}
        for kt, fields in deltas.items():
            row = existing.get(kt)
            if row is None:
                r = {**(defaults or {}), **dict(zip(keys, kt))}
                for f_, d in fields.items():
                    r[f_] = D(r.get(f_) or 0) + D(d)
                new_rows.append(r)
            else:
                for f_, d in fields.items():
                    if D(d) != 0:
                        sets.setdefault(f_, []).append((dict(zip(keys, kt)), row[f_], D(row[f_] or 0) + D(d)))
        for f_, items in sets.items():
            self.set_many(tbl, f_, items, reason)
        self.insert_many(tbl, new_rows, reason)

    # -- writes --------------------------------------------------------------------
    def set(self, tbl: str, key: dict, fld: str, value, reason: str = "") -> bool:
        row = get_row(self.conn, tbl, key)
        if row is None:
            raise StaleStateError(f"{tbl} {key} does not exist")
        before, after = row.get(fld), _norm(value)
        if before == after or (before is not None and after is not None and same_number(before, after)
                               and _is_num(before) and _is_num(after)):
            return False
        _raw_set(self.conn, tbl, key, fld, after)
        self.changes.append(Change("SET", tbl, dict(key), fld, before, after, reason=reason))
        return True

    def insert(self, tbl: str, row: dict, reason: str = "") -> None:
        keys = _check_table(tbl)
        key = {k: row[k] for k in keys}
        if get_row(self.conn, tbl, key) is not None:
            raise StaleStateError(f"{tbl} {key} already exists")
        row = {k: _norm(v) for k, v in row.items()}
        _raw_insert(self.conn, tbl, row)
        self.changes.append(Change("INSERT", tbl, key, row=get_row(self.conn, tbl, key), reason=reason))

    def delete(self, tbl: str, key: dict, reason: str = "") -> None:
        row = get_row(self.conn, tbl, key)
        if row is None:
            raise StaleStateError(f"{tbl} {key} does not exist")
        _raw_delete(self.conn, tbl, key)
        self.changes.append(Change("DELETE", tbl, dict(key), row=row, reason=reason))

    def add(self, tbl: str, key: dict, fld: str, delta, reason: str = "", defaults: dict | None = None) -> None:
        """Upsert-increment, e.g. credit cash or add shares of a new security."""
        delta = D(delta)
        if delta == 0:
            return
        row = get_row(self.conn, tbl, key)
        if row is None:
            self.insert(tbl, {**(defaults or {}), **key, fld: delta}, reason)
        else:
            self.set(tbl, key, fld, D(row[fld] or 0) + delta, reason)

    # -- reporting ---------------------------------------------------------------------
    def impact(self, category: str, line) -> None:
        """`line` may be a str or a zero-arg callable; callables are only formatted
        while there is room, so per-holder text costs nothing past the first 25."""
        lines = self.impacts.setdefault(category, [])
        if len(lines) < IMPACT_LINES:
            lines.append(line() if callable(line) else line)
        else:
            self.overflow[category] = self.overflow.get(category, 0) + 1

    def room(self, category: str) -> bool:
        """True if another detail line for `category` will be kept; otherwise counts it.
        Hot loops check this first so they skip formatting text nobody will see."""
        if len(self.impacts.setdefault(category, [])) < IMPACT_LINES:
            return True
        self.overflow[category] = self.overflow.get(category, 0) + 1
        return False

    def impact_report(self) -> dict[str, list[str]]:
        out = {k: list(v) for k, v in self.impacts.items()}
        for k, n in self.overflow.items():
            out[k].append(f"… and {n:,} more (full detail in the journal)")
        return out

    def touched(self) -> dict[str, int]:
        out: dict[str, set] = {}
        bulk: dict[str, int] = {}
        for c in self.changes:
            if c.op.startswith("BULK"):
                bulk[c.tbl] = max(bulk.get(c.tbl, 0), c.row["count"])
            else:
                out.setdefault(c.tbl, set()).add(json.dumps(c.key, sort_keys=True))
        return {k: len(out.get(k, ())) + bulk.get(k, 0) for k in {*out, *bulk}}


def _is_num(v) -> bool:
    try:
        D(v)
        return True
    except (ValueError, TypeError):
        return False


def reverse_changes(conn: sqlite3.Connection, changes: list[dict]) -> list[str]:
    """Undo journal rows (dicts with op/tbl/key/field/before/after/row), newest first.

    Returns warnings for places where state had moved on since the event and a
    delta-reversal (rather than an exact restore) was used.
    """
    warnings: list[str] = []
    for ch in changes:
        tbl, op = ch["tbl"], ch["op"]
        if op.startswith("BULK"):
            warnings += _reverse_bulk(conn, ch)
            continue
        key = ch["key"] if isinstance(ch["key"], dict) else json.loads(ch["key"])
        row = ch.get("row")
        row = json.loads(row) if isinstance(row, str) else row
        if op == "SET":
            cur_row = get_row(conn, tbl, key)
            if cur_row is None:
                warnings.append(f"{tbl} {key}: row vanished, could not restore {ch['field']}")
                continue
            cur = cur_row.get(ch["field"])
            if cur == ch["after"] or (_is_num(cur) and _is_num(ch["after"]) and same_number(cur, ch["after"])):
                _raw_set(conn, tbl, key, ch["field"], ch["before"])
            elif (tbl, ch["field"]) in ADDITIVE and _is_num(cur):
                delta = D(ch["after"] or 0) - D(ch["before"] or 0)
                _raw_set(conn, tbl, key, ch["field"], fmt(D(cur) - delta))
                warnings.append(f"{tbl} {key}.{ch['field']} changed after the event "
                                f"(now {cur}); removed only this event's delta {fmt(delta)}")
            else:
                warnings.append(f"{tbl} {key}.{ch['field']} changed after the event "
                                f"(expected {ch['after']}, found {cur}); left as is")
        elif op == "INSERT":
            cur_row = get_row(conn, tbl, key)
            if cur_row is None:
                continue
            fld = next((f for (t, f) in ADDITIVE if t == tbl), None)
            if fld and row and not same_number(cur_row.get(fld) or 0, row.get(fld) or 0):
                delta = D(row.get(fld) or 0)
                _raw_set(conn, tbl, key, fld, fmt(D(cur_row[fld]) - delta))
                warnings.append(f"{tbl} {key} was used after creation; removed only this event's {fmt(delta)}")
            else:
                _raw_delete(conn, tbl, key)
        elif op == "DELETE":
            if get_row(conn, tbl, key) is None:
                _raw_insert(conn, tbl, row)
            else:
                warnings.append(f"{tbl} {key} re-created after the event; not restored")
    return warnings


def _reverse_bulk(conn, ch) -> list[str]:
    tbl = ch["tbl"]
    key = ch["key"] if isinstance(ch["key"], dict) else json.loads(ch["key"])
    bid, fld = key["bulk_id"], ch.get("field")
    keys = TABLE_KEYS[tbl]
    k1, k2 = keys[0], (keys[1] if len(keys) > 1 else None)
    jon = f"{tbl}.{k1}=jb.k1" + (f" AND {tbl}.{k2}=jb.k2" if k2 else "")
    if ch["op"] == "BULK_INSERT":
        conn.execute(f"DELETE FROM {tbl} WHERE EXISTS (SELECT 1 FROM journal_bulk jb WHERE jb.bulk_id=? AND {jon})", [bid])
        return []
    # rows that moved on since the event (e.g. traded) get delta treatment, one by one
    moved = [dict(r) for r in conn.execute(
        f"""SELECT jb.*, {tbl}.{fld} AS cur FROM journal_bulk jb JOIN {tbl} ON {jon}
            WHERE jb.bulk_id=? AND {tbl}.{fld} IS NOT jb.after""", [bid])]
    # everything else is restored exactly, set-based
    conn.execute(f"""UPDATE {tbl} SET {fld}=jb.before FROM journal_bulk jb
                     WHERE jb.bulk_id=? AND jb.existed=1 AND {jon} AND {tbl}.{fld} IS jb.after""", [bid])
    conn.execute(f"""DELETE FROM {tbl} WHERE EXISTS (SELECT 1 FROM journal_bulk jb WHERE jb.bulk_id=?
                     AND jb.existed=0 AND {jon} AND {tbl}.{fld} IS jb.after)""", [bid])
    rows = [{"op": "SET" if m["existed"] else "INSERT", "tbl": tbl,
             "key": {k1: m["k1"], **({k2: m["k2"]} if k2 else {})}, "field": fld,
             "before": m["before"], "after": m["after"],
             "row": None if m["existed"] else {k1: m["k1"], **({k2: m["k2"]} if k2 else {}), fld: m["after"]}}
            for m in moved]
    return reverse_changes(conn, rows) if rows else []


def fetch_keys(conn, tbl: str, keylist: list[tuple]) -> list[dict]:
    """Read exactly the rows for these primary keys (via a temp key table + join),
    instead of scanning everything in scope: 25k targeted rows, not 1M."""
    keys = TABLE_KEYS[tbl]
    if not keylist:
        return []
    cols = ", ".join(f"c{i}" for i in range(len(keys)))
    conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS _k{len(keys)}({cols})")
    conn.execute(f"DELETE FROM temp._k{len(keys)}")
    conn.executemany(f"INSERT INTO temp._k{len(keys)} VALUES({','.join('?' * len(keys))})", keylist)
    on = " AND ".join(f"t.{k}=k.c{i}" for i, k in enumerate(keys))
    return [dict(r) for r in conn.execute(f"SELECT t.* FROM {tbl} t JOIN temp._k{len(keys)} k ON {on}")]
