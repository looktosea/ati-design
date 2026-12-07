def assess_snapshot(records, expected_min=1):
 reasons=[]
 if not records: reasons.append('NO_DATA')
 if len(records)<expected_min: reasons.append('INSUFFICIENT_COVERAGE')
 for r in records:
  if not r.get('event_time') or not r.get('received_at'): reasons.append('MISSING_TIMESTAMPS'); break
 return {'status':'VALID' if not reasons else 'BLOCKED','reasons':sorted(set(reasons)),'count':len(records)}
