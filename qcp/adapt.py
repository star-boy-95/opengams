from pathlib import Path
import os
w=Path(os.environ['W'])
a=w/'a'
s=(w/'zcode/kit/swc.py').read_text()
s=s.replace(s.splitlines()[4],f'V={{"061":"{a}/base","062":"{Path.cwd()}"}}')
s=s.replace('    assert opengams.', '    print(opengams.__file__,flush=True)\n    assert opengams.').replace('stdout=subprocess.DEVNULL','stdout=None')
s=s.replace('dir="/data/tmp"','dir=os.environ["A"]').replace('ThreadPoolExecutor(8)','ThreadPoolExecutor(1)').replace('cache.mkdir(exist_ok=True); ','')
s=s.replace('cs.fetch(cache,e[0],e[1])','cache/(cs.slug(*e[:2])+".git")')
s=s.replace('    def go(t):', '''    import re
    def types(t):
        return re.findall(r"\\b(?:qcp|nlp|dnlp)\\b",(t[1]/t[2]).read_text(errors="ignore").lower())
    print("types",[(str(t[2]),sorted(set(types(t)))) for t in tasks if types(t)],flush=True)
    if os.environ.get("SCAN"):sys.exit()
    def go(t):
        print(str(t[2]),os.getloadavg(),flush=True)''')
s=s.replace('    if sys.argv[1]=="work":','    if sys.argv[1]=="work":')
s=s.replace('round(time.time()-a,1)','round(time.time()-a,4)')
(a/'swc.py').write_text(s)
