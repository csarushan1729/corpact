"""SWIFT ISO 15022 MT564 (Corporate Action Notification) parser.

This is how custodians and depositories announce events to their clients.
Supported tags (the subset needed for the event types we process):

  :20C::CORP//<ref>        corporate action reference (stable across amendments)
  :23G:NEWM|REPL|CANC      new / replacement (amendment) / cancellation
  :22F::CAEV//<code>       event type: DVCA DVSE BONU SPLF SPLR RHTS SOFF MRGR CHAN DLST
  :35B:ISIN <isin>         underlying security (first occurrence)
  :98A::XDTE//YYYYMMDD     ex-date            :98A::RDTE// record date
  :98A::PAYD//             pay date           :98A::EFFD// effective date
  :92F::GRSS//INR10,5      gross dividend rate
  :92D::NEWO//2,/1,        new-to-old ratio    :92D::ADEX// additional-for-existing (bonus)
  :90B::PRPP//ACTU/INR558, subscription price  :90B::OFFR// cash offered per share
  :92A::CAPP//<pct>        cost apportionment to the new security (spin-off)
  :70E::ADTX//KEY=VALUE    additional text; used for NEWSYMBOL, NEWNAME, NEWISIN, REFPRICE
In the SECMOVE (securities movement) sequence, :35B: names the security delivered
(spin-off child or acquirer).

File naming: <YYYYMMDDTHHMM>_<anything>.txt ; the timestamp is the receipt time.
Messages in a file are separated by '-}' (end of block 4).
"""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from ..models import CAType, Function, Notice, Tier
from ..money import D, fmt, reduce_ratio
from .base import FetchResult, Source, SymbolResolver

CAEV = {"DVCA": CAType.CASH_DIVIDEND, "DVSE": CAType.STOCK_DIVIDEND, "BONU": CAType.BONUS_ISSUE,
        "SPLF": CAType.STOCK_SPLIT, "SPLR": CAType.REVERSE_SPLIT, "RHTS": CAType.RIGHTS_ISSUE,
        "SOFF": CAType.SPIN_OFF, "MRGR": CAType.MERGER, "CHAN": CAType.SYMBOL_CHANGE,
        "DLST": CAType.DELISTING}
FUNC = {"NEWM": Function.NEW, "REPL": Function.AMEND, "CANC": Function.CANCEL}


def swift_num(s: str):
    """SWIFT numbers use a decimal comma and may end with it: '10,5' '2,' -> Decimal."""
    s = s.strip()
    if s.endswith(","):
        s = s[:-1]
    return D(s.replace(",", ".")) if s else None


def _ymd(s: str) -> str:
    return datetime.strptime(s.strip()[:8], "%Y%m%d").date().isoformat()


def split_messages(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"-\}", text) if ":16R:GENL" in p]
    return parts


