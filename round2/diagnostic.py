from run import *
for i in [10,33]:
 p=base/Path('collect.log').read_text().splitlines()[i-1]
 s=p.read_text(errors='replace')
 if i==10:s='option iterlim=10000000;\n'+s
 else:s=re.sub(r'(?im)^(Res[34]\(i,j\))\.\.',r'\1$(ord(i)<>ord(j))..',s)
 run(p,s,base/f'diagnostic{i}.json')
