import sys,math
from pathlib import Path
from opengams.gdx.binary import GdxFile
a,b=Path(sys.argv[1]),Path(sys.argv[2]); print(sys.argv[3])
skip={'restot','resgen','resusd','prep','heapsize','solve','totsec','post','final'}
for f in sorted((b/'outputs').glob('*.gdx')):
    n=diff=miss=0; worst=(0,'')
    with GdxFile(a/'outputs'/f.name) as l,GdxFile(f) as r:
        l.acronyms=r.acronyms=[s.lower() for s in {**l._acronyms,**r._acronyms}.values()]
        miss+=len(l.symbols.keys()^r.symbols.keys())
        for k in l.symbols.keys()&r.symbols.keys():
            x,y=({tuple(s.lower() for s in ix):v for ix,v in g.load(k).records.items()} for g in (l,r))
            for ix in x.keys()|y.keys():
                if any(s.lower() in skip for s in ix): continue
                if ix not in x or ix not in y: miss+=1; continue
                u,v=x[ix],y[ix]; u=u if isinstance(u,tuple) else (u,); v=v if isinstance(v,tuple) else (v,)
                for p,q in zip(u,v):
                    n+=1
                    if p!=q and isinstance(p,float) and isinstance(q,float) and not (math.isnan(p) and math.isnan(q)):
                        diff+=1; e=abs(p-q)/max(abs(p),abs(q),1e-6); worst=max(worst,(e,f"{k}{ix} {p} {q}"))
    print("  ",f.name,"numbers",n,"different",diff,"missing",miss,"largest relative",worst[0],worst[1][:120])
