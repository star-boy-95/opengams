import os,json,gzip,sys
from pathlib import Path
w=Path(os.environ["WORK"])/"private"
j=w/'manage'/('job-'+sys.argv[1])
cols,rows,used=json.loads((w/('row'+sys.argv[1]+'.json')).read_bytes())
with gzip.open(j/'expected.gz') as f:ref=json.load(f)[0]
rec=ref["solves"][0]
def norm(a):return a[0],tuple(k.casefold() for k in a[1])
for k,raw in [('columns',cols),('rows',rows)]:
 x=[norm(a) for a in raw]; y=[norm(a) for a in rec[k]];s=set(y);t=set(x)
 first=next((i for i,(a,b) in enumerate(zip(x,y)) if a!=b),None)
 print(k,'total',len(x),len(y),'first mismatch',first,'extra',len(t-s),'missing',len(s-t),'order', [e for e in x if e in s]==[e for e in y if e in t])
 if k=='columns':
  for col in list(t-s)[:8]:
   i=x.index(col)
   print('extra',i,'arity',len(col[1]),'variable rank',list(ref['before']['vars']).index(col[0]),'same symbol',sum(c[0]==col[0] for c in y),'used in',len(used[i]),'lines',[(rows[r][2],rows[r][3],rows[r][4]) for r in used[i][:8]],'fixed',cols[i][2])
   print('paramN label',[(i, [u in col[1] for u in a[0]]) for i,v in enumerate(ref['before']['params'].values()) if i==0 for a in v['records'][:3]])
print('options',list(ref['before']['models'][rec['model']]['options']))
