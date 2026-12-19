"""A fake NSE and BSE for tests, built to the exchanges' published formats (not captured responses).

Behaves like the real site where it matters:
  * the corporate-actions API returns 401 unless the session cookie from a page visit is sent
  * bhavcopy files exist only for trading days (404 on weekends/holidays)
  * EQUITY_L.csv headers have stray leading spaces, like the real file
  * subjects combine items ("Annual General Meeting/Dividend - Rs 21.50 Per Share")
  * failure injection: next N calls return 503 / 429 with Retry-After / time out
BSE, like the real api.bseindia.com:
  * Akamai "Access Denied" (403) unless the request carries BSE's Referer, as a browser would
  * BSE wording and dates: "Final Dividend - Rs. - 21.5000", "Bonus issue 1:1",
    "Stock Split From Rs.10/- to Rs.1/-", "Right Issue of Equity Shares", "23 Dec 2026"
  * companies identified by scrip code; ISIN only in the separate securities list
  * an actual payment date where BSE has one (NSE never does)
  * the same dividend NSE prints on one line listed as two rows (interim + special)
"""
from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import date, timedelta

import httpx

MASTER = [("RELIANCE", "Reliance Industries Limited", "INE002A01018", "10"),
          ("INFY", "Infosys Limited", "INE009A01021", "5"),
          ("ITC", "ITC Limited", "INE154A01025", "1"),
          ("MRF", "MRF Limited", "INE883A01011", "10"),
          ("TCS", "Tata Consultancy Services Limited", "INE467B01029", "1"),
          ("HDFCBANK", "HDFC Bank Limited", "INE040A01034", "1")]
CLOSE = {"INE002A01018": 1545.4, "INE009A01021": 1612.25, "INE154A01025": 412.35, "INE883A01011": 141250.0,
         "INE467B01029": 3410.8, "INE040A01034": 1780.5}


def ca_rows(as_of: date) -> list[dict]:
    d = lambda k: (as_of + timedelta(days=k)).strftime("%d-%b-%Y")  # noqa: E731
    row = lambda sym, subj, ex, fv, isin: {  # noqa: E731
        "symbol": sym, "series": "EQ", "ind": "-", "faceVal": fv, "subject": subj, "exDate": ex, "recDate": ex,
        "bcStartDate": "-", "bcEndDate": "-", "ndStartDate": "-", "comp": sym + " Limited", "isin": isin,
        "ndEndDate": "-", "caBroadcastDate": None}
    return [
        row("RELIANCE", "Bonus 1:1", d(-3), "10", "INE002A01018"),                       # past: applied late
        row("INFY", "Annual General Meeting/Dividend - Rs 21.50 Per Share", d(0), "5", "INE009A01021"),
        row("ITC", "Interim Dividend - Rs 6.25 Per Share/Special Dividend - Rs 10 Per Share", d(1), "1",
            "INE154A01025"),
        row("MRF", "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 1/- Per Share", d(2), "10",
            "INE883A01011"),
        row("HDFCBANK", "Annual General Meeting", d(5), "1", "INE040A01034"),               # not a CA
        row("TCS", "Buy Back", d(7), "1", "INE467B01029"),                                  # voluntary
        row("SMECO", "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", d(-5), "10",
            "INE999Z01011"),                                                                # not in our master (SME)
    ]


# BSE scrip codes are real; ISINs map to the NSE master above. 543999 is an SME scrip only BSE lists.
BSE_SCRIPS = [("500325", "RELIANCE", "INE002A01018", "10.00"), ("500209", "INFY", "INE009A01021", "5.00"),
              ("500875", "ITC", "INE154A01025", "1.00"), ("500290", "MRF", "INE883A01011", "10.00"),
              ("532540", "TCS", "INE467B01029", "1.00"), ("500180", "HDFCBANK", "INE040A01034", "1.00"),
              ("543999", "BSESME", "INE998Z01013", "10.00")]


def bse_scrips() -> list[dict]:
    return [{"SCRIP_CD": int(c), "Scrip_Name": f"{sym} Ltd", "Status": "Active", "GROUP": "A", "FACE_VALUE": fv,
             "ISIN_NUMBER": isin, "INDUSTRY": "-", "scrip_id": sym, "Segment": "Equity", "NSURL": "",
             "Issuer_Name": f"{sym} Ltd", "Mktcap": "1000.00"} for c, sym, isin, fv in BSE_SCRIPS]


def bse_rows(as_of: date) -> list[dict]:
    d = lambda k: (as_of + timedelta(days=k)).strftime("%d %b %Y")  # noqa: E731
    row = lambda code, short, purpose, ex, pay=None: {  # noqa: E731
        "scrip_code": int(code), "short_name": short, "long_name": f"{short} Ltd", "Ex_date": ex,
        "Purpose": purpose, "RD_Date": ex, "BCRD_FROM": "", "BCRD_TO": "", "ND_START_DATE": d(-1),
        "ND_END_DATE": ex, "payment_date": pay, "exdate": ex}
    return [
        row("500325", "RELIANCE", "Bonus issue 1:1", d(-3)),
        row("500209", "INFY", "Final Dividend - Rs. - 21.5000", d(0), pay=d(21)),    # real payment date
        row("500875", "ITC", "Interim Dividend - Rs. - 6.2500", d(1)),               # NSE: one combined line
        row("500875", "ITC", "Special Dividend - Rs. - 10.0000", d(1)),
        row("500290", "MRF", "Stock Split From Rs.10/- to Rs.1/-", d(2)),
        row("532540", "TCS", "Buy Back of Shares", d(7)),
        row("543999", "BSESME", "Bonus issue 1:2", d(4)),                             # BSE-only SME, not held
    ]


