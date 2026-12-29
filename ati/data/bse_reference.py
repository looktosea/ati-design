"""Dated BSE static reference observations from the first-party security page."""
from datetime import date, datetime, time, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..adapters.fuyao import RawBatch
from .asof import SHANGHAI, timestamp

ENDPOINT = "https://www.bse.cn/nqxxController/nqxxInfo.do"
SOURCE = "bse_static_reference"
CODE = re.compile(r"[0-9]{6}\.BJ")
SUSPENSION_FLAGS = {"F", "T", "H"}
REFERENCE_STATUSES = {"N", "Y", "D", "I", "F"}
MAX_RESPONSE = 64 * 1024


def _decimal(value):
    return Decimal(str(value)) if type(value) in (int, float) else Decimal("NaN")


def parse_reference(content, security_id, day, receipt):
    """Require the exact stock, reference date, and source update timestamp."""
    value = re.fullmatch(rb"\s*(?:null|[a-zA-Z_$][a-zA-Z_$0-9]*)\((.*)\);?\s*", content, re.DOTALL)
    if value is None:
        raise ValueError("BSE reference response is not JSONP")
    decoded = json.loads(value[1])
    if not isinstance(decoded, list):
        raise ValueError("BSE reference response is not a list")
    rows = [entry for entry in decoded if isinstance(entry, dict) and "xxzqdm" in entry]
    if len(rows) != 1 or rows[0]["xxzqdm"] != security_id[:-3]:
        raise ValueError("BSE reference did not resolve the exact requested security")
    row = rows[0]
    if (row.get("xxjsrq") != day.strftime("%Y%m%d") or row.get("xxfcbj") != "2"
            or row.get("xxhbzl") != "00" or row.get("xxzqjb") != "T"):
        raise ValueError("BSE reference is not the requested day's RMB exchange-listed stock")
    update = str(row.get("xxgxsj", "")).zfill(6)
    if not re.fullmatch(r"[0-9]{6}", update) or update == "000000":
        raise ValueError("BSE reference has no usable update time")
    clock = time.fromisoformat(update)
    event = datetime.combine(day, clock, SHANGHAI)
    if event > receipt:
        raise ValueError("BSE reference is from after receipt")
    status, suspended = row.get("xxzrzt"), row.get("xxtpbz")
    if status not in REFERENCE_STATUSES or suspended not in SUSPENSION_FLAGS:
        raise ValueError("BSE reference has an unknown trading or suspension state")
    listed_date = date.fromisoformat(row["fxssrq"]) if row.get("fxssrq") else None
    up, down = _decimal(row.get("xxztjg")), _decimal(row.get("xxdtjg"))
    tick = _decimal(row.get("xxjgdw"))
    # Neither the opening status nor a finance site's trading-method label is a live status.
    # Exchange sentinels encode unrestricted days rather than executable prices.
    name = row.get("xxzqjc")
    if (status != "N" or row.get("xxzrlx") != "B" or listed_date == day
            or isinstance(name, str) and name.upper().strip().startswith(("ST", "*ST", "退市"))):
        limit_status = "NOT_APPLICABLE"
    elif not isinstance(name, str) or not name.strip() or listed_date is None or listed_date > day:
        limit_status = "UNVERIFIED"
    elif up == Decimal("99999.99") or down == 0:
        limit_status = "NO_BILATERAL_LIMIT"
    elif (up.is_finite() and down.is_finite() and tick.is_finite()
          and 0 < down < up < Decimal("99999.99") and tick > 0
          and up % tick == 0 and down % tick == 0):
        limit_status = "VERIFIED"
    else:
        limit_status = "UNVERIFIED"
    if limit_status != "VERIFIED":
        up = down = None
    return {
        "security_id": security_id, "trade_date": day.isoformat(),
        "event_time": timestamp(event).isoformat(), "received_at": timestamp(receipt).isoformat(),
        "limit_up": float(up) if up is not None else None,
        "limit_down": float(down) if down is not None else None,
        "limit_status": limit_status,
        "suspension_flag": suspended, "reference_status": status,
        "listed_date": listed_date.isoformat() if listed_date else None,
    }


def load_references(conn, cutoff):
    cutoff = timestamp(cutoff)
    day = cutoff.astimezone(SHANGHAI).date().isoformat()
    rows = conn.execute("""
        SELECT * FROM picker_bse_reference
        WHERE trade_date=? AND event_time<=? AND received_at<=?
        ORDER BY event_time, received_at
    """, (day, cutoff.isoformat(), cutoff.isoformat()))
    references = {row["security_id"]: dict(row) for row in rows}
    return references, {row["source_batch_id"] for row in references.values()}


