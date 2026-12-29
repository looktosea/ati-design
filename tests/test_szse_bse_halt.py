from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from ati.data.sse_risk import load_exchange_risk
from ati.data.szse_bse_halt import BSE_CALLBACK, SZSE_PAGE, refresh_bse_halts, refresh_szse_halts
from ati.db.store import Store


def stamp(label):
    return datetime.fromisoformat(label + "+08:00")


def bse_row(code, day, event="0600", comments="紧急停牌，停牌一天"):
    return {"companycode": code, "productType": "10", "typecode": event,
            "publishdate": day, "comments": comments}


def bse_response(day, rows, *, index=0, pages=None, total=None):
    page = {"number": index, "totalPages": pages if pages is not None else bool(rows)*1,
            "numberOfElements": len(rows), "totalElements": len(rows) if total is None else total,
            "content": rows}
    return (f"{BSE_CALLBACK}([" + json.dumps([page], ensure_ascii=False)
            + f", [], '{day}', '{day}'])").encode()


class ExchangeHaltTests(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(Store(f"sqlite:///{self.directory}/test.db")))
        self.store.migrate()

    def test_szse_only_explicit_stock_intervals_are_active_at_receipt(self):
        observed = stamp("2026-11-03T10:47:00")
        requested = []
        listing = """
        var curHref = './t20261103_623684.html'; //var curTitle = '关于“N皇冠新材”盘中临时停牌的公告';
        var curTitle ='关于“N皇冠新材”盘中临时停牌的公告';
        var curHref = './t20261103_623683.html'; var curTitle ='关于“N皇冠新材”盘中临时停牌的公告';
        var curHref = './t20261103_623682.html'; var curTitle ='关于“24珠华01债”盘中临时停牌的公告';
        var curHref = './t20261102_623640.html'; var curTitle ='关于某股票盘中临时停牌的公告';
        """
        notices = {
            "623683": ("10时33分39秒", "10时43分40秒"),
            "623684": ("10时45分52秒", "10时55分53秒"),
        }

        def opener(request, *, timeout):
            self.assertTrue(request.get_header("User-agent").startswith("ATI/"))
            requested.append(request.full_url)
            if request.full_url == SZSE_PAGE:
                return BytesIO(listing.encode())
            key = request.full_url.rsplit("_", 1)[1].split(".", 1)[0]
            start, end = notices[key]
            return BytesIO(f"<p>“N皇冠新材”（001381）盘中发生波动，本所自今日{start}起对该证券实施临时停牌，于{end}复牌。</p>".encode())

        result = refresh_szse_halts(self.store, observed.date(), raw_dir=self.directory,
                                    opener=opener, clock=lambda: observed)
        self.assertEqual(result["observations"], 2)
        self.assertEqual(len(requested), 3)
        self.assertEqual(load_exchange_risk(self.store.conn, observed - timedelta(seconds=1))[0], {})
        self.assertEqual(load_exchange_risk(self.store.conn, observed)[0], {"001381.SZ": {"trade_status": "SUSPENDED"}})
        self.assertEqual(load_exchange_risk(self.store.conn, stamp("2026-11-03T10:55:53"))[0], {})
        self.assertEqual(len(list(Path(self.directory).glob("szse_halts/**/*.raw"))), 3)

    def test_bse_full_day_flag_does_not_infer_positive_status(self):
        observed = stamp("2026-12-07T10:00:00")
        day = "2026-12-07"
        payload = bse_response(day, [
            bse_row("920023", day), bse_row("920022", day, event="0700", comments=""),
            bse_row("920021", day, event="9001", comments="盘中临停"),
            bse_row("920029", day, comments="撤销此前停牌一天"),
        ])
        first = refresh_bse_halts(self.store, day, raw_dir=self.directory,
                                  opener=lambda *_args, **_kw: BytesIO(payload), clock=lambda: observed)
        self.assertEqual(first["observations"], 1)
        positive = {"920023.BJ": {"trade_status": "SUSPENDED"}}
        self.assertEqual(load_exchange_risk(self.store.conn, observed)[0], positive)
        self.assertEqual(load_exchange_risk(self.store.conn, observed - timedelta(seconds=1))[0], {})
        self.assertEqual(load_exchange_risk(self.store.conn, stamp("2026-12-07T15:00:00"))[0], {})

        later = observed + timedelta(minutes=1)
        empty = refresh_bse_halts(self.store, day, raw_dir=self.directory,
                                  opener=lambda *_args, **_kw: BytesIO(bse_response(day, [])),
                                  clock=lambda: later)
        self.assertEqual((empty["status"], empty["observations"]), ("SUCCESS", 0))
        self.assertEqual(load_exchange_risk(self.store.conn, later)[0], positive)

    def test_bse_missing_page_or_echo_date_never_registers_a_capture(self):
        observed = stamp("2026-12-07T10:00:00")
        day = "2026-12-07"
        seen = []
        def opener(request, **kwargs):
            index = int(parse_qs(urlsplit(request.full_url).query)["page"][0])
            seen.append(index)
            return BytesIO(bse_response(day if index == 0 else "2026-12-08",
                                        [bse_row("920023", day)], index=index, pages=2, total=2))
        bad = refresh_bse_halts(self.store, day, raw_dir=self.directory, opener=opener, clock=lambda: observed)
        self.assertEqual((bad["status"], seen), ("FAILED", [0, 1]))
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM picker_exchange_risk_capture").fetchone()[0], 0)
        historical = refresh_bse_halts(self.store, "2026-12-04", raw_dir=self.directory,
                                       opener=opener, clock=lambda: observed)
        self.assertEqual(historical["reason"], "SAME_DAY_RECEIPT_REQUIRED")
        self.assertEqual(seen, [0, 1])
