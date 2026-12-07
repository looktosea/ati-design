"""Small persistence helpers for strategy runs, approvals and experiments."""
from __future__ import annotations
import json, hashlib
from datetime import datetime, timezone

def _now(): return datetime.now(timezone.utc).isoformat()
def _json(v): return json.dumps(v or {}, ensure_ascii=False, sort_keys=True)
def parameter_hash(config): return hashlib.sha256(_json(config).encode()).hexdigest()

def record_run(store, result, *, decision_cutoff, mode='REPLAY', data_snapshot_id=None, policy_id=None):
    run_id = 'run-' + hashlib.sha256((str(decision_cutoff)+_json(result)).encode()).hexdigest()[:24]
    quality = result.get('quality', 'VALID')
    quality_status = quality.get('status', 'VALID') if isinstance(quality, dict) else str(quality)
    data_snapshot_id = data_snapshot_id or result.get('data_snapshot_id')
    store.conn.execute("INSERT OR REPLACE INTO strategy_run(run_id,policy_id,mode,data_snapshot_id,decision_cutoff,market_state,quality,status,result_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (run_id,policy_id,mode,data_snapshot_id,decision_cutoff,result.get('market_state'),quality_status,'SUCCESS',_json(result),_now()))
    for c in result.get('candidates',[]):
        sid=str(c.get('security_id') or c.get('ticker') or c.get('code')); strategies=c.get('strategies') or c.get('strategy_ids') or [c.get('strategy_id','UNKNOWN')]
        for strategy in strategies:
            if isinstance(strategy,dict): strategy=strategy.get('strategy_id') or strategy.get('id')
            store.conn.execute("INSERT OR REPLACE INTO candidate_gate_result VALUES (?,?,?,?,?,?,?)", (run_id,sid,str(strategy),1,_json(c.get('failure_reasons',[])),_json(c)))
    store.conn.commit(); return run_id

def record_review(store, *, review_id, reviewer, decision, publication_id=None, security_id=None, note=None, reason=None):
    store.conn.execute("INSERT OR REPLACE INTO manual_review VALUES (?,?,?,?,?,?,?,?)", (review_id,publication_id,security_id,reviewer,decision,note,_json(reason),_now())); store.conn.commit()

def approve_policy(store, policy_id, reviewer, note=''):
    now=_now(); cur=store.conn.execute("UPDATE strategy_policy SET status='APPROVED',approved_by=?,approved_at=?,approval_note=? WHERE policy_id=? AND status='PENDING'", (reviewer,now,note,policy_id)); store.conn.commit(); return cur.rowcount
