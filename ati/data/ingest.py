import json
from datetime import datetime,timezone

def import_jsonl(store,path):
 n=0
 for line in open(path,encoding='utf8'):
  if line.strip():
   row=json.loads(line); store.insert_picker_bar(row); n+=1
 return n
