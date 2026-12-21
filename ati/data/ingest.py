"""Atomic JSONL import of verified observations and source timestamps."""
from datetime import date, datetime, time, timezone
import json
import math
from pathlib import Path
import re

from .asof import SHANGHAI, timestamp
from .snapshot import FRAMES, _ohlc

PRICE_BASES = {"RAW", "FORWARD", "BACKWARD"}
RISK_LEVELS = {"LOW", "MEDIUM", "HIGH", "DELISTING", "FRAUD", "UNKNOWN"}
SECURITY_ID = re.compile(r"[0-9]{6}\.(SH|SZ|BJ|TI|CSI)")


def _iso(value):
    return timestamp(value).isoformat()


def _number(row, key, *, required=False, positive=False):
    value = row.get(key)
    if value is None and not required:
        return
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or positive and value == 0):
        raise ValueError(f"{key} must be a finite {'positive' if positive else 'non-negative'} number")


def _common(row, now):
    if not isinstance(row, dict):
        raise ValueError("expected a JSON object")
    if not SECURITY_ID.fullmatch(row.get("security_id") or ""):
        raise ValueError("security_id must be a qualified six-digit code")
    if not isinstance(row.get("source"), str) or not row["source"].strip():
        raise ValueError("source is required")
    event = timestamp(row["event_time"])
    receipt = timestamp(row["received_at"])
    cutoff = timestamp(row.get("decision_cutoff") or receipt)
    if not event <= receipt <= cutoff <= now:
        raise ValueError("require event_time <= received_at <= decision_cutoff <= import time")
    return {**row, "event_time": event.isoformat(), "received_at": receipt.isoformat(),
            "decision_cutoff": cutoff.isoformat()}


def _bar(row):
    frame = row.get("timeframe")
    basis = row.get("price_basis", "RAW")
    if frame not in {*FRAMES, "1d"} or basis not in PRICE_BASES or frame != "1d" and basis != "RAW":
        raise ValueError("invalid timeframe or price_basis")
    if type(row.get("is_complete")) is not bool:
        raise ValueError("is_complete must be boolean")
    start, end = (timestamp(row[key]).astimezone(SHANGHAI) for key in ("bar_start", "bar_end"))
    if start.date() != end.date() or start >= end or start.second or end.second or start.microsecond or end.microsecond:
        raise ValueError("bar_start and bar_end must be on one session date and minute aligned")
    if row["is_complete"] and timestamp(row["event_time"]) < end:
        raise ValueError("complete bar is only available once the interval ends")
    if timestamp(row["event_time"]) < start:
        raise ValueError("bar event precedes the interval")
    if frame == "1d":
        if (start.time(), end.time()) != (time(9, 30), time(15)):
            raise ValueError("daily bars must cover 09:30–15:00 China time")
    else:
        session = next((begin for begin, finish in ((time(9, 30), time(11, 30)), (time(13), time(15)))
                        if begin <= start.time() < end.time() <= finish), None)
        length = (end - start).total_seconds()
        minute = start.hour * 60 + start.minute
        if (session is None or length != FRAMES[frame] * 60
                or (minute - session.hour * 60 - session.minute) % FRAMES[frame]):
            raise ValueError("intraday bars must align to their trading session and timeframe")
    for key in ("open", "high", "low", "close"):
        _number(row, key, required=True, positive=True)
    if not _ohlc(row):
        raise ValueError("OHLC range is inconsistent")
    for key in ("volume_shares", "turnover_cny"):
        _number(row, key, required=True)
    for key in ("prev_close", "limit_up", "limit_down"):
        _number(row, key, positive=True)
    return {**row, "bar_start": _iso(start), "bar_end": _iso(end), "price_basis": basis}


def _market_fields(row):
    if row.get("kind", "STOCK") not in {"STOCK", "INDEX"}:
        raise ValueError("kind must be STOCK or INDEX")
    if row.get("is_st") is not None and type(row["is_st"]) is not bool:
        raise ValueError("is_st must be boolean if supplied")
    if row.get("risk_status") is not None and row["risk_status"] not in RISK_LEVELS:
        raise ValueError("invalid risk_status")
    for key in ("limit_up", "limit_down"):
        _number(row, key, positive=True)
    if row.get("limit_up") and row.get("limit_down") and row["limit_up"] <= row["limit_down"]:
        raise ValueError("limit_up must exceed limit_down")


def _identity(row):
    _market_fields(row)
    if row["security_id"].split(".")[1] not in {"SH", "SZ", "BJ"}:
        raise ValueError("identity requires an A-share security")
    valid_from = _iso(row["valid_from"])
    valid_to = _iso(row["valid_to"]) if row.get("valid_to") else None
    if valid_to and timestamp(valid_to) <= timestamp(valid_from):
        raise ValueError("valid_to must be after valid_from")
    if row.get("listed_date"):
        date.fromisoformat(row["listed_date"])
    if not row.get("name"):
        raise ValueError("identity name is required")
    return {**row, "valid_from": valid_from, "valid_to": valid_to,
            "exchange": row["security_id"].split(".")[1]}


def _quote(row):
    _market_fields(row)
    for key in ("last_price", "prev_close", "high", "low", "open"):
        _number(row, key, required=key == "last_price", positive=True)
    for key in ("volume_shares", "turnover_cny"):
        _number(row, key, required=row.get("kind", "STOCK") == "STOCK")
    volume = row.get("volume_shares")
    amount = row.get("turnover_cny")
    return {**row, "vwap": amount / volume if volume and amount else None}


def _upsert(conn, table, row, keys, fields):
    packed = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    values = [row[field] for field in fields] + [packed]
    columns = ",".join((*fields, "payload_json"))
    cursor = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({','.join('?' for _ in values)}) ON CONFLICT DO NOTHING", values)
    if cursor.rowcount == 0:
        old = conn.execute(f"SELECT payload_json FROM {table} WHERE " + " AND ".join(f"{key} = ?" for key in keys),
                           [row[key] for key in keys]).fetchone()
        if old is None or json.loads(old["payload_json"]) != row:
            raise ValueError("conflicting observation at the same source and receipt timestamp")
        return "unchanged"
    return "inserted"


def import_jsonl(store, path):
    """Stream one atomic archive transaction without trusting a provider's inferred availability."""
    now = datetime.now(timezone.utc)
    sources = ("event_time", "received_at", "source")
    outcomes = {"inserted": 0, "unchanged": 0}
    with Path(path).open(encoding="utf-8") as stream, store.conn:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = _common(json.loads(line), now)
                record_type = row.get("record_type", "bar")
                if record_type == "bar":
                    row = _bar(row)
                    keys = ("security_id", "timeframe", "bar_start", "source", "price_basis", "received_at")
                    fields = (*keys, "bar_end", "event_time", "decision_cutoff", "is_complete")
                    table = "picker_bar"
                elif record_type == "identity":
                    row = _identity(row)
                    keys = ("security_id", "valid_from", "source", "received_at")
                    fields = (*keys, "valid_to", "event_time")
                    table = "picker_identity"
                elif record_type == "quote":
                    row = _quote(row)
                    keys = ("security_id", *sources)
                    fields = keys
                    table = "picker_quote"
                else:
                    raise ValueError("record_type must be bar, quote or identity")
                outcomes[_upsert(store.conn, table, row, keys, fields)] += 1
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"line {number}: {exc}") from exc
    return outcomes
