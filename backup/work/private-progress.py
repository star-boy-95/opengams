from pathlib import Path
import os,json,sys,re
from types import SimpleNamespace
from run import cases,replay,ROOT
w=Path(os.environ["WORK"])
args=SimpleNamespace(work=w,trust_model=True,timeout=120,bin=w/'timing/target/release/ogrun' if '--profile' in sys.argv else ROOT / ("target/debug/ogrun" if '--debug' in sys.argv else "target/release/ogrun"))
patterns=re.compile(r"^(?:preprocessor directive )?(\$(?:batinclude|macro|onembeddedcode|if|ifi|ifthen|call|gdxin|load|unload|set|else|clear|include|goto|label|on|off)[a-z]*|scalar|parameters|parameter|sets|set|acronym|acronyms|variable|equation|option|model|solve|loop|abort|put|file|execute_unload|execute_load)(?:$|[ :])")
for name,job,folder in reversed(list(cases("manage",args))):
 if any(x.startswith("step-") for x in sys.argv) and name not in sys.argv:continue
 out,_=replay(job,"rust",args,folder)
 e=out.get("error",out.get("unsupported",{}))
 s=e.get("message","")
 m=patterns.match(s.lower())
 msg=m[1] if m else "other"
 print(name,e.get("kind"),e.get("line"),len(e.get("chain",[])),msg)
 if '--write' in sys.argv:
  (folder.parent/'observed.json').write_text(json.dumps(out))
