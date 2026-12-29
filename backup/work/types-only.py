import os,re,json
from pathlib import Path
w=Path(os.environ["WORK"])/"private"/"manage"
public=' '.join(s.read_text() for p in ['opengams/lang','opengams/solvers','crates/opengams-engine/src'] for s in Path(p).rglob('*.*') if s.suffix in ('.rs','.py'))
for o in sorted(w.glob('*/observed.json')):
 j=json.loads(o.read_bytes())
 e=j.get('error',j.get('unsupported',{}));m=e.get("message","")
 if m:
  tokens=re.findall(r"[a-zA-Z_0-9]+",m.lower())
  print(o.parent.name,e.get("kind"),e.get("line"),' '.join(x if re.search(r'["\']'+x+r'["\']',public) else '?' for x in tokens[:12]))