def _archive(settings, store, url, content, requested, received, row):
    digest = hashlib.sha256(content).hexdigest()
    path = (Path(settings.raw_data_dir).resolve() / SOURCE /
            row["trade_date"] / f"{digest}.jsonp")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    batch = RawBatch(
        f"bse-ref-{digest}", SOURCE, url, None, requested, received, "SUCCESS",
        digest, str(path), 1, timestamp(row["event_time"]),
    )
    batch_id = store.insert_source_batch(batch, {"security_id": row["security_id"], "trade_date": row["trade_date"]})
    keys = ("security_id", "trade_date", "event_time", "received_at", "limit_up", "limit_down", "limit_status",
            "suspension_flag", "reference_status", "listed_date")
    store.write(lambda: store.conn.execute("""
        INSERT INTO picker_bse_reference
          (security_id,trade_date,event_time,received_at,limit_up,limit_down,limit_status,
           suspension_flag,reference_status,listed_date,source_batch_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING
    """, (*[row[key] for key in keys], batch_id)))


def refresh_bse_reference(settings, store, *, codes=None, trade_date=None, opener=urlopen, gap=1.0):
    """Fetch one current-day reference per listed BSE code; retry only unresolved rows."""
    today = datetime.now(SHANGHAI).date()
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date or today
    if day != today or gap < 0:
        raise ValueError("BSE reference source is current-day only and requires a non-negative request gap")
    calendar = store.conn.execute("SELECT is_trading_day FROM trading_calendar WHERE trade_date=?",
                                  (day.isoformat(),)).fetchone()
    if not calendar:
        return {"status": "FAILED", "trade_date": day.isoformat(), "reason": "TRADING_DAY_UNVERIFIED"}
    if not calendar[0]:
        return {"status": "SKIPPED", "trade_date": day.isoformat(), "reason": "NON_TRADING_DAY"}
    if codes is None:
        codes = [row[0] for row in store.conn.execute("""
            SELECT DISTINCT security_id FROM security_master_snapshot WHERE security_id LIKE '%.BJ'
        """)]
    universe = sorted({code.strip().upper() for code in codes})
    if not universe or any(not CODE.fullmatch(code) for code in universe):
        raise ValueError("BSE reference requires qualified Beijing-listed stock codes")
    known, _ = load_references(store.conn, datetime.now(timezone.utc))
    pending = [sid for sid in universe if sid not in known or known[sid]["limit_status"] == "UNVERIFIED"]
    failed = {}
    deferred = 0
    for index, sid in enumerate(pending):
        if index:
            sleep(gap)
        requested = datetime.now(timezone.utc)
        if requested.astimezone(SHANGHAI).date() != day:
            deferred = len(pending) - index
            break
        url = ENDPOINT + "?" + urlencode({"siteId": 6, "xxzqdm": sid[:-3]})
        headers = {
            "Accept": "application/javascript, application/json",
            "User-Agent": "ATI/1.0 (public exchange reference research)",
            "Referer": "https://www.bse.cn/products/neeq_listed_companies/company_time_sharing.html?"
                       + urlencode({"companyCode": sid[:-3], "typename": "G"}),
        }
        try:
            with opener(Request(url, headers=headers), timeout=8) as response:
                content = response.read(MAX_RESPONSE + 1)
            received = datetime.now(timezone.utc)
            if received.astimezone(SHANGHAI).date() != day:
                deferred = len(pending) - index
                break
            if len(content) > MAX_RESPONSE:
                raise ValueError("BSE reference response exceeds its expected size")
            row = parse_reference(content, sid, day, received)
            _archive(settings, store, url, content, requested, received, row)
            known[sid] = row
            if row["limit_status"] == "UNVERIFIED":
                failed[sid] = "UNVERIFIED_LIMIT_FIELDS"
        except HTTPError as exc:
            failed[sid] = f"HTTP_{exc.code}"
            exc.close()
            if exc.code in (401, 403, 429, 503):
                deferred = len(pending) - index - 1
                break
        except (OSError, ValueError, TypeError, ArithmeticError) as exc:
            failed[sid] = type(exc).__name__
    available = [known[sid] for sid in universe if sid in known]
    status = "SUCCESS" if len(available) == len(universe) and not failed and not deferred else "PARTIAL" if available else "FAILED"
    return {
        "status": status, "trade_date": day.isoformat(), "requested": len(universe),
        "available": len(available), "with_limits": sum(row["limit_up"] is not None for row in available),
        "morning_halts": sum(row["suspension_flag"] in {"T", "H"} for row in available),
        "without_bilateral_limit": sum(row["limit_status"] == "NO_BILATERAL_LIMIT" for row in available),
        "failed_count": len(failed), "deferred": deferred,
        "failure_examples": list(failed.items())[:10],
    }
