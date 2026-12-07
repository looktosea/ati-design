import hashlib,json
from datetime import datetime,timezone
from .data.quality import assess_snapshot

def run_picker(store, decision_cutoff, *, mode='REPLAY', scope_id=None, config=None, calibration=(), experiments=None, snapshot=None):
 from ati.strategies import run_strategies
 snap=snapshot or {'decision_cutoff':decision_cutoff,'mode':mode,'scope_id':scope_id,'securities':[]}
 snap['decision_cutoff']=decision_cutoff; snap.setdefault('quality',assess_snapshot(snap.get('securities',[])))
 snap.setdefault('data_snapshot_id','snap-'+hashlib.sha256(json.dumps(snap,sort_keys=True,default=str).encode()).hexdigest()[:16]); store.save_picker_snapshot(snap)
 if snap['quality']['status']!='VALID': result={'status':'BLOCKED','candidates':[],'quality':snap['quality']}
 else: result=run_strategies(snap,config,calibration=calibration,experiments=experiments)
 pid='pub-'+hashlib.sha256((snap['data_snapshot_id']+decision_cutoff+mode).encode()).hexdigest()[:16]; pub={'publication_id':pid,'data_snapshot_id':snap['data_snapshot_id'],'decision_cutoff':decision_cutoff,'published_at':decision_cutoff if mode=='REPLAY' else datetime.now(timezone.utc).isoformat(),'mode':mode,'status':result.get('status','VALID'),'candidates':result.get('candidates',[]),'quality':snap['quality']}; store.publish_picker(pub); return pub

def list_publications(store, limit=50): return [dict(r) for r in store.conn.execute('SELECT * FROM picker_publication ORDER BY created_at DESC LIMIT ?', (limit,))]
def get_publication(store, publication_id):
 r=store.conn.execute('SELECT * FROM picker_publication WHERE publication_id=?',(publication_id,)).fetchone(); return json.loads(r['payload_json']) if r else None
