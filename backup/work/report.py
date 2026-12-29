from pathlib import Path
import os,json,gzip,sys,re,collections
work=Path(__file__).parent
group=sys.argv[1] if len(sys.argv)>1 else 'tests'
rows=[json.loads(line) for line in (work/(group+'.jsonl')).read_text().splitlines()]
print(len(rows),collections.Counter(o['status'] for o in rows))
print('failures',collections.Counter((o.get('oracle_failure') or '')[:48] for o in rows if o.get('oracle_failure')).most_common(8))
print('gaps',collections.Counter(re.sub('^\\d+: ','',o['reason'])[:56] for o in rows if o['status']=='unsupported').most_common(16))
print('diffs',collections.Counter(o['reason'].split(':')[0][:52] for o in rows if o['status']=='different').most_common(15))
print('matched refusals',collections.Counter(o['reference_error'] for o in rows if o['status']=='equal'))
if len(sys.argv)>2:
 for o in [o for o in rows if o["status"]==sys.argv[2] and (len(sys.argv)<4 or re.search(sys.argv[3],o["name"]+' '+o["reason"]))][:int(sys.argv[4]) if len(sys.argv)>4 else 20]:
  print(o["name"],o["reason"][:220])
  if group=='tests':
   j=json.loads(next((work/'cases').glob(o["name"].split(".")[-1]+'*.json')).read_text())
   print(repr(j["source"][:380]))
  if '--details' in sys.argv:
   ref=json.load(gzip.open(work/'oracle'/(o['key']+'.gz')))[0]
   print(str(ref.get("error",ref))[:500])
