from run import *
for i in [35,37,114,10,33,5,6,7,11,8,9,12]:
 p=(base/Path('collect.log').read_text().splitlines()[i-1])
 run(p,p.read_text(errors='replace'),base/f'clean{i}.json')
