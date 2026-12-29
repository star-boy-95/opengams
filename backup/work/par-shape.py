from pathlib import Path
import gzip,json,os,re,sys
j=Path(os.environ["WORK"])/"private/manage"/('job-'+sys.argv[1])
with gzip.open(j/'expected.gz') as f: ref=json.load(f)[0]
b=ref['before']
sets=b['sets'];params=b['params'];aliases=b['aliases'];fields=b['vars']|b['eqs']
names={}
targets={list(params)[int(i)]:'target'+i for i in sys.argv[2:]}
def t(m):
 v=m[0].lower()
 if v.startswith(("'",'"')):return "'text'"
 if v[0].isnumeric():return 'n'
 if v in targets:return targets[v]
 if v in ['set','scalar','scalars','parameter','parameters','variable','variables','option','clear','kill','loop','sum','prod','max','min','smin','smax','ord','card','sqr','sqrt','sameas','diag','log','exp','and','or','not','power','ncpvupow','ncpvusin','e','l','g','n','ifthen','gt','ge','lt','le','load','gdxin','gdxxrw','execute','execute_unload','execute_load','execute_loadpoint','onmultir','onmulti','offmulti','onmultir','if','ifi','ifthen','else','endif','eps','yes','no']:return v
 if v not in names:
  kind='S' if v in sets else 'A' if v in aliases else 'P' if v in params else 'F' if v in fields else 'X'
  names[v]=kind+str(len(names))
 return names[v]
def shape(line):
 if line.startswith(('*',)):return ''
 return re.sub(r"""'[^']*'|"[^"]*"|[\w]+""",t,line)
pat=re.compile('(?i)\\b('+'|'.join(re.escape(n) for n in targets)+')\\b')
hits=0
for path in (j/'inputs').rglob('*'):
 if not path.is_file() or path.suffix.casefold() not in ['.gms','.inc','.dat','.txt'] or path.stat().st_size>10000000:continue
 src=path.read_text(errors='ignore')
 for line in src.splitlines():
  if pat.search(line) and not line.startswith('*'):
   if hits<30:print(shape(line)[:140])
   hits+=1
print('count',hits)
