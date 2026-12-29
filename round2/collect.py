from pathlib import Path
import urllib.request as u,urllib.parse,json,re,hashlib
def get(url):
 with u.urlopen(url,timeout=25) as f:return f.read(6000000)
for line in open('repos'):
 owner,name,_,sha=line.strip().split('/')
 repo=owner+'/'+name;d=Path('pairs',owner);d.mkdir(parents=True,exist_ok=True)
 try:
  t=d/'tree.json'
  if not t.exists():t.write_bytes(get('https://api.github.com/repos/'+repo+'/git/trees/'+sha+'?recursive=1'))
  files={i['path'].lower():i for i in json.loads(t.read_bytes())['tree'] if i['type']=='blob'}
  def fetch(i):
   b=get('https://raw.githubusercontent.com/'+repo+'/'+sha+'/'+urllib.parse.quote(i['path']))
   assert hashlib.sha1(b'blob %d\0'%len(b)+b).hexdigest()==i['sha']
   return b
  lic='None found'
  for k,i in files.items():
   if k in ['license','license.md','license.txt']:
    lic=fetch(i).decode(errors='replace').strip()[:90];break
  (d/'SOURCE.md').write_text('https://github.com/'+repo+'/tree/'+sha+'\n'+lic+'\n')
  for k,i in files.items():
   if not k.endswith('.gms') or k[:-3]+'lst' not in files or re.search('gtap|manage|trnsport|transport.gms|gamslib|testlib|worldbank|license',k):continue
   j=files[k[:-3]+'lst']
   if i['size']>300000 or j['size']>5000000:continue
   dest=d/i['path'];assert dest.resolve().is_relative_to(d.resolve())
   if dest.with_suffix('.lst').exists():continue
   try:
    g=fetch(i)
    if re.search(rb'SEQ\s*=|gtap|world bank|gamslib|testlib|\bmanage\b',g,re.I):continue
    l=fetch(j)
    if b'MODEL STATUS' not in l or re.search(rb'SEQ\s*=|gtap|world bank|gamslib|testlib',l,re.I):continue
    dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(g);dest.with_suffix('.lst').write_bytes(l);print(dest,flush=True)
   except Exception as e:print(k,e,flush=True)
 except Exception as e:print(repo,e,flush=True)
