"""Capture explicit adverse trading intervals from SZSE and BSE notices."""
from datetime import date, datetime, time, timezone
import hashlib
from html import unescape
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen

from ..adapters.fuyao import RawBatch
from .asof import SHANGHAI, timestamp
from .sse_risk import record_exchange_risk

SZSE_PAGE = "https://www.szse.cn/disclosure/notice/temp/index.html"
BSE_PAGE = "https://www.bse.cn/disclosure/tradingtips.html"
BSE_API = "https://www.bse.cn/tradingtipsController/tradingtipsExPage.do"
SZSE_FEED = "szse_halts"
BSE_FEED = "bse_halts"
BSE_CALLBACK = "ati_bse_halt"
MAX_BYTES = 600_000
MAX_SZSE_NOTICES = 6
MAX_BSE_PAGES = 4
SZSE_NOTICE = re.compile(
    r"var curHref\s*=\s*'(?P<href>\./t(?P<day>[0-9]{8})_[0-9]+\.html)'\s*;"
    r"(?:(?!var curHref).){0,500}?(?<!//)var curTitle\s*=\s*'(?P<title>[^']+)'", re.S
)
SZSE_STOCK = re.compile(r"(?:000|001|002|003|300|301)[0-9]{3}")
SZSE_CODE_IN_TEXT = re.compile(r"（([0-9]{6})）|\(([0-9]{6})\)")
CN_CLOCK = r"(?P<{name}>[0-9]{{1,2}}时[0-9]{{1,2}}分(?:[0-9]{{1,2}}秒)?)"
SZSE_HALT = re.compile(
    r"本所自今日" + CN_CLOCK.format(name="start")
    + r"起对该证券实施临时停牌[，,]\s*于" + CN_CLOCK.format(name="end") + r"复牌"
)
BSE_STOCK = re.compile(r"(?:920|4[0-9]{2}|8[0-9]{2})[0-9]{3}")
BSE_ALL_DAY = re.compile(r"(?:紧急停牌[，,])?(?:全天停牌|停牌一天|停牌1天)[。.]?")


def _now():
    return datetime.now(timezone.utc)