def parse_message(msg: str) -> dict:
    """Return a dict of extracted fields; raises ValueError on malformed input."""
    lines = msg.splitlines()
    out: dict = {"terms": {}}
    block: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith(":16R:"):
            block.append(line[5:])
        elif line.startswith(":16S:") and block:
            block.pop()
        elif line.startswith(":20C::CORP//"):
            out["corp_ref"] = line.split("//", 1)[1]
        elif line.startswith(":23G:"):
            out["function"] = FUNC.get(line[5:9])
        elif line.startswith(":22F::CAEV//"):
            out["caev"] = line.split("//", 1)[1][:4]
        elif line.startswith(":35B:"):
            isin_m = re.match(r":35B:ISIN\s+([A-Z0-9]{12})", line)
            name = lines[i + 1].strip() if i + 1 < len(lines) and not lines[i + 1].startswith(":") else None
            if isin_m:
                if "SECMOVE" in block:
                    out["deliver_isin"], out["deliver_name"] = isin_m.group(1), name
                elif "isin" not in out:
                    out["isin"], out["name"] = isin_m.group(1), name
        elif line.startswith(":98A::"):
            q, v = line[6:10], line.split("//", 1)[1]
            key = {"XDTE": "ex_date", "RDTE": "record_date", "PAYD": "pay_date", "EFFD": "effective_date"}.get(q)
            if key:
                out[key] = _ymd(v)
        elif line.startswith(":92F::GRSS//"):
            v = line.split("//", 1)[1]
            out["terms"]["currency"], out["terms"]["amount"] = v[:3], fmt(swift_num(v[3:]))
        elif line.startswith(":92D::NEWO//") or line.startswith(":92D::ADEX//"):
            n, o = line.split("//", 1)[1].split("/")
            out["ratio_kind"] = line[6:10]
            out["terms"]["ratio_new"], out["terms"]["ratio_old"] = reduce_ratio(swift_num(n), swift_num(o))
        elif line.startswith(":90B::PRPP//") or line.startswith(":90B::OFFR//"):
            q = line[6:10]
            v = line.split("//", 1)[1].split("/", 1)[1]              # ACTU/INR558,
            amt = fmt(swift_num(v[3:]))
            out["terms"]["subscription_price" if q == "PRPP" else "cash_per_share"] = amt
        elif line.startswith(":92A::CAPP//"):
            out["terms"]["cost_alloc_child_pct"] = fmt(swift_num(line.split("//", 1)[1]))
        elif line.startswith(":70E::ADTX//"):
            txt = line.split("//", 1)[1]
            j = i + 1
            while j < len(lines) and not lines[j].startswith(":"):
                txt += " " + lines[j].strip()
                j += 1
            for k, v in re.findall(r"([A-Z]+)=([^\s;]+)", txt):
                key = {"NEWSYMBOL": "new_symbol", "NEWNAME": "new_name", "NEWISIN": "new_isin",
                       "REFPRICE": "child_ref_price", "RIGHTSISIN": "rights_isin"}.get(k)
                if key:
                    out["terms"][key] = v.replace("_", " ") if key == "new_name" else v
        i += 1
    for req in ("corp_ref", "function", "caev", "isin"):
        if not out.get(req):
            raise ValueError(f"missing {req}")
    return out


class Mt564Source(Source):
    tier = Tier.PRIMARY

    def __init__(self, folder: str | Path, name: str = "CUSTODIAN_MT564"):
        self.folder, self.name = Path(folder), name

    def fetch(self, as_of: date, resolve: SymbolResolver) -> FetchResult:
        out = FetchResult()
        for path in sorted(self.folder.glob("*.txt")):
            m = re.match(r"(\d{8}T\d{4})", path.name)
            received = datetime.strptime(m.group(1), "%Y%m%dT%H%M") if m else datetime.combine(as_of, datetime.min.time())
            if received.date() > as_of:
                continue
            for k, msg in enumerate(split_messages(path.read_text(encoding="utf-8"))):
                ref = f"{path.name}#{k + 1}"
                try:
                    p = parse_message(msg)
                except (ValueError, IndexError) as exc:
                    out.notices.append(Notice(self.name, self.tier, ref, Function.NEW, received.isoformat(),
                                              None, None, raw=msg, parse_error=f"MT564: {exc}"))
                    continue
                ca = CAEV.get(p["caev"])
                terms = p["terms"]
                if ca == CAType.SPIN_OFF and p.get("deliver_isin"):
                    terms.setdefault("new_isin", p["deliver_isin"])
                    if p.get("deliver_name"):
                        terms.setdefault("new_name", p["deliver_name"])
                if ca == CAType.MERGER and p.get("deliver_isin"):
                    terms["acquirer_isin"] = p["deliver_isin"]
                if ca == CAType.MERGER:
                    terms.setdefault("cash_per_share", "0")
                if ca in (CAType.BONUS_ISSUE, CAType.STOCK_DIVIDEND) and p.get("ratio_kind") == "NEWO" \
                        and "ratio_new" in terms:
                    # NEWO for a bonus expresses total-after:before; convert to additional:existing
                    n, o = D(terms["ratio_new"]), D(terms["ratio_old"])
                    terms["ratio_new"], terms["ratio_old"] = reduce_ratio(n - o, o)
                ex = p.get("ex_date") or p.get("effective_date")
                out.notices.append(Notice(
                    source=self.name, tier=self.tier, source_ref=p["corp_ref"], function=p["function"],
                    received_at=received.isoformat(), ca_type=ca.value if ca else None, isin=p["isin"],
                    symbol=None, ex_date=ex, record_date=p.get("record_date"), pay_date=p.get("pay_date"),
                    terms=terms, raw=msg,
                    parse_error=None if ca else f"unsupported CAEV {p['caev']}"))
        return out
