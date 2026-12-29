from pathlib import Path
import subprocess,re
for d in Path('../zcode/corpus-cache').glob('*.git'):
 if re.search('paopis|manage|gtap|worldbank',d.name,re.I):continue
 a=subprocess.run(['git','-C',str(d),'ls-tree','-r','--name-only',d.name.split('@')[-1][:10]],capture_output=True,text=True)
 print(d.name,a.returncode,[p for p in a.stdout.splitlines() if re.search(r'\.lst$|(?:results?|output).*(?:xlsx|gdx|csv)$',p,re.I)][:4])
