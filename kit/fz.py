import random,sys,pickle,time
def gen(seed):
    r=random.Random(seed); fam=seed%10; n=r.randint(2,6); X=[f"x{i}" for i in range(1,n+1)]
    c=lambda a=3:round(r.uniform(-a,a),r.choice([0,1,3]))
    p=lambda:f"({c()})" 
    rows=[];bnd=[];init=[];solver="nlp"
    lin=lambda k=None:" + ".join(f"{p()}*{x}" for x in r.sample(X,k or r.randint(1,n)))
    if fam in(0,1): # convex least squares, dependent rows, scales
        s=[10**r.uniform(-7,5) if fam else 1 for _ in X]
        obj=" + ".join(f"sqr(({x}-({c()*k:.6g}))/{k:.6g})" for x,k in zip(X,s))
        a=" + ".join(f"{x}" for x in X); rows.append(f"{a} =e= {sum(s)*r.uniform(.5,2):.8g}"); 
        if r.random()<.6: rows.append(f"2*({a}) =e= {0 if 0 else 2}*({rows[0].split('=e=')[1]})")
        for x,k in zip(X,s):
            if r.random()<.6: bnd.append(f"{x}.lo={r.choice([0,k*1e-3]):.6g};")
        solver=r.choice(["nlp","qcp"])
    elif fam==2: # indefinite quadratic
        obj=" + ".join(f"{p()}*{a}*{b}" for a in X for b in X if a<=b and r.random()<.7) or "x1*x2"
        if r.random()<.6: rows.append(f"{lin()} {r.choice(['=e=','=l=','=g='])} {c()}")
        bnd=[f"{x}.lo=-{r.randint(1,4)}; {x}.up={r.randint(1,4)};" for x in X if r.random()<.9]
        if r.random()<.4: init=[f"{x}.l=0;" for x in X]
    elif fam==3: # ratios with a free scale
        obj=" + ".join(f"sqr({a}/{b} - {r.uniform(.3,3):.3f})" for a,b in zip(X,X[1:]+X[:1])); bnd=[f"{x}.lo=1e-6; {x}.up={r.choice([2,100])}; {x}.l={r.uniform(.2,2):.3f};" for x in X]
    elif fam==4: # bilinear rows
        obj=" + ".join(f"sqr({x}-{p()})" for x in X); rows=[f"{a}*{b} {r.choice(['=e=','=l=','=g='])} {c(2)}" for a,b in [r.sample(X,2) for _ in range(r.randint(1,2))]]
        init=[f"{x}.l={c()};" for x in X] if r.random()<.6 else []
    elif fam==5: # flat and quartic
        obj=" + ".join(r.choice([f"sqr(sqr({x}-{p()}))",f"sqr({x})",f"-0.01*sqr({x})",f"power({x},3)",f"{x}*{r.choice(X)}",f"sqr({x}-{r.choice(X)})"]) for x in X); bnd=[f"{x}.lo=-2; {x}.up=2;" for x in X]
        if r.random()<.5: init=[f"{x}.l=0;" for x in X]
    elif fam==6: # very different sizes: rounding decides
        a,b=r.sample(X,2); k=10**r.randint(6,17); obj=f"{k}*sqr({a}+{b}) {r.choice('+-')} {10**-r.randint(0,6):g}*sqr({a}-{b})"+"".join(f" + sqr({x})" for x in X if x not in(a,b)); bnd=[f"{x}.lo=-5; {x}.up=5;" for x in X]
        if r.random()<.5: init=[f"{x}.l={c()};" for x in X]
    elif fam==7: # tiny objective or coefficients
        k=10**-r.uniform(4,12); obj=f"{k:.4g}*("+" + ".join(f"{r.uniform(.5,3):.2f}*sqr({x})" for x in X)+")"; rows=[" + ".join(X)+" =e= 1"]; 
        if r.random()<.5: rows.append(f"{X[0]}/{10**-r.uniform(3,9):.3g} + {X[1]} =g= {c()}")
        bnd=[f"{x}.lo=0;" for x in X]
    elif fam==8: # other functions
        obj=" + ".join(r.choice([f"exp({x})-{x}",f"sqr({x})",f"abs({x}-1)",f"{x}*log({x}+3)"]) for x in X); solver=r.choice(["dnlp"]); bnd=[f"{x}.lo=-2; {x}.up=2;" for x in X]
    else: # rational, infeasible ones too
        obj=" + ".join(f"{abs(c())+.1}*{x} + {abs(c())+.1}/{x}" for x in X); bnd=[f"{x}.lo=1e-3; {x}.up={r.choice([1,10])}; {x}.l=1;" for x in X]; rows=[f"{a}/({b}+1) {r.choice(['=l=','=g=','=e='])} {r.uniform(0,3):.2f}" for a,b in [r.sample(X,2) for _ in range(r.randint(0,2))]]
    sense=r.choice(["min","min","max"]) if fam in(2,5,6) else "min"
    if fam in (0,1,7) and r.random()<.3: obj=f"-({obj})"; sense="max"
    il=r.choice(["","","","option iterlim=60;"])
    E="".join(f" c{i}.. {e};" for i,e in enumerate(rows)); names=["e"]+[f"c{i}" for i in range(len(rows))]
    return f"Variables z,{','.join(X)}; Equations {','.join(names)}; e.. z =e= {obj};{E} {' '.join(bnd)} {' '.join(init)} Model m /all/; {il} Solve m using {solver} {sense} z;"
def problem(seed):
    from opengams.lang.runtime import GAMSRuntime
    return GAMSRuntime(check_only=True).run_source(gen(seed)).solves[-1].problem
if __name__=="__main__":
    from opengams.solvers.registry import solve_problem
    out={}; a,b=int(sys.argv[1]),int(sys.argv[2])
    for s in range(a,b):
        try:
            p=problem(s); t=time.time(); r=solve_problem(p, solver_name="ipopt" if s%3==0 else None); out[s]=(r.model_status.name,r.solve_status.name,r.objective_value,r.primal,r.duals,r.reduced_costs,r.equation_levels,r.iterations,r.message,time.time()-t)
        except Exception as e: out[s]=("EXC",repr(e))
    pickle.dump(out,open(f"{sys.argv[3]}.{a}","wb"))
