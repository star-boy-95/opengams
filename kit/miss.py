import sys
from collections import Counter
from opengams.gdx.binary import GdxFile
c=Counter(); ex={}
with GdxFile(sys.argv[1]+"/outputs/baseline.gdx") as l,GdxFile(sys.argv[2]+"/outputs/baseline.gdx") as r:
    l.acronyms=r.acronyms=[s.lower() for s in {**l._acronyms,**r._acronyms}.values()]
    print("symbols on one side",l.symbols.keys()^r.symbols.keys())
    for k in l.symbols.keys()&r.symbols.keys():
        x,y=(g.load(k).records for g in (l,r))
        for ix in x.keys()^y.keys(): c[k]+=1; ex[k]=(ix,x.get(ix,y.get(ix)))
print(c); print(ex)
