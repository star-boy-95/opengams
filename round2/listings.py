from run import *
paths=Path('collect.log').read_text().splitlines()
ids=[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,33,35,36,37,62,63,64,83,84,85,86,90,91,92,93,94,95,97,98,99,100,101,102,103,104,106,113,114,120,121,122,123]
for i in [-1,0]+ids:
 p=(base.parent/'refgams'/json.load(open('../refgams/manifest.json'))[-i]['gms'] if i<=0 else base/paths[i-1])
 s=p.read_text(errors='replace')
 if re.search(r'(?im)^\s*(?:\$call|\$include|execute\b|file\s|\$onecho)|\b(?:seq\s*=|gtap|testlib|gamslib)',s):print('screen',i,p);continue
 out=base/f'list{i}.json'
 if not out.exists():run(p,s,out)
