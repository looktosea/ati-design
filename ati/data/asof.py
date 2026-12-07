from datetime import datetime, timezone

def _dt(v):
 if isinstance(v,datetime): return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
 return datetime.fromisoformat(str(v).replace('Z','+00:00'))
def eligible(record, cutoff):
 c=_dt(cutoff); return _dt(record.get('event_time')) <= c and _dt(record.get('received_at')) <= c and (record.get('decision_cutoff') is None or _dt(record['decision_cutoff']) <= c)
def filter_asof(records, cutoff): return [r for r in records if eligible(r,cutoff)]
def complete_bars(records, cutoff): return [r for r in filter_asof(records,cutoff) if r.get('is_complete') is True or r.get('is_complete')==1]
