from pathlib import Path
from openpyxl import load_workbook
import json,re,math,csv,collections,opengams
for p in sorted(Path('.').glob('sim-*.json')):
 n=p.stem[4:];a=json.load(open(p))
 if 'error' in a or n.startswith('Table'):a=json.load(open('check'+p.name))
 print(n,opengams.__file__)
 rows=[];seen=set();unmapped=[]
 def check(label,ref,actual):
  x=0 if str(ref).lower()=='eps' else float(ref)
  t='missing' if actual is None else 'tight' if math.isclose(x,actual,rel_tol=1e-8,abs_tol=1e-8) else 'close' if math.isclose(x,actual,rel_tol=1e-4,abs_tol=1e-5) else 'diff'
  rows.append([label,ref,actual,t])
 if n=='SIGASUS':
  r=csv.reader(open('SIGASUS/results.csv',errors='replace'));cols=next(r);v=dict((tuple(k),x) for k,x in a['summary'])
  for line in r:
   for col,x in zip(cols[1:],line[1:]):check(col+' '+line[0],x,v[line[0].lower(),col.lower()])
 else:
  book=n[:6] if n.startswith('Fig2-') else n.replace(' ','-') if n.startswith('Fig') else n
  w=load_workbook('mark/'+book+'.xlsx',data_only=True)
  s=Path('mark',n+'.gms').read_text(errors='replace')
  for k,sh,rg in re.findall(r'(?im)^execute .*?par=\s*(\w+) rng=(\w+)!([A-Z0-9:]+)',s):
   if sh not in w.sheetnames:unmapped.append(sh);continue
   cells=w[sh][rg];k=k.lower();vals={tuple(t):x for t,x in a[k]}
   for row in cells[1:]:
    for head,c in zip(cells[0][1:],row[1:]):
     if not isinstance(c.value,(int,float)) and str(c.value).lower()!='eps':continue
     key=(str(row[0].value).lower(),str(head.value).lower())
     if n=="Fig2-B-LGMC" and k=="results1e": key=(key[0],"profshr")
     if n=="Fig6a 6b" and key[1]=="domestic sales":continue
     if isinstance(row[0].value,(float,int)):
      idx=[i for (i,j),x in a["results1"] if j=="tcost" and abs(x-row[0].value)<1e-9];assert len(idx)==1;key=(idx[0],key[1])
     if key not in vals and k=="results1d" and key[0].startswith("i"):vals[key]=0.
     assert (sh,c.coordinate) not in seen;seen.add((sh,c.coordinate))
     check(sh+'!'+c.coordinate+' '+k+' '+str(key),c.value,vals.get(key))
 if n=="Fig6a 6b":
  from opengams.gdx.exchange import open_data
  v={tuple(t):x for t,x in a["results1h"]}
  for t,x in open_data("mark/Fig6a-6b.gdx").load("RESULTS1h").records.items():check("GDX "+str(t),x,v.get(tuple(i.lower() for i in t)))
 print(collections.Counter(r[-1] for r in rows),unmapped,[r for r in rows if r[-1] in ('missing','diff')][:2])
 with open('cells-'+n+'.csv','w') as f:csv.writer(f).writerows(rows)