def _day(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _utc(day, clock):
    return timestamp(datetime.combine(day, clock, SHANGHAI)).isoformat()


def _fetch(url, public_page, deadline, opener, clock):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("exchange halt capture exceeded its time budget")
    requested = timestamp(clock())
    request = Request(url, headers={"Referer": public_page,
                                    "Accept": "text/html,application/json,application/javascript",
                                    "User-Agent": "ATI/1.0 (public exchange halt research)"})
    with opener(request, timeout=min(4, remaining)) as response:
        raw = response.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("invalid exchange halt response size")
    return url, raw, requested, timestamp(clock())


def _archive(store, root, feed, day, pages):
    batches = []
    for url, raw, requested, received in pages:
        digest = hashlib.sha256(raw).hexdigest()
        path = Path(root) / feed / day.isoformat() / f"{digest}.raw"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                temporary.write(raw)
            Path(temporary.name).replace(path)
        batches.append(store.insert_source_batch(RawBatch(
            f"{feed}-{digest}", feed, url, None, requested, received, "SUCCESS",
            digest, str(path), None, None,
        ), {"public_exchange_page": SZSE_PAGE if feed == SZSE_FEED else BSE_PAGE}))
    return batches


def _szse_links(raw, trade_day):
    text = raw.decode("utf-8")
    entries = list(SZSE_NOTICE.finditer(text))
    if not entries:
        raise ValueError("SZSE public listing did not include its notice index")
    day = trade_day.strftime("%Y%m%d")
    links = {urljoin(SZSE_PAGE, entry["href"]) for entry in entries
             if entry["day"] == day and "停牌" in entry["title"]
             and not any(asset in entry["title"] for asset in ("转债", "债", "基金", "ETF", "LOF"))}
    if len(links) > MAX_SZSE_NOTICES:
        raise ValueError("SZSE stock notices exceed this capture budget")
    return sorted(links)


def _cn_time(label):
    fields = re.findall(r"[0-9]+", label)
    return time(*(int(value) for value in fields))


def _szse_interval(raw, trade_day):
    text = raw.decode("utf-8")
    for line in re.findall(r"<p(?:\s[^>]*)?>(.*?)</p>", text, re.S | re.I):
        plain = unescape(re.sub(r"<[^>]*>", "", line))
        plain = re.sub(r"\s+", "", plain)
        match = SZSE_HALT.search(plain)
        codes = {first or second for first, second in SZSE_CODE_IN_TEXT.findall(plain)}
        if not match or len(codes) != 1:
            continue
        code = codes.pop()
        start, end = _cn_time(match["start"]), _cn_time(match["end"])
        if SZSE_STOCK.fullmatch(code) and time(9, 15) <= start < end <= time(15):
            return (f"{code}.SZ", "SUSPENDED", _utc(trade_day, start), _utc(trade_day, end))
    return None


def _bse_url(trade_day, page, security_id=""):
    day = trade_day.isoformat()
    params = [("xxfcbj[]", "2"), ("label[]", "0"), ("label[]", "2"), ("typecode", ""),
              ("companycode", security_id), ("publishDate", day), ("startTime", day), ("endTime", day),
              ("page", page), ("sortfield", "publish_date"), ("needPublishDate", "true"),
              ("isInit", "0"), ("sorttype", "desc"), ("callback", BSE_CALLBACK)]
    return BSE_API + "?" + urlencode(params)


def _bse_page(raw, trade_day, index):
    text = raw.decode("utf-8").strip()
    prefix = f"{BSE_CALLBACK}(["
    if not text.startswith(prefix):
        raise ValueError("unexpected BSE JSONP wrapper")
    decoder = json.JSONDecoder()
    pages, consumed = decoder.raw_decode(text[len(prefix):])
    remaining = text[len(prefix) + consumed:].strip()
    if not remaining.startswith(","):
        raise ValueError("missing BSE notice counters")
    counts, consumed = decoder.raw_decode(remaining[1:].lstrip())
    suffix = remaining[1:].lstrip()[consumed:]
    day = re.escape(trade_day.isoformat())
    if (not isinstance(counts, list)
            or not re.fullmatch(rf"\s*,\s*'{day}'\s*,\s*'{day}'\s*\]\)\s*;?", suffix)
            or not isinstance(pages, list) or len(pages) != 1 or not isinstance(pages[0], dict)):
        raise ValueError("unexpected BSE notice date or structure")
    page = pages[0]
    rows = page["content"]
    total, page_count = page["totalElements"], page["totalPages"]
    if (type(total) is not int or type(page_count) is not int or page["number"] != index
            or total < 0 or not 0 <= page_count <= MAX_BSE_PAGES
            or not isinstance(rows, list) or len(rows) != page["numberOfElements"]):
        raise ValueError("BSE public notice paging did not match")
    return rows, total, page_count


def _bse_intervals(rows, trade_day):
    flags = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("publishdate") != trade_day.isoformat():
            raise ValueError("BSE public notice returned a different date")
        code = row.get("companycode")
        comments = row.get("comments")
        if (row.get("typecode") != "0600" or row.get("productType") != "10"
                or not isinstance(code, str) or not BSE_STOCK.fullmatch(code)
                or not isinstance(comments, str) or not BSE_ALL_DAY.fullmatch(re.sub(r"\s+", "", comments))):
            continue
        flags.add((f"{code}.BJ", "SUSPENDED", _utc(trade_day, time(9, 30)), _utc(trade_day, time(15))))
    return sorted(flags)


def _read_szse(trade_day, deadline, opener, clock):
    listing = _fetch(SZSE_PAGE, SZSE_PAGE, deadline, opener, clock)
    pages = [listing]
    flags = []
    for url in _szse_links(listing[1], trade_day):
        notice = _fetch(url, SZSE_PAGE, deadline, opener, clock)
        pages.append(notice)
        flag = _szse_interval(notice[1], trade_day)
        if flag is not None:
            flags.append(flag)
    return pages, sorted(set(flags))


def _read_bse(trade_day, deadline, opener, clock):
    initial = _fetch(_bse_url(trade_day, 0), BSE_PAGE, deadline, opener, clock)
    pages = [initial]
    rows, total, page_count = _bse_page(initial[1], trade_day, 0)
    for index in range(1, page_count):
        page = _fetch(_bse_url(trade_day, index), BSE_PAGE, deadline, opener, clock)
        more, expected, expected_pages = _bse_page(page[1], trade_day, index)
        if (expected, expected_pages) != (total, page_count):
            raise ValueError("BSE public notice paging changed")
        pages.append(page)
        rows.extend(more)
    if len(rows) != total or len({json.dumps(row, sort_keys=True) for row in rows}) != total:
        raise ValueError("BSE public notice result incomplete")
    return pages, _bse_intervals(rows, trade_day)


def _refresh(store, trade_day, raw_dir, feed, reader, opener, clock):
    day = _day(trade_day)
    if day != timestamp(clock()).astimezone(SHANGHAI).date():
        return {"status": "BLOCKED", "feed": feed, "trade_date": day.isoformat(), "reason": "SAME_DAY_RECEIPT_REQUIRED"}
    try:
        pages, flags = reader(day, monotonic() + 12, opener, clock)
        received = max(page[-1] for page in pages)
        if any(page[-1].astimezone(SHANGHAI).date() != day for page in pages):
            raise ValueError("exchange halt capture crossed trading days")
        batches = _archive(store, raw_dir, feed, day, pages)
        record_exchange_risk(store, feed, received, day, batches, flags)
    except HTTPError as exc:
        exc.close()
        return {"status": "FAILED", "feed": feed, "trade_date": day.isoformat(), "reason": f"HTTP_{exc.code}"}
    except (KeyError, OSError, TypeError, ValueError) as exc:
        return {"status": "FAILED", "feed": feed, "trade_date": day.isoformat(), "reason": type(exc).__name__}
    return {"status": "SUCCESS", "feed": feed, "trade_date": day.isoformat(),
            "observations": len(flags), "source_batches": len(batches)}


def refresh_szse_halts(store, trade_day, *, raw_dir="data/raw", opener=urlopen, clock=_now):
    """Archive SZSE share notices with exact intraday stop and resume times."""
    return _refresh(store, trade_day, raw_dir, SZSE_FEED, _read_szse, opener, clock)


def refresh_bse_halts(store, trade_day, *, raw_dir="data/raw", opener=urlopen, clock=_now):
    """Archive BSE notices that explicitly suspend a share for the full day."""
    return _refresh(store, trade_day, raw_dir, BSE_FEED, _read_bse, opener, clock)
