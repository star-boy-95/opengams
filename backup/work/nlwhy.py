from pathlib import Path
import gzip,json,os,re,sys
j=Path(os.environ["WORK"])/"private/manage"/('job-'+sys.argv[1])
with gzip.open(j/'observed.gz') as f: out=json.load(f)
e=out.get('unsupported',out.get("error",{}));s=e.get('message','')
pub=' '.join(s.read_text() for p in ['opengams/lang','opengams/solvers','crates/opengams-engine/src'] for s in Path(p).rglob('*.*') if s.suffix in ('.rs','.py'))
allowed=set(re.findall(r'(?:^|\b)[A-Za-z0-9_]+\b',' '.join(re.findall('"(?:[^"{}\\n]*)(?:"|\\{)',pub))))
print(e.get('kind'),e.get("line"),[x if x in allowed and not x.isdigit() else '?' for x in re.findall(r'[a-zA-Z0-9_]+',re.sub(r"(['\"]).*?\1"," REDACTED ",s))[:36]])
