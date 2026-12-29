import random,math,collections,opengams
from opengams.lang.ad import NLBinOp,NLConst,NLVar
from opengams.lang.precise import precise_interval
print(opengams.__file__,flush=True)
random.seed(26993)
for kind in ['smooth','kink','jump','domain']:
 stats=collections.Counter()
 for i in range(100):
    a,b=random.uniform(-1.8,1.8),random.uniform(-1.8,1.8)
    if kind=='smooth':b=a
    k=random.choice([.25,.5,2,3])
    jump=random.uniform(-1,1) if kind=='jump' else 0.
    if kind=='domain':
        left,right=f'sqr(x-({a}))-log(0.125-x)',f'sqr(x-({b}))-log(0.125+x)'
        def obj(x):return (x-(a if x<=0 else b))**2-math.log(.125+abs(x))
    else:
        left,right=f'sqr(x-({a}))-sqr({a})',f'{k}*sqr(x)-2*({b})*x+({jump})'
        def obj(x):return x*x-2*a*x if x<=0 else k*x*x-2*b*x+jump
    x=random.uniform(-1.9,1.9)
    seen=set()
    for n in range(3):
        side=x<=0
        if side in seen:
            stats['cycle']+=1
            break
        seen.add(side)
        src=f'variables x,z; x.lo=-2;x.up=2;x.l={x};equation e;e..z=e=ifthen({int(side)}, {left}, {right});model m /all/;solve m using dnlp minimizing z;'
        r=opengams.run_gams(src).solves[0].result
        if not r.is_optimal:
            stats['refused']+=1
            break
        x=r.primal[1]
        if (x<=0)!=side:continue
        lo,hi=precise_interval(NLVar(1),[0.,(x-1e-6,x+1e-6)])
        if lo<=0<=hi:
            stats['boundary']+=1
            break
        assert abs(r.objective_value-obj(x))<1e-6
        nearby=min(obj(x+j*1e-8) for j in range(-100,101) if -2<=x+j*1e-8<=2)
        assert nearby>=obj(x)-1e-6
        brute=min(obj(j/2000) for j in range(-4000,4001))
        stats['local only' if brute<obj(x)-1e-6 else 'grid best']+=1
        break
 assert sum(stats.values())==100
 print(kind,stats,flush=True)
