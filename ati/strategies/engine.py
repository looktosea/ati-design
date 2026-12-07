from statistics import mean
from .config import load_config, parameter_hash

def _unit(value):
    return max(0.0, min(1.0, float(value)))

def _bars(x): return [b for b in (x or []) if b.get('is_complete', True)]
def _ret(x,n=1):
 b=_bars(x) if x and isinstance(x[0], dict) else list(x or [])
 return b[-1].get('close',0)/b[-1-n].get('close',1)-1 if b and isinstance(b[0],dict) and len(b)>n else (b[-1]/b[-1-n]-1 if len(b)>n else 0.0)
def market_router(snapshot, policy):
 m=snapshot.get('market',{}); r=_ret(m.get('daily')); breadth=m.get('breadth')
 if r<=policy['market']['panic_return'] or (breadth is not None and breadth<=policy['market']['panic_breadth']): return 'PANIC'
 if r>=policy['market']['recovery_return'] and (breadth is not None and breadth>policy['market']['bear_breadth']): return 'RECOVERY'
 if breadth is not None and breadth<policy['market']['bear_breadth']: return 'BEAR'
 if breadth is not None and breadth>=policy['market']['bull_breadth']: return 'BULL'
 return 'SIDEWAYS'
def _risk(s):
 r=[]
 if s.get('is_st') or s.get('trade_status') not in (None,'TRADING',True): r.append('INELIGIBLE_STATUS')
 if s.get('risk_status') in ('HIGH','DELISTING','FRAUD'): r.append('RISK_EVENT')
 if s.get('quote',{}).get('last_price') is None:r.append('MISSING_PRICE')
 return not r,r
def run_strategies(snapshot, config=None, *, calibration=(), experiments=None):
 p=config or load_config(); state=market_router(snapshot,p); out={}; allc=[]
 for sid,sp in p['strategies'].items():
  route,mult=p['market']['routes'][state][sid]; rows=[]
  for s in snapshot.get('securities',[]):
   d=_bars(s.get('daily')); q=s.get('quote',{}); c=[x.get('close') for x in d if x.get('close')]; ok,rr=_risk(s); gates=[('risk',ok,rr)]; vals={}; score=0
   if len(c)>=60 and q.get('last_price') is not None:
    ma20,ma60=mean(c[-20:]),mean(c[-60:]); p0=q['last_price']; v=q.get('vwap'); late=_ret(s.get('bars_15m'))
    if sid=='TR': vals={'relative_strength':_unit(_ret(c,20)/sp['conditions']['relative_scale']),'late_relative_strength':_unit(late/sp['conditions']['late_relative_scale'] if sp['conditions']['late_relative_scale'] else 0),'pullback_quality':1}; gates += [('trend',ma20>ma60,['MA_TREND']),('vwap',v is not None and p0>v,['VWAP'])]
    elif sid=='BR': high=max(c[-21:-1]); vals={'compression':1,'breakout_quality':float(p0>=high),'trade_activity':1,'industry_strength':1}; gates += [('trend',ma20>ma60,['MA_TREND']),('breakout',p0>=high,['BREAKOUT'])]
    elif sid=='OR': loss=_ret(c,5); conf=sum((v is not None and p0>v,late>0,bool(s.get('bars_5m')))); vals={'selloff':min(1,max(0,-loss/.12)),'bias':max(0,1-p0/ma20),'oversold':1,'exhaustion':1,'late_reversal':conf/3}; gates += [('selloff',loss<=sp['conditions']['loss_5d'],['PANIC_DROP']),('confirm',conf>=sp['conditions']['minimum_confirmations'],['REVERSAL_CONFIRMATION'])]
    else:
     div=s.get('divergence',{}) or {}
     price_count=int(div.get('price_divergence_count', div.get('price_indicators', 0)) or 0)
     obv=bool(div.get('obv_bullish', div.get('obv_divergence', False)))
     lower_low=bool(div.get('price_lower_low', div.get('lower_low', False)))
     triggered=bool(div.get('triggered', False)) and price_count >= sp['conditions']['minimum_price_indicators'] and obv and lower_low
     vals={'price_divergence':min(1,price_count/3),'volume_divergence':float(obv),'resonance':float(div.get('resonance',False)),'late_reversal':float(late>0)}
     gates += [('divergence',triggered,['DIVERGENCE_TRIGGERED','PRICE_LOWER_LOW','OBV_BULLISH'])]
    score=sum(vals.get(k,0)*w for k,w in sp['weights'].items())
   eligible=snapshot.get('quality',{'status':'VALID'}).get('status')=='VALID' and route not in ('PAUSED','OBSERVE') and all(g[1] for g in gates)
   rows.append({'security_id':s.get('security_id'),'name':s.get('name'),'industry':s.get('industry'),'strategy_id':sid,'strategy_version':sp['version'],'eligible':eligible,'gates':gates,'score_components':vals,'score':score*mult,'parameter_hash':parameter_hash(p),'data_snapshot_id':snapshot.get('data_snapshot_id'),'decision_cutoff':snapshot.get('decision_cutoff')})
  rows.sort(key=lambda x:x['score'],reverse=True)
  eligible_rows = [x for x in rows if x['eligible']]
  out[sid]={'route':route,'candidates':eligible_rows[:p['max_per_strategy']],'candidate_count':len(eligible_rows)}
  allc += eligible_rows
 final=[]
 for x in sorted(allc,key=lambda z:z['score'],reverse=True):
  if len(final)>=p['max_candidates']: break
  old=next((z for z in final if z['security_id']==x['security_id']),None)
  if old: old['strategy_labels'].append(x['strategy_id']); continue
  x['strategy_labels']=[x['strategy_id']]; final.append(x)
 return {'policy_version':p['policy_version'],'factor_version':p['factor_version'],'parameter_hash':parameter_hash(p),'market_state':state,'quality':snapshot.get('quality',{}),'strategies':out,'candidates':final}