def master_csv() -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["SYMBOL", "NAME OF COMPANY", " SERIES", " DATE OF LISTING", " PAID UP VALUE", " MARKET LOT",
                " ISIN NUMBER", " FACE VALUE"])
    for sym, name, isin, fv in MASTER:
        w.writerow([sym, name, "EQ", "29-NOV-1995", fv, "1", isin, fv])
    return out.getvalue().encode()


def bhavcopy_zip(d: date) -> bytes:
    hdr = ["TradDt", "BizDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "ISIN", "TckrSymb", "SctySrs", "XpryDt",
           "FininstrmActlXpryDt", "StrkPric", "OptnTp", "FinInstrmNm", "OpnPric", "HghPric", "LwPric", "ClsPric",
           "LastPric", "PrvsClsgPric", "UndrlygPric", "SttlmPric", "OpnIntrst", "ChngInOpnIntrst", "TtlTradgVol",
           "TtlTrfVal", "TtlNbOfTxsExctd", "SsnId", "NewBrdLotQty", "Rmks", "Rsvd1", "Rsvd2", "Rsvd3", "Rsvd4"]
    out = io.StringIO()
    w = csv.DictWriter(out, hdr)
    w.writeheader()
    drift = 1 + ((d.toordinal() % 7) - 3) / 400
    for sym, _, isin, _ in MASTER:
        c = round(CLOSE[isin] * drift / 0.05) * 0.05
        w.writerow({k: "" for k in hdr} | {"TradDt": d.isoformat(), "BizDt": d.isoformat(), "Sgmt": "CM",
                                           "Src": "NSE", "FinInstrmTp": "STK", "ISIN": isin, "TckrSymb": sym,
                                           "SctySrs": "EQ", "ClsPric": f"{c:.2f}", "FinInstrmNm": sym})
    # a non-equity row that must be ignored
    w.writerow({k: "" for k in hdr} | {"TradDt": d.isoformat(), "ISIN": "INF000000001", "TckrSymb": "SOMEETF",
                                       "SctySrs": "GB", "ClsPric": "10.00"})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv", out.getvalue())
    return buf.getvalue()


class FakeNse:
    def __init__(self, as_of: date, holidays: set[date] | None = None):
        self.as_of, self.holidays = as_of, holidays or set()
        self.calls: list[str] = []
        self.fail_next: list = []          # e.g. [503, 503] or [("429", "2")] or ["timeout"]
        self.rows = ca_rows(as_of)
        self.bse = bse_rows(as_of)
        self.block = False                 # simulate an IP block: everything 403
        self.block_hosts: set[str] = set()  # block only some hosts (e.g. BSE blocks the server, NSE doesn't)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(f"{req.url.host}{req.url.path}")
        if self.block or req.url.host in self.block_hosts:
            return httpx.Response(403, text="Access Denied")
        if self.fail_next:
            f = self.fail_next.pop(0)
            if f == "timeout":
                raise httpx.ReadTimeout("simulated", request=req)
            if isinstance(f, tuple):
                return httpx.Response(int(f[0]), headers={"Retry-After": f[1]})
            return httpx.Response(f)
        host, path = req.url.host, req.url.path
        if host == "www.nseindia.com" and not path.startswith("/api/"):
            return httpx.Response(200, text="<html>NSE</html>",
                                  headers={"set-cookie": "nsit=abc123; Path=/; Domain=.nseindia.com"})
        if host == "www.nseindia.com" and path == "/api/corporates-corporateActions":
            if "nsit=abc123" not in req.headers.get("cookie", ""):
                return httpx.Response(401, text="Unauthorized")
            return httpx.Response(200, content=json.dumps(self.rows).encode(),
                                  headers={"content-type": "application/json"})
        if host == "api.bseindia.com":
            if "bseindia.com" not in req.headers.get("referer", ""):
                return httpx.Response(403, text="<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD></HTML>")
            if path == "/BseIndiaAPI/api/DefaultData/w":
                return httpx.Response(200, content=json.dumps(self.bse).encode(),
                                      headers={"content-type": "application/json"})
            if path == "/BseIndiaAPI/api/ListofScripData/w":
                return httpx.Response(200, content=json.dumps(bse_scrips()).encode(),
                                      headers={"content-type": "application/json"})
        if host == "nsearchives.nseindia.com" and path.endswith("EQUITY_L.csv"):
            return httpx.Response(200, content=master_csv(), headers={"content-type": "text/csv"})
        if host == "nsearchives.nseindia.com" and "BhavCopy_NSE_CM" in path:
            import re
            y, m, dd = re.search(r"_(\d{4})(\d{2})(\d{2})_F_", path).groups()
            d = date(int(y), int(m), int(dd))
            if d.weekday() >= 5 or d in self.holidays or d > self.as_of:
                return httpx.Response(404, text="Not Found")
            return httpx.Response(200, content=bhavcopy_zip(d), headers={"content-type": "application/zip"})
        return httpx.Response(404)
