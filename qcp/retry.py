"""swc.py work FILE OUT | swc.py all CACHE OUTDIR LIMIT JOBS: every public program with two checkouts, all values compared"""
import sys,os,json,math,pickle,subprocess,tempfile,shutil,time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
V={"061":"$WORK/a/base","062":"$HOME/.t3/worktrees/opengams/feat-ifthen-dnlp-92a0069cdadfd9b2"}
def work(file,out):
    sys.path.insert(0,os.environ["OGROOT"])
    import opengams,dataclasses; from opengams import run_gams; from opengams.errors import OpenGAMSError
    print(opengams.__file__,flush=True)
    assert opengams.__file__.startswith(os.environ["OGROOT"])
    f=Path(file); src=f.read_text(encoding="utf-8",errors="replace"); r={"v":opengams.__version__}
    try:
        c=run_gams(src,base_dir=str(f.parent),filename=f.name)
        r["solves"]=[(s.model_name,s.result.model_status.name,s.result.solve_status.name,s.result.objective_value,s.result.solver_name) for s in c.solves]
        for kind in ("sets","params","vars","eqs"):
            for n,sym in getattr(c,kind).items():
                for fl in dataclasses.fields(sym):
                    v=getattr(sym,fl.name)
                    if isinstance(v,(set,frozenset)): v=dict.fromkeys(v)
                    if isinstance(v,list) and kind=="sets": v={i:repr(x) for i,x in enumerate(v)}
                    if isinstance(v,dict): r[kind,n,fl.name]={repr(k):(x if isinstance(x,float) else repr(x)) for k,x in v.items()}
        r["stage"]="ok"
    except (OpenGAMSError,RecursionError) as e: r["stage"]="error";r["error"]=str(e) or type(e).__name__
    except Exception as e: r["stage"]="CRASH";r["error"]=f"{type(e).__name__}: {e}"
    pickle.dump(r,open(out,"wb"))
def one(folder,prog,v,limit):
    assert int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0])>2*1024*1024
    low=os.getloadavg()[0]<4
    t=tempfile.mkdtemp(dir=TMP); d=Path(t,"w"); shutil.copytree(folder,d); o=Path(t,"r.pkl"); a=time.time()
    env={**os.environ,"OGROOT":V[v],"HOME":t,"PYTHONDONTWRITEBYTECODE":"1","OMP_NUM_THREADS":"1","OPENBLAS_NUM_THREADS":"1"}
    try: subprocess.run([sys.executable,"-I",__file__,"work",str(d/prog),str(o)],cwd=(d/prog).parent,env=env,timeout=limit,stdout=None,stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired: r={"stage":"time"}
    else: r=pickle.load(open(o,"rb")) if o.exists() else {"stage":"CRASH","error":"no result"}
    r["sec"]=round(time.time()-a,4) if low and os.getloadavg()[0]<4 else None
    if "error" in r: r["error"]=r["error"].replace(str(d),"")
    shutil.rmtree(t); return r
def same(a,b):
    if isinstance(a,float) and isinstance(b,float): return a==b or (a!=a and b!=b) or abs(a-b)<=1e-9*max(1,abs(a),abs(b))
    return a==b
def diff(a,b):
    out=[]
    if a["stage"]!=b["stage"] or a.get("error")!=b.get("error"): out.append(f"{a['stage']}: {a.get('error','')[:300]}  ==>  {b['stage']}: {b.get('error','')[:300]}")
    if a["stage"]==b["stage"]=="ok":
        for i,(x,y) in enumerate(zip(a["solves"],b["solves"])):
            if x[:3]!=y[:3] or not same(x[3] or 0.0,y[3] or 0.0): out.append(f"solve {i}: {x} ==> {y}")
        if len(a["solves"])!=len(b["solves"]): out.append("number of solves")
        for k in a.keys()|b.keys():
            if isinstance(k,tuple):
                x,y=a.get(k),b.get(k)
                if x is None or y is None: out.append(f"{k} only in one"); continue
                d=[(i,x.get(i),y.get(i)) for i in x.keys()|y.keys() if not same(x.get(i),y.get(i))]
                if d: out.append(f"{k}: {len(d)} of {len(x)}/{len(y)} differ, e.g. {sorted(d,key=repr)[:3]}")
                elif list(x)!=list(y): out.append(f"{k}: order only")
    return out
if __name__=="__main__":
    if sys.argv[1]=="work": work(*sys.argv[2:]); sys.exit()
    import importlib.util
    cache,outd,limit,jobs=Path(sys.argv[2]),Path(sys.argv[3]),float(sys.argv[4]),int(sys.argv[5]); outd.mkdir(exist_ok=True)
    sp=importlib.util.spec_from_file_location("cs",V["062"]+"/scripts/corpus_sweep.py"); cs=importlib.util.module_from_spec(sp); sys.modules["cs"]=cs; sp.loader.exec_module(cs)
    TMP=tempfile.mkdtemp(prefix="swc",dir=os.environ["A"]); tasks=[]
    with ThreadPoolExecutor(1) as p: arch=list(p.map(lambda e:cache/(cs.slug(*e[:2])+".git"),cs.CORPUS))
    for e,a in zip(cs.CORPUS,arch):
        f=Path(TMP,"src-"+cs.slug(e[0],e[1])); cs.unpack(a,e[1],f)
        tasks+=[(e[0],f,x.relative_to(f)) for x in cs.main_files(f)[0]]
    print("programs",len(tasks),flush=True)
    import re
    def types(t):
        return re.findall(r"\b(?:qcp|nlp|dnlp)\b",(t[1]/t[2]).read_text(errors="ignore").lower())
    print("types",[(str(t[2]),sorted(set(types(t)))) for t in tasks if types(t)],flush=True)
    if os.environ.get("SCAN"):sys.exit()
    tasks.sort(key=lambda t:bool(types(t)))
    tasks=[t for t in tasks if t[2].name in ("ARO-GEP.gms","8 DEDhydro24hrs.gms")]
    def go(t):
        print(str(t[2]),os.getloadavg(),flush=True)
        a,b=(one(t[1],t[2],v,limit) for v in V); return t,a,b,diff(a,b)
    from collections import Counter
    st={v:Counter() for v in V}; bad=0; js=[]
    with ThreadPoolExecutor(jobs) as p:
        for t,a,b,d in p.map(go,tasks):
            st["061"][a["stage"]]+=1; st["062"][b["stage"]]+=1; js.append({"types":types(t),"f":f"{t[0]}/{t[2]}","a":a["stage"],"b":b["stage"],"ea":a.get("error"),"eb":b.get("error"),"sa":a["sec"],"sb":b["sec"],"solves":len(b.get("solves",[])),"d":d})
            if d: bad+=1; print(f"DIFF {t[0]}/{t[2]} [{a['sec']}s {b['sec']}s]\n    "+"\n    ".join(x[:700] for x in d[:8])+(f"\n    ... {len(d)} in all" if len(d)>8 else ""),flush=True)
    json.dump(js,open(outd/"r.json","w"),indent=1); print("STAGES",{k:dict(v) for k,v in st.items()}); print("DIFFERENT",bad,"DONE")
    shutil.rmtree(TMP)
