"""Capture the provider's current stock-to-industry relation as observed."""
from datetime import datetime
import re

from ..adapters.fuyao import FuyaoClient, FuyaoDailyLimitError
from .asof import SHANGHAI, timestamp

A_SHARE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
INDUSTRY = re.compile(r"[0-9]{6}\.TI")
BATCH_SIZE = 100


def _parse_mappings(data, codes):
    items = data.get("item") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("Fuyao industry response has no item list")
    results = {}
    for row in items:
        if not isinstance(row, dict) or row.get("thscode") not in codes:
            raise ValueError("Fuyao industry response contains an unexpected stock")
        sid = row["thscode"]
        indexes = row.get("index_list")
        if sid in results or not isinstance(indexes, list):
            raise ValueError("Fuyao industry response contains a duplicate or invalid mapping")
        industry = set()
        for item in indexes:
            if (not isinstance(item, dict) or item.get("type") != "industry"
                    or not INDUSTRY.fullmatch(item.get("thscode") or "")):
                raise ValueError("Fuyao industry response contains an invalid industry")
            industry.add(item["thscode"])
        if len(industry) == 1:
            results[sid] = (industry.pop(), "UNIQUE")
        else:
            results[sid] = (None, "AMBIGUOUS" if industry else "UNMAPPED")
    if results.keys() != set(codes):
        raise ValueError("Fuyao industry response omitted a requested stock")
    return results


def refresh_industries(settings, store, *, codes=None, client=None):
    """Use the documented industry-filtered reverse lookup, retaining changed mappings."""
    if codes is None:
        codes = [row[0] for row in store.conn.execute(
            "SELECT DISTINCT security_id FROM security_master_snapshot"
        ) if A_SHARE.fullmatch(row[0])]
    codes = sorted({code.strip().upper() for code in codes})
    if not codes or any(not A_SHARE.fullmatch(code) for code in codes):
        raise ValueError("industry refresh requires qualified A-share security codes")
    client = client if client is not None else FuyaoClient(settings)
    day = datetime.now(SHANGHAI).date().isoformat()
    batches = []
    for offset in range(0, len(codes), BATCH_SIZE):
        group = codes[offset:offset + BATCH_SIZE]
        job_id, should_run = store.begin_job(
            "picker_industry_refresh", f"picker-industry:{day}:" + ",".join(group)
        )
        if not should_run:
            batches.append({"status": "SKIPPED", "stocks": len(group)})
            continue
        try:
            envelope, batch = client.indexes_for_securities(group, kind="industry")
            mappings = _parse_mappings(envelope.data, group)
            batch_id = store.insert_source_batch(batch, {"stock_count": len(group), "type": "industry"})
            receipt = timestamp(batch.received_at).isoformat()
            inserted = 0
            with store.conn:
                for sid, mapping in mappings.items():
                    prior = store.conn.execute("""
                        SELECT index_id, status FROM picker_industry_observation
                        WHERE security_id=? AND received_at<=? ORDER BY received_at DESC LIMIT 1
                    """, (sid, receipt)).fetchone()
                    if prior is not None and tuple(prior) == mapping:
                        continue
                    store.conn.execute("INSERT INTO picker_industry_observation VALUES (?,?,?,?,?)",
                                       (sid, receipt, batch_id, *mapping))
                    inserted += 1
            result = {"status": "SUCCESS", "stocks": len(group), "inserted": inserted,
                      **{status.lower(): sum(value[1] == status for value in mappings.values())
                         for status in ("UNIQUE", "AMBIGUOUS", "UNMAPPED")}}
            store.finish_job(job_id, "SUCCESS", result)
            batches.append(result)
        except FuyaoDailyLimitError:
            result = {"status": "FAILED", "stocks": len(group), "reason": "DAILY_LIMIT"}
            store.finish_job(job_id, "FAILED", result)
            batches.append(result)
            break
        except (RuntimeError, ValueError) as exc:
            result = {"status": "FAILED", "stocks": len(group), "reason": type(exc).__name__}
            store.finish_job(job_id, "FAILED", result)
            batches.append(result)
    failures = sum(batch["status"] == "FAILED" for batch in batches)
    status = "SUCCESS" if not failures else "FAILED" if failures == len(batches) else "PARTIAL"
    return {"status": status, "requested_stocks": len(codes), "batches": batches}
