"""Capture the Shanghai Stock Exchange's public adverse status evidence."""
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..adapters.fuyao import RawBatch
from .asof import SHANGHAI, timestamp

URL = "https://query.sse.com.cn/commonSoaQuery.do"
MAIN_RISK_PAGE = "https://www.sse.com.cn/disclosure/listedinfo/riskplate/"
STAR_RISK_PAGE = "https://star.sse.com.cn/disclosure/listedinfo/starriskplate/"
SUSPENSION_PAGE = "https://www.sse.com.cn/disclosure/dealinstruc/suspension/stock/"
STOCK_CODE = re.compile(r"6[0-9]{5}")
RISK_FEEDS = {
    "sse_main_warning": {"sqlId": "PL_SSGSXX_FXJSBGPLB", "domesticIndicator": "S", "productType": "0"},
    "sse_main_delisting": {"sqlId": "PL_SSGSXX_FXJSBGPLB", "domesticIndicator": "P", "productType": "0"},
    "sse_star_warning": {"sqlId": "SSE_PL_SSGSXX_KCBFXTS_L", "type": "0"},
    "sse_star_delisting": {"sqlId": "SSE_PL_SSGSXX_KCBFXTS_L", "type": "1"},
}
HALT_FEED = "sse_suspension"


def _utc(day, clock):
    return timestamp(datetime.combine(day, clock, SHANGHAI)).isoformat()


def _flags(feed, rows, day):
    flags = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("unexpected SSE risk row")
        if feed != HALT_FEED:
            star = feed.startswith("sse_star")
            key, name_key = ("secCode", "secNameCn") if star else ("INSTRUMENT_ID", "INSTRUMENT_SHORT")
            code, name = row.get(key), row.get(name_key)
            if isinstance(code, str) and re.fullmatch(r"900[0-9]{3}", code):
                continue  # The main-board risk list also includes B shares.
            if not isinstance(code, str) or not STOCK_CODE.fullmatch(code) or not isinstance(name, str):
                raise ValueError("unexpected SSE listed security")
            flag = "DELISTING" if feed.endswith("delisting") else ("ST" if name.lstrip().upper().startswith(("ST", "*ST")) else "RISK_ALERT")
            flags.add((f"{code}.SH", flag, _utc(day, time.min), _utc(day, time(15))))
        else:
            code = row.get("productCode")
            if not isinstance(code, str) or not STOCK_CODE.fullmatch(code) or row.get("controlType") != "TR":
                continue
            start = date.fromisoformat(row["startStopDate"])
            end = date.fromisoformat(row["endStopDate"]) if row.get("endStopDate") else None
            if start > day or end and end < day:
                continue
            clocks = {"WH": (time(9, 30), time(15)), "AM": (time(9, 30), time(11, 30)),
                      "PM": (time(13), time(15)), "930": (time(9, 30), time(10, 30))}
            period = clocks.get(row.get("stopTime"))
            if period is None and row.get("type") == "LXTP" and start < day and (end is None or end > day):
                # A fully interior day of an explicitly continuous suspension.
                period = clocks["WH"]
            if period is not None:
                flags.add((f"{code}.SH", "SUSPENDED", _utc(day, period[0]), _utc(day, period[1])))
    return sorted(flags)


def _fetch(params, deadline, opener, clock, *, public_page):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("SSE risk capture time budget exhausted")
    requested = timestamp(clock())
    url = URL + "?" + urlencode(params)
    headers = {"Referer": public_page, "Accept": "application/json",
               "User-Agent": "ATI/1.0 (public exchange risk research)",
               "Cache-Control": "no-cache"}
    with opener(Request(url, headers=headers), timeout=min(4, remaining)) as response:
        data = response.read(1_000_001)
        date_header = response.headers.get("Date")
        age = response.headers.get("Age", "0")
    received = timestamp(clock())
    if len(data) > 1_000_000 or not date_header or int(age) > 180:
        raise ValueError("unverified SSE response freshness")
    server = parsedate_to_datetime(date_header)
    if abs(received - server) > timedelta(minutes=3) or server.astimezone(SHANGHAI).date() != received.astimezone(SHANGHAI).date():
        raise ValueError("stale SSE response")
    payload = json.loads(data)
    if (not isinstance(payload, dict) or payload.get("sqlId") != params["sqlId"]
            or payload.get("actionErrors") or payload.get("fieldErrors")
            or not isinstance(payload.get("result"), list)):
        raise ValueError("SSE returned unexpected risk data")
    return url, public_page, data, payload, requested, received


def _archive(store, settings, page):
    url, public_page, data, payload, requested, received = page
    digest = hashlib.sha256(data).hexdigest()
    path = Path(settings.raw_data_dir) / "sse_risk" / received.date().isoformat() / f"{digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        temporary = path.with_suffix(f".{received.strftime('%H%M%S%f')}.tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
    return store.insert_source_batch(RawBatch(
        f"sse-risk-{digest}", "sse_official_risk", url, None, requested, received,
        "SUCCESS", digest, str(path), len(payload["result"]), None,
    ), {"public_page": public_page, "purpose": "adverse exchange risk research"})


