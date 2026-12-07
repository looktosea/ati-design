"""Time-ordered baselines and ablation matrix helpers."""
from __future__ import annotations
from .picker_evaluation import summarize

def time_split(rows, train_fraction=.7):
    ordered=sorted(rows,key=lambda r:str(r.get('decision_cutoff',''))); cut=max(1,min(len(ordered)-1,round(len(ordered)*train_fraction))) if len(ordered)>1 else len(ordered)
    return ordered[:cut], ordered[cut:]

def ablation_matrix(publications, evaluate, variants=None):
    variants=variants or ('TR','BR','OR','DV','TR+BR','OR+DV','TR+BR+OR+DV','MOMENTUM_BASELINE')
    out=[]
    for variant in variants:
        ev=[]
        for publication in publications:
            selected=publication if variant=='TR+BR+OR+DV' else dict(publication, candidates=[c for c in publication.get('candidates',[]) if variant=='MOMENTUM_BASELINE' or variant in c.get('strategy_labels',[]) or any(x in variant.split('+') for x in c.get('strategy_labels',[]))])
            ev.extend(evaluate(selected))
        out.append({'variant':variant,'metrics':summarize(ev),'sample_count':len(ev)})
    return out
