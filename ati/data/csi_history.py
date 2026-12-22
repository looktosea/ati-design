"""Archive completed CSI All Share observations from the index publisher."""
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..adapters.fuyao import RawBatch
from .asof import SHANGHAI
from .intraday_collector import DEFAULT_BENCHMARK
from .snapshot import _ohlc

ENDPOINT = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
INDEX_CODE = "000985"
SOURCE = "csindex"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def _completed_rows(payload, first, last, received_at):
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or str(payload.get("code")) != "200":
        raise ValueError("CSI historical response has no successful daily records")
    rows = {}
    for item in items:
        if (not isinstance(item, dict) or item.get("indexCode") != INDEX_CODE
                or item.get("indexNameEnAll") != "CSI All Share Index"):
            raise ValueError("CSI historical response has an unexpected index identity")
        day = date.fromisoformat(item["tradeDate"])
        if (not first <= day <= last
                or datetime.combine(day, time(15), SHANGHAI) > received_at):
            raise ValueError("CSI historical response contains an out-of-range or incomplete session")
        if not _ohlc(item):
            raise ValueError("CSI historical response contains invalid OHLC")
        values = tuple(item[key] for key in ("open", "high", "low", "close"))
        if day in rows and rows[day] != values:
            raise ValueError("CSI historical response has conflicting daily rows")
        rows[day] = values
    return rows


def refresh_csi_history(settings, store, *, start=None, end=None, recent_days=550, opener=urlopen):
    """Download the publisher's daily file and keep revisions at their actual receipt time."""
    requested = datetime.now(timezone.utc)
    local = requested.astimezone(SHANGHAI)
    completed = local.date() if local.time() >= time(15) else local.date() - timedelta(days=1)
    upper = date.fromisoformat(end) if end else completed
    if recent_days < 1:
        raise ValueError("CSI history requires a positive lookback")
    lower = date.fromisoformat(start) if start else upper - timedelta(days=recent_days - 1)
    if not lower <= upper <= completed:
        raise ValueError("CSI history requires an ordered range of completed China dates")
    sessions = {
        date.fromisoformat(row[0])
        for row in store.conn.execute("""
            SELECT calendar.trade_date
            FROM trading_calendar calendar
            LEFT JOIN source_batch batch ON batch.batch_id=calendar.source_batch_id
            WHERE calendar.is_trading_day=1 AND calendar.trade_date BETWEEN ? AND ?
              AND (calendar.source_batch_id IS NULL OR
                   (batch.status='SUCCESS' AND julianday(batch.received_at)<=julianday(?)))
        """, (lower.isoformat(), upper.isoformat(), requested.isoformat()))
    }
    if not sessions:
        raise ValueError("CSI history requires a local A-share trading calendar for the requested range")
    url = ENDPOINT + "?" + urlencode({
        "startDate": lower.strftime("%Y%m%d"),
        "endDate": upper.strftime("%Y%m%d"),
        "indexCode": INDEX_CODE,
    })
    try:
        with opener(Request(url, headers={"Accept": "application/json"}), timeout=20) as response:
            content = response.read(MAX_RESPONSE_BYTES + 1)
    except OSError as exc:
        raise RuntimeError(f"CSI historical download failed ({type(exc).__name__})") from exc
    received = datetime.now(timezone.utc)
    if len(content) > MAX_RESPONSE_BYTES:
        raise ValueError("CSI historical response exceeds the size limit")
    try:
        records = _completed_rows(json.loads(content), lower, upper, received)
    except (KeyError, TypeError, UnicodeError) as exc:
        raise ValueError("CSI historical response has malformed daily records") from exc

    # The publisher's chart response can duplicate neighboring values on a non-trading boundary.
    accepted = {day: values for day, values in records.items() if day in sessions}
    summary = {"security_id": DEFAULT_BENCHMARK, "sessions": len(accepted), "inserted": 0,
               "missing_sessions": len(sessions - accepted.keys()),
               "ignored_non_sessions": len(records) - len(accepted)}
    if not records:
        return {"status": "NO_DATA", **summary}
    digest = hashlib.sha256(content).hexdigest()
    path = (Path(settings.raw_data_dir).resolve() / SOURCE /
            f"{received:%Y/%m/%d}" / f"{digest}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    batch = RawBatch(f"csi-{digest}", SOURCE, url, None, requested, received, "SUCCESS",
                     digest, str(path), len(records), None)
    batch_id = store.insert_source_batch(batch, summary)
    with store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        latest = {
            date.fromisoformat(row[0]): tuple(row)[1:]
            for row in store.conn.execute("""
                SELECT d.trade_date, d.open, d.high, d.low, d.close
                FROM picker_daily_observation d
                JOIN source_batch b ON b.batch_id=d.source_batch_id
                WHERE d.kind='INDEX' AND d.security_id=? AND b.source_name=?
                  AND d.trade_date BETWEEN ? AND ? AND d.received_at<=?
                ORDER BY d.received_at, d.source_batch_id
            """, (DEFAULT_BENCHMARK, SOURCE, lower.isoformat(), upper.isoformat(), received.isoformat()))
        }
        values = [
            ("INDEX", DEFAULT_BENCHMARK, day.isoformat(), received.isoformat(), batch_id, *prices)
            for day, prices in sorted(accepted.items()) if latest.get(day) != prices
        ]
        cursor = store.conn.executemany("""
            INSERT OR IGNORE INTO picker_daily_observation
              (kind,security_id,trade_date,received_at,source_batch_id,open,high,low,close)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, values)
    status = "SUCCESS" if len(accepted) == len(sessions) else "PARTIAL" if accepted else "NO_DATA"
    return {**summary, "status": status, "inserted": cursor.rowcount, "source_batch_id": batch_id}
