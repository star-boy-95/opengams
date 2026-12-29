from pathlib import Path
import gzip,json,os,re,sys
j=Path(os.environ["WORK"])/"private/manage"/('job-'+sys.argv[1])
with gzip.open(j/'observed.gz') as f: out=json.load(f)
e=out.get('unsupported',out.get("error",{}))
s=e.get('message','');m=re.search(r"index '(\w+)'",s)
target=(list(out["before"]["vars"])[int(sys.argv[3])] if len(sys.argv)>3 else m[1] if m else "__")
suffix=Path(e.get('file') or '').name
root=j/'inputs'
srcs=list(root.rglob(suffix)) if suffix else []
print('file matches',len(srcs))
if len(srcs)!=1:sys.exit(1)
src=srcs[0].read_text(errors='replace').splitlines()
line=(int(sys.argv[2]) if len(sys.argv)>2 else e["line"])-1
b=out['before']
sets=b['sets'];params=b['params'];aliases=b['aliases'];fields=b['vars']|b['eqs']
names={}
def t(m):
 v=m[0].lower()
 if v.startswith(("'",'"')):return "'text'"
 if v[0].isnumeric():return 'n'
 if v==target:return 'INDEX'
 if v in ['sum','prod','max','min','smin','smax','ord','card','sqr','sqrt','sameas','diag','log','exp','and','or','not','power','ncpvupow','ncpvusin','e','l','g','n','ifthen','gt','ge','lt','le']:return v
 if v not in names:
  kind='S' if v in sets else 'A' if v in aliases else 'P' if v in params else 'F' if v in fields else 'X'
  names[v]=kind+str(len(names))
 return names[v]
def shape(line):
 if line.startswith(('*','$')):return ''
 return re.sub(r"""'[^']*'|"[^"]*"|[\w]+""",t,line)
cols,rows,used=json.loads((j.parent.parent/('row'+sys.argv[1]+'.json')).read_bytes())
index=int(sys.argv[2])
target=cols[index][0]
row_name=rows[used[index][0]][0]
hits=0
for path in root.rglob('*'):
 if not path.is_file() or path.suffix.casefold() not in ['.gms','.inc','.dat','.txt'] or path.stat().st_size>10000000:continue
 src=path.read_text(errors='ignore')
 for line in re.findall(r'(?im)^\s*'+re.escape(row_name)+r'(?=[\s(.$])[^;]{0,3000};',src):
  if '..' in line and target in line.lower():
   hits+=1
   print('match',hits)
   for line0 in line.splitlines()[:38]:print(shape(line0)[:173])
for sym,repl in names.items():
 if repl not in {"F17","P18"}:continue
 a=(fields|params)[sym];key=cols[index][1]
 out=[]
 for k in ("lower","upper","level","records"):
  for pair in a.get(k,[]):
   if pair[0]==key:out.append((k,'zero' if pair[1]==0 else 'nonzero'))
 print(repl,out,'scalar',len(a["domain"])==0,'zero defaults',[k for k,v in enumerate(a.get("defaults",[])) if v==0])
print('total',hits)
