"""Point-in-time evaluation for picker publications.

Only complete bars received by the decision cutoff are eligible for entry. Missing
or limit-locked prices remain explicit statuses and are never converted to zero.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from statistics import mean, median

@dataclass(frozen=True)
class Evaluation:
    security_id: str
    horizon_days: int
    status: str
    reference_price: float | None
    exit_price: float | None
    gross_return: float | None
    net_return: float | None
    mae: float | None
    mfe: float | None
    reason: str | None = None

def _dt(v):
    return datetime.fromisoformat(str(v).replace('Z','+00:00'))

def evaluate_candidate(candidate, bars, *, decision_cutoff, horizon_days=3, cost_bps=30.0, entry_delay_bars=1):
    sid = candidate.get('security_id') or candidate.get('ticker')
    eligible = [b for b in bars if b.get('is_complete', False) and _dt(b['event_time']) <= _dt(decision_cutoff) and _dt(b.get('received_at', b['event_time'])) <= _dt(decision_cutoff)]
    eligible.sort(key=lambda b: b['event_time'])
    future = [b for b in bars if b.get('is_complete', False) and _dt(b['event_time']) > _dt(decision_cutoff)]
    future.sort(key=lambda b: b['event_time'])
    entry = future[entry_delay_bars - 1] if len(future) >= entry_delay_bars else None
    if entry is None or entry.get('close') is None:
        return Evaluation(sid, horizon_days, 'ENTRY_UNCERTAIN', None, None, None, None, None, None, 'NO_COMPLETE_ENTRY_BAR')
    if entry.get('trade_status') in ('SUSPENDED','LIMIT_DOWN','UNTRADABLE') or entry.get('last_price') is None and entry.get('close') is None:
        return Evaluation(sid, horizon_days, 'UNTRADEABLE', None, None, None, None, None, None, 'ENTRY_UNTRADABLE')
    entry_price = float(entry.get('close', entry.get('last_price')))
    endpoint = future[entry_delay_bars - 1 + horizon_days - 1] if len(future) >= entry_delay_bars + horizon_days - 1 else None
    if endpoint is None or endpoint.get('close') is None:
        return Evaluation(sid, horizon_days, 'DATA_UNRESOLVED', entry_price, None, None, None, None, None, 'NO_COMPLETE_ENDPOINT')
    window = future[entry_delay_bars - 1:entry_delay_bars - 1 + horizon_days]
    closes = [float(x['close']) for x in window if x.get('close') is not None]
    if not closes or entry_price <= 0:
        return Evaluation(sid, horizon_days, 'DATA_UNRESOLVED', entry_price, None, None, None, None, None, 'INVALID_PRICES')
    gross = float(endpoint['close']) / entry_price - 1
    cost = 2 * float(cost_bps) / 10000
    return Evaluation(sid, horizon_days, 'EVALUATED', entry_price, float(endpoint['close']), gross, gross-cost, min(x/entry_price-1 for x in closes), max(x/entry_price-1 for x in closes))

def evaluate_publication(publication, bars_by_security, *, decision_cutoff=None, horizons=(1,3,5), cost_bps=30.0):
    cutoff = decision_cutoff or publication['decision_cutoff']
    results=[]
    for candidate in publication.get('candidates', []):
        sid=candidate.get('security_id') or candidate.get('ticker')
        for horizon in horizons:
            results.append(evaluate_candidate(candidate, bars_by_security.get(sid, []), decision_cutoff=cutoff, horizon_days=horizon, cost_bps=cost_bps))
    return results

def summarize(evaluations):
    done=[e for e in evaluations if e.status=='EVALUATED' and e.net_return is not None]
    returns=[e.net_return for e in done]
    wins=[x for x in returns if x>0]
    return {'count':len(evaluations),'evaluated':len(done),'mean_net_return':mean(returns) if returns else None,'median_net_return':median(returns) if returns else None,'win_rate':len(wins)/len(returns) if returns else None,'mean_mae':mean(e.mae for e in done) if done else None,'mean_mfe':mean(e.mfe for e in done) if done else None}
