"""Keep ordering comparisons independent of the source's ISO timestamp offset."""
from datetime import datetime, timezone

from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def timestamp(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Picker timestamps must include an offset")
    return stamp.astimezone(timezone.utc)


def eligible(record, cutoff):
    try:
        cutoff = timestamp(cutoff)
        event = timestamp(record["event_time"])
        receipt = timestamp(record["received_at"])
        recorded_cutoff = timestamp(record.get("decision_cutoff") or receipt)
    except (KeyError, TypeError, ValueError):
        return False
    return event <= receipt <= cutoff and recorded_cutoff <= cutoff


def filter_asof(records, cutoff):
    return [record for record in records if eligible(record, cutoff)]


def complete_bars(records, cutoff):
    cutoff = timestamp(cutoff)
    complete = []
    for record in filter_asof(records, cutoff):
        if record.get("is_complete") not in (1, True):
            continue
        try:
            start = timestamp(record["bar_start"])
            end = timestamp(record["bar_end"])
            event = timestamp(record["event_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if start < end <= event <= cutoff:
            complete.append(record)
    return complete