def record_exchange_risk(store, feed, received_at, trade_date, source_batch_ids, flags):
    """Persist one complete exchange observation without overwriting earlier receipts."""
    received = timestamp(received_at)
    trade_day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    batches = list(dict.fromkeys(source_batch_ids))
    if not batches or received.astimezone(SHANGHAI).date() != trade_day:
        raise ValueError("exchange risk evidence must have same-day receipt and source batches")
    received_text = received.isoformat()
    normalized = []
    for sid, flag, valid_from, valid_to in flags:
        start = timestamp(valid_from)
        end = timestamp(valid_to)
        if (not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", sid)
                or flag not in {"RISK_ALERT", "ST", "DELISTING", "SUSPENDED"}
                or start.astimezone(SHANGHAI).date() != trade_day
                or not start < end <= datetime.combine(trade_day, time(15), SHANGHAI)):
            raise ValueError("exchange risk evidence must have a qualified stock and same-session interval")
        normalized.append((feed, received_text, batches[0], sid, flag, start.isoformat(), end.isoformat()))

    def persist():
        store.conn.executemany("INSERT OR IGNORE INTO picker_exchange_risk_capture VALUES (?,?,?,?)",
                               [(feed, received_text, trade_day.isoformat(), batch) for batch in batches])
        store.conn.executemany("INSERT OR IGNORE INTO picker_exchange_risk_flag VALUES (?,?,?,?,?,?,?)", normalized)

    store.write(persist)


def capture_sse_risk(settings, store, *, opener=urlopen, clock=lambda: datetime.now(timezone.utc)):
    """Return feed coverage, preserving adverse evidence from complete official results."""
    day = timestamp(clock()).astimezone(SHANGHAI).date()
    deadline = monotonic() + 18
    counts, failures = {}, {}
    start = (day - timedelta(days=45)).strftime("%Y%m%d")
    halt_params = {"sqlId": "GW_PL_JYTS_TFPXX", "isPagination": "true", "pageHelp.pageSize": "25",
                   "startStopDate": start, "endStopDate": day.strftime("%Y%m%d"), "productCode": "", "keyWords": ""}
    feeds = {**RISK_FEEDS, HALT_FEED: halt_params}
    http_stop = None
    for feed, params in feeds.items():
        if http_stop is not None:
            failures[feed] = "REQUESTS_STOPPED"
            continue
        try:
            is_halt = feed == HALT_FEED
            request = {**params, "pageHelp.pageNo": "1"} if is_halt else params
            public_page = SUSPENSION_PAGE if is_halt else STAR_RISK_PAGE if feed.startswith("sse_star") else MAIN_RISK_PAGE
            page = _fetch(request, deadline, opener, clock, public_page=public_page)
            pages = [page]
            payload = page[3]
            help_values = payload.get("pageHelp") or {}
            page_count = int(help_values["pageCount"])
            total = int(help_values["total"])
            if page_count > (8 if is_halt else 1) or total < 0:
                raise ValueError("SSE risk pagination exceeds bounded capture")
            for index in range(2, page_count + 1):
                following = _fetch({**params, "pageHelp.pageNo": str(index)}, deadline, opener, clock,
                                   public_page=public_page)
                paging = following[3]["pageHelp"]
                if int(paging["pageNo"]) != index or int(paging["total"]) != total or int(paging["pageCount"]) != page_count:
                    raise ValueError("SSE risk pagination changed during capture")
                pages.append(following)
            rows = [row for part in pages for row in part[3]["result"]]
            if len(rows) != total or any(part[-1].astimezone(SHANGHAI).date() != day for part in pages):
                raise ValueError("SSE risk snapshot incomplete or rolls across dates")
            # Repeated pages can add apparent coverage; second copies within a page are also abnormal.
            if len({json.dumps(row, sort_keys=True) for row in rows}) != len(rows):
                raise ValueError("SSE risk returned duplicate observations")
            flags = _flags(feed, rows, day)
            batches = [_archive(store, settings, source_page) for source_page in pages]
            record_exchange_risk(store, feed, pages[-1][-1], day, batches, flags)
            counts[feed] = len(flags)
        except HTTPError as exc:
            exc.close()
            failures[feed] = f"HTTP_{exc.code}"
            if exc.code in (401, 403, 429):
                http_stop = exc.code
        except (OSError, TypeError, ValueError, KeyError) as exc:
            failures[feed] = type(exc).__name__
    status = "SUCCESS" if not failures else "PARTIAL" if counts else "FAILED"
    return {"status": status, "trade_date": day.isoformat(), "observations": counts, "failures": failures}


def load_exchange_risk(conn, cutoff):
    cutoff = timestamp(cutoff)
    feed_day = cutoff.astimezone(SHANGHAI).date().isoformat()
    moment = cutoff.isoformat()
    rows = conn.execute("""
        WITH relevant AS (
            SELECT feed, MAX(received_at) AS received_at FROM picker_exchange_risk_capture
            WHERE trade_date=? AND received_at <= ? GROUP BY feed
            UNION
            -- These two feeds are events, so absence from a later page says
            -- nothing about an earlier still-active exchange notice.
            SELECT f.feed, f.received_at FROM picker_exchange_risk_flag f
            JOIN picker_exchange_risk_capture c USING(feed, received_at, source_batch_id)
            WHERE c.trade_date=? AND f.feed IN ('szse_halts','bse_halts')
              AND f.received_at <= ? AND f.valid_from <= ? AND f.valid_to > ?
        )
        SELECT c.source_batch_id, f.security_id, f.flag
        FROM relevant JOIN picker_exchange_risk_capture c USING(feed, received_at)
        LEFT JOIN picker_exchange_risk_flag f
          ON f.feed=c.feed AND f.received_at=c.received_at AND f.source_batch_id=c.source_batch_id
          AND f.valid_from <= ? AND f.valid_to > ?
    """, (feed_day, moment, feed_day, moment, moment, moment, moment, moment))
    flags, batches = {}, set()
    for source, sid, flag in rows:
        batches.add(source)
        if sid is not None:
            values = flags.setdefault(sid, {})
            if flag == "SUSPENDED":
                values["trade_status"] = "SUSPENDED"
            elif flag == "DELISTING":
                values["risk_status"] = "DELISTING"
            else:
                values.setdefault("risk_status", "HIGH")
                if flag == "ST":
                    values["is_st"] = True
    return flags, batches
