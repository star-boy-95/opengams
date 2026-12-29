from pathlib import Path
import os,json,sys,gzip
w=Path(os.environ["WORK"])
rows=list(map(json.loads,(w/"public.jsonl").read_text().splitlines()))
for i in list(map(int,sys.argv[1:])):
 row=rows[i]
 path=next((w/'public').rglob(row["name"].split("/")[-1]))
 if path.is_file():
  source=path.read_text(errors="replace")
  (w/f"case-{i}.gms").write_text(source)
  print(i,path.name, [line.strip()[:67] for line in source.splitlines() if 'optcr' in line.lower()][:2])
  r=json.load(gzip.open(w/"oracle"/(row["key"]+".gz")))[0]
  if r.get("solves"):
   s=r["solves"][0]
   print({k:s[k] for k in ("model_status","solve_status","best_bound","objective","mip_gap")})
   print({k:v for k,v in r['state']['models'][s["model"].lower()]['results'].items() if k in ('numnopt','maxinfes','numinfes','absgap','relgap')})
