import os,sys,json
from pathlib import Path
sys.path.insert(0,str(Path.cwd()/"crates"/"parity"))
from reference import observe
for prog in sys.stdin.read().split("\n---\n"):
 if not prog.strip():continue
 result=observe({"source":prog,"options":{"check_only":"--check" in sys.argv}})[0]
 if "error" in result: print(result["error"]);continue
 if "--both" in sys.argv:print("before", result.get("before"))
 st=result["state"]
 print({k:v for k,v in st.items() if v and k not in ("names", "labels", "sets","aliases")})
 if result["solves"]: print(result["solves"])
